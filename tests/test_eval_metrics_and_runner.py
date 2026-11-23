"""Metric computation on hand-built outcomes, and the runner end to end with an oracle LLM
(returns the exact ground truth), which must score 100% and catch every trap."""

from __future__ import annotations

import copy
import json
import re
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from invoice_workflow.adapters.ports import LlmReply
from invoice_workflow.datagen.write_synthetic_dataset import MANIFEST_NAME, write_dataset
from invoice_workflow.evaluation.eval_cli import summarize_run
from invoice_workflow.evaluation.eval_metrics import (
    compare_extraction,
    pass_metrics,
    path_value_correct,
    percentile,
    stability,
    summarize,
)
from invoice_workflow.evaluation.eval_offline_regrade import regrade_run
from invoice_workflow.evaluation.eval_runner import run_pass, write_json
from invoice_workflow.evaluation.eval_summary_markdown import render_summary_markdown
from invoice_workflow.evaluation.live_demo_run import pick_demo_invoices
from invoice_workflow.settings import Settings

from .conftest import GOOD_EXTRACTION, ROOT


def truth(doc_id: str, route: str = "auto_approve", reasons: tuple[str, ...] = (),
          traps: tuple[str, ...] = (), variant: str = "plain") -> dict[str, Any]:
    return {"doc_id": doc_id, "variant": variant, "traps": list(traps),
            "expected": {"route": route, "reasons": list(reasons)},
            "extraction": copy.deepcopy(GOOD_EXTRACTION)}


def outcome(doc_id: str, status: str = "posted", route: str | None = "auto_approve",
            codes: tuple[str, ...] = (), extraction: dict[str, Any] | None = None,
            ungrounded: tuple[str, ...] = (), llm: float = 2.0, total: float = 2.5,
            dead: str | None = None) -> dict[str, Any]:
    return {"doc_id": doc_id, "status": status, "route": route, "reason_codes": list(codes),
            "extraction": copy.deepcopy(GOOD_EXTRACTION) if extraction is None else extraction,
            "ungrounded_fields": list(ungrounded), "dead_letter_reason": dead,
            "llm_seconds": llm, "total_seconds": total,
            "llm_calls": [{"seconds": llm, "ok": True, "prompt_tokens": 1000,
                           "completion_tokens": 250}]}


def test_compare_extraction_normalizes_text_and_compares_numbers() -> None:
    exp = copy.deepcopy(GOOD_EXTRACTION)
    act = copy.deepcopy(GOOD_EXTRACTION)
    act["vendor_name"] = "  NORTHWIND   office supplies"
    act["total"] = "899.870"
    act["line_items"][1]["unit_price"] = "45.50"
    assert all(compare_extraction(exp, act).values())
    act["line_items"][1]["amount"] = 19.0
    act["due_date"] = None
    cmp = compare_extraction(exp, act)
    assert not cmp["line_items"] and not cmp["due_date"] and cmp["total"]
    assert not any(compare_extraction(exp, None).values())
    assert path_value_correct("line_items[0].amount", exp, act)
    assert not path_value_correct("line_items[1].amount", exp, act)
    assert not path_value_correct("line_items[5].amount", exp, act)


def test_percentile_interpolates() -> None:
    assert percentile([], 50) is None
    assert percentile([3.0], 95) == 3.0
    assert percentile([1.0, 2.0, 3.0, 4.0], 50) == 2.5
    assert percentile([float(i) for i in range(1, 21)], 95) == pytest.approx(19.05)


def test_pass_metrics_routing_traps_grounding_and_cost() -> None:
    wrong = copy.deepcopy(GOOD_EXTRACTION)
    wrong["total"] = 989.87
    gt = [truth("a"),
          truth("b", "needs_approval", ("total_mismatch",), ("total_mismatch",)),
          truth("c", "needs_approval", ("unknown_vendor",), ("unknown_vendor",)),
          truth("d"),
          truth("e", "dead_letter", ("no_text_layer",), ("scanned",), "scanned")]
    outs = {"a": outcome("a"),
            "b": outcome("b", "awaiting_approval", "needs_approval", ("total_mismatch",)),
            "c": outcome("c"),  # missed: auto-approved although the vendor is unknown
            "d": outcome("d", "awaiting_approval", "needs_approval", ("value_not_in_pdf",),
                         extraction=wrong, ungrounded=("total", "vendor_name")),
            "e": {**outcome("e", "dead_letter", None, dead="PDF has no text layer (scanned"
                                                          " image?)"), "llm_calls": [],
                  "extraction": None}}
    m = pass_metrics(gt, outs)
    assert m["text_invoices"] == 4 and m["field_accuracy"]["total"] == 0.75
    assert m["document_all_fields_correct"] == 0.75
    assert m["routing"] == {**m["routing"], "tp": 2, "fp": 1, "fn": 1, "tn": 1}
    assert m["routing"]["precision_needs_human"] == pytest.approx(2 / 3, abs=1e-4)
    assert m["traps"]["total_mismatch"]["caught"] == 1
    assert m["traps"]["unknown_vendor"] == {"expected": 1, "caught": 0, "missed": ["c"]}
    assert m["traps"]["no_text_layer"]["caught"] == 1
    assert m["unexpected_reason_codes"] == {"value_not_in_pdf": 1}
    assert m["grounding"] == {"invoices_with_ungrounded_values": 1, "ungrounded_values": 2,
                              "ungrounded_but_correct": 1, "wrong_fields": 1,
                              "wrong_fields_flagged_by_grounding": 1}
    assert m["tokens"] == {"prompt": 4000, "completion": 1000, "per_invoice_mean": 1250.0}
    assert m["cost_usd"]["total"] == pytest.approx(4000 * 0.4e-6 + 1000 * 1.6e-6)
    assert m["latency_seconds"]["llm_per_invoice"]["p50"] == 2.0


def test_stability_reports_changed_invoices() -> None:
    gt = [truth("a"), truth("b")]
    a = {"a": outcome("a"), "b": outcome("b")}
    changed = copy.deepcopy(GOOD_EXTRACTION)
    changed["tax"] = "58.86"
    b = {"a": outcome("a"), "b": outcome("b", extraction=changed)}
    s = stability(gt, a, b)
    assert s["identical_extraction"] == 0.5 and s["changed_invoices"] == ["b"]
    assert s["fields_that_differed"] == {"tax": 1} and s["identical_routing"] == 1.0
    formatting_only = copy.deepcopy(GOOD_EXTRACTION)
    formatting_only["tax"] = "58.870"  # same value, different JSON
    s = stability(gt, a, {"a": outcome("a"), "b": outcome("b", extraction=formatting_only)})
    assert s["identical_extraction"] == 1.0 and s["identical_raw_output"] == 0.5
    assert s["raw_output_changed_invoices"] == ["b"] and s["changed_invoices"] == []


class OracleLlm:
    """Answers with the ground truth of the invoice whose number is in the document."""

    def __init__(self, manifest: dict[str, Any]) -> None:
        self.by_number = {t["extraction"]["invoice_number"]: t["extraction"]
                          for t in manifest["invoices"]}
        self.calls = 0

    def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
        self.calls += 1
        text = messages[-1]["content"]
        number = max((n for n in self.by_number if re.search(re.escape(n), text)), key=len)
        return LlmReply(json.dumps(self.by_number[number]),
                        {"prompt_tokens": 900, "completion_tokens": 300})


def test_runner_with_oracle_llm_scores_perfectly_and_resummarizes_offline(
        tmp_path: Path) -> None:
    dataset = tmp_path / "dataset"
    manifest = write_dataset(dataset)
    settings = replace(Settings(), known_vendors_file=ROOT / "config" / "known-vendors.json")
    llm = OracleLlm(manifest)
    record = run_pass(dataset, manifest, settings, llm, 1)
    assert llm.calls == 39  # the scanned page never reaches the LLM
    assert record["redelivery"]["created"] is False
    assert record["redelivery"]["extra_llm_calls"] == 0
    m = summarize(manifest, [record])["passes"][0]
    assert set(m["field_accuracy"].values()) == {1.0} and m["document_all_fields_correct"] == 1.0
    assert m["grounding"]["ungrounded_values"] == 0
    assert m["routing"]["fp"] == 0 and m["routing"]["fn"] == 0
    assert all(t["caught"] == t["expected"] for t in m["traps"].values())
    assert m["unexpected_reason_codes"] == {} and m["duplicates"]["flagged"] == 2

    run_dir = tmp_path / "run"
    (run_dir).mkdir()
    (run_dir / MANIFEST_NAME).write_text(json.dumps(manifest), encoding="utf-8")
    write_json(run_dir / "pass-1.json", record)
    write_json(run_dir / "pass-2.json", {**record, "pass": 2})
    summary = summarize_run(run_dir)
    assert summary["stability_pass1_vs_pass2"]["identical_extraction"] == 1.0
    md = (run_dir / "summary.md").read_text(encoding="utf-8")
    assert "**100.0%** (39/39)" in md and "| pass 1 | pass 2 |" in md
    assert md == render_summary_markdown(json.loads((run_dir / "summary.json").read_text()))

    # Offline regrade: the stored extractions are replayed, no model is called, and the
    # measured LLM timings are kept from the original run.
    out_dir = tmp_path / "regraded"
    regrade_run(run_dir, dataset, out_dir, settings)
    regraded = json.loads((out_dir / "pass-1.json").read_text(encoding="utf-8"))
    assert regraded["regraded"]["replayed_extractions"] == 39
    assert [o["route"] for o in regraded["invoices"]] == [o["route"] for o in record["invoices"]]
    assert [o["llm_calls"] for o in regraded["invoices"]] == [
        o["llm_calls"] for o in record["invoices"]]
    assert llm.calls == 39  # unchanged: the oracle was not asked again

    auto, needs, dup = pick_demo_invoices(manifest)
    assert auto["expected"]["route"] == "auto_approve" and dup["duplicate_of"] == auto["doc_id"]
    assert needs["traps"] == ["over_threshold"]
