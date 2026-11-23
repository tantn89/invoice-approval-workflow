"""Run every dataset PDF through the real pipeline and save one outcome record per invoice.

Real parts: PDF text extraction, the guard-backed LLM client (with its per-call timeout and
retries), grounding, validation, routing and the state machine. Swapped parts: a fresh
throwaway SQLite DB, the local SQLite ledger and the queue approver, so the Google Sheet and
Telegram are never touched. The clock is pinned to the dataset's as-of date (plus real
elapsed time) so date rules give the same answer on any day the run is repeated.
"""

from __future__ import annotations

import hashlib
import json
import logging
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from ..adapters.local_fake_adapters import QueueApprover, SqliteLedger
from ..adapters.ports import LlmClient, LlmReply
from ..evidence_grounding import ground_extraction
from ..invoice_pipeline import InvoicePipeline
from ..invoice_schemas import InvoiceExtraction
from ..invoice_state_machine import Status
from ..invoice_state_store import InvoiceRecord, InvoiceStateStore, utc_now
from ..retry_policy import PermanentError, TransientError
from ..settings import Settings
from ..validation_rules import load_known_vendors

log = logging.getLogger(__name__)


@dataclass
class TimedLlmClient:
    """Wraps the real client and records wall time, outcome and token usage of every call."""

    inner: LlmClient
    calls: list[dict[str, Any]] = field(default_factory=list)

    def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
        start = time.perf_counter()
        try:
            reply = self.inner.complete_json(messages)
        except (TransientError, PermanentError) as exc:
            self.calls.append({"seconds": round(time.perf_counter() - start, 3), "ok": False,
                               "error": str(exc)[:200]})
            raise
        usage = reply.usage
        self.calls.append({"seconds": round(time.perf_counter() - start, 3), "ok": True,
                           "prompt_tokens": usage.get("prompt_tokens"),
                           "completion_tokens": usage.get("completion_tokens")})
        return reply


def pinned_clock(as_of_iso: str) -> Callable[[], datetime]:
    """Noon Asia/Bangkok (05:00 UTC) on the as-of date, advancing with real time from now."""
    start, anchor = utc_now(), datetime.fromisoformat(as_of_iso).replace(hour=5, tzinfo=UTC)
    return lambda: anchor + (utc_now() - start)


def outcome_record(store: InvoiceStateStore, rec: InvoiceRecord, doc_id: str,
             calls: list[dict[str, Any]], total_seconds: float) -> dict[str, Any]:
    extraction: dict[str, Any] | None = None
    ungrounded: list[str] = []
    if rec.extraction_json is not None:
        ex = InvoiceExtraction.model_validate_json(rec.extraction_json)
        extraction = ex.model_dump(mode="json")
        ungrounded = sorted(k for k, ok in ground_extraction(ex, rec.pdf_text or "").items()
                            if not ok)
    decision = json.loads(rec.decision_json) if rec.decision_json else {}
    reasons: list[str] = decision.get("reasons", [])
    return {
        "doc_id": doc_id, "invoice_id": rec.id, "status": rec.status.value,
        "route": decision.get("route"), "reasons": reasons,
        "reason_codes": [r.split(":", 1)[0] for r in reasons],
        "decided_by": rec.decided_by, "extraction": extraction, "ungrounded_fields": ungrounded,
        "dead_letter_reason": rec.dead_letter_reason, "last_error": rec.last_error,
        "failed_runs": rec.failed_runs, "llm_calls": calls,
        "llm_seconds": round(sum(c["seconds"] for c in calls), 3),
        "total_seconds": round(total_seconds, 3),
        "audit_events": [e["event"] if e["event"] != "transition" else e["to_status"]
                         for e in store.audit_entries(rec.id)],
    }


def _run_one(dataset_dir: Path, t: dict[str, Any], pipeline: InvoicePipeline,
             timed: TimedLlmClient, pass_no: int, n: int, count: int) -> dict[str, Any]:
    pdf = (dataset_dir / t["file"]).read_bytes()
    if hashlib.sha256(pdf).hexdigest() != t["pdf_sha256"]:
        raise ValueError(f"{t['file']} does not match the manifest; regenerate it")
    first_call = len(timed.calls)
    start = time.perf_counter()
    rec, _ = pipeline.ingest(t["message_id"], t["sender"], t["file"], pdf, "eval")
    rec = pipeline.process(rec.id)
    while rec.status == Status.FAILED:  # re-run now instead of waiting for the run backoff
        rec = pipeline.process(rec.id)
    out = outcome_record(pipeline.store, rec, t["doc_id"], timed.calls[first_call:],
                         time.perf_counter() - start)
    log.info("pass %s %2d/%d %s %s llm=%.1fs total=%.1fs %s", pass_no, n, count, t["doc_id"],
             out["status"], out["llm_seconds"], out["total_seconds"],
             ",".join(out["reason_codes"]))
    return out


def run_pass(dataset_dir: Path, manifest: dict[str, Any], base: Settings, llm: LlmClient,
             pass_no: int) -> dict[str, Any]:
    """One full pass on a fresh throwaway DB. Returns the pass record (not yet written)."""
    thresholds = {c: Decimal(v) for c, v in manifest["thresholds"].items()}
    timed = TimedLlmClient(llm)
    started = utc_now().isoformat(timespec="seconds")
    with tempfile.TemporaryDirectory(prefix="invoice-eval-") as tmp:
        settings = replace(base, db_path=Path(tmp) / "state.db", currency_thresholds=thresholds)
        clock = pinned_clock(manifest["as_of"])
        store = InvoiceStateStore(settings.db_path, clock=clock)
        ledger = SqliteLedger(Path(tmp) / "ledger.db")
        try:
            pipeline = InvoicePipeline(store, timed, ledger, QueueApprover(), settings,
                                       load_known_vendors(settings.known_vendors_file),
                                       clock=clock)
            outcomes = [_run_one(dataset_dir, t, pipeline, timed, pass_no, n,
                                 len(manifest["invoices"]))
                        for n, t in enumerate(manifest["invoices"], start=1)]
            redelivery = _redelivery_check(dataset_dir, manifest, pipeline, timed)
        finally:  # close before the temp dir is removed (Windows keeps open files locked)
            store.close()
            ledger.close()
    return {"pass": pass_no, "model": base.llm_model, "started_at": started,
            "finished_at": utc_now().isoformat(timespec="seconds"),
            "settings": {"thresholds": manifest["thresholds"],
                         "retry_attempts": base.retry_attempts,
                         "llm_timeout_seconds": base.llm_timeout_seconds,
                         "ledger": "local-sqlite (throwaway)", "approver": "queue (fake)"},
            "redelivery": redelivery, "invoices": outcomes}


def _redelivery_check(dataset_dir: Path, manifest: dict[str, Any], pipeline: InvoicePipeline,
                      timed: TimedLlmClient) -> dict[str, Any]:
    """Deliver the first text invoice's message again: it must be a no-op."""
    t = next(i for i in manifest["invoices"] if i["variant"] != "scanned")
    pdf = (dataset_dir / t["file"]).read_bytes()
    before = len(timed.calls)
    rec, created = pipeline.ingest(t["message_id"], t["sender"], t["file"], pdf, "eval")
    status_before = rec.status
    after = pipeline.process(rec.id)
    return {"doc_id": t["doc_id"], "created": created,
            "extra_llm_calls": len(timed.calls) - before,
            "status_unchanged": after.status == status_before}


def write_json(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False, default=str) + "\n",
                    encoding="utf-8", newline="\n")
