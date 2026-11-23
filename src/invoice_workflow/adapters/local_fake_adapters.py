"""Credential-free adapters: the app runs on these until Telegram/Sheets are configured.

- SqliteLedger keeps ledger rows in a local table, so state survives restarts.
- QueueApprover logs approval requests and applies decisions queued by the CLI or tests.
"""

from __future__ import annotations

import json
import logging
import sqlite3
import threading
from collections import deque
from pathlib import Path

from ..invoice_schemas import normalize_key_part, normalize_vendor
from .ports import (
    LEDGER_STATUS_REJECTED,
    ApprovalDecision,
    ApprovalRequest,
    DecisionHandler,
    LedgerRow,
)

log = logging.getLogger(__name__)

LEDGER_DDL = """
CREATE TABLE IF NOT EXISTS local_ledger (
    row_id          INTEGER PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    vendor_key      TEXT NOT NULL,
    number_key      TEXT NOT NULL,
    row_json        TEXT NOT NULL,
    status          TEXT NOT NULL DEFAULT 'posted'
);
"""


class SqliteLedger:
    def __init__(self, db_path: Path) -> None:
        if str(db_path) != ":memory:":
            db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=30)
        self._conn.executescript(LEDGER_DDL)
        columns = {r[1] for r in self._conn.execute("PRAGMA table_info(local_ledger)")}
        if "status" not in columns:  # ledgers created before rejected rows were recorded
            with self._conn:
                self._conn.execute("ALTER TABLE local_ledger ADD COLUMN status TEXT NOT NULL"
                                   " DEFAULT 'posted'")
        self._lock = threading.Lock()

    def find_by_idempotency_key(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT row_id FROM local_ledger WHERE idempotency_key = ?",
                                     (key,)).fetchone()
        return None if row is None else f"local:{row[0]}"

    def has_invoice(self, vendor_key: str, number_key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM local_ledger WHERE vendor_key = ? AND number_key = ?"
                " AND status != ?",
                (vendor_key, number_key, LEDGER_STATUS_REJECTED)).fetchone()
        return row is not None

    def append(self, row: LedgerRow) -> str:
        with self._lock, self._conn:
            cur = self._conn.execute(
                "INSERT INTO local_ledger(idempotency_key, vendor_key, number_key, row_json,"
                " status) VALUES (?,?,?,?,?)",
                (row.idempotency_key, normalize_vendor(row.vendor_name),
                 normalize_key_part(row.invoice_number), json.dumps(row.values()), row.status))
        return f"local:{cur.lastrowid}"

    def rows(self) -> list[list[str | int]]:
        with self._lock:
            found = self._conn.execute("SELECT row_json FROM local_ledger ORDER BY row_id")
            return [json.loads(r[0]) for r in found.fetchall()]

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class QueueApprover:
    """Records requests; `poll_decisions` applies decisions queued with `enqueue`."""

    def __init__(self) -> None:
        self.requests: list[ApprovalRequest] = []
        self._pending: deque[ApprovalDecision] = deque()
        self._lock = threading.Lock()

    def request_approval(self, request: ApprovalRequest) -> str:
        with self._lock:
            self.requests.append(request)
        log.info("approval needed for invoice %s (%s %s %s): %s", request.invoice_id,
                 request.vendor_name, request.currency, request.total, "; ".join(request.reasons))
        return f"fake:{request.invoice_id}"

    def enqueue(self, decision: ApprovalDecision) -> None:
        with self._lock:
            self._pending.append(decision)

    def poll_decisions(self, handle: DecisionHandler, timeout_seconds: int = 0) -> int:
        handled = 0
        while True:
            with self._lock:
                if not self._pending:
                    return handled
                decision = self._pending.popleft()
            handle(decision)
            handled += 1
