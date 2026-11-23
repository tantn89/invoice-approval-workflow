"""Re-grade a finished evaluation run with the current rules, without any LLM call.

Each pass record stores the model's extraction per invoice. The regrade replays those
extractions through the real pipeline (PDF text, grounding, validation, routing, state
machine, fake ledger and approver) on a fresh throwaway DB, so a rule change is measured
on exactly the outputs the model gave. The measured LLM timings and token counts are copied
from the original run; they did not change.

    invoice-eval regrade results/<run-id> [--dataset dataset] [--out results/<run-id>-regraded]
"""

from __future__ import annotations

import hashlib
import json
import shutil
from pathlib import Path
from typing import Any

from ..adapters.ports import LlmReply
from ..datagen.write_synthetic_dataset import MANIFEST_NAME
from ..llm_invoice_extractor import build_messages
from ..pdf_text_extraction import extract_pdf_text
from ..retry_policy import PermanentError
from ..settings import Settings
from .eval_runner import run_pass, write_json

KEPT_FROM_ORIGINAL = ("llm_calls", "llm_seconds", "total_seconds")


class ReplayLlmClient:
    """Answers each extraction request with the model output an earlier run stored for that
    document (keyed by the exact prompt text). It never calls a model."""

    def __init__(self, replies: dict[str, str]) -> None:
        self._replies = replies
        self.calls = 0

    def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
        self.calls += 1
        reply = self._replies.get(hashlib.sha256(messages[-1]["content"].encode()).hexdigest())
        if reply is None:
            raise PermanentError("no stored extraction for this document")
        return LlmReply(reply, {})


def stored_replies(dataset_dir: Path, manifest: dict[str, Any],
                   record: dict[str, Any]) -> dict[str, str]:
    """Prompt-text hash -> stored extraction JSON, for every invoice the run extracted."""
    files = {t["doc_id"]: t["file"] for t in manifest["invoices"]}
    replies: dict[str, str] = {}
    for outcome in record["invoices"]:
        if outcome.get("extraction") is None:
            continue
        text = extract_pdf_text((dataset_dir / files[outcome["doc_id"]]).read_bytes())
        prompt = build_messages(text)[-1]["content"]
        replies[hashlib.sha256(prompt.encode()).hexdigest()] = json.dumps(outcome["extraction"])
    return replies


def regrade_pass(dataset_dir: Path, manifest: dict[str, Any], record: dict[str, Any],
                 settings: Settings) -> dict[str, Any]:
    replay = ReplayLlmClient(stored_replies(dataset_dir, manifest, record))
    new = run_pass(dataset_dir, manifest, settings, replay, int(record["pass"]))
    old = {o["doc_id"]: o for o in record["invoices"]}
    for outcome in new["invoices"]:
        for field in KEPT_FROM_ORIGINAL:
            outcome[field] = old[outcome["doc_id"]][field]
    new["model"] = record["model"]
    new["regraded"] = {"from_started_at": record["started_at"], "llm_calls_made": 0,
                       "replayed_extractions": replay.calls}
    return new


def regrade_run(run_dir: Path, dataset_dir: Path, out_dir: Path,
                settings: Settings) -> list[Path]:
    """Write re-graded pass-*.json and the ground truth to `out_dir`; returns the passes."""
    manifest: dict[str, Any] = json.loads((run_dir / MANIFEST_NAME).read_text(encoding="utf-8"))
    out_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(run_dir / MANIFEST_NAME, out_dir / MANIFEST_NAME)
    written = []
    for path in sorted(run_dir.glob("pass-*.json"), key=lambda p: int(p.stem.split("-")[1])):
        record = json.loads(path.read_text(encoding="utf-8"))
        write_json(out_dir / path.name, regrade_pass(dataset_dir, manifest, record, settings))
        written.append(out_dir / path.name)
    if not written:
        raise FileNotFoundError(f"no pass-*.json in {run_dir}")
    return written
