"""Rejected invoices get one ledger row (status "rejected") and never count as duplicates."""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_workflow.adapters.google_sheets_ledger import GoogleSheetsLedger
from invoice_workflow.adapters.local_fake_adapters import SqliteLedger
from invoice_workflow.adapters.ports import ApprovalDecision
from invoice_workflow.approval_decisions import apply_decision
from invoice_workflow.invoice_state_machine import Status
from invoice_workflow.retry_policy import TransientError

from .conftest import Harness, SimulatedCrash
from .test_telegram_and_sheets_adapters import SheetsFake, row


def _reject_first(harness: Harness, pdf: bytes, message_id: str = "<r1@mail>") -> int:
    """Ingest an invoice that needs approval (low threshold) and leave it awaiting."""
    pipeline = harness.make_pipeline(harness.llm, auto_approve_threshold=Decimal("500"))
    rec, _ = pipeline.ingest(message_id, "", "inv.pdf", pdf, "test")
    assert pipeline.process(rec.id).status == Status.AWAITING_APPROVAL
    return rec.id


def test_rejected_row_does_not_make_a_later_invoice_a_duplicate(harness: Harness,
                                                                invoice_pdf: bytes) -> None:
    first = _reject_first(harness, invoice_pdf)
    apply_decision(harness.pipeline, ApprovalDecision(first, False, "telegram:alice"))
    second, created = harness.pipeline.ingest("<r2@mail>", "", "inv.pdf", invoice_pdf, "test")
    assert created
    final = harness.pipeline.process(second.id)
    assert final.status == Status.POSTED and final.decided_by == "auto"  # no possible_duplicate
    assert [r[14] for r in harness.ledger.rows()] == ["rejected", "posted"]


def test_redelivery_of_a_rejected_invoice_is_ignored_by_idempotency_key(
        harness: Harness, invoice_pdf: bytes) -> None:
    first = _reject_first(harness, invoice_pdf)
    apply_decision(harness.pipeline, ApprovalDecision(first, False, "cli:me"))
    again, created = harness.pipeline.ingest("<r1@mail>", "", "inv.pdf", invoice_pdf, "test")
    assert not created and again.id == first and again.status == Status.REJECTED
    assert harness.pipeline.resume_all() == [] and len(harness.ledger.rows()) == 1


def test_ledger_outage_during_reject_is_retried_by_resume(harness: Harness,
                                                          invoice_pdf: bytes) -> None:
    first = _reject_first(harness, invoice_pdf)
    harness.ledger.append_errors = [TransientError("sheets down")] * 3  # all in-call retries
    out = apply_decision(harness.pipeline, ApprovalDecision(first, False, "cli:me"))
    assert "ledger record pending" in out
    rec = harness.store.get(first)
    assert rec.status == Status.REJECTED and rec.ledger_ref is None
    assert harness.ledger.rows() == []
    [resumed] = harness.pipeline.resume_all()
    assert resumed.ledger_ref is not None and len(harness.ledger.rows()) == 1
    events = [e["event"] for e in harness.store.audit_entries(first)]
    assert "rejection_ledger_write_failed" in events and events[-1] == "rejection_recorded"


def test_crash_after_rejected_row_append_leaves_one_row(harness: Harness,
                                                        invoice_pdf: bytes) -> None:
    first = _reject_first(harness, invoice_pdf)
    harness.ledger.crash_after_append = SimulatedCrash()
    with pytest.raises(SimulatedCrash):
        apply_decision(harness.pipeline, ApprovalDecision(first, False, "cli:me"))
    assert harness.store.get(first).ledger_ref is None and len(harness.ledger.rows()) == 1
    harness.make_pipeline(harness.llm).resume_all()  # a restarted process
    rec = harness.store.get(first)
    assert rec.ledger_ref is not None and len(harness.ledger.rows()) == 1
    assert harness.store.audit_entries(first)[-1]["detail"]["already_in_ledger"] is True


def test_sheets_duplicate_lookup_skips_rejected_rows_but_key_lookup_finds_them() -> None:
    fake = SheetsFake()
    ledger = GoogleSheetsLedger(fake, "sheet-id", "ledger!A:N")  # old range: tab name only
    ledger.append(replace(row("k1", "Acme Paper Goods Inc", "INV-9"), status="rejected"))
    assert not ledger.has_invoice("acme paper goods", "inv-9")
    assert ledger.find_by_idempotency_key("k1") == "sheets:ledger!2"
    ledger.append(row("k2", "Acme Paper Goods Inc", "INV-9"))
    assert ledger.has_invoice("acme paper goods", "inv-9")
    assert fake.rows[0][-2:] == ["status", "source"]
    assert fake.rows[1][-2:] == ["rejected", "code-first"]


def test_sqlite_ledger_migrates_a_table_without_status(tmp_path: Path) -> None:
    db = tmp_path / "old.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE local_ledger (row_id INTEGER PRIMARY KEY, idempotency_key"
                     " TEXT NOT NULL UNIQUE, vendor_key TEXT NOT NULL, number_key TEXT NOT NULL,"
                     " row_json TEXT NOT NULL)")
        conn.execute("INSERT INTO local_ledger VALUES (1, 'k0', 'acme paper goods', 'inv-1',"
                     " '[]')")
    conn.close()
    ledger = SqliteLedger(db)
    assert ledger.has_invoice("acme paper goods", "inv-1")  # old rows count as posted
    ledger.append(replace(row("k1", "Acme Paper Goods", "INV-2"), status="rejected"))
    assert not ledger.has_invoice("acme paper goods", "inv-2")
