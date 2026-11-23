"""Shared fixtures: a real PDF built with fpdf2, a scripted (mocked) LLM, and a pipeline
wired to local fakes on a temp SQLite DB with a controllable clock. No network calls."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from fpdf import FPDF

from invoice_workflow.adapters.local_fake_adapters import QueueApprover, SqliteLedger
from invoice_workflow.adapters.ports import LedgerRow, LlmReply
from invoice_workflow.invoice_pipeline import InvoicePipeline
from invoice_workflow.invoice_state_store import InvoiceStateStore
from invoice_workflow.retry_policy import RetryPolicy
from invoice_workflow.settings import Settings
from invoice_workflow.validation_rules import load_known_vendors

ROOT = Path(__file__).resolve().parent.parent

INVOICE_LINES = [
    "Northwind Office Supplies",
    "Tax ID: TH0105551234567",
    "TAX INVOICE",
    "Invoice No: INV-2026-0042",
    "Invoice Date: 10 November 2026",
    "Due Date: 10/12/2026",
    "Currency: THB",
    "Description            Qty   Unit price     Amount",
    "A4 copy paper (box)      3       250.00     750.00",
    "Stapler heavy duty       2        45.50      91.00",
    "Subtotal                                    841.00",
    "VAT 7%                                       58.87",
    "Total                                       899.87",
]

GOOD_EXTRACTION: dict[str, Any] = {
    "vendor_name": "Northwind Office Supplies", "vendor_tax_id": "TH0105551234567",
    "invoice_number": "INV-2026-0042", "invoice_date": "2026-11-10", "due_date": "2026-12-10",
    "currency": "THB",
    "line_items": [
        {"description": "A4 copy paper (box)", "quantity": 3, "unit_price": 250.0, "amount": 750.0},
        {"description": "Stapler heavy duty", "quantity": 2, "unit_price": 45.5, "amount": 91.0},
    ],
    "subtotal": 841.0, "tax": 58.87, "total": 899.87,
}


def make_pdf(lines: list[str]) -> bytes:
    pdf = FPDF()
    pdf.add_page()
    pdf.set_font("Courier", size=10)
    for line in lines:
        pdf.cell(0, 6, line, new_x="LMARGIN", new_y="NEXT")
    return bytes(pdf.output())


def extraction(**overrides: Any) -> dict[str, Any]:
    return {**json.loads(json.dumps(GOOD_EXTRACTION)), **overrides}


class ScriptedLlm:
    """Mocked LLM: each call pops the next item; an Exception item is raised."""

    def __init__(self, *script: dict[str, Any] | str | BaseException) -> None:
        self.script = list(script)
        self.calls = 0

    def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
        self.calls += 1
        item = self.script.pop(0) if len(self.script) > 1 else self.script[0]
        if isinstance(item, BaseException):
            raise item
        content = item if isinstance(item, str) else json.dumps(item)
        return LlmReply(content, {"prompt_tokens": 500, "completion_tokens": 120})


class FlakyLedger(SqliteLedger):
    """SqliteLedger whose append/lookup can fail N times or 'crash' after writing."""

    def __init__(self, db_path: Path) -> None:
        super().__init__(db_path)
        self.append_errors: list[BaseException] = []
        self.crash_after_append: BaseException | None = None

    def append(self, row: LedgerRow) -> str:
        if self.append_errors:
            raise self.append_errors.pop(0)
        ref = super().append(row)
        if self.crash_after_append is not None:
            exc, self.crash_after_append = self.crash_after_append, None
            raise exc
        return ref


class SimulatedCrash(BaseException):
    """Not an Exception: bypasses the pipeline's error handling like a killed process."""


@dataclass
class Clock:
    now: datetime = field(default_factory=lambda: datetime(2026, 11, 23, 3, 0, tzinfo=UTC))

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@dataclass
class Harness:
    settings: Settings
    clock: Clock
    store: InvoiceStateStore
    ledger: FlakyLedger
    approver: QueueApprover
    llm: ScriptedLlm
    pipeline: InvoicePipeline
    make_pipeline: Callable[..., InvoicePipeline]


@pytest.fixture
def harness(tmp_path: Path) -> Harness:
    settings = replace(Settings(), db_path=tmp_path / "state.db",
                       known_vendors_file=ROOT / "config" / "known-vendors.json",
                       retry_base_seconds=1.0, max_failed_runs=3)
    clock = Clock()
    ledger = FlakyLedger(tmp_path / "ledger.db")
    approver = QueueApprover()
    llm = ScriptedLlm(GOOD_EXTRACTION)

    def make_pipeline(llm_client: ScriptedLlm, **overrides: Any) -> InvoicePipeline:
        """A fresh pipeline + store on the same files: what a restarted process sees."""
        store = InvoiceStateStore(settings.db_path, clock=clock)
        return InvoicePipeline(store, llm_client, ledger, approver, replace(settings, **overrides),
                               load_known_vendors(settings.known_vendors_file),
                               retry=RetryPolicy(3, 1.0, sleep=lambda _s: None), clock=clock)

    pipeline = make_pipeline(llm)
    return Harness(settings, clock, pipeline.store, ledger, approver, llm, pipeline, make_pipeline)


@pytest.fixture
def invoice_pdf() -> bytes:
    return make_pdf(INVOICE_LINES)
