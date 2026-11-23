"""Telegram approver: an inline Approve/Reject card plus long-polled callbacks (no webhook).

Only button presses from the configured chat are accepted. The bot token is part of every
request URL, so errors are reported by exception type only and httpx request logging is muted.
"""

from __future__ import annotations

import html
import logging
from collections.abc import Callable
from typing import Any

import httpx

from ..retry_policy import PermanentError, TransientError
from .ports import ApprovalDecision, ApprovalRequest, DecisionHandler

logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include the token URL
log = logging.getLogger(__name__)

API = "https://api.telegram.org"
OFFSET_KEY = "telegram_update_offset"
# Cards sent by the n8n build of this workflow (same bot) carry this callback prefix. Their
# presses belong to the n8n poller, so this poller never answers or edits them.
N8N_CALLBACK_PREFIX = "n8n:"


def callback_data(action: str, invoice_id: int) -> str:
    return f"{action}:{invoice_id}"


def parse_callback_data(data: str) -> tuple[bool, int] | None:
    """'approve:12' -> (True, 12); anything malformed -> None."""
    action, _, raw_id = data.partition(":")
    if action not in ("approve", "reject") or not raw_id.isdigit():
        return None
    return action == "approve", int(raw_id)


def format_card(req: ApprovalRequest) -> str:
    reasons = "\n".join(f"• {html.escape(r)}" for r in req.reasons) or "• (none)"
    return (f"<b>Invoice #{req.invoice_id} needs approval</b>\n"
            f"Vendor: {html.escape(req.vendor_name)}\n"
            f"Number: {html.escape(req.invoice_number)}\n"
            f"Total: {html.escape(req.currency)} {html.escape(req.total)}\n"
            f"Due: {html.escape(req.due_date or '-')}\n\nWhy:\n{reasons}")


class TelegramApprover:
    def __init__(self, token: str, chat_id: str, get_offset: Callable[[], str | None],
                 set_offset: Callable[[str], None],
                 transport: httpx.BaseTransport | None = None) -> None:
        self._base = f"{API}/bot{token}"
        self._chat_id = str(chat_id)
        self._get_offset, self._set_offset = get_offset, set_offset
        self._http = httpx.Client(timeout=httpx.Timeout(15, read=60), transport=transport)

    def _call(self, method: str, payload: dict[str, Any], read_timeout: float = 15) -> Any:
        try:
            resp = self._http.post(f"{self._base}/{method}", json=payload,
                                   timeout=httpx.Timeout(15, read=read_timeout))
        except httpx.HTTPError as exc:  # message may embed the URL (token): type only
            raise TransientError(f"telegram {method}: {type(exc).__name__}") from None
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code == 429 or resp.status_code >= 500:
            raise TransientError(f"telegram {method}: HTTP {resp.status_code}")
        if resp.status_code != 200 or not body.get("ok"):
            desc = str(body.get("description", ""))[:200]
            raise PermanentError(f"telegram {method}: HTTP {resp.status_code} {desc}")
        return body["result"]

    def request_approval(self, request: ApprovalRequest) -> str:
        keyboard = {"inline_keyboard": [[
            {"text": "Approve", "callback_data": callback_data("approve", request.invoice_id)},
            {"text": "Reject", "callback_data": callback_data("reject", request.invoice_id)},
        ]]}
        result = self._call("sendMessage", {
            "chat_id": self._chat_id, "text": format_card(request), "parse_mode": "HTML",
            "reply_markup": keyboard})
        return f"telegram:{result['chat']['id']}:{result['message_id']}"

    def poll_decisions(self, handle: DecisionHandler, timeout_seconds: int = 30) -> int:
        offset = self._get_offset()
        payload: dict[str, Any] = {"timeout": timeout_seconds,
                                   "allowed_updates": ["callback_query"]}
        if offset:
            payload["offset"] = int(offset)
        updates = self._call("getUpdates", payload, read_timeout=timeout_seconds + 15)
        handled = 0
        for update in updates:
            # Advance first: a poisoned update must not be re-delivered forever.
            self._set_offset(str(int(update["update_id"]) + 1))
            query = update.get("callback_query")
            if query and self._handle_query(query, handle):
                handled += 1
        return handled

    def _handle_query(self, query: dict[str, Any], handle: DecisionHandler) -> bool:
        message = query.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        data = str(query.get("data", ""))
        if data.startswith(N8N_CALLBACK_PREFIX):
            log.info("left a callback of the n8n build unanswered")
            return False
        parsed = parse_callback_data(data)
        if chat_id != self._chat_id or parsed is None:
            log.warning("ignored callback from chat %s (data ok: %s)", chat_id, parsed is not None)
            self._answer(query["id"], "Not accepted here.")
            return False
        approve, invoice_id = parsed
        user = query.get("from") or {}
        actor = f"telegram:{user.get('username') or user.get('id', 'unknown')}"
        outcome = handle(ApprovalDecision(invoice_id, approve, actor))
        self._answer(query["id"], outcome)
        self._close_card(message, outcome)
        return True

    def _answer(self, query_id: str, text: str) -> None:
        try:
            self._call("answerCallbackQuery", {"callback_query_id": query_id, "text": text[:190]})
        except (TransientError, PermanentError) as exc:  # cosmetic; the decision is recorded
            log.warning("answerCallbackQuery failed: %s", exc)

    def _close_card(self, message: dict[str, Any], outcome: str) -> None:
        if "message_id" not in message:
            return
        try:
            self._call("editMessageText", {
                "chat_id": self._chat_id, "message_id": message["message_id"],
                "text": f"{message.get('text', '')}\n\n{outcome}"[:4000]})
        except (TransientError, PermanentError) as exc:
            log.warning("editMessageText failed: %s", exc)

    def send_text(self, text: str) -> None:
        self._call("sendMessage", {"chat_id": self._chat_id, "text": text[:4000]})
