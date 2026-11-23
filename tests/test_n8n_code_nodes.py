"""The n8n Code nodes run under Node.js with fake n8n globals (tests/n8n_code_node_harness.js):
the poller's non-consuming offset, decision handling, and the ports of validation, routing,
schema and grounding. Skipped when `node` is not installed."""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from invoice_workflow.adapters.ports import ApprovalDecision
from invoice_workflow.adapters.telegram_approver import TelegramApprover

from .shared_telegram_queue_fake import SharedTelegramQueue

ROOT = Path(__file__).resolve().parents[1]
CODE = ROOT / "n8n" / "code"
HARNESS = Path(__file__).with_name("n8n_code_node_harness.js")
NODE = shutil.which("node")
pytestmark = pytest.mark.skipif(NODE is None, reason="node is not installed")
CHAT = "4242"


def run(source: str, **case: Any) -> dict[str, Any]:
    assert NODE is not None
    spec = {"file": str(CODE / f"{source}.js"), "today": "2026-11-23", **case}
    proc = subprocess.run([NODE, str(HARNESS)], input=json.dumps(spec), text=True,  # noqa: S603
                          capture_output=True, timeout=60, check=True, encoding="utf-8")
    out: dict[str, Any] = json.loads(proc.stdout)
    return out


def press(update_id: int, data: str, chat: str = CHAT) -> dict[str, Any]:
    return {"update_id": update_id, "callback_query": {
        "id": f"q{update_id}", "data": data, "from": {"id": 7, "username": "alice"},
        "message": {"message_id": 30 + update_id % 10, "chat": {"id": int(chat)},
                    "text": "Invoice card"}}}


def pick(updates: list[dict[str, Any]], state: dict[str, Any],
         approvers: str = "") -> dict[str, Any]:
    return run("pick-n8n-decisions", input=[{"ok": True, "result": updates}],
               nodes={"Poll state": [{"chat_id": CHAT, "approver_user_ids": approvers}]},
               staticData=state)


def save(picked: dict[str, Any], state: dict[str, Any],
         committed: list[int] | None = None) -> dict[str, Any]:
    """Save poll state after the Sheets writes of `committed` presses (default: all)."""
    decisions = [d["json"] for d in picked["result"]]
    ids = [d["update_id"] for d in decisions] if committed is None else committed
    return run("save-poll-state", input=[{"update_id": i} for i in ids],
               nodes={"Pick n8n decisions": decisions}, staticData=state)


A = "0123456789abcdef"
B = "fedcba9876543210"
C = "aaaaaaaaaaaaaaaa"


def test_poller_confirms_only_up_to_a_code_first_press_and_applies_presses_once() -> None:
    updates = [press(100, f"n8n:approve:{A}"), press(101, "approve:2"),
               press(102, f"n8n:reject:{B}")]
    first = pick(updates, {})
    decided = [(d["json"]["approval_id"], d["json"]["approve"]) for d in first["result"]]
    assert decided == [(A, True), (B, False)]
    assert first["staticData"].get("offset") is None  # nothing committed before the writes
    saved = save(first, first["staticData"])
    # The code-first press (101) stays unconfirmed for its own poller.
    assert saved["staticData"]["offset"] == 101
    assert list(saved["staticData"]["handled"]) == ["102"]
    # Next tick: Telegram re-sends 101 and 102; 102 is not applied again.
    second = pick(updates[1:], saved["staticData"])
    assert second["result"] == [] and second["staticData"]["offset"] == 101


class N8nPoller:
    """The real Poll state + Pick n8n decisions Code nodes, polling a shared fake queue."""

    def __init__(self, queue: SharedTelegramQueue) -> None:
        self.queue = queue
        self.state: dict[str, Any] = {}
        self.decided: list[tuple[str, bool]] = []

    def tick(self) -> None:
        polled = run("poll-state", input=[{"chat_id": CHAT}], staticData=self.state)
        self.state = polled["staticData"]
        request = polled["result"][0]["json"]["request"]
        picked = run("pick-n8n-decisions", input=[self.queue.get_updates(request)],
                     nodes={"Poll state": [{"chat_id": CHAT}]}, staticData=self.state)
        self.state = picked["staticData"]
        if picked["result"]:  # the Sheets writes succeed, then Save poll state commits
            self.state = save(picked, self.state)["staticData"]
        self.decided += [(d["json"]["approval_id"], d["json"]["approve"])
                         for d in picked["result"]]


def test_both_builds_share_one_bot_without_losing_a_press() -> None:
    """Interleaved presses on one bot: the code-first `serve` long-polls continuously and the
    n8n poller runs every 20 s. Neither may confirm (delete) a press of the other build."""
    queue = SharedTelegramQueue()
    n8n = N8nPoller(queue)
    kv: dict[str, str] = {}
    code_first_seen: list[ApprovalDecision] = []
    code_first = TelegramApprover("123:fake-token", CHAT, kv.get, kv.__setitem__,
                                  queue.transport(), sleep=lambda _s: None)

    def code_first_polls() -> None:
        for _ in range(2):
            code_first.poll_decisions(lambda d: code_first_seen.append(d) or "ok", 0)

    queue.add(press(192, f"n8n:approve:{A}"))
    n8n.tick()
    for update_id, data in ((193, "approve:2"), (194, "reject:3"), (195, f"n8n:reject:{B}")):
        queue.add(press(update_id, data))
    code_first_polls()
    n8n.tick()
    queue.add(press(196, f"n8n:reject:{C}"))
    code_first_polls()
    for _ in range(2):
        n8n.tick()
        code_first_polls()

    assert n8n.decided == [(A, True), (B, False), (C, False)]
    assert [(d.invoice_id, d.approve) for d in code_first_seen] == [(2, True), (3, False)]
    assert queue.queued_ids() == []  # each build confirmed its own presses in the end


def test_poller_ignores_other_chats_and_skips_a_failed_poll() -> None:
    other = pick([press(5, f"n8n:approve:{A}", chat="999"), press(6, "n8n:approve:zz")], {})
    assert other["result"] == [] and other["staticData"]["offset"] == 7
    down = run("pick-n8n-decisions", input=[{"error": {"message": "ECONNRESET"}}],
               nodes={"Poll state": [{"chat_id": CHAT}]}, staticData={"offset": 3})
    assert down["result"] == [] and down["staticData"] == {"offset": 3}


def decision(approval_id: str, approve: bool, update_id: int = 1) -> dict[str, Any]:
    return {"update_id": update_id, "query_id": "q", "approve": approve,
            "approval_id": approval_id, "not_approver": False, "actor": "telegram:alice",
            "message_id": 9, "message_text": "card"}


def delivery(approval_id: str, key: str, status: str = "awaiting_approval") -> dict[str, Any]:
    row = {"posted_at": "", "idempotency_key": key, "invoice_id": f"n8n-{approval_id}",
           "decided_by": "", "status": "posted", "source": "n8n", "total": "1500.00"}
    return {"approval_id": approval_id, "idempotency_key": key, "status": status,
            "ledger_row_json": json.dumps(row)}


def test_decisions_write_once_and_late_presses_are_answered() -> None:
    out = run("apply-decision", nodes={
        "Pick n8n decisions": [decision(A, False), decision(A, True), decision(B, True),
                               decision("1111111111111111", True)],
        "Read deliveries": [delivery(A, "ka"), delivery(B, "kb", status="posted")],
        "Read ledger": [{"idempotency_key": "other"}]})["result"]
    first, again, late, unknown = (r["json"] for r in out)
    assert first["action"] == "write" and first["status"] == "rejected"
    assert first["ledger_row"]["decided_by"] == "telegram:alice"
    assert first["ledger_row"]["status"] == "rejected" and first["ledger_row"]["source"] == "n8n"
    assert again["action"] == "reply" and "just now" in again["outcome"]
    assert late["action"] == "reply" and "posted" in late["outcome"]
    assert unknown["outcome"] == "Unknown invoice."


def test_a_decision_whose_row_is_already_in_the_ledger_is_only_recorded() -> None:
    out = run("apply-decision", nodes={
        "Pick n8n decisions": [decision(A, True)], "Read deliveries": [delivery(A, "ka")],
        "Read ledger": [{"idempotency_key": "ka"}]})["result"]
    assert out[0]["json"]["action"] == "record"


def extraction(**over: Any) -> dict[str, Any]:
    ex = {"vendor_name": "Acme Paper Goods Inc", "vendor_tax_id": "US-12-3456789",
          "invoice_number": "INV-7",
          "invoice_date": "2026-11-01", "due_date": "2026-12-01", "currency": "USD",
          "line_items": [{"description": "Paper", "quantity": "2", "unit_price": "60",
                          "amount": "120"}],
          "subtotal": "120", "tax": "0", "total": "120"}
    ex.update(over)
    return ex


def route(ex: dict[str, Any], ledger: list[dict[str, Any]] | None = None,
          grounding: dict[str, bool] | None = None, env: dict[str, str] | None = None,
          instruction_text: list[str] | None = None) -> dict[str, Any]:
    item = {"extraction": ex, "grounding": grounding or {"total": True}, "idempotency_key": "k1",
            "approval_id": A, "instruction_text": instruction_text or []}
    out = run("validate-and-route", input=[item], env=env or {},
              nodes={"Read ledger": ledger or [{}], "Read deliveries": [{}]})
    assert "error" not in out, out
    result: dict[str, Any] = out["result"][0]["json"]
    return result


def test_routing_matches_the_code_first_rules() -> None:
    clean = route(extraction())
    assert clean["route"] == "auto_approve" and clean["reason_codes"] == []
    assert clean["ledger_row"]["total"] == "120.00" and clean["ledger_row"]["decided_by"] == "auto"
    big = route(extraction(line_items=[{"description": "P", "quantity": "1",
                                        "unit_price": "1000", "amount": "1000"}],
                           subtotal="1000", total="1000"))
    assert big["route"] == "needs_approval" and big["reason_codes"] == ["amount_over_threshold"]
    vnd = route(extraction(currency="VND", line_items=[{"description": "P", "quantity": "1",
                           "unit_price": "20000000", "amount": "20000000"}],
                           subtotal="20000000", total="20000000"))
    assert vnd["route"] == "auto_approve"  # per-currency threshold
    off = route(extraction(total="125.5", due_date="2026-10-01"),
                grounding={"total": False, "subtotal": True})
    assert off["reason_codes"] == ["value_not_in_pdf", "total_mismatch", "due_before_invoice"]
    assert "<b>Invoice n8n-0123456789abcdef needs approval</b>" in off["card_text"]


def test_duplicates_skip_rejected_rows_and_a_known_key_is_already_in_the_ledger() -> None:
    posted = {"idempotency_key": "k0", "vendor_name": "ACME Paper Goods, Inc.",
              "invoice_number": " inv-7", "status": "posted"}
    rejected = {**posted, "status": "rejected"}
    assert route(extraction(), [posted])["reason_codes"] == ["possible_duplicate"]
    assert route(extraction(), [rejected])["route"] == "auto_approve"
    assert route(extraction(), [{**posted, "idempotency_key": "k1"}])["route"] == \
        "already_in_ledger"
    unknown = route(extraction(vendor_name="Zephyr Quill Trading Ltd"))
    assert unknown["reason_codes"] == ["unknown_vendor"]


PDF_TEXT = """ACME PAPER GOODS INC
Invoice INV-7   Date: 2026-11-01   Due: December 1, 2026
Paper  2  617.25  1,234.50
Subtotal 1,234.50 Tax 0.00 Total USD 1.234,50"""


def check(reply: dict[str, Any]) -> dict[str, Any]:
    content = json.dumps(reply)
    return run("schema-and-grounding-check",
               input=[{"choices": [{"message": {"content": content}}], "usage": {"total": 1}}],
               nodes={"Confirm claim": [{"idempotency_key": "k", "approval_id": A}],
                      "Extract PDF text": [{"text": PDF_TEXT}]})


def test_schema_check_and_grounding_against_the_pdf_text() -> None:
    ok = check({"vendor_name": "Acme Paper Goods Inc", "vendor_tax_id": " ",
                "invoice_number": "INV-7", "invoice_date": "2026-11-01",
                "due_date": "2026-12-01", "currency": "usd",
                "line_items": [{"description": "Paper", "quantity": 2, "unit_price": 617.25,
                                "amount": 1234.5}],
                "subtotal": 1234.5, "tax": 0, "total": 1234.50})["result"]["json"]
    assert ok["extraction"]["currency"] == "USD" and ok["extraction"]["vendor_tax_id"] is None
    assert all(ok["grounding"].values()), ok["grounding"]
    invented = check({**ok["extraction"], "total": 9999})["result"]["json"]
    assert invented["grounding"]["total"] is False


@pytest.mark.parametrize("bad", [
    {"extra_key": 1},
    {"total": 12.345},
    {"invoice_date": "2026-02-30"},
    {"line_items": []},
    {"currency": "US"},
])
def test_schema_failures_throw(bad: dict[str, Any]) -> None:
    base = {"vendor_name": "Acme", "vendor_tax_id": None, "invoice_number": "1",
            "invoice_date": "2026-11-01", "due_date": None, "currency": "USD",
            "line_items": [{"description": "x", "quantity": 1, "unit_price": 1, "amount": 1}],
            "subtotal": 1, "tax": 0, "total": 1}
    out = check({**base, **bad})
    assert out.get("error", "").startswith("llm output failed schema")
