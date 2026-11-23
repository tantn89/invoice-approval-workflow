"""Google Sheets ledger over the Sheets v4 REST API with a service account.

Rows go to one tab (default `ledger`, columns A..O = ports.LEDGER_COLUMNS, header in row 1).
Only the tab name of the configured range is used; the column span always follows
LEDGER_COLUMNS, so an older `ledger!A:N` setting keeps working after a column is added.
Lookups read the tab once per call; that is fine for demo-sized ledgers (thousands of rows).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Protocol
from urllib.parse import quote

from ..invoice_schemas import normalize_key_part, normalize_vendor
from ..retry_policy import PermanentError, TransientError
from .ports import LEDGER_COLUMNS, LEDGER_STATUS_REJECTED, LedgerRow

API = "https://sheets.googleapis.com/v4/spreadsheets"
SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]
COL = {name: i for i, name in enumerate(LEDGER_COLUMNS)}
LAST_COLUMN = chr(ord("A") + len(LEDGER_COLUMNS) - 1)  # fine while there are <= 26 columns


class HttpResponse(Protocol):
    status_code: int

    def json(self) -> Any: ...


class HttpSession(Protocol):
    def request(self, method: str, url: str, **kwargs: Any) -> HttpResponse: ...


def service_account_session(key_file: Path) -> HttpSession:
    """Authorized requests session; the key file is read by google-auth, never logged."""
    from google.auth.transport.requests import AuthorizedSession
    from google.oauth2 import service_account

    # google-auth ships without complete type hints.
    creds = service_account.Credentials.from_service_account_file(  # type: ignore[no-untyped-call]
        str(key_file), scopes=SCOPES)
    session: HttpSession = AuthorizedSession(creds)  # type: ignore[no-untyped-call]
    return session


class GoogleSheetsLedger:
    def __init__(self, session: HttpSession, spreadsheet_id: str,
                 range_a1: str = "ledger!A:O") -> None:
        self._s = session
        self._id = spreadsheet_id
        self._tab = range_a1.split("!", 1)[0]
        self._range = f"{self._tab}!A:{LAST_COLUMN}"
        self._header = f"{self._tab}!A1:{LAST_COLUMN}1"

    def _req(self, method: str, path: str, **kwargs: Any) -> Any:
        url = f"{API}/{self._id}{path}"
        try:
            resp = self._s.request(method, url, timeout=30, **kwargs)
        except Exception as exc:  # transport/auth refresh errors: type only
            raise TransientError(f"sheets {method}: {type(exc).__name__}") from None
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"sheets {method}: HTTP {resp.status_code}")
        if resp.status_code >= 400:
            try:
                msg = str(resp.json().get("error", {}).get("message", ""))[:200]
            except ValueError:
                msg = ""
            raise PermanentError(f"sheets {method}: HTTP {resp.status_code} {msg}")
        return resp.json() if resp.status_code != 204 else {}

    def _values(self, a1: str) -> list[list[str]]:
        data = self._req("GET", f"/values/{quote(a1)}")
        rows: list[list[str]] = data.get("values", [])
        return rows

    def _data_rows(self) -> list[list[str]]:
        return [r for r in self._values(self._range)[1:] if r]

    @staticmethod
    def _cell(row: list[str], column: str) -> str:
        i = COL[column]
        return row[i] if i < len(row) else ""

    def find_by_idempotency_key(self, key: str) -> str | None:
        for n, row in enumerate(self._values(self._range), start=1):
            if n > 1 and self._cell(row, "idempotency_key") == key:
                return f"sheets:{self._tab}!{n}"
        return None

    def has_invoice(self, vendor_key: str, number_key: str) -> bool:
        return any(normalize_vendor(self._cell(r, "vendor_name")) == vendor_key
                   and normalize_key_part(self._cell(r, "invoice_number")) == number_key
                   and self._cell(r, "status") != LEDGER_STATUS_REJECTED
                   for r in self._data_rows())

    def append(self, row: LedgerRow) -> str:
        data = self._req("POST", f"/values/{quote(self._range)}:append",
                         params={"valueInputOption": "RAW", "insertDataOption": "INSERT_ROWS"},
                         json={"values": [row.values()]})
        updated = data.get("updates", {}).get("updatedRange", self._range)
        return f"sheets:{updated}"

    def ensure_tab_and_header(self) -> bool:
        """Create the tab if missing and write the header row if empty. True if changed."""
        meta = self._req("GET", "", params={"fields": "sheets.properties.title"})
        titles = {s["properties"]["title"] for s in meta.get("sheets", [])}
        changed = False
        if self._tab not in titles:
            self._req("POST", ":batchUpdate",
                      json={"requests": [{"addSheet": {"properties": {"title": self._tab}}}]})
            changed = True
        if self._values(self._header) != [list(LEDGER_COLUMNS)]:
            self._req("PUT", f"/values/{quote(self._header)}",
                      params={"valueInputOption": "RAW"}, json={"values": [list(LEDGER_COLUMNS)]})
            changed = True
        return changed

    def delete_row(self, row_number: int) -> None:
        """Remove one sheet row (1-based); used to clean up smoke-test rows."""
        if row_number < 2:
            raise ValueError("refusing to delete the header row")
        meta = self._req("GET", "", params={"fields": "sheets.properties"})
        sheet_id = next(s["properties"]["sheetId"] for s in meta["sheets"]
                        if s["properties"]["title"] == self._tab)
        self._req("POST", ":batchUpdate", json={"requests": [{"deleteDimension": {"range": {
            "sheetId": sheet_id, "dimension": "ROWS",
            "startIndex": row_number - 1, "endIndex": row_number}}}]})
