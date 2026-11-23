"""Apply a human Approve/Reject decision. Repeated or late button presses are no-ops."""

from __future__ import annotations

from .adapters.ports import ApprovalDecision
from .invoice_pipeline import InvoicePipeline
from .invoice_state_machine import Status
from .invoice_state_store import StaleStatus


def apply_decision(pipeline: InvoicePipeline, decision: ApprovalDecision) -> str:
    """Move awaiting_approval -> approved (then post) or rejected (then write the rejected
    ledger row). Returns a short outcome."""
    store = pipeline.store
    try:
        rec = store.get(decision.invoice_id)
    except KeyError:
        return f"Invoice #{decision.invoice_id} not found."
    target = Status.APPROVED if decision.approve else Status.REJECTED
    try:
        store.transition(rec.id, target, decision.actor, {"decision": target.value},
                         expect=Status.AWAITING_APPROVAL, decided_by=decision.actor)
    except StaleStatus as exc:
        store.record_event(rec.id, "decision_ignored", decision.actor,
                           {"wanted": target.value, "status": exc.current.value})
        return f"Invoice #{rec.id} is already {exc.current.value}; no change."
    if not decision.approve:
        recorded = pipeline.record_rejection(rec.id).ledger_ref is not None
        return (f"Invoice #{rec.id} rejected by {decision.actor}; "
                f"{'recorded in the ledger' if recorded else 'ledger record pending (retried)'}.")
    final = pipeline.process(rec.id)
    if final.status == Status.POSTED:
        return f"Invoice #{rec.id} approved by {decision.actor} and posted."
    return f"Invoice #{rec.id} approved by {decision.actor}; posting is {final.status.value}."
