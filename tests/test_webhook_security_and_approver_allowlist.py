"""The webhook API's auth, Host check and body cap, `serve` refusing to run without a token,
and the APPROVER_USER_IDS allowlist on Telegram presses."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from dataclasses import replace
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from invoice_workflow import cli
from invoice_workflow.adapters.ports import ApprovalDecision
from invoice_workflow.adapters.telegram_approver import TelegramApprover
from invoice_workflow.app_wiring import AppContext, build_approver
from invoice_workflow.settings import SettingsError, load_settings
from invoice_workflow.webhook_api import create_app

from .conftest import ROOT, Harness

TOKEN = "s3cret-webhook-token"
CHAT = "4242"


def client(harness: Harness, host: str = "127.0.0.1", **settings: Any) -> TestClient:
    s = replace(harness.settings, **{"webhook_token": TOKEN, **settings})
    ctx = AppContext(s, harness.store, harness.pipeline, harness.ledger, harness.approver)
    return TestClient(create_app(ctx), base_url=f"http://{host}")


def payload(pdf: bytes) -> dict[str, Any]:
    return {"message_id": "<sec@mail>", "attachments": [
        {"filename": "inv.pdf", "content_base64": base64.b64encode(pdf).decode()}]}


def test_invoice_status_needs_the_token(harness: Harness, invoice_pdf: bytes) -> None:
    c = client(harness)
    made = c.post("/webhooks/email", json=payload(invoice_pdf), headers={"X-Webhook-Token": TOKEN})
    invoice_id = made.json()["invoices"][0]["invoice_id"]
    assert c.get(f"/invoices/{invoice_id}").status_code == 401
    assert c.get(f"/invoices/{invoice_id}", headers={"X-Webhook-Token": "wrong"}).status_code == 401
    ok = c.get(f"/invoices/{invoice_id}", headers={"X-Webhook-Token": TOKEN})
    assert ok.status_code == 200 and ok.json()["status"] == "posted"
    assert c.get("/healthz").status_code == 200  # liveness stays open


def test_a_foreign_host_header_is_refused(harness: Harness) -> None:
    """DNS rebinding: a browser page on evil.example resolving to 127.0.0.1 sends its own
    Host header."""
    assert client(harness, host="evil.example").get("/healthz").status_code == 400
    assert client(harness, host="localhost").get("/healthz").status_code == 200


def test_an_oversized_body_is_refused_before_parsing(harness: Harness,
                                                     invoice_pdf: bytes) -> None:
    c = client(harness, max_request_bytes=1000)
    body = json.dumps(payload(invoice_pdf)).encode()
    assert len(body) > 1000
    resp = c.post("/webhooks/email", content=body,
                  headers={"X-Webhook-Token": TOKEN, "Content-Type": "application/json"})
    assert resp.status_code == 413
    chunked = c.post("/webhooks/email", content=iter([body[:600], body[600:]]),
                     headers={"X-Webhook-Token": TOKEN, "Content-Type": "application/json"})
    assert chunked.status_code == 413  # no Content-Length: the streamed bytes are counted
    assert harness.ledger.rows() == []


def test_serve_refuses_to_start_without_a_webhook_token(harness: Harness,
                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(cli, "start_workers", lambda _ctx: started.append("workers"))
    import uvicorn
    monkeypatch.setattr(uvicorn, "run", lambda *_a, **_k: started.append("uvicorn"))
    ctx = AppContext(replace(harness.settings, webhook_token=None), harness.store,
                     harness.pipeline, harness.ledger, harness.approver)
    with pytest.raises(SystemExit, match="WEBHOOK_TOKEN"):
        cli.cmd_serve(ctx, "127.0.0.1", 8765)
    assert started == []


# ---- APPROVER_USER_IDS -------------------------------------------------------------------


def press(update_id: int, user_id: int) -> dict[str, Any]:
    return {"update_id": update_id, "callback_query": {
        "id": f"q{update_id}", "data": "approve:12", "from": {"id": user_id, "username": "u"},
        "message": {"message_id": 7, "chat": {"id": int(CHAT)}, "text": "card"}}}


def test_only_listed_approvers_can_decide() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def telegram(req: httpx.Request) -> httpx.Response:
        method, body = req.url.path.rsplit("/", 1)[-1], json.loads(req.content)
        calls.append((method, body))
        if method == "getUpdates":
            return httpx.Response(200, json={"ok": True, "result": [press(1, 111), press(2, 222)]})
        return httpx.Response(200, json={"ok": True, "result": True})

    seen: list[ApprovalDecision] = []
    approver = TelegramApprover("123:fake-token", CHAT, {}.get, {}.__setitem__,
                                httpx.MockTransport(telegram), allowed_user_ids=frozenset({"222"}),
                                sleep=lambda _s: None)
    assert approver.poll_decisions(lambda d: seen.append(d) or "ok", 0) == 1
    assert seen == [ApprovalDecision(12, True, "telegram:u")]
    answers = [b["text"] for m, b in calls if m == "answerCallbackQuery"]
    assert answers == ["Not an approver for this workflow.", "ok"]


def test_updates_numbered_below_the_saved_offset_are_still_applied() -> None:
    """After a quiet week Telegram may restart update ids below the saved offset."""
    state = {"telegram_update_offset": "900000"}

    def telegram(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/getUpdates"):
            return httpx.Response(200, json={"ok": True, "result": [press(12, 111)]})
        return httpx.Response(200, json={"ok": True, "result": True})

    seen: list[ApprovalDecision] = []
    approver = TelegramApprover("123:fake-token", CHAT, state.get, state.__setitem__,
                                httpx.MockTransport(telegram), sleep=lambda _s: None)
    assert approver.poll_decisions(lambda d: seen.append(d) or "ok", 0) == 1
    assert seen == [ApprovalDecision(12, True, "telegram:u")]
    assert state["telegram_update_offset"] == "13"


def test_private_env_files_are_git_ignored() -> None:
    if shutil.which("git") is None or not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    for path in ("app.env", "config/app.env", "deploy/prod.env", "n8n-runtime.vars"):
        ignored = subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT,  # noqa: S603, S607
                                 check=False).returncode == 0
        assert ignored, path


def test_approver_user_ids_are_parsed_and_wired(harness: Harness) -> None:
    s = load_settings({"INVOICE_WORKFLOW_ENV_FILE": "/nonexistent",
                       "APPROVER_USER_IDS": " 111, 222 ,", "TELEGRAM_BOT_TOKEN": "123:x",
                       "TELEGRAM_CHAT_ID": CHAT})
    assert s.approver_user_ids == frozenset({"111", "222"})
    approver = build_approver(s, harness.store)
    assert isinstance(approver, TelegramApprover)
    assert approver.allowed_user_ids == s.approver_user_ids
    with pytest.raises(SettingsError, match="APPROVER_USER_IDS"):
        load_settings({"INVOICE_WORKFLOW_ENV_FILE": "/nonexistent", "APPROVER_USER_IDS": "alice"})
