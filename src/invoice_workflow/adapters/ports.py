"""Interfaces the pipeline depends on. Real adapters and test fakes both implement them."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class LlmReply:
    content: str
    usage: dict[str, Any]


class LlmClient(Protocol):
    def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
        """Return the assistant's JSON text. Raise TransientError / PermanentError."""
        ...


# Column order of one ledger row (Google Sheets columns A..P). `status` is "posted" for an
# approved invoice and "rejected" for a human rejection, so the ledger is the full audit
# trail; `decided_by` is "auto" or the human approver/rejecter. `source` names the build that
# wrote the row ("code-first" here, "n8n" for the n8n workflow sharing the same ledger).
LEDGER_COLUMNS = (
    "posted_at", "idempotency_key", "invoice_id", "vendor_name", "vendor_tax_id",
    "invoice_number", "invoice_date", "due_date", "currency", "subtotal", "tax", "total",
    "decided_by", "line_count", "status", "source",
)
LEDGER_STATUS_POSTED = "posted"
LEDGER_STATUS_REJECTED = "rejected"
LEDGER_SOURCE = "code-first"


@dataclass(frozen=True)
class LedgerRow:
    posted_at: str
    idempotency_key: str
    invoice_id: int
    vendor_name: str
    vendor_tax_id: str
    invoice_number: str
    invoice_date: str
    due_date: str
    currency: str
    subtotal: str
    tax: str
    total: str
    decided_by: str
    line_count: int
    status: str = LEDGER_STATUS_POSTED
    source: str = LEDGER_SOURCE

    def values(self) -> list[str | int]:
        return [getattr(self, c) for c in LEDGER_COLUMNS]


class Ledger(Protocol):
    def find_by_idempotency_key(self, key: str) -> str | None:
        """Reference of the row already written for this invoice, if any."""
        ...

    def has_invoice(self, vendor_key: str, number_key: str) -> bool:
        """True when a non-rejected row with this normalized vendor + invoice number exists.
        Rejected rows are audit records, not booked invoices, so they never make a later
        invoice a duplicate (a replay of the same delivery is caught by idempotency key)."""
        ...

    def append(self, row: LedgerRow) -> str:
        """Write one row and return its reference."""
        ...


@dataclass(frozen=True)
class ApprovalRequest:
    invoice_id: int
    vendor_name: str
    invoice_number: str
    currency: str
    total: str
    due_date: str
    reasons: list[str]


@dataclass(frozen=True)
class ApprovalDecision:
    invoice_id: int
    approve: bool
    actor: str


# Applies a decision; returns a short outcome text shown back to the approver.
DecisionHandler = Callable[[ApprovalDecision], str]


class Approver(Protocol):
    def request_approval(self, request: ApprovalRequest) -> str:
        """Ask a human; return a message reference."""
        ...

    def poll_decisions(self, handle: DecisionHandler, timeout_seconds: int) -> int:
        """Fetch pending decisions, apply each with `handle`; return how many were handled."""
        ...
