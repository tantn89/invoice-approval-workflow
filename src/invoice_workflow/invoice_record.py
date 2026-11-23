"""Persisted invoice row as an immutable record, plus the idempotency key and clock."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .invoice_state_machine import Status

Clock = Callable[[], datetime]



def utc_now() -> datetime:
    return datetime.now(UTC)


def idempotency_key(message_id: str, attachment_sha256: str) -> str:
    """Same message and same attachment bytes -> same key, whatever the delivery count."""
    return hashlib.sha256(f"{message_id}\n{attachment_sha256}".encode()).hexdigest()


@dataclass(frozen=True)
class InvoiceRecord:
    id: int
    idempotency_key: str
    message_id: str
    filename: str
    attachment_sha256: str
    status: Status
    retry_from: Status | None
    failed_runs: int
    last_error: str | None
    dead_letter_reason: str | None
    pdf_text: str | None
    extraction_json: str | None
    validation_json: str | None
    decision_json: str | None
    approval_ref: str | None
    decided_by: str | None
    ledger_ref: str | None

    @classmethod
    def from_row(cls, row: Any) -> InvoiceRecord:
        return cls(
            id=row["id"], idempotency_key=row["idempotency_key"], message_id=row["message_id"],
            filename=row["filename"], attachment_sha256=row["attachment_sha256"],
            status=Status(row["status"]),
            retry_from=Status(row["retry_from"]) if row["retry_from"] else None,
            failed_runs=row["failed_runs"], last_error=row["last_error"],
            dead_letter_reason=row["dead_letter_reason"], pdf_text=row["pdf_text"],
            extraction_json=row["extraction_json"], validation_json=row["validation_json"],
            decision_json=row["decision_json"], approval_ref=row["approval_ref"],
            decided_by=row["decided_by"], ledger_ref=row["ledger_ref"],
        )
