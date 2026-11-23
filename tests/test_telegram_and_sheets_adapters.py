"""Real adapters against mocked HTTP (no network, fake tokens)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from invoice_workflow.adapter_smoke_check import SMOKE_KEY_PREFIX, is_test_card_callback
from invoice_workflow.adapters.google_sheets_ledger import GoogleSheetsLedger
from invoice_workflow.adapters.ports import (
    LEDGER_COLUMNS,
    ApprovalDecision,
    ApprovalRequest,
    LedgerRow,
)
from invoice_workflow.adapters.telegram_approver import TelegramApprover, parse_callback_data
from invoice_workflow.cli import POLL_RETRY_SECONDS, poll_approvals
from invoice_workflow.retry_policy import PermanentError, TransientError

from .shared_telegram_queue_fake import CHAT, SharedTelegramQueue, press


class TelegramFake:
    def __init__(self, updates: list[dict[str, Any]]) -> None:
        self.updates, self.calls = updates, []  # type: list[tuple[str, dict[str, Any]]]

    def __call__(self, req: httpx.Request) -> httpx.Response:
        method = req.url.path.rsplit("/", 1)[-1]
        body = json.loads(req.content)
        self.calls.append((method, body))
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": self.updates})
        if method == "sendMessage":
            return httpx.Response(200, json={"ok": True, "result": {
                "message_id": 7, "chat": {"id": int(CHAT)}}})
        return httpx.Response(200, json={"ok": True, "result": True})


def callback(update_id: int, chat: str, data: str) -> dict[str, Any]:
    return {"update_id": update_id, "callback_query": {
        "id": f"q{update_id}", "data": data, "from": {"id": 1, "username": "alice"},
        "message": {"message_id": 7, "chat": {"id": int(chat)}, "text": "card"}}}


OFF = "telegram_update_offset"


def approver(fake: TelegramFake | SharedTelegramQueue, store: dict[str, str],
             naps: list[float] | None = None) -> TelegramApprover:
    transport = fake.transport() if isinstance(fake, SharedTelegramQueue) else \
        httpx.MockTransport(fake)
    return TelegramApprover("123:fake-token", CHAT, store.get, store.__setitem__, transport,
                            sleep=(naps if naps is not None else []).append, clock=lambda: 1000.0)


def test_card_has_inline_approve_reject_buttons() -> None:
    fake = TelegramFake([])
    ref = approver(fake, {}).request_approval(ApprovalRequest(
        12, "Acme <Paper>", "INV-1", "USD", "1500.00", "", ["amount_over_threshold: big"]))
    method, body = fake.calls[0]
    assert method == "sendMessage" and ref == f"telegram:{CHAT}:7"
    buttons = body["reply_markup"]["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == ["approve:12", "reject:12"]
    assert "Acme &lt;Paper&gt;" in body["text"]  # HTML-escaped vendor text


def test_poll_applies_only_callbacks_from_the_approver_chat() -> None:
    fake = TelegramFake([callback(100, CHAT, "approve:12"), callback(101, "999", "reject:12"),
                         callback(102, CHAT, "drop table"), {"update_id": 103}])
    state: dict[str, str] = {OFF: "100"}
    seen: list[ApprovalDecision] = []
    handled = approver(fake, state).poll_decisions(lambda d: seen.append(d) or "ok", 0)
    assert handled == 1 and seen == [ApprovalDecision(12, True, "telegram:alice")]
    assert state[OFF] == "104"  # offset moves past every update this build owns
    get_updates = fake.calls[0][1]
    assert get_updates["offset"] == 100 and get_updates["allowed_updates"] == ["callback_query"]
    answered = [b["text"] for m, b in fake.calls if m == "answerCallbackQuery"]
    assert answered == ["ok", "Not accepted here.", "Not accepted here."]


def test_actor_label_replaces_the_telegram_username() -> None:
    fake = TelegramFake([callback(800, CHAT, "reject:5")])
    seen: list[ApprovalDecision] = []
    a = TelegramApprover("123:fake-token", CHAT, {}.get, {}.__setitem__,
                         httpx.MockTransport(fake), actor_label="reviewer",
                         sleep=lambda _s: None)
    assert a.poll_decisions(lambda d: seen.append(d) or "ok", 0) == 1
    assert seen == [ApprovalDecision(5, False, "telegram:reviewer")]


def test_poll_leaves_n8n_build_callbacks_unanswered_and_unconfirmed() -> None:
    fake = TelegramFake([callback(200, CHAT, "n8n:approve:0123456789abcdef")])
    state: dict[str, str] = {}
    seen: list[ApprovalDecision] = []
    naps: list[float] = []
    handled = approver(fake, state, naps).poll_decisions(lambda d: seen.append(d) or "ok", 0)
    assert handled == 0 and seen == [] and OFF not in state  # offset not moved past it
    assert [m for m, _ in fake.calls] == ["getUpdates"]  # no answer, no card edit
    assert naps == [2.0]  # only a foreign press is queued: back off instead of spinning


N8N_PRESS = "n8n:approve:0123456789abcdef"


def test_code_first_poll_never_confirms_a_pending_n8n_press() -> None:
    """The lost-update scenario: an n8n press, then a code-first press, on one bot. Before the
    fix the code-first poller moved its offset past the n8n press, so its next getUpdates
    deleted that press before the n8n poller (every 20 s) could read it."""
    queue = SharedTelegramQueue()
    queue.add(press(300, N8N_PRESS))
    queue.add(press(301, "approve:2"))
    state: dict[str, str] = {}
    seen: list[ApprovalDecision] = []
    naps: list[float] = []
    code_first = approver(queue, state, naps)
    assert code_first.poll_decisions(lambda d: seen.append(d) or "ok", 0) == 1
    assert code_first.poll_decisions(lambda d: seen.append(d) or "ok", 0) == 0  # re-sent: once
    assert seen == [ApprovalDecision(2, True, "telegram:alice")]
    assert queue.queued_ids() == [300, 301]  # the n8n press is still there for n8n
    assert max(queue.offsets_sent()) <= 300 and naps == [2.0]
    # The n8n poller confirms its press; the code-first state then lets 301 go as well.
    queue.get_updates({"offset": 301})
    queue.add(press(302, "reject:3"))
    assert code_first.poll_decisions(lambda d: seen.append(d) or "ok", 0) == 1
    assert seen[-1] == ApprovalDecision(3, False, "telegram:alice") and state[OFF] == "303"
    assert json.loads(state["telegram_handled_updates"]) == {}  # confirmed ids are pruned


def test_a_code_first_press_is_applied_while_n8n_keeps_seeing_it() -> None:
    queue = SharedTelegramQueue()
    queue.add(press(400, "approve:2"))
    for _ in range(5):  # n8n polls with its offset every 20 s and leaves 400 alone
        queue.now += 20
        queue.get_updates({"offset": 400})
    seen: list[ApprovalDecision] = []
    assert approver(queue, {}).poll_decisions(lambda d: seen.append(d) or "ok", 0) == 1
    assert seen == [ApprovalDecision(2, True, "telegram:alice")]


def test_a_press_not_collected_within_the_callback_ttl_is_gone() -> None:
    """Telegram's rule, not ours: why `serve` must run while approvers press buttons."""
    queue = SharedTelegramQueue()
    queue.add(press(500, "approve:2"))
    queue.now += 151
    assert approver(queue, {}).poll_decisions(lambda _d: "ok", 0) == 0


def test_the_smoke_check_poll_owns_only_test_card_presses() -> None:
    queue = SharedTelegramQueue()
    queue.add(press(600, "approve:2"))
    queue.add(press(601, "approve:0"))
    state: dict[str, str] = {}
    seen: list[ApprovalDecision] = []
    smoke = TelegramApprover("123:fake-token", CHAT, state.get, state.__setitem__,
                             queue.transport(), key_prefix=SMOKE_KEY_PREFIX,
                             owns=is_test_card_callback, sleep=lambda _s: None)
    assert smoke.poll_decisions(lambda d: seen.append(d) or "ok", 0) == 1
    assert seen == [ApprovalDecision(0, True, "telegram:alice")]
    assert OFF not in state and "smoke_telegram_update_offset" not in state
    smoke.poll_decisions(lambda d: seen.append(d) or "ok", 0)
    assert queue.queued_ids() == [600, 601] and len(seen) == 1  # the real press is kept


def test_callback_data_parsing() -> None:
    assert parse_callback_data("reject:3") == (False, 3)
    assert parse_callback_data("approve:") is None
    assert parse_callback_data("approve:-1") is None


@pytest.mark.parametrize(("status", "error"), [(429, TransientError), (502, TransientError),
                                               (409, TransientError), (401, PermanentError)])
def test_telegram_errors_are_classified_without_leaking_the_token(status: int,
                                                                  error: type[Exception]) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(status, json={"ok": False}))
    a = TelegramApprover("123:fake-token", CHAT, lambda _k: None, lambda _k, _v: None, transport)
    with pytest.raises(error) as info:
        a.poll_decisions(lambda _d: "", 0)
    assert "fake-token" not in str(info.value)


class _StopPolling(Exception):
    """Ends the endless `poll-approvals` loop inside a test."""


def test_poll_approvals_loop_retries_after_a_409_and_applies_the_press(
        capsys: pytest.CaptureFixture[str]) -> None:
    """Another poller's overlapping getUpdates ends ours with HTTP 409. The loop must keep
    going (as `serve` does) and still apply the press, instead of exiting."""
    replies = iter([
        httpx.Response(409, json={"ok": False, "description": "Conflict: terminated by other "
                                  "getUpdates request"}),
        httpx.Response(200, json={"ok": True, "result": [callback(700, CHAT, "approve:4")]}),
    ])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/getUpdates"):
            try:
                return next(replies)
            except StopIteration:
                raise _StopPolling from None
        return httpx.Response(200, json={"ok": True, "result": True})

    state: dict[str, str] = {}
    naps: list[float] = []
    a = TelegramApprover("123:fake-token", CHAT, state.get, state.__setitem__,
                         httpx.MockTransport(handler), sleep=naps.append, clock=lambda: 1000.0)
    seen: list[ApprovalDecision] = []
    with pytest.raises(_StopPolling):
        poll_approvals(a, lambda d: seen.append(d) or "ok", once=False, sleep=naps.append)
    assert seen == [ApprovalDecision(4, True, "telegram:alice")]
    assert naps == [POLL_RETRY_SECONDS] and state[OFF] == "701"
    assert "applied 1 decision(s)" in capsys.readouterr().out


def test_poll_approvals_once_reports_a_409_instead_of_looping() -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(409, json={"ok": False}))
    a = TelegramApprover("123:fake-token", CHAT, lambda _k: None, lambda _k, _v: None, transport)
    naps: list[float] = []
    with pytest.raises(TransientError, match="HTTP 409"):
        poll_approvals(a, lambda _d: "", once=True, sleep=naps.append)
    assert naps == []

# ---- Google Sheets ----------------------------------------------------------------------


class SheetsFake:
    def __init__(self) -> None:
        self.rows: list[list[Any]] = [list(LEDGER_COLUMNS)]
        self.fail_next: int | None = None

    def request(self, method: str, url: str, **kw: Any) -> httpx.Response:
        if self.fail_next:
            status, self.fail_next = self.fail_next, None
            return httpx.Response(status, json={"error": {"message": "nope"}})
        if method == "POST" and ":append" in url:
            self.rows.extend(kw["json"]["values"])
            return httpx.Response(200, json={"updates": {
                "updatedRange": f"ledger!A{len(self.rows)}:N{len(self.rows)}"}})
        return httpx.Response(200, json={"values": self.rows})


def row(key: str, vendor: str, number: str) -> LedgerRow:
    return LedgerRow("2026-11-23T03:00:00+00:00", key, 1, vendor, "", number, "2026-11-10", "",
                     "THB", "841.00", "58.87", "899.87", "auto", 2)


def test_sheets_append_lookup_and_normalized_duplicate_check() -> None:
    fake = SheetsFake()
    ledger = GoogleSheetsLedger(fake, "sheet-id")
    assert ledger.append(row("k1", "Northwind Office Supplies Ltd.", "INV-7")) == \
        "sheets:ledger!A2:N2"
    assert ledger.find_by_idempotency_key("k1") == "sheets:ledger!2"
    assert ledger.find_by_idempotency_key("k2") is None
    assert ledger.has_invoice("northwind office supplies", "inv-7")
    assert not ledger.has_invoice("northwind office supplies", "inv-8")


@pytest.mark.parametrize(("status", "error"), [(429, TransientError), (503, TransientError),
                                               (403, PermanentError)])
def test_sheets_errors_are_classified(status: int, error: type[Exception]) -> None:
    fake = SheetsFake()
    fake.fail_next = status
    with pytest.raises(error):
        GoogleSheetsLedger(fake, "sheet-id").append(row("k", "v", "n"))
