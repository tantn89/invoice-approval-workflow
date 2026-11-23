"""Live run of the n8n build: seeded invoices through the real n8n instance, guard, Sheet and
Telegram, compared with the dataset's ground truth.

Each invoice is delivered (webhook POST, or a file dropped into the watched inbox), then the
intake execution is read back through the n8n public API: its timing, the LLM usage from the
guard reply, the checked extraction and the routing decision. Approval cards are sent and
left pending. The record holds message ids and idempotency keys only, never the chat id or a
token.

    invoice-n8n live-run [--dataset dataset] [--out results/n8n-live-YYYYMMDD.json]
"""

from __future__ import annotations

import base64
import shutil
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from ..datagen.write_synthetic_dataset import load_manifest
from ..evaluation.eval_metrics import compare_extraction
from ..evaluation.eval_runner import write_json
from .n8n_setup_cli import N8N_URL, WORKFLOW_IDS, public_api, webhook_token

INBOX = Path("~/.n8n-invoice/files/invoice-inbox").expanduser()
WEBHOOK_URL = f"{N8N_URL}/webhook/invoice-intake"
PRICE_PER_M = {"prompt": 0.40, "completion": 1.60}  # gpt-4.1-mini list price, USD


@dataclass(frozen=True)
class Step:
    role: str
    doc_id: str
    channel: str = "webhook"  # or "folder"
    message_suffix: str = ""
    counts_toward_six: bool = True


# Three clean invoices (one through the folder trigger), one over the threshold, one duplicate
# of an invoice auto-approved earlier in this run, one failing validation; then two checks of
# the plumbing: a re-delivery (must be a no-op) and a scanned PDF (must be dead-lettered).
PLAN = (
    Step("auto_approve", "inv-005"),
    Step("auto_approve", "inv-010"),
    Step("auto_approve", "inv-008", channel="folder"),
    Step("over_threshold", "inv-003"),
    Step("duplicate", "inv-039"),
    Step("failing_validation", "inv-006"),
    Step("redelivery", "inv-005", counts_toward_six=False),
    Step("dead_letter", "inv-001", counts_toward_six=False),
)


def message_id(doc_id: str) -> str:
    return f"<n8n-{doc_id}@demo.synthetic.invalid>"


class N8nApi:
    def __init__(self) -> None:
        self._api = public_api()

    def executions(self, workflow: str, limit: int = 20) -> list[dict[str, Any]]:
        resp = self._api.get("/executions", params={"workflowId": WORKFLOW_IDS[workflow],
                                                    "limit": limit})
        resp.raise_for_status()
        data: list[dict[str, Any]] = resp.json().get("data", [])
        return data

    def saves_successful(self, workflow: str) -> bool | None:
        resp = self._api.get(f"/workflows/{WORKFLOW_IDS[workflow]}")
        if resp.status_code != 200:
            return None
        setting = (resp.json().get("settings") or {}).get("saveDataSuccessExecution")
        return setting != "none"

    def last_id(self, workflow: str) -> int:
        found = self.executions(workflow, 1)
        return int(found[0]["id"]) if found else 0

    def execution(self, eid: int) -> dict[str, Any]:
        resp = self._api.get(f"/executions/{eid}", params={"includeData": "true"})
        resp.raise_for_status()
        data: dict[str, Any] = resp.json()
        return data

    def wait_finished(self, workflow: str, after: int, timeout_s: float = 240) -> dict[str, Any]:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            done = [e for e in self.executions(workflow) if int(e["id"]) > after
                    and e.get("finished") is not None and e.get("stoppedAt")]
            if done:
                return self.execution(min(int(e["id"]) for e in done))
            time.sleep(1.0)
        raise TimeoutError(f"no finished {workflow} execution after #{after}")


def _node_json(ex: dict[str, Any], node: str) -> dict[str, Any] | None:
    runs = ex.get("data", {}).get("resultData", {}).get("runData", {}).get(node)
    if not runs:
        return None
    items = (runs[0].get("data", {}).get("main") or [[]])[0] or []
    return items[0]["json"] if items else None


def _node_ms(ex: dict[str, Any], node: str) -> int | None:
    runs = ex.get("data", {}).get("resultData", {}).get("runData", {}).get(node)
    return int(runs[0].get("executionTime", 0)) if runs else None


def _seconds(ex: dict[str, Any]) -> float:
    start = datetime.fromisoformat(ex["startedAt"].replace("Z", "+00:00"))
    stop = datetime.fromisoformat(ex["stoppedAt"].replace("Z", "+00:00"))
    return round((stop - start).total_seconds(), 3)


def deliver(step: Step, truth: dict[str, Any], dataset: Path, token: str) -> int | None:
    pdf = (dataset / truth["file"]).read_bytes()
    if step.channel == "folder":
        INBOX.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(dataset / truth["file"], INBOX / truth["file"])
        return None
    payload = {"message_id": message_id(step.doc_id), "from": truth["sender"],
               "subject": f"Invoice {truth['extraction']['invoice_number']}",
               "attachments": [{"filename": truth["file"], "content_type": "application/pdf",
                                "content_base64": base64.b64encode(pdf).decode()}]}
    resp = httpx.post(WEBHOOK_URL, json=payload, headers={"X-Webhook-Token": token}, timeout=60)
    return resp.status_code


def run_step(api: N8nApi, step: Step, truth: dict[str, Any], dataset: Path,
             token: str) -> dict[str, Any]:
    after = api.last_id("intake")
    started = time.monotonic()
    http_status = deliver(step, truth, dataset, token)
    ex = api.wait_finished("intake", after)
    wall = round(time.monotonic() - started, 3)
    checked = _node_json(ex, "Schema and grounding check")
    routed = _node_json(ex, "Validate and route")
    ack = _node_json(ex, "Confirm claim") or _node_json(ex, "Check delivery") or {}
    card = _node_json(ex, "Send approval card")
    usage = (checked or {}).get("usage") or {}
    record: dict[str, Any] = {
        "role": step.role, "doc_id": step.doc_id, "channel": step.channel,
        "counts_toward_six": step.counts_toward_six, "http_status": http_status,
        "execution_id": int(ex["id"]), "execution_status": ex.get("status"),
        "idempotency_key": ack.get("idempotency_key"), "duplicate_delivery": ack.get("duplicate"),
        "approval_id": ack.get("approval_id"),
        "expected_route": truth["expected"]["route"],
        "expected_reasons": truth["expected"]["reasons"],
        "route": (routed or {}).get("route"),
        "reason_codes": (routed or {}).get("reason_codes", []),
        "telegram_message_id": ((card or {}).get("result") or {}).get("message_id"),
        "wall_seconds": wall, "execution_seconds": _seconds(ex),
        "llm_seconds": round((_node_ms(ex, "Guard chat completion") or 0) / 1000, 3),
        "prompt_tokens": usage.get("prompt_tokens", 0),
        "completion_tokens": usage.get("completion_tokens", 0),
        "error": None,
    }
    if ex.get("status") == "error":
        err = ex.get("data", {}).get("resultData", {}).get("error") or {}
        record["error"] = str(err.get("message", ""))[:300]
        record["route"] = "dead_letter"
    if step.role == "redelivery":  # the same message again: nothing may happen
        record["expected_route"], record["expected_reasons"] = "no-op", []
        record["route"] = "no-op" if ack.get("duplicate") and checked is None else record["route"]
    if checked is not None:
        fields = compare_extraction(truth["extraction"], checked["extraction"])
        record["fields_correct"] = fields
        record["all_fields_correct"] = all(fields.values())
        record["ungrounded"] = sorted(k for k, ok in checked["grounding"].items() if not ok)
    record["route_correct"] = record["route"] == record["expected_route"]
    record["reasons_match"] = sorted(record["reason_codes"]) == sorted(
        truth["expected"]["reasons"]) if checked is not None else None
    return record


def summarize(records: list[dict[str, Any]]) -> dict[str, Any]:
    six = [r for r in records if r["counts_toward_six"]]
    extracted = [r for r in six if "fields_correct" in r]
    field_names = sorted({f for r in extracted for f in r["fields_correct"]})
    prompt = sum(r["prompt_tokens"] for r in records)
    completion = sum(r["completion_tokens"] for r in records)
    cost = prompt / 1e6 * PRICE_PER_M["prompt"] + completion / 1e6 * PRICE_PER_M["completion"]
    times = sorted(r["execution_seconds"] for r in six)
    return {
        "invoices": len(six),
        "routes_correct": sum(r["route_correct"] for r in six),
        "reasons_match": sum(bool(r["reasons_match"]) for r in six),
        "all_fields_correct": sum(r.get("all_fields_correct", False) for r in extracted),
        "field_accuracy": {f: sum(r["fields_correct"][f] for r in extracted) / len(extracted)
                           for f in field_names} if extracted else {},
        "execution_seconds": {"min": times[0], "median": times[len(times) // 2],
                              "max": times[-1]} if times else {},
        "llm_calls": sum(1 for r in records if r["prompt_tokens"]),
        "prompt_tokens": prompt, "completion_tokens": completion,
        "cost_usd_list_price": round(cost, 6),
    }


def run_live(dataset: Path, out: Path, steps: list[int] | None = None) -> dict[str, Any]:
    """Run PLAN (or the given 1-based steps of it) and write the record to `out`."""
    manifest = load_manifest(dataset)
    truth = {t["doc_id"]: t for t in manifest["invoices"]}
    api, token = N8nApi(), webhook_token()
    if api.saves_successful("intake") is False:
        raise SystemExit(
            "the intake workflow does not store successful executions (their data holds the "
            "webhook token header and the PDF), so a measured run cannot read them back. For "
            "a measured run, set 'Save successful production executions' to Save in its "
            "settings, then turn it off again and delete those executions.")
    records = []
    for step in [PLAN[i - 1] for i in steps] if steps else PLAN:
        rec = run_step(api, step, truth[step.doc_id], dataset, token)
        records.append(rec)
        print(f"{step.role}: {step.doc_id} via {step.channel} -> exec #{rec['execution_id']} "
              f"{rec['execution_status']} route={rec['route']} "
              f"reasons={','.join(rec['reason_codes'])} {rec['execution_seconds']}s", flush=True)
    result = {"run_at": datetime.now(ZoneInfo("Asia/Bangkok")).isoformat(timespec="seconds"),
              "build": "n8n", "model": "gpt-4.1-mini", "summary": summarize(records),
              "invoices": records}
    write_json(out, result)
    return result
