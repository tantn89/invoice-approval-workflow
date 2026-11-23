from __future__ import annotations

from decimal import Decimal

import pytest

from invoice_workflow.adapters.ports import ApprovalDecision
from invoice_workflow.approval_decisions import apply_decision
from invoice_workflow.invoice_state_machine import InvalidTransition, Status, check_transition

from .conftest import Harness, ScriptedLlm, extraction


def test_clean_small_invoice_is_auto_approved_and_posted(harness: Harness,
                                                         invoice_pdf: bytes) -> None:
    rec, created = harness.pipeline.ingest("<m1@mail>", "ap@northwind", "inv.pdf", invoice_pdf,
                                           "test")
    final = harness.pipeline.process(rec.id)
    assert created and final.status == Status.POSTED and final.decided_by == "auto"
    rows = harness.ledger.rows()
    assert len(rows) == 1 and rows[0][5] == "INV-2026-0042" and rows[0][11] == "899.87"
    trail = [(e["from_status"], e["to_status"]) for e in harness.store.audit_entries(rec.id)]
    assert trail == [(None, "received"), ("received", "extracted"), ("extracted", "validated"),
                     ("validated", "approved"), ("approved", "posted")]
    usage = harness.store.audit_entries(rec.id)[1]["detail"]["usage"]
    assert usage["prompt_tokens"] == 500  # LLM cost evidence per invoice


def test_large_invoice_waits_for_a_human_then_posts_on_approve(harness: Harness,
                                                               invoice_pdf: bytes) -> None:
    pipeline = harness.make_pipeline(harness.llm, auto_approve_threshold=Decimal("500"))
    rec, _ = pipeline.ingest("<m2@mail>", "", "inv.pdf", invoice_pdf, "test")
    waiting = pipeline.process(rec.id)
    assert waiting.status == Status.AWAITING_APPROVAL and harness.ledger.rows() == []
    request = harness.approver.requests[-1]
    assert request.invoice_id == rec.id and "amount_over_threshold" in request.reasons[0]

    out = apply_decision(pipeline, ApprovalDecision(rec.id, True, "telegram:alice"))
    assert "approved by telegram:alice and posted" in out
    posted = harness.store.get(rec.id)
    assert posted.status == Status.POSTED and posted.decided_by == "telegram:alice"
    assert harness.ledger.rows()[0][12] == "telegram:alice"

    again = apply_decision(pipeline, ApprovalDecision(rec.id, False, "telegram:bob"))
    assert "already posted" in again and len(harness.ledger.rows()) == 1


def test_resend_approval_sends_a_fresh_card_for_a_waiting_invoice_only(
        harness: Harness, invoice_pdf: bytes) -> None:
    pipeline = harness.make_pipeline(harness.llm, auto_approve_threshold=Decimal("500"))
    rec, _ = pipeline.ingest("<m6@mail>", "", "inv.pdf", invoice_pdf, "test")
    pipeline.process(rec.id)
    first = harness.approver.requests[-1]
    again = pipeline.resend_approval(rec.id, "cli")
    assert len(harness.approver.requests) == 2 and harness.approver.requests[-1] == first
    assert again.status == Status.AWAITING_APPROVAL and again.approval_ref == f"fake:{rec.id}"
    last = harness.store.audit_entries(rec.id)[-1]
    assert last["event"] == "approval_resent" and last["detail"]["previous_ref"] == f"fake:{rec.id}"
    apply_decision(pipeline, ApprovalDecision(rec.id, True, "telegram:alice"))
    with pytest.raises(ValueError, match="posted, not awaiting approval"):
        pipeline.resend_approval(rec.id, "cli")
    assert len(harness.approver.requests) == 2


def test_threshold_is_taken_in_the_invoice_currency(harness: Harness,
                                                    invoice_pdf: bytes) -> None:
    pipeline = harness.make_pipeline(harness.llm, currency_thresholds={"THB": Decimal("800")})
    rec, _ = pipeline.ingest("<m5@mail>", "", "inv.pdf", invoice_pdf, "test")
    assert pipeline.process(rec.id).status == Status.AWAITING_APPROVAL  # THB 899.87 >= 800
    assert "limit 800" in harness.approver.requests[-1].reasons[0]


def test_reject_is_terminal_and_recorded_once_as_rejected(harness: Harness,
                                                          invoice_pdf: bytes) -> None:
    harness.llm.script = [extraction(vendor_name="Unknown Trading")]
    rec, _ = harness.pipeline.ingest("<m3@mail>", "", "inv.pdf", invoice_pdf, "test")
    waiting = harness.pipeline.process(rec.id)
    assert waiting.status == Status.AWAITING_APPROVAL
    reasons = harness.approver.requests[-1].reasons
    assert any(r.startswith("unknown_vendor") for r in reasons)
    assert any(r.startswith("value_not_in_pdf") for r in reasons)  # name not in the PDF
    out = apply_decision(harness.pipeline, ApprovalDecision(rec.id, False, "cli:me"))
    assert "rejected by cli:me; recorded in the ledger" in out
    final = harness.store.get(rec.id)
    assert final.status == Status.REJECTED and final.ledger_ref is not None
    assert harness.pipeline.resume_all() == []  # nothing left to do, no second row
    rows = harness.ledger.rows()
    assert len(rows) == 1 and rows[0][12] == "cli:me" and rows[0][14] == "rejected"
    events = [e["event"] for e in harness.store.audit_entries(rec.id)]
    assert events[-1] == "rejection_recorded"


def test_same_vendor_and_number_in_another_message_needs_approval(harness: Harness,
                                                                  invoice_pdf: bytes) -> None:
    first, _ = harness.pipeline.ingest("<a@mail>", "", "a.pdf", invoice_pdf, "test")
    assert harness.pipeline.process(first.id).status == Status.POSTED
    second, created = harness.pipeline.ingest("<b@mail>", "", "b.pdf", invoice_pdf, "test")
    assert created  # a different message, so not an idempotent replay
    assert harness.pipeline.process(second.id).status == Status.AWAITING_APPROVAL
    reasons = harness.approver.requests[-1].reasons
    assert any("possible_duplicate" in r and "ledger" in r for r in reasons)


def test_decision_for_unknown_invoice(harness: Harness) -> None:
    assert "not found" in apply_decision(harness.pipeline, ApprovalDecision(999, True, "x"))


def test_state_machine_rejects_illegal_moves(harness: Harness, invoice_pdf: bytes) -> None:
    for current, target in [(Status.RECEIVED, Status.POSTED), (Status.POSTED, Status.APPROVED),
                            (Status.REJECTED, Status.APPROVED)]:
        with pytest.raises(InvalidTransition):
            check_transition(current, target)
    rec, _ = harness.pipeline.ingest("<m@x>", "", "i.pdf", invoice_pdf, "test")
    with pytest.raises(InvalidTransition):
        harness.store.transition(rec.id, Status.POSTED, "test")
    assert harness.store.get(rec.id).status == Status.RECEIVED


def test_fresh_llm_is_unused_for_already_extracted_invoice(harness: Harness,
                                                           invoice_pdf: bytes) -> None:
    rec, _ = harness.pipeline.ingest("<m4@mail>", "", "inv.pdf", invoice_pdf, "test")
    harness.pipeline.process(rec.id)
    llm = ScriptedLlm(RuntimeError("must not be called"))
    harness.make_pipeline(llm).resume_all()
    assert llm.calls == 0
