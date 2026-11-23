"""At most one ledger row per idempotency key when a write commits and then fails, fenced
leases (a worker that lost its lease cannot commit), per-step lease renewal, and the approval
card going out only after `awaiting_approval` is committed."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from decimal import Decimal
from pathlib import Path
from typing import Any

from invoice_workflow.adapters.local_fake_adapters import QueueApprover
from invoice_workflow.adapters.ports import (
    LEDGER_STATUS_REJECTED,
    ApprovalDecision,
    ApprovalRequest,
    LedgerRow,
    LlmReply,
)
from invoice_workflow.approval_decisions import apply_decision
from invoice_workflow.invoice_pipeline import InvoicePipeline
from invoice_workflow.invoice_schemas import normalize_key_part, normalize_vendor
from invoice_workflow.invoice_state_machine import Status
from invoice_workflow.invoice_state_store import InvoiceStateStore
from invoice_workflow.retry_policy import PermanentError, RetryPolicy, TransientError
from invoice_workflow.sqlite_schema import DDL
from invoice_workflow.validation_rules import load_known_vendors

from .conftest import GOOD_EXTRACTION, Clock, Harness, ScriptedLlm

LEASE = 600


class CommitThenFailLedger:
    """A ledger without a UNIQUE key (like a Google Sheet) whose append commits the row and
    then raises, as an HTTP 5xx or a read timeout after the write would."""

    def __init__(self, fail_after_commit: int = 1,
                 on_append: Callable[[], None] | None = None) -> None:
        self.rows: list[LedgerRow] = []
        self.fail_after_commit = fail_after_commit
        self.on_append = on_append

    def find_by_idempotency_key(self, key: str) -> str | None:
        return next((f"mem:{i}" for i, r in enumerate(self.rows) if r.idempotency_key == key),
                    None)

    def has_invoice(self, vendor_key: str, number_key: str) -> bool:
        return any(normalize_vendor(r.vendor_name) == vendor_key
                   and normalize_key_part(r.invoice_number) == number_key
                   and r.status != LEDGER_STATUS_REJECTED for r in self.rows)

    def append(self, row: LedgerRow) -> str:
        if self.on_append is not None:
            self.on_append()
        self.rows.append(row)
        if self.fail_after_commit:
            self.fail_after_commit -= 1
            raise TransientError("sheets append: HTTP 503")
        return f"mem:{len(self.rows) - 1}"


def pipeline_with(harness: Harness, ledger: Any, *, llm: Any = None, approver: Any = None,
                  **overrides: Any) -> InvoicePipeline:
    settings = replace(harness.settings, **overrides)
    return InvoicePipeline(harness.store, llm or ScriptedLlm(GOOD_EXTRACTION), ledger,
                           approver or harness.approver, settings,
                           load_known_vendors(settings.known_vendors_file),
                           retry=RetryPolicy(3, 1.0, sleep=lambda _s: None), clock=harness.clock)


# ---- at most one ledger row per idempotency key ------------------------------------------


def test_a_posted_row_that_committed_before_a_5xx_is_not_written_again(
        harness: Harness, invoice_pdf: bytes) -> None:
    ledger = CommitThenFailLedger()
    pipeline = pipeline_with(harness, ledger)
    rec, _ = pipeline.ingest("<h1@mail>", "", "inv.pdf", invoice_pdf, "test")
    final = pipeline.process(rec.id)
    assert final.status == Status.POSTED
    assert len(ledger.rows) == 1  # the retry looked the key up first and found the row
    post = harness.store.audit_entries(rec.id)[-1]
    assert post["detail"]["already_in_ledger"] is True


def test_a_rejected_row_that_committed_before_a_5xx_is_not_written_again(
        harness: Harness, invoice_pdf: bytes) -> None:
    ledger = CommitThenFailLedger(fail_after_commit=0)
    pipeline = pipeline_with(harness, ledger, auto_approve_threshold=Decimal("500"))
    rec, _ = pipeline.ingest("<h1r@mail>", "", "inv.pdf", invoice_pdf, "test")
    assert pipeline.process(rec.id).status == Status.AWAITING_APPROVAL
    ledger.fail_after_commit = 1
    apply_decision(pipeline, ApprovalDecision(rec.id, False, "cli:me"))
    assert harness.store.get(rec.id).ledger_ref is not None
    assert [r.status for r in ledger.rows] == [LEDGER_STATUS_REJECTED]


# ---- fenced leases ----------------------------------------------------------------------


def test_a_database_from_before_fenced_leases_gains_the_token_column(tmp_path: Path,
                                                                     invoice_pdf: bytes) -> None:
    old = tmp_path / "old.db"
    conn = sqlite3.connect(old)
    conn.executescript(DDL.replace("    lease_token        TEXT,\n", ""))
    assert "lease_token" not in {r[1] for r in conn.execute("PRAGMA table_info(invoices)")}
    conn.close()
    store = InvoiceStateStore(old)
    rec, _ = store.insert_received("<old@mail>", "", "inv.pdf", invoice_pdf, "test")
    token = store.claim(rec.id, LEASE)
    assert token is not None and store.renew(rec.id, token, LEASE)
    store.close()


def test_release_with_a_stale_token_keeps_the_new_owners_lease(harness: Harness,
                                                               invoice_pdf: bytes) -> None:
    rec, _ = harness.pipeline.ingest("<m1@mail>", "", "inv.pdf", invoice_pdf, "test")
    first = harness.store.claim(rec.id, LEASE)
    assert first is not None
    harness.clock.advance(seconds=LEASE + 1)
    second = harness.store.claim(rec.id, LEASE)
    assert second is not None and second != first
    harness.store.release(rec.id, first)  # the slow first worker finishes late
    assert harness.store.claim(rec.id, LEASE) is None  # the second worker still holds it
    harness.store.release(rec.id, second)
    assert harness.store.claim(rec.id, LEASE) is not None


class TakeoverLlm:
    """While the first worker waits on the LLM its lease runs out and a second worker
    claims the invoice."""

    def __init__(self, store: InvoiceStateStore, clock: Clock, invoice_id: int) -> None:
        self.store, self.clock, self.invoice_id = store, clock, invoice_id
        self.takeover_token: str | None = None

    def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
        self.clock.advance(seconds=LEASE + 1)
        self.takeover_token = self.store.claim(self.invoice_id, LEASE)
        return LlmReply(json.dumps(GOOD_EXTRACTION), {})


def test_a_worker_that_lost_its_lease_cannot_commit(harness: Harness,
                                                    invoice_pdf: bytes) -> None:
    rec, _ = harness.pipeline.ingest("<m2@mail>", "", "inv.pdf", invoice_pdf, "test")
    llm = TakeoverLlm(harness.store, harness.clock, rec.id)
    stale = pipeline_with(harness, harness.ledger, llm=llm)
    after = stale.process(rec.id)
    assert llm.takeover_token is not None  # the second worker got the lease
    assert after.status == Status.RECEIVED  # the first worker committed nothing
    assert harness.ledger.rows() == []
    assert "lease_lost" in [e["event"] for e in harness.store.audit_entries(rec.id)]
    assert harness.store.claim(rec.id, LEASE) is None  # its release left the new lease alone


def test_the_lease_is_renewed_before_every_step(harness: Harness, invoice_pdf: bytes) -> None:
    """Each step takes 60% of the lease, so the run outlasts one lease. Renewal per step keeps
    any other worker out for the whole run."""
    rec, _ = harness.pipeline.ingest("<m3@mail>", "", "inv.pdf", invoice_pdf, "test")
    stolen: list[str | None] = []

    def slow_append() -> None:
        harness.clock.advance(seconds=LEASE * 0.6)
        stolen.append(harness.store.claim(rec.id, LEASE))

    class SlowLlm(ScriptedLlm):
        def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
            harness.clock.advance(seconds=LEASE * 0.6)
            return super().complete_json(messages)

    ledger = CommitThenFailLedger(fail_after_commit=0, on_append=slow_append)
    final = pipeline_with(harness, ledger, llm=SlowLlm(GOOD_EXTRACTION)).process(rec.id)
    assert final.status == Status.POSTED and stolen == [None]


# ---- the approval card is sent after awaiting_approval is committed ----------------------


class StatusRecordingApprover(QueueApprover):
    def __init__(self, store: InvoiceStateStore, errors: list[BaseException]) -> None:
        super().__init__()
        self.store, self.errors = store, errors
        self.status_at_send: list[Status] = []

    def request_approval(self, request: ApprovalRequest) -> str:
        self.status_at_send.append(self.store.get(request.invoice_id).status)
        if self.errors:
            raise self.errors.pop(0)
        return super().request_approval(request)


def test_the_card_is_sent_only_after_awaiting_approval_is_committed(
        harness: Harness, invoice_pdf: bytes) -> None:
    approver = StatusRecordingApprover(harness.store, [])
    pipeline = pipeline_with(harness, harness.ledger, approver=approver,
                             auto_approve_threshold=Decimal("500"))
    rec, _ = pipeline.ingest("<l8a@mail>", "", "inv.pdf", invoice_pdf, "test")
    waiting = pipeline.process(rec.id)
    assert approver.status_at_send == [Status.AWAITING_APPROVAL]
    assert waiting.approval_ref == f"fake:{rec.id}"


def test_a_failed_card_send_is_retried_by_resume_without_leaving_awaiting(
        harness: Harness, invoice_pdf: bytes) -> None:
    approver = StatusRecordingApprover(harness.store, [TransientError("telegram: HTTP 502")] * 3)
    pipeline = pipeline_with(harness, harness.ledger, approver=approver,
                             auto_approve_threshold=Decimal("500"))
    rec, _ = pipeline.ingest("<l8b@mail>", "", "inv.pdf", invoice_pdf, "test")
    waiting = pipeline.process(rec.id)
    assert waiting.status == Status.AWAITING_APPROVAL and waiting.approval_ref is None
    assert pipeline.resume_all() == []  # the next card attempt is not due yet
    harness.clock.advance(minutes=2)
    sent = pipeline.resume_all()
    assert [(r.status, r.approval_ref) for r in sent] == [
        (Status.AWAITING_APPROVAL, f"fake:{rec.id}")]
    assert len(approver.requests) == 1  # one card reached the approver
    assert pipeline.resume_all() == []


def test_a_permanent_card_error_dead_letters_the_invoice(harness: Harness,
                                                         invoice_pdf: bytes) -> None:
    approver = StatusRecordingApprover(harness.store, [PermanentError("chat not found")])
    pipeline = pipeline_with(harness, harness.ledger, approver=approver,
                             auto_approve_threshold=Decimal("500"))
    rec, _ = pipeline.ingest("<l8c@mail>", "", "inv.pdf", invoice_pdf, "test")
    dead = pipeline.process(rec.id)
    assert dead.status == Status.DEAD_LETTER and "chat not found" in (dead.dead_letter_reason or "")
