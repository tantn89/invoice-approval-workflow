"""Sheet tabs the n8n build uses next to the shared `ledger` tab.

- `n8n_processed`: one row per delivery (idempotency key = sha256(message id + attachment
  sha256)). It makes re-delivery a no-op, holds the pending approval state the poller needs,
  and records the outcome.
- `n8n_claims`: append-only claim rows. Sheets has no unique constraint, but it orders
  appended rows, so the first fresh row for a claim key decides which execution may go on
  (a delivery, or the decision on a press). Rows older than a day can be deleted.
- `n8n_dead_letter`: one row per failed n8n execution, written by the error workflow.

The n8n Google Sheets nodes map fields to these headers by name, so the column tuples here
are the contract; a test checks that the exported workflows produce exactly these fields.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from ..adapters.google_sheets_ledger import API, HttpSession
from ..adapters.ports import LEDGER_COLUMNS, LEDGER_SOURCE

PROCESSED_TAB = "n8n_processed"
PROCESSED_COLUMNS = (
    "idempotency_key", "approval_id", "message_id", "filename", "attachment_sha256",
    "received_at", "execution_id", "status", "route", "reasons", "vendor_name",
    "invoice_number", "currency", "total", "telegram_message_id", "ledger_row_json",
    "decided_by", "decided_at", "error",
)
CLAIMS_TAB = "n8n_claims"
CLAIMS_COLUMNS = ("claim_key", "execution_id", "claimed_at")
DEAD_LETTER_TAB = "n8n_dead_letter"
DEAD_LETTER_COLUMNS = ("failed_at", "workflow", "execution_id", "node", "error",
                       "idempotency_key")
LEDGER_TAB = "ledger"


def column_letter(index: int) -> str:
    """0 -> A, 25 -> Z, 26 -> AA."""
    out = ""
    index += 1
    while index:
        index, rem = divmod(index - 1, 26)
        out = chr(ord("A") + rem) + out
    return out


class SheetTabs:
    """Minimal Sheets v4 calls for tab setup; errors raise with the HTTP status only."""

    def __init__(self, session: HttpSession, spreadsheet_id: str) -> None:
        self._s, self._id = session, spreadsheet_id

    def _req(self, method: str, path: str, **kwargs: Any) -> Any:
        resp = self._s.request(method, f"{API}/{self._id}{path}", timeout=30, **kwargs)
        if resp.status_code >= 400:
            raise RuntimeError(f"sheets {method} {path.split('?')[0][:40]}: "
                               f"HTTP {resp.status_code}")
        return resp.json() if resp.status_code != 204 else {}

    def titles(self) -> set[str]:
        meta = self._req("GET", "", params={"fields": "sheets.properties.title"})
        return {s["properties"]["title"] for s in meta.get("sheets", [])}

    def values(self, a1: str) -> list[list[str]]:
        rows: list[list[str]] = self._req("GET", f"/values/{quote(a1)}").get("values", [])
        return rows

    def put(self, a1: str, rows: list[list[str]]) -> None:
        self._req("PUT", f"/values/{quote(a1)}", params={"valueInputOption": "RAW"},
                  json={"values": rows})

    def ensure_tab(self, tab: str, header: tuple[str, ...]) -> bool:
        """Create the tab if missing and write the header row if it differs."""
        changed = False
        if tab not in self.titles():
            self._req("POST", ":batchUpdate",
                      json={"requests": [{"addSheet": {"properties": {"title": tab}}}]})
            changed = True
        a1 = f"{tab}!A1:{column_letter(len(header) - 1)}1"
        if self.values(a1) != [list(header)]:
            self.put(a1, [list(header)])
            changed = True
        return changed

    def backfill_ledger_source(self) -> int:
        """Rows written before the `source` column existed came from the code-first build."""
        source_col = column_letter(LEDGER_COLUMNS.index("source"))
        rows = self.values(f"{LEDGER_TAB}!A:{source_col}")
        filled = 0
        for n, row in enumerate(rows[1:], start=2):
            has_key = len(row) > 1 and row[1].strip() != ""
            has_source = len(row) >= len(LEDGER_COLUMNS) and row[-1].strip() != ""
            if has_key and not has_source:
                self.put(f"{LEDGER_TAB}!{source_col}{n}", [[LEDGER_SOURCE]])
                filled += 1
        return filled

    def prepare(self) -> dict[str, Any]:
        return {
            "ledger_header_changed": self.ensure_tab(LEDGER_TAB, LEDGER_COLUMNS),
            "ledger_rows_backfilled": self.backfill_ledger_source(),
            "processed_tab_changed": self.ensure_tab(PROCESSED_TAB, PROCESSED_COLUMNS),
            "claims_tab_changed": self.ensure_tab(CLAIMS_TAB, CLAIMS_COLUMNS),
            "dead_letter_tab_changed": self.ensure_tab(DEAD_LETTER_TAB, DEAD_LETTER_COLUMNS),
        }
