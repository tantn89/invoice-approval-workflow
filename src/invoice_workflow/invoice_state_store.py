"""Persistent invoice state: idempotent intake, checked transitions, leases and audit log.

Every status change and its audit entry are written in one transaction, so a crash leaves
the invoice in its last committed status and the pipeline resumes from there.

Leases are fenced: `claim` returns a random token, and a transition or field update made
under a lease commits only while that token still holds an unexpired lease. A worker that
stalled past its lease (and lost the invoice to another worker) therefore commits nothing,
and its late `release` leaves the new owner's lease alone.
"""

from __future__ import annotations

import hashlib
import json
import secrets
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

from .invoice_record import Clock, InvoiceRecord, idempotency_key, utc_now
from .invoice_state_machine import RUNNABLE, Status, check_transition
from .sqlite_schema import connect

__all__ = ["Clock", "InvoiceRecord", "InvoiceStateStore", "LeaseLost", "StaleStatus", "utc_now"]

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

    def _guard(self, db: Any, invoice_id: int, expect: Status | None,
               lease: str | None) -> Status:
        """Current status, after checking `expect` and (when given) that `lease` still
        holds an unexpired lease on the invoice."""
        row = db.execute("SELECT status, lease_token, lease_until FROM invoices WHERE id = ?",
                         (invoice_id,)).fetchone()
        if row is None:
            raise KeyError(f"invoice {invoice_id} not found")
        current = Status(row["status"])
        if lease is not None and (row["lease_token"] != lease or row["lease_until"] is None
                                  or row["lease_until"] < self._now()):
            raise LeaseLost(invoice_id)
        if expect is not None and current != expect:
            raise StaleStatus(current, expect)
        return current

    @staticmethod
    def _checked_fields(fields: dict[str, Any]) -> None:
        unknown = set(fields) - UPDATABLE
        if unknown:
            raise ValueError(f"not updatable: {sorted(unknown)}")

    def transition(self, invoice_id: int, target: Status, actor: str,
                   detail: dict[str, Any] | None = None, expect: Status | None = None,
                   lease: str | None = None, **fields: Any) -> InvoiceRecord:
        """Move to `target` and audit it atomically. `expect` guards against status races;
        `lease` makes the change conditional on still holding that lease."""
        self._checked_fields(fields)
        with self._tx() as db:
            current = self._guard(db, invoice_id, expect, lease)
            check_transition(current, target)
            cols = {**fields, "status": target, "updated_at": self._now()}
            sets = ", ".join(f"{c} = ?" for c in cols)
            db.execute(f"UPDATE invoices SET {sets} WHERE id = ?",  # noqa: S608 - cols allowlisted
                       (*cols.values(), invoice_id))
            self._audit(db, invoice_id, "transition", actor, current, target, detail or {})
        return self.get(invoice_id)

    def update_fields(self, invoice_id: int, expect: Status, event: str, actor: str,
                      detail: dict[str, Any], lease: str | None = None,
                      **fields: Any) -> InvoiceRecord:
        """Audited field update that keeps the status (`expect`), e.g. the approval card
        reference written after the card went out."""
        self._checked_fields(fields)
        with self._tx() as db:
            self._guard(db, invoice_id, expect, lease)
            cols = {**fields, "updated_at": self._now()}
            sets = ", ".join(f"{c} = ?" for c in cols)
            db.execute(f"UPDATE invoices SET {sets} WHERE id = ?",  # noqa: S608 - cols allowlisted
                       (*cols.values(), invoice_id))
            self._audit(db, invoice_id, event, actor, expect, expect, detail)
        return self.get(invoice_id)

    def record_event(self, invoice_id: int, event: str, actor: str,
                     detail: dict[str, Any]) -> None:
        """Audit a non-transition event (retry attempt, ignored callback, ...)."""
        with self._tx() as db:
            self._audit(db, invoice_id, event, actor, None, None, detail)

    def _until(self, lease_seconds: int) -> str:
        return (self._clock() + timedelta(seconds=lease_seconds)).isoformat(timespec="seconds")

    def claim(self, invoice_id: int, lease_seconds: int) -> str | None:
        """Take a time-bound lease so two workers never run the same invoice at once, and
        return its token (None when another worker holds a live lease). A crashed worker's
        lease simply expires."""
        token = secrets.token_hex(16)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE invoices SET lease_until = ?, lease_token = ? WHERE id = ?"
                " AND (lease_until IS NULL OR lease_until < ?)",
                (self._until(lease_seconds), token, invoice_id, self._now()))
            return token if cur.rowcount == 1 else None

    def renew(self, invoice_id: int, token: str, lease_seconds: int) -> bool:
        """Extend a lease that is still ours and unexpired; False when it was lost."""
        with self._tx() as db:
            cur = db.execute(
                "UPDATE invoices SET lease_until = ? WHERE id = ? AND lease_token = ?"
                " AND lease_until >= ?", (self._until(lease_seconds), invoice_id, token,
                                          self._now()))
            return bool(cur.rowcount == 1)

    def release(self, invoice_id: int, token: str) -> None:
        """Drop our lease; a lease another worker took over in the meantime is kept."""
        with self._tx() as db:
            db.execute("UPDATE invoices SET lease_until = NULL, lease_token = NULL"
                       " WHERE id = ? AND lease_token = ?", (invoice_id, token))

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

    def cards_to_send_ids(self) -> list[int]:
        """Invoices committed as awaiting_approval whose card has not gone out yet (the send
        failed, or the process stopped in between) and whose next attempt is due."""
        now = self._now()
        with self._lock:
            rows = self._conn.execute(
                "SELECT id FROM invoices WHERE status = ? AND approval_ref IS NULL"
                " AND (lease_until IS NULL OR lease_until < ?)"
                " AND (next_attempt_at IS NULL OR next_attempt_at <= ?) ORDER BY id",
                (Status.AWAITING_APPROVAL, now, now)).fetchall()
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


class LeaseLost(RuntimeError):
    """The worker's lease expired or was taken over: it must commit nothing more."""

    def __init__(self, invoice_id: int) -> None:
        super().__init__(f"lease on invoice {invoice_id} was lost")
        self.invoice_id = invoice_id
