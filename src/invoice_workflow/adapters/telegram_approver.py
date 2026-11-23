"""Telegram approver: an inline Approve/Reject card plus long-polled callbacks (no webhook).

Only button presses from the configured chat are accepted, and, when APPROVER_USER_IDS is
set, only from those Telegram users (`from.id`). The bot token is part of every request URL,
so errors are reported by exception type only and httpx request logging is muted.

The bot is shared with the n8n build, and Telegram has one update queue per bot: a
`getUpdates` call with offset N deletes every update below N for every poller. So each poller
owns a disjoint set of updates and its offset only advances over a contiguous run of updates
it owns. Another poller's press stops the offset and is left for that poller; presses of ours
behind it are remembered by `update_id`, so each is applied once.

An unconfirmed callback_query expires about 150 s after the press, whether or not anyone
polled it (per the Bot API server source, `add_update(CallbackQuery, ..., 150, ...)` in
tdlib/telegram-bot-api; not measured here). A press is only applied if this poller (`serve`,
or `poll-approvals`) runs within that window.

After a week without updates Telegram may number new updates below the saved offset. The
offset follows whatever ids getUpdates returns (it can move down), so such updates are
still applied; if the server stops returning them at all, delete the saved
`telegram_update_offset` kv entry to poll from scratch.
"""

from __future__ import annotations

import html
import json
import logging
import time
from collections.abc import Callable
from typing import Any

import httpx

from ..retry_policy import PermanentError, TransientError
from .ports import ApprovalDecision, ApprovalRequest, DecisionHandler

logging.getLogger("httpx").setLevel(logging.WARNING)  # its INFO lines include the token URL
log = logging.getLogger(__name__)

API = "https://api.telegram.org"
KEY_PREFIX = "telegram"  # kv keys: telegram_update_offset, telegram_handled_updates
OFFSET_KEY = f"{KEY_PREFIX}_update_offset"
# Cards sent by the n8n build of this workflow (same bot) carry this callback prefix. Their
# presses belong to the n8n poller, so this poller never confirms, answers or edits them.
N8N_CALLBACK_PREFIX = "n8n:"
CALLBACK_QUERY_TTL_SECONDS = 150  # per the Bot API server source; not measured
HANDLED_RETENTION_SECONDS = 3600  # far longer than any update we can be sent again
FOREIGN_ONLY_BACKOFF_SECONDS = 2.0  # the queue head is another poller's press: do not spin

KvGet = Callable[[str], str | None]
KvSet = Callable[[str, str], None]


def owned_by_code_first(data: str) -> bool:
    """Every callback except the n8n build's. Malformed ones are ours to answer and drop."""
    return not data.startswith(N8N_CALLBACK_PREFIX)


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
    """`get_kv`/`set_kv` persist the poll state under `<key_prefix>_update_offset` and
    `<key_prefix>_handled_updates`. `owns(callback_data)` decides which presses are ours.

    A decision's actor is `telegram:<username>`; `actor_label` replaces the username with a
    fixed display name (for demos and screenshots, where the approver's handle must not show).
    `allowed_user_ids` (Telegram `from.id` values) limits who may decide; empty allows any
    member of the configured chat.
    """

    def __init__(self, token: str, chat_id: str, get_kv: KvGet, set_kv: KvSet,
                 transport: httpx.BaseTransport | None = None, *, key_prefix: str = KEY_PREFIX,
                 owns: Callable[[str], bool] = owned_by_code_first,
                 actor_label: str | None = None,
                 allowed_user_ids: frozenset[str] = frozenset(),
                 sleep: Callable[[float], None] = time.sleep,
                 clock: Callable[[], float] = time.time) -> None:
        self._base = f"{API}/bot{token}"
        self._chat_id = str(chat_id)
        self._actor_label = actor_label
        self.allowed_user_ids = allowed_user_ids
        self._get_kv, self._set_kv = get_kv, set_kv
        self._offset_key = f"{key_prefix}_update_offset"
        self._handled_key = f"{key_prefix}_handled_updates"
        self._owns, self._sleep, self._clock = owns, sleep, clock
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
        # 409: another getUpdates call on the same bot ended this one ("terminated by other
        # getUpdates request"). Nothing was confirmed, so polling again is safe.
        if resp.status_code in (409, 429) or resp.status_code >= 500:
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
        stored = self._get_kv(self._offset_key)
        offset = int(stored) if stored else 0
        handled = self._load_handled()
        payload: dict[str, Any] = {"timeout": timeout_seconds,
                                   "allowed_updates": ["callback_query"]}
        if offset:
            payload["offset"] = offset
        updates = self._call("getUpdates", payload, read_timeout=timeout_seconds + 15)
        applied = fresh = 0
        contiguous = True
        for update in updates:
            update_id = int(update["update_id"])
            query = update.get("callback_query")
            if query is not None and not self._owns(str(query.get("data", ""))):
                contiguous = False  # another poller's press: never confirm it
                continue
            if contiguous:
                offset = update_id + 1
            if str(update_id) in handled:
                continue
            fresh += 1
            # Record first: a poisoned update must not be applied again and again.
            handled[str(update_id)] = int(self._clock())
            self._save(offset, handled)
            if query is not None and self._handle_query(query, handle):
                applied += 1
        self._save(offset, handled)
        if updates and not fresh:
            # Only presses of another poller (or ones applied already) are queued. Telegram
            # answers at once while they sit there, so wait instead of polling in a tight loop.
            self._sleep(FOREIGN_ONLY_BACKOFF_SECONDS)
        return applied

    def _load_handled(self) -> dict[str, int]:
        raw = self._get_kv(self._handled_key)
        try:
            data = json.loads(raw) if raw else {}
        except ValueError:
            data = {}
        return {str(k): int(v) for k, v in data.items()} if isinstance(data, dict) else {}

    def _save(self, offset: int, handled: dict[str, int]) -> None:
        """Persist the offset and the applied ids. Ids below the offset are confirmed and
        never sent again; old ids have expired at Telegram."""
        now = int(self._clock())
        keep = {k: t for k, t in handled.items()
                if int(k) >= offset and now - t <= HANDLED_RETENTION_SECONDS}
        handled.clear()
        handled.update(keep)
        if offset:
            self._set_kv(self._offset_key, str(offset))
        self._set_kv(self._handled_key, json.dumps(keep, sort_keys=True))

    def _handle_query(self, query: dict[str, Any], handle: DecisionHandler) -> bool:
        message = query.get("message") or {}
        chat_id = str((message.get("chat") or {}).get("id", ""))
        data = str(query.get("data", ""))
        parsed = parse_callback_data(data)
        if chat_id != self._chat_id or parsed is None:
            log.warning("ignored callback from chat %s (data ok: %s)", chat_id, parsed is not None)
            self._answer(query["id"], "Not accepted here.")
            return False
        approve, invoice_id = parsed
        user = query.get("from") or {}
        if self.allowed_user_ids and str(user.get("id", "")) not in self.allowed_user_ids:
            log.warning("ignored press on invoice %s from a user not in APPROVER_USER_IDS",
                        invoice_id)
            self._answer(query["id"], "Not an approver for this workflow.")
            return False
        name = self._actor_label or user.get("username") or user.get("id", "unknown")
        actor = f"telegram:{name}"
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
