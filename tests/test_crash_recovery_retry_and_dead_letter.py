from __future__ import annotations

import pytest

from invoice_workflow.invoice_state_machine import Status
from invoice_workflow.retry_policy import PermanentError, RetryPolicy, TransientError

from .conftest import GOOD_EXTRACTION, Harness, ScriptedLlm, SimulatedCrash, make_pdf

# ---- crash mid-run: resume from persisted state -----------------------------------------


def test_crash_during_llm_call_resumes_from_received(harness: Harness,
                                                     invoice_pdf: bytes) -> None:
    crashing = harness.make_pipeline(ScriptedLlm(SimulatedCrash()))
    rec, _ = crashing.ingest("<c1@mail>", "", "inv.pdf", invoice_pdf, "test")
    with pytest.raises(SimulatedCrash):
        crashing.process(rec.id)
    assert harness.store.get(rec.id).status == Status.RECEIVED

    restarted = harness.make_pipeline(ScriptedLlm(GOOD_EXTRACTION))
    assert [r.status for r in restarted.resume_all()] == [Status.POSTED]
    assert len(harness.ledger.rows()) == 1


def test_crash_after_ledger_write_never_double_posts(harness: Harness,
                                                     invoice_pdf: bytes) -> None:
    harness.ledger.crash_after_append = SimulatedCrash()
    rec, _ = harness.pipeline.ingest("<c2@mail>", "", "inv.pdf", invoice_pdf, "test")
    with pytest.raises(SimulatedCrash):
        harness.pipeline.process(rec.id)
    # The row is in the ledger but the status change never committed.
    assert harness.store.get(rec.id).status == Status.APPROVED
    assert len(harness.ledger.rows()) == 1

    restarted = harness.make_pipeline(ScriptedLlm(RuntimeError("no LLM needed")))
    final = restarted.resume_all()[0]
    assert final.status == Status.POSTED and len(harness.ledger.rows()) == 1
    post = harness.store.audit_entries(rec.id)[-1]
    assert post["to_status"] == "posted" and post["detail"]["already_in_ledger"] is True


def test_lease_of_a_dead_worker_expires(harness: Harness, invoice_pdf: bytes) -> None:
    rec, _ = harness.pipeline.ingest("<c3@mail>", "", "inv.pdf", invoice_pdf, "test")
    assert harness.store.claim(rec.id, harness.settings.lease_seconds)  # worker then "dies"
    assert harness.pipeline.resume_all() == []  # still leased: nobody else runs it
    harness.clock.advance(seconds=harness.settings.lease_seconds + 1)
    assert [r.status for r in harness.pipeline.resume_all()] == [Status.POSTED]

# ---- retries, failed, dead_letter -------------------------------------------------------


def test_transient_llm_errors_are_retried_with_backoff(harness: Harness,
                                                       invoice_pdf: bytes) -> None:
    llm = ScriptedLlm(TransientError("HTTP 502"), "not json", GOOD_EXTRACTION)
    pipeline = harness.make_pipeline(llm)
    rec, _ = pipeline.ingest("<r1@mail>", "", "inv.pdf", invoice_pdf, "test")
    assert pipeline.process(rec.id).status == Status.POSTED
    retries = [e for e in harness.store.audit_entries(rec.id) if e["event"] == "retry"]
    assert llm.calls == 3 and [e["detail"]["attempt"] for e in retries] == [1, 2]
    assert retries[1]["detail"]["wait_s"] > retries[0]["detail"]["wait_s"]


def test_exhausted_retries_fail_then_dead_letter(harness: Harness, invoice_pdf: bytes) -> None:
    pipeline = harness.make_pipeline(ScriptedLlm(TransientError("HTTP 503")))
    rec, _ = pipeline.ingest("<r2@mail>", "", "inv.pdf", invoice_pdf, "test")
    failed = pipeline.process(rec.id)
    assert failed.status == Status.FAILED and failed.retry_from == Status.RECEIVED
    assert failed.failed_runs == 1 and "HTTP 503" in (failed.last_error or "")
    assert pipeline.resume_all() == []  # next run not due yet

    harness.clock.advance(minutes=2)
    assert pipeline.resume_all()[0].status == Status.FAILED  # second failed run
    harness.clock.advance(minutes=5)
    dead = pipeline.resume_all()[0]
    assert dead.status == Status.DEAD_LETTER and dead.failed_runs == 3
    assert "gave up after 3 failed runs" in (dead.dead_letter_reason or "")
    harness.clock.advance(days=1)
    assert pipeline.resume_all() == []  # dead letters stay put


def test_failed_run_recovers_when_the_dependency_comes_back(harness: Harness,
                                                            invoice_pdf: bytes) -> None:
    harness.ledger.append_errors = [TransientError("HTTP 500")] * 3
    rec, _ = harness.pipeline.ingest("<r3@mail>", "", "inv.pdf", invoice_pdf, "test")
    failed = harness.pipeline.process(rec.id)
    assert failed.status == Status.FAILED and failed.retry_from == Status.APPROVED
    harness.clock.advance(minutes=2)
    assert harness.pipeline.resume_all()[0].status == Status.POSTED
    assert len(harness.ledger.rows()) == 1


def test_permanent_errors_dead_letter_immediately(harness: Harness, invoice_pdf: bytes) -> None:
    blocked = harness.make_pipeline(ScriptedLlm(PermanentError("HTTP 403 blocked by guard")))
    rec, _ = blocked.ingest("<p1@mail>", "", "inv.pdf", invoice_pdf, "test")
    dead = blocked.process(rec.id)
    assert dead.status == Status.DEAD_LETTER and "403" in (dead.dead_letter_reason or "")

    scan, _ = harness.pipeline.ingest("<p2@mail>", "", "scan.pdf", make_pdf([]), "test")
    dead_scan = harness.pipeline.process(scan.id)
    assert dead_scan.status == Status.DEAD_LETTER
    assert "no text layer" in (dead_scan.dead_letter_reason or "")


def test_retry_policy_backoff_is_exponential_and_capped() -> None:
    policy = RetryPolicy(attempts=5, base_seconds=1, max_seconds=5, jitter=lambda: 0.5)
    assert [policy.delay(n) for n in (1, 2, 3, 4)] == [1, 2, 4, 5]
    calls: list[float] = []
    policy = RetryPolicy(attempts=2, base_seconds=1, sleep=calls.append, jitter=lambda: 0.5)

    def always_fail() -> None:
        raise TransientError("x")

    with pytest.raises(TransientError):
        policy.call(always_fail)
    assert calls == [1.0]
