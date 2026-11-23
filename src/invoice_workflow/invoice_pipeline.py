"""The workflow: advance each invoice one persisted step at a time.

Each step reads only committed state and ends with one atomic transition, so a crash at any
point resumes from the last committed status. External calls run under RetryPolicy; when the
retries are exhausted the invoice goes to `failed` (re-run later with backoff) and, after
`max_failed_runs`, to `dead_letter`. Permanent errors dead-letter at once.

A run holds a fenced lease, renewed before every step; every transition is conditional on
the expected status and on that lease, so a worker that stalled past its lease commits
nothing. The ledger write keeps at most one row per idempotency key: every append attempt,
including each retry, first looks the key up, so a write that committed before a timeout or
a 5xx is found instead of appended again. The approval card is sent only after
`awaiting_approval` is committed, so a press always finds the invoice waiting; a card that
could not be sent is retried by `resume_all`.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable, Mapping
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
from .evidence_grounding import field_confidence, ground_extraction, normalize_text
from .invoice_schemas import InvoiceExtraction, normalize_key_part, normalize_vendor
from .invoice_state_machine import RUNNABLE, Status
from .invoice_state_store import (
    Clock,
    InvoiceRecord,
    InvoiceStateStore,
    LeaseLost,
    StaleStatus,
    utc_now,
)
from .llm_invoice_extractor import extract_invoice
from .pdf_text_extraction import extract_pdf_text
from .retry_policy import PermanentError, RetryPolicy, TransientError, next_run_delay
from .settings import Settings
from .validation_rules import (
    ValidationContext,
    find_instruction_text,
    issues_to_json,
    validate_invoice,
)

log = logging.getLogger(__name__)
T = TypeVar("T")
ACTOR = "pipeline"


class InvoicePipeline:
    def __init__(self, store: InvoiceStateStore, llm: LlmClient, ledger: Ledger,
                 approver: Approver, settings: Settings,
                 known_vendors: Mapping[str, str | None],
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
    def _leased(self, invoice_id: int, run: Callable[[InvoiceRecord, str], InvoiceRecord],
                ) -> InvoiceRecord:
        """Run `run(record, lease)` under a fenced lease. No-op if another worker holds the
        lease; if the lease is lost mid-run, stop without committing anything more."""
        lease = self.store.claim(invoice_id, self.settings.lease_seconds)
        if lease is None:
            return self.store.get(invoice_id)
        try:
            return run(self.store.get(invoice_id), lease)
        except (LeaseLost, StaleStatus) as exc:
            log.warning("invoice %s: %s; leaving it to the current owner", invoice_id, exc)
            self.store.record_event(invoice_id, "lease_lost", ACTOR, {"error": str(exc)})
            return self.store.get(invoice_id)
        finally:
            self.store.release(invoice_id, lease)

    def process(self, invoice_id: int) -> InvoiceRecord:
        """Advance until the invoice waits for a human, finishes or fails."""
        def run(rec: InvoiceRecord, lease: str) -> InvoiceRecord:
            if rec.status == Status.FAILED and rec.retry_from is not None:
                rec = self.store.transition(rec.id, rec.retry_from, "resume",
                                            {"failed_runs": rec.failed_runs},
                                            expect=Status.FAILED, lease=lease)
            while rec.status in RUNNABLE:
                if not self.store.renew(rec.id, lease, self.settings.lease_seconds):
                    raise LeaseLost(rec.id)
                rec = self._run_step(rec, lease)
            return rec
        return self._leased(invoice_id, run)

    def send_pending_card(self, invoice_id: int) -> InvoiceRecord:
        """Send the approval card of an invoice committed as awaiting_approval without one."""
        def run(rec: InvoiceRecord, lease: str) -> InvoiceRecord:
            if rec.status != Status.AWAITING_APPROVAL or rec.approval_ref is not None:
                return rec
            return self._send_card(rec, lease)
        return self._leased(invoice_id, run)

    def resume_all(self) -> list[InvoiceRecord]:
        """Crash recovery / scheduler tick: run everything that is runnable now, send any
        approval card that is still owed, and write any rejected invoice's ledger row that a
        crash or outage left unwritten."""
        done = [self.process(i) for i in self.store.runnable_ids()]
        done += [self.send_pending_card(i) for i in self.store.cards_to_send_ids()]
        return done + [self.record_rejection(i) for i in self.store.rejected_without_ledger_ids()]

    def record_rejection(self, invoice_id: int) -> InvoiceRecord:
        """Write the ledger row of a rejected invoice (status `rejected`, with the reviewer),
        at most once per idempotency key, so the ledger is the full audit trail. On a ledger
        error the invoice stays rejected with no ledger_ref and the next `resume_all` tries
        again."""
        def run(rec: InvoiceRecord, _lease: str) -> InvoiceRecord:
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
        return self._leased(invoice_id, run)

    def _run_step(self, rec: InvoiceRecord, lease: str) -> InvoiceRecord:
        step = {Status.RECEIVED: self._extract, Status.EXTRACTED: self._validate,
                Status.VALIDATED: self._route, Status.APPROVED: self._post}[rec.status]
        try:
            return step(rec, lease)
        except (LeaseLost, StaleStatus):
            raise
        except PermanentError as exc:
            return self._dead_letter(rec, str(exc), lease)
        except Exception as exc:  # TransientError after retries, or an unexpected bug
            reason = str(exc) if isinstance(exc, TransientError) else f"{type(exc).__name__}: {exc}"
            if not isinstance(exc, TransientError):
                log.exception("unexpected error on invoice %s", rec.id)
            return self._fail(rec, reason, lease)

    def _call(self, rec: InvoiceRecord, what: str, fn: Callable[[], T]) -> T:
        def on_retry(attempt: int, exc: TransientError, wait: float) -> None:
            self.store.record_event(rec.id, "retry", ACTOR, {
                "call": what, "attempt": attempt, "error": str(exc), "wait_s": round(wait, 2)})
        return self.retry.call(fn, on_retry)

    def _next_attempt(self, runs: int) -> str:
        wait = next_run_delay(runs, self.settings.retry_base_seconds)
        return (self.clock() + timedelta(seconds=wait)).isoformat(timespec="seconds")

    def _fail(self, rec: InvoiceRecord, reason: str, lease: str) -> InvoiceRecord:
        runs = rec.failed_runs + 1
        if runs >= self.settings.max_failed_runs:
            return self._dead_letter(rec, f"gave up after {runs} failed runs: {reason}", lease,
                                     failed_runs=runs)
        return self.store.transition(rec.id, Status.FAILED, ACTOR, {"error": reason},
                                     expect=rec.status, lease=lease, retry_from=rec.status,
                                     failed_runs=runs, last_error=reason,
                                     next_attempt_at=self._next_attempt(runs))

    def _dead_letter(self, rec: InvoiceRecord, reason: str, lease: str,
                     **fields: Any) -> InvoiceRecord:
        log.warning("invoice %s dead-lettered: %s", rec.id, reason)
        return self.store.transition(rec.id, Status.DEAD_LETTER, ACTOR, {"reason": reason},
                                     expect=rec.status, lease=lease, dead_letter_reason=reason,
                                     last_error=reason, **fields)

    # ---- steps --------------------------------------------------------------------------
    def _extract(self, rec: InvoiceRecord, lease: str) -> InvoiceRecord:
        text = rec.pdf_text or extract_pdf_text(self.store.pdf_bytes(rec.id))
        ex, usage = self._call(rec, "llm", lambda: extract_invoice(self.llm, text))
        return self.store.transition(
            rec.id, Status.EXTRACTED, ACTOR, {"usage": usage, "model": self.settings.llm_model},
            expect=rec.status, lease=lease, pdf_text=text,
            extraction_json=ex.model_dump_json(), vendor_key=normalize_vendor(ex.vendor_name),
            number_key=normalize_key_part(ex.invoice_number))

    def _validate(self, rec: InvoiceRecord, lease: str) -> InvoiceRecord:
        ex = self._extraction(rec)
        text = rec.pdf_text or ""
        grounding = ground_extraction(ex, text)
        vendor, number = normalize_vendor(ex.vendor_name), normalize_key_part(ex.invoice_number)
        dupes = [f"invoice #{i}" for i in self.store.same_vendor_and_number(vendor, number, rec.id)]
        if self._call(rec, "ledger_lookup", lambda: self.ledger.has_invoice(vendor, number)):
            dupes.append("ledger")
        today = self.clock().astimezone(ZoneInfo(self.settings.timezone)).date()
        issues = validate_invoice(ex, ValidationContext(
            today=today, tolerance=self.settings.amount_tolerance,
            max_age_days=self.settings.max_invoice_age_days, known_vendors=self.known_vendors,
            duplicate_sources=tuple(dupes), grounding=grounding,
            instruction_text=tuple(find_instruction_text(normalize_text(text)))))
        decision = route_invoice(issues, ex.total, self.settings.threshold_for(ex.currency))
        return self.store.transition(
            rec.id, Status.VALIDATED, ACTOR,
            {"issues": [i.code for i in issues], "route": decision.route,
             "confidence": field_confidence(grounding)},
            expect=rec.status, lease=lease, validation_json=issues_to_json(issues),
            decision_json=decision.to_json())

    def _route(self, rec: InvoiceRecord, lease: str) -> InvoiceRecord:
        decision = _decision(rec)
        if decision["route"] == "auto_approve":
            return self.store.transition(rec.id, Status.APPROVED, "auto",
                                         {"route": "auto_approve"}, expect=rec.status,
                                         lease=lease, decided_by="auto")
        # Commit first, then send: a press can only ever find the invoice waiting.
        waiting = self.store.transition(rec.id, Status.AWAITING_APPROVAL, ACTOR,
                                        {"reasons": decision["reasons"]}, expect=rec.status,
                                        lease=lease, approval_ref=None, next_attempt_at=None)
        return self._send_card(waiting, lease)

    def _send_card(self, rec: InvoiceRecord, lease: str) -> InvoiceRecord:
        """Send the card of a committed awaiting_approval invoice and record its reference.
        A failure keeps the invoice waiting (no card yet) for `resume_all` to retry with
        backoff; a permanent error or too many failed runs dead-letters it. A send that
        reached Telegram but then failed, or a crash before the reference is recorded, can
        mean a second card: harmless, since a decision is applied once from either card."""
        req = approval_request(rec.id, self._extraction(rec), _decision(rec)["reasons"])
        try:
            ref = self._call(rec, "approval_request", lambda: self.approver.request_approval(req))
        except PermanentError as exc:
            return self._dead_letter(rec, f"approval card: {exc}", lease)
        except Exception as exc:  # TransientError after retries, or an unexpected bug
            if not isinstance(exc, TransientError):
                log.exception("unexpected error sending the card of invoice %s", rec.id)
            reason = f"approval card: {exc}"
            runs = rec.failed_runs + 1
            if runs >= self.settings.max_failed_runs:
                return self._dead_letter(rec, f"gave up after {runs} failed runs: {reason}",
                                         lease, failed_runs=runs)
            return self.store.update_fields(
                rec.id, Status.AWAITING_APPROVAL, "approval_card_failed", ACTOR,
                {"error": reason}, lease=lease, failed_runs=runs, last_error=reason,
                next_attempt_at=self._next_attempt(runs))
        return self.store.update_fields(rec.id, Status.AWAITING_APPROVAL, "approval_card_sent",
                                        ACTOR, {"approval_ref": ref}, lease=lease,
                                        approval_ref=ref, next_attempt_at=None)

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

    def _post(self, rec: InvoiceRecord, lease: str) -> InvoiceRecord:
        ref, already = self._write_ledger_once(rec, LEDGER_STATUS_POSTED)
        return self.store.transition(rec.id, Status.POSTED, ACTOR,
                                     {"already_in_ledger": already, "ledger_ref": ref},
                                     expect=rec.status, lease=lease, ledger_ref=ref)

    def _write_ledger_once(self, rec: InvoiceRecord, status: str) -> tuple[str, bool]:
        """Append the ledger row unless one with this idempotency key exists. The lookup runs
        inside every retried attempt: an append that committed and then timed out or got a
        5xx is found by the next attempt instead of written twice. Returns (ledger reference,
        row already existed)."""
        key = rec.idempotency_key
        row = ledger_row(rec, self._extraction(rec), self.clock(), status)

        def attempt() -> tuple[str, bool]:
            ref = self.ledger.find_by_idempotency_key(key)
            if ref is not None:
                return ref, True
            return self.ledger.append(row), False
        return self._call(rec, "ledger_write", attempt)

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
