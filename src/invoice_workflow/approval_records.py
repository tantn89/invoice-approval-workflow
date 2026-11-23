"""Build the approval card and the ledger row from persisted invoice state."""

from __future__ import annotations

from datetime import datetime

from .adapters.ports import LEDGER_STATUS_POSTED, ApprovalRequest, LedgerRow
from .invoice_schemas import InvoiceExtraction
from .invoice_state_store import InvoiceRecord


def approval_request(invoice_id: int, ex: InvoiceExtraction, reasons: list[str]) -> ApprovalRequest:
    return ApprovalRequest(
        invoice_id=invoice_id, vendor_name=ex.vendor_name, invoice_number=ex.invoice_number,
        currency=ex.currency, total=f"{ex.total:.2f}",
        due_date=ex.due_date.isoformat() if ex.due_date else "", reasons=reasons)


def ledger_row(rec: InvoiceRecord, ex: InvoiceExtraction, now: datetime,
               status: str = LEDGER_STATUS_POSTED) -> LedgerRow:
    return LedgerRow(
        posted_at=now.isoformat(timespec="seconds"), idempotency_key=rec.idempotency_key,
        invoice_id=rec.id, vendor_name=ex.vendor_name, vendor_tax_id=ex.vendor_tax_id or "",
        invoice_number=ex.invoice_number, invoice_date=ex.invoice_date.isoformat(),
        due_date=ex.due_date.isoformat() if ex.due_date else "", currency=ex.currency,
        subtotal=f"{ex.subtotal:.2f}", tax=f"{ex.tax:.2f}", total=f"{ex.total:.2f}",
        decided_by=rec.decided_by or "", line_count=len(ex.line_items), status=status)
