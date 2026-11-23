"""Persistent invoice state: idempotent intake, checked transitions, leases and audit log.

Every status change and its audit entry are written in one transaction, so a crash leaves
the invoice in its last committed status and the pipeline resumes from there.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from .invoice_record import Clock, InvoiceRecord, idempotency_key, utc_now
from .invoice_state_machine import RUNNABLE, Status, check_transition
from .sqlite_schema import connect

__all__ = ["Clock", "InvoiceRecord", "InvoiceStateStore", "StaleStatus", "utc_now"]

UPDATABLE = frozenset({
    "retry_from", "failed_runs", "last_error", "dead_letter_reason", "pdf_text",
    "extraction_json", "validation_json", "decision_json", "vendor_key", "number_key",
    "approval_ref", "decided_by", "ledger_ref", "next_attempt_at",
})


class InvoiceStateStore:
    def __init__(self, db_path: Path, clock: Clock = utc_now) -> None:
        self._conn = connect(db_path)
        self._lock = threading.RLock()
        self._clock = clock

    def _now(self) -> str:
        return self._clock().isoformat(timespec="seconds")

    @contextmanager
    def _tx(self) -> Iterator[Any]:
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                yield self._conn
            except BaseException:
                self._conn.execute("ROLLBACK")
                raise
            self._conn.execute("COMMIT")

    def _audit(self, db: Any, invoice_id: int, event: str, actor: str,
               from_s: str | None, to_s: str | None, detail: dict[str, Any]) -> None:
        db.execute(
            "INSERT INTO audit_log(invoice_id, ts, event, from_status, to_status, actor,"
            " detail_json) VALUES (?,?,?,?,?,?,?)",
            (invoice_id, self._now(), event, from_s, to_s, actor,
             json.dumps(detail, default=str, sort_keys=True)))

    def insert_received(self, message_id: str, sender: str, filename: str, pdf: bytes,
                        actor: str) -> tuple[InvoiceRecord, bool]:
        """Create the invoice, or return the existing one for a repeated delivery."""
        sha = hashlib.sha256(pdf).hexdigest()
        key = idempotency_key(message_id, sha)
        now = self._now()
        with self._tx() as db:
            cur = db.execute(
                "INSERT OR IGNORE INTO invoices(idempotency_key, message_id, sender, filename,"
                " attachment_sha256, status, created_at, updated_at) VALUES (?,?,?,?,?,?,?,?)",
                (key, message_id, sender, filename, sha, Status.RECEIVED, now, now))
            created = cur.rowcount == 1
            row = db.execute("SELECT * FROM invoices WHERE idempotency_key = ?", (key,)).fetchone()
            if created:
                db.execute("INSERT INTO documents(invoice_id, pdf) VALUES (?,?)", (row["id"], pdf))
                self._audit(db, row["id"], "received", actor, None, Status.RECEIVED,
                            {"filename": filename, "sha256": sha, "bytes": len(pdf)})
            else:
                self._audit(db, row["id"], "duplicate_delivery_ignored", actor, row["status"],
                            row["status"], {"message_id": message_id})
        return InvoiceRecord.from_row(row), created

    def get(self, invoice_id: int) -> InvoiceRecord:
        with self._lock:
            row = self._conn.execute("SELECT * FROM invoices WHERE id = ?",
                                     (invoice_id,)).fetchone()
        if row is None:
            raise KeyError(f"invoice {invoice_id} not found")
        return InvoiceRecord.from_row(row)

    def pdf_bytes(self, invoice_id: int) -> bytes:
        with self._lock:
            row = self._conn.execute("SELECT pdf FROM documents WHERE invoice_id = ?",
                                     (invoice_id,)).fetchone()
        if row is None:
            raise KeyError(f"document for invoice {invoice_id} not found")
        return bytes(row["pdf"])

    def transition(self, invoice_id: int, target: Status, actor: str,
                   detail: dict[str, Any] | None = None, expect: Status | None = None,
                   **fields: Any) -> InvoiceRecord:
        """Move to `target` and audit it atomically. `expect` guards against races."""
        unknown = set(fields) - UPDATABLE
        if unknown:
            raise ValueError(f"not updatable: {sorted(unknown)}")
        with self._tx() as db:
            row = db.execute("SELECT status FROM invoices WHERE id = ?", (invoice_id,)).fetchone()
            if row is None:
                raise KeyError(f"invoice {invoice_id} not found")
            current = Status(row["status"])
            if expect is not None and current != expect:
                raise StaleStatus(current, expect)
            check_transition(current, target)
            cols = {**fields, "status": target, "updated_at": self._now()}
            sets = ", ".join(f"{c} = ?" for c in cols)
            db.execute(f"UPDATE invoices SET {sets} WHERE id = ?",  # noqa: S608 - cols allowlisted
                       (*cols.values(), invoice_id))
            self._audit(db, invoice_id, "transition", actor, current, target, detail or {})
        return self.get(invoice_id)

    def record_event(self, invoice_id: int, event: str, actor: str,
                     detail: dict[str, Any]) -> None:
        """Audit a non-transition event (retry attempt, ignored callback, ...)."""
        with self._tx() as db:
            self._audit(db, invoice_id, event, actor, None, None, detail)

    def claim(self, invoice_id: int, lease_seconds: int) -> bool:
        """Take a time-bound lease so two workers never run the same invoice at once.
        A crashed worker's lease simply expires."""
        now = self._clock()
        until = (now + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")
        with self._tx() as db:
            cur = db.execute(
                "UPDATE invoices SET lease_until = ? WHERE id = ?"
                " AND (lease_until IS NULL OR lease_until < ?)",
                (until, invoice_id, now.isoformat(timespec="seconds")))
            return bool(cur.rowcount == 1)

    def release(self, invoice_id: int) -> None:
        with self._tx() as db:
            db.execute("UPDATE invoices SET lease_until = NULL WHERE id = ?", (invoice_id,))

    def runnable_ids(self) -> list[int]:
        """Invoices the pipeline can advance now (lease free, retry time reached)."""
        now = self._now()
        marks = ",".join("?" * len(RUNNABLE))
        with self._lock:
            rows = self._conn.execute(
                f"SELECT id FROM invoices WHERE (lease_until IS NULL OR lease_until < ?) AND"  # noqa: S608
                f" (status IN ({marks}) OR (status = ? AND next_attempt_at <= ?)) ORDER BY id",
                (now, *RUNNABLE, Status.FAILED, now)).fetchall()
        return [r["id"] for r in rows]

    def rejected_without_ledger_ids(self) -> list[int]:
        """Rejected invoices whose audit row is not in the ledger yet (lease free)."""
        now = self._now()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM invoices WHERE status = ? AND ledger_ref IS NULL"
                " AND (lease_until IS NULL OR lease_until < ?) ORDER BY id",
                (Status.REJECTED, now)).fetchall()
        return [r["id"] for r in rows]

    def set_rejected_ledger_ref(self, invoice_id: int, ledger_ref: str, actor: str,
                                detail: dict[str, Any]) -> InvoiceRecord:
        """Record where a rejected invoice's ledger row went. The status stays `rejected`
        (terminal), so this is an audited field update, not a transition."""
        with self._tx() as db:
            cur = db.execute(
                "UPDATE invoices SET ledger_ref = ?, updated_at = ? WHERE id = ? AND status = ?",
                (ledger_ref, self._now(), invoice_id, Status.REJECTED))
            if cur.rowcount != 1:
                raise ValueError(f"invoice {invoice_id} is not rejected")
            self._audit(db, invoice_id, "rejection_recorded", actor, Status.REJECTED,
                        Status.REJECTED, {**detail, "ledger_ref": ledger_ref})
        return self.get(invoice_id)

    def set_approval_ref(self, invoice_id: int, approval_ref: str, actor: str,
                         detail: dict[str, Any]) -> InvoiceRecord:
        """Point a waiting invoice at a newly sent approval card. The status stays
        `awaiting_approval`, so this is an audited field update, not a transition."""
        with self._tx() as db:
            cur = db.execute(
                "UPDATE invoices SET approval_ref = ?, updated_at = ? WHERE id = ? AND status = ?",
                (approval_ref, self._now(), invoice_id, Status.AWAITING_APPROVAL))
            if cur.rowcount != 1:
                raise ValueError(f"invoice {invoice_id} is not awaiting approval")
            self._audit(db, invoice_id, "approval_resent", actor, Status.AWAITING_APPROVAL,
                        Status.AWAITING_APPROVAL, {**detail, "approval_ref": approval_ref})
        return self.get(invoice_id)

    def same_vendor_and_number(self, vendor_key: str, number_key: str,
                               exclude_id: int) -> list[int]:
        """Other live invoices with the same vendor + number (rejected/dead-lettered excluded)."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM invoices WHERE vendor_key = ? AND number_key = ? AND id != ?"
                " AND status NOT IN (?, ?)",
                (vendor_key, number_key, exclude_id, Status.REJECTED, Status.DEAD_LETTER)
            ).fetchall()
        return [r["id"] for r in rows]

    def audit_entries(self, invoice_id: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM audit_log WHERE invoice_id = ? ORDER BY id",
                                      (invoice_id,)).fetchall()
        return [{**dict(r), "detail": json.loads(r["detail_json"])} for r in rows]

    def get_kv(self, key: str) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM kv WHERE key = ?", (key,)).fetchone()
        return None if row is None else str(row["value"])

    def set_kv(self, key: str, value: str) -> None:
        with self._tx() as db:
            db.execute("INSERT INTO kv(key, value) VALUES (?,?) ON CONFLICT(key)"
                       " DO UPDATE SET value = excluded.value", (key, value))

    def close(self) -> None:
        with self._lock:
            self._conn.close()


class StaleStatus(RuntimeError):
    def __init__(self, current: Status, expected: Status) -> None:
        super().__init__(f"invoice is {current}, expected {expected}")
        self.current, self.expected = current, expected
