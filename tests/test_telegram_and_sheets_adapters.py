"""Real adapters against mocked HTTP (no network, fake tokens)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from invoice_workflow.adapters.google_sheets_ledger import GoogleSheetsLedger
from invoice_workflow.adapters.ports import (
    LEDGER_COLUMNS,
    ApprovalDecision,
    ApprovalRequest,
    LedgerRow,
)
from invoice_workflow.adapters.telegram_approver import TelegramApprover, parse_callback_data
from invoice_workflow.retry_policy import PermanentError, TransientError

CHAT = "4242"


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


def approver(fake: TelegramFake, store: dict[str, str]) -> TelegramApprover:
    return TelegramApprover("123:fake-token", CHAT, lambda: store.get("off"),
                            lambda v: store.__setitem__("off", v), httpx.MockTransport(fake))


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
    state: dict[str, str] = {"off": "100"}
    seen: list[ApprovalDecision] = []
    handled = approver(fake, state).poll_decisions(lambda d: seen.append(d) or "ok", 0)
    assert handled == 1 and seen == [ApprovalDecision(12, True, "telegram:alice")]
    assert state["off"] == "104"  # offset moves past every update, accepted or not
    get_updates = fake.calls[0][1]
    assert get_updates["offset"] == 100 and get_updates["allowed_updates"] == ["callback_query"]
    answered = [b["text"] for m, b in fake.calls if m == "answerCallbackQuery"]
    assert answered == ["ok", "Not accepted here.", "Not accepted here."]


def test_poll_leaves_n8n_build_callbacks_unanswered() -> None:
    fake = TelegramFake([callback(200, CHAT, "n8n:approve:0123456789abcdef")])
    state: dict[str, str] = {}
    seen: list[ApprovalDecision] = []
    handled = approver(fake, state).poll_decisions(lambda d: seen.append(d) or "ok", 0)
    assert handled == 0 and seen == [] and state["off"] == "201"
    assert [m for m, _ in fake.calls] == ["getUpdates"]  # no answer, no card edit


def test_callback_data_parsing() -> None:
    assert parse_callback_data("reject:3") == (False, 3)
    assert parse_callback_data("approve:") is None
    assert parse_callback_data("approve:-1") is None


@pytest.mark.parametrize(("status", "error"), [(429, TransientError), (502, TransientError),
                                               (401, PermanentError), (409, PermanentError)])
def test_telegram_errors_are_classified_without_leaking_the_token(status: int,
                                                                  error: type[Exception]) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(status, json={"ok": False}))
    a = TelegramApprover("123:fake-token", CHAT, lambda: None, lambda _v: None, transport)
    with pytest.raises(error) as info:
        a.poll_decisions(lambda _d: "", 0)
    assert "fake-token" not in str(info.value)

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
