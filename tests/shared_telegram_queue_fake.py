"""One Telegram update queue shared by every poller of a bot, with the Bot API rules:

- `getUpdates` with offset N deletes (confirms) every update below N, for all pollers;
- an unconfirmed callback_query expires `ttl` seconds after the press (150 s per the Bot API
  server source).
"""

from __future__ import annotations

import json
from typing import Any

import httpx

CHAT = "4242"
CALLBACK_QUERY_TTL = 150


def press(update_id: int, data: str, chat: str = CHAT) -> dict[str, Any]:
    return {"update_id": update_id, "callback_query": {
        "id": f"q{update_id}", "data": data, "from": {"id": 1, "username": "alice"},
        "message": {"message_id": 7, "chat": {"id": int(chat)}, "text": "card"}}}


class SharedTelegramQueue:
    def __init__(self, ttl: int = CALLBACK_QUERY_TTL) -> None:
        self.now = 0
        self.ttl = ttl
        self._queue: list[tuple[int, dict[str, Any]]] = []  # (pressed at, update)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def add(self, update: dict[str, Any]) -> None:
        self._queue.append((self.now, update))

    def queued_ids(self) -> list[int]:
        self._expire()
        return [u["update_id"] for _, u in self._queue]

    def _expire(self) -> None:
        self._queue = [(t, u) for t, u in self._queue if self.now - t <= self.ttl]

    def get_updates(self, body: dict[str, Any]) -> dict[str, Any]:
        """The getUpdates answer, as JSON. Used directly for the n8n poller's HTTP node."""
        self.calls.append(("getUpdates", body))
        offset = int(body.get("offset") or 0)
        if offset:
            self._queue = [(t, u) for t, u in self._queue if u["update_id"] >= offset]
        self._expire()
        return {"ok": True, "result": [u for _, u in self._queue][: int(body.get("limit", 100))]}

    def transport(self) -> httpx.MockTransport:
        def handler(req: httpx.Request) -> httpx.Response:
            method = req.url.path.rsplit("/", 1)[-1]
            body = json.loads(req.content)
            if method == "getUpdates":
                return httpx.Response(200, json=self.get_updates(body))
            self.calls.append((method, body))
            return httpx.Response(200, json={"ok": True, "result": True})
        return httpx.MockTransport(handler)

    def offsets_sent(self) -> list[int]:
        return [int(b.get("offset") or 0) for m, b in self.calls if m == "getUpdates"]
