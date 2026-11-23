"""The workflow: advance each invoice one persisted step at a time.

Each step reads only committed state and ends with one atomic transition, so a crash at any
point resumes from the last committed status. External calls run under RetryPolicy; when the
retries are exhausted the invoice goes to `failed` (re-run later with backoff) and, after
`max_failed_runs`, to `dead_letter`. Permanent errors dead-letter at once.
The ledger write is idempotent: before appending, the row is looked up by idempotency key, so
a crash between "row written" and "status = posted" never produces a second row.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any, TypeVar
from zoneinfo import ZoneInfo

from .adapters.ports import (
    LEDGER_STATUS_POSTED,
    LEDGER_STATUS_REJECTED,
    Approver,
    Ledger,
    LlmClient,
)
from .approval_records import approval_request, ledger_row
from .approval_routing import route_invoice
from .evidence_grounding import field_confidence, ground_extraction
from .invoice_schemas import InvoiceExtraction, normalize_key_part, normalize_vendor
from .invoice_state_machine import RUNNABLE, Status
from .invoice_state_store import Clock, InvoiceRecord, InvoiceStateStore, utc_now
from .llm_invoice_extractor import extract_invoice
from .pdf_text_extraction import extract_pdf_text
from .retry_policy import PermanentError, RetryPolicy, TransientError, next_run_delay
from .settings import Settings
from .validation_rules import ValidationContext, issues_to_json, validate_invoice

log = logging.getLogger(__name__)
T = TypeVar("T")
ACTOR = "pipeline"


class InvoicePipeline:
    def __init__(self, store: InvoiceStateStore, llm: LlmClient, ledger: Ledger,
                 approver: Approver, settings: Settings, known_vendors: frozenset[str],
                 retry: RetryPolicy | None = None, clock: Clock = utc_now) -> None:
        self.store, self.llm, self.ledger, self.approver = store, llm, ledger, approver
        self.settings, self.known_vendors, self.clock = settings, known_vendors, clock
        self.retry = retry or RetryPolicy(settings.retry_attempts, settings.retry_base_seconds)

    # ---- intake -------------------------------------------------------------------------
    def ingest(self, message_id: str, sender: str, filename: str, pdf: bytes,
               actor: str) -> tuple[InvoiceRecord, bool]:
        """Persist the delivery. A repeated delivery returns the existing invoice untouched."""
        return self.store.insert_received(message_id, sender, filename, pdf, actor)

    # ---- running ------------------------------------------------------------------------
    def process(self, invoice_id: int) -> InvoiceRecord:
        """Advance until the invoice waits for a human, finishes or fails. No-op if another
        worker holds the lease."""
        if not self.store.claim(invoice_id, self.settings.lease_seconds):
            return self.store.get(invoice_id)
        try:
            rec = self.store.get(invoice_id)
            if rec.status == Status.FAILED and rec.retry_from is not None:
                rec = self.store.transition(invoice_id, rec.retry_from, "resume",
                                            {"failed_runs": rec.failed_runs})
            while rec.status in RUNNABLE:
                rec = self._run_step(rec)
            return rec
        finally:
            self.store.release(invoice_id)

    def resume_all(self) -> list[InvoiceRecord]:
        """Crash recovery / scheduler tick: run everything that is runnable now, and write
        any rejected invoice's ledger row that a crash or outage left unwritten."""
        done = [self.process(i) for i in self.store.runnable_ids()]
        return done + [self.record_rejection(i) for i in self.store.rejected_without_ledger_ids()]

    def record_rejection(self, invoice_id: int) -> InvoiceRecord:
        """Write the ledger row of a rejected invoice exactly once (status `rejected`, with the
        reviewer), so the ledger is the full audit trail. On a ledger error the invoice stays
        rejected with no ledger_ref and the next `resume_all` tries again."""
        if not self.store.claim(invoice_id, self.settings.lease_seconds):
            return self.store.get(invoice_id)
        try:
            rec = self.store.get(invoice_id)
            if rec.status != Status.REJECTED or rec.ledger_ref is not None:
                return rec
            try:
                ref, already = self._write_ledger_once(rec, LEDGER_STATUS_REJECTED)
            except (TransientError, PermanentError) as exc:
                self.store.record_event(rec.id, "rejection_ledger_write_failed", ACTOR,
                                        {"error": str(exc)})
                return rec
            return self.store.set_rejected_ledger_ref(rec.id, ref, ACTOR,
                                                      {"already_in_ledger": already})
        finally:
            self.store.release(invoice_id)

    def _run_step(self, rec: InvoiceRecord) -> InvoiceRecord:
        step = {Status.RECEIVED: self._extract, Status.EXTRACTED: self._validate,
                Status.VALIDATED: self._route, Status.APPROVED: self._post}[rec.status]
        try:
            return step(rec)
        except PermanentError as exc:
            return self._dead_letter(rec, str(exc))
        except Exception as exc:  # TransientError after retries, or an unexpected bug
            reason = str(exc) if isinstance(exc, TransientError) else f"{type(exc).__name__}: {exc}"
            if not isinstance(exc, TransientError):
                log.exception("unexpected error on invoice %s", rec.id)
            return self._fail(rec, reason)

    def _call(self, rec: InvoiceRecord, what: str, fn: Callable[[], T]) -> T:
        def on_retry(attempt: int, exc: TransientError, wait: float) -> None:
            self.store.record_event(rec.id, "retry", ACTOR, {
                "call": what, "attempt": attempt, "error": str(exc), "wait_s": round(wait, 2)})
        return self.retry.call(fn, on_retry)

    def _fail(self, rec: InvoiceRecord, reason: str) -> InvoiceRecord:
        runs = rec.failed_runs + 1
        if runs >= self.settings.max_failed_runs:
            return self._dead_letter(rec, f"gave up after {runs} failed runs: {reason}",
                                     failed_runs=runs)
        wait = next_run_delay(runs, self.settings.retry_base_seconds)
        at = (self.clock() + timedelta(seconds=wait)).isoformat(timespec="seconds")
        return self.store.transition(rec.id, Status.FAILED, ACTOR, {"error": reason},
                                     retry_from=rec.status, failed_runs=runs,
                                     last_error=reason, next_attempt_at=at)

    def _dead_letter(self, rec: InvoiceRecord, reason: str, **fields: Any) -> InvoiceRecord:
        log.warning("invoice %s dead-lettered: %s", rec.id, reason)
        return self.store.transition(rec.id, Status.DEAD_LETTER, ACTOR, {"reason": reason},
                                     dead_letter_reason=reason, last_error=reason, **fields)

    # ---- steps --------------------------------------------------------------------------
    def _extract(self, rec: InvoiceRecord) -> InvoiceRecord:
        text = rec.pdf_text or extract_pdf_text(self.store.pdf_bytes(rec.id))
        ex, usage = self._call(rec, "llm", lambda: extract_invoice(self.llm, text))
        return self.store.transition(
            rec.id, Status.EXTRACTED, ACTOR, {"usage": usage, "model": self.settings.llm_model},
            pdf_text=text, extraction_json=ex.model_dump_json(),
            vendor_key=normalize_vendor(ex.vendor_name),
            number_key=normalize_key_part(ex.invoice_number))

    def _validate(self, rec: InvoiceRecord) -> InvoiceRecord:
        ex = self._extraction(rec)
        grounding = ground_extraction(ex, rec.pdf_text or "")
        vendor, number = normalize_vendor(ex.vendor_name), normalize_key_part(ex.invoice_number)
        dupes = [f"invoice #{i}" for i in self.store.same_vendor_and_number(vendor, number, rec.id)]
        if self._call(rec, "ledger_lookup", lambda: self.ledger.has_invoice(vendor, number)):
            dupes.append("ledger")
        today = self.clock().astimezone(ZoneInfo(self.settings.timezone)).date()
        issues = validate_invoice(ex, ValidationContext(
            today=today, tolerance=self.settings.amount_tolerance,
            max_age_days=self.settings.max_invoice_age_days, known_vendors=self.known_vendors,
            duplicate_sources=tuple(dupes), grounding=grounding))
        decision = route_invoice(issues, ex.total, self.settings.threshold_for(ex.currency))
        return self.store.transition(
            rec.id, Status.VALIDATED, ACTOR,
            {"issues": [i.code for i in issues], "route": decision.route,
             "confidence": field_confidence(grounding)},
            validation_json=issues_to_json(issues), decision_json=decision.to_json())

    def _route(self, rec: InvoiceRecord) -> InvoiceRecord:
        decision = _decision(rec)
        if decision["route"] == "auto_approve":
            return self.store.transition(rec.id, Status.APPROVED, "auto",
                                         {"route": "auto_approve"}, decided_by="auto")
        req = approval_request(rec.id, self._extraction(rec), decision["reasons"])
        ref = self._call(rec, "approval_request", lambda: self.approver.request_approval(req))
        return self.store.transition(rec.id, Status.AWAITING_APPROVAL, ACTOR,
                                     {"approval_ref": ref, "reasons": decision["reasons"]},
                                     approval_ref=ref)

    def resend_approval(self, invoice_id: int, actor: str) -> InvoiceRecord:
        """Send a fresh approval card for an invoice still waiting for a decision, e.g. after
        a press expired at Telegram before a poller collected it. The old card keeps working:
        a decision is applied once, whichever card it comes from."""
        rec = self.store.get(invoice_id)
        if rec.status != Status.AWAITING_APPROVAL:
            raise ValueError(f"invoice {invoice_id} is {rec.status.value}, not awaiting approval")
        req = approval_request(rec.id, self._extraction(rec), _decision(rec)["reasons"])
        ref = self.approver.request_approval(req)
        return self.store.set_approval_ref(rec.id, ref, actor, {"previous_ref": rec.approval_ref})

    def _post(self, rec: InvoiceRecord) -> InvoiceRecord:
        ref, already = self._write_ledger_once(rec, LEDGER_STATUS_POSTED)
        return self.store.transition(rec.id, Status.POSTED, ACTOR,
                                     {"already_in_ledger": already, "ledger_ref": ref},
                                     ledger_ref=ref)

    def _write_ledger_once(self, rec: InvoiceRecord, status: str) -> tuple[str, bool]:
        """Append the ledger row unless one with this idempotency key exists (a crash after
        the append). Returns (ledger reference, row already existed)."""
        key = rec.idempotency_key
        ref = self._call(rec, "ledger_lookup", lambda: self.ledger.find_by_idempotency_key(key))
        if ref is not None:
            return ref, True
        row = ledger_row(rec, self._extraction(rec), self.clock(), status)
        return self._call(rec, "ledger_append", lambda: self.ledger.append(row)), False

    @staticmethod
    def _extraction(rec: InvoiceRecord) -> InvoiceExtraction:
        if rec.extraction_json is None:
            raise PermanentError("extraction missing from persisted state")
        return InvoiceExtraction.model_validate_json(rec.extraction_json)


def _decision(rec: InvoiceRecord) -> dict[str, Any]:
    if rec.decision_json is None:
        raise PermanentError("routing decision missing from persisted state")
    data: dict[str, Any] = json.loads(rec.decision_json)
    return data
