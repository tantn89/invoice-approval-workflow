from __future__ import annotations

import base64
from dataclasses import replace
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from invoice_workflow.app_wiring import AppContext
from invoice_workflow.folder_watch_intake import scan_folder_once
from invoice_workflow.webhook_api import create_app

from .conftest import Harness


def api(harness: Harness, **settings: Any) -> TestClient:
    s = replace(harness.settings, **settings)
    ctx = AppContext(s, harness.store, harness.pipeline, harness.ledger, harness.approver)
    return TestClient(create_app(ctx), base_url="http://127.0.0.1")


def payload(pdf: bytes, message_id: str = "<inv-42@northwind>") -> dict[str, Any]:
    return {"message_id": message_id, "from": "ap@northwind.example", "subject": "Invoice",
            "attachments": [
                {"filename": "inv.pdf", "content_type": "application/pdf",
                 "content_base64": base64.b64encode(pdf).decode()},
                {"filename": "logo.png", "content_type": "image/png",
                 "content_base64": base64.b64encode(b"png").decode()}]}


def test_same_webhook_delivered_twice_writes_one_ledger_row(harness: Harness,
                                                            invoice_pdf: bytes) -> None:
    client = api(harness)
    first = client.post("/webhooks/email", json=payload(invoice_pdf))
    second = client.post("/webhooks/email", json=payload(invoice_pdf))
    assert first.status_code == second.status_code == 202
    assert first.json()["invoices"][0]["duplicate"] is False
    assert first.json()["skipped"] == ["logo.png"]
    dup = second.json()["invoices"][0]
    assert dup["duplicate"] is True and dup["invoice_id"] == first.json()["invoices"][0][
        "invoice_id"]
    assert harness.llm.calls == 1 and len(harness.ledger.rows()) == 1

    status = client.get(f"/invoices/{dup['invoice_id']}").json()
    assert status["status"] == "posted"
    assert [a["event"] for a in status["audit"]].count("duplicate_delivery_ignored") == 1


def test_webhook_rejects_bad_input(harness: Harness, invoice_pdf: bytes) -> None:
    client = api(harness)
    bad_b64 = payload(invoice_pdf)
    bad_b64["attachments"][0]["content_base64"] = "not base64!!"
    assert client.post("/webhooks/email", json=bad_b64).status_code == 422
    not_pdf = payload(b"PK zip file")
    assert client.post("/webhooks/email", json=not_pdf).status_code == 422
    no_pdf = {"message_id": "<x>", "attachments": []}
    assert client.post("/webhooks/email", json=no_pdf).status_code == 422
    assert client.post("/webhooks/email", json={"attachments": []}).status_code == 422
    small = api(harness, max_attachment_bytes=100)
    assert small.post("/webhooks/email", json=payload(invoice_pdf)).status_code == 413
    assert client.get("/invoices/999").status_code == 404
    assert harness.ledger.rows() == []


def test_webhook_token_is_enforced_when_configured(harness: Harness, invoice_pdf: bytes) -> None:
    client = api(harness, webhook_token="s3cret-webhook-token")
    assert client.post("/webhooks/email", json=payload(invoice_pdf)).status_code == 401
    ok = client.post("/webhooks/email", json=payload(invoice_pdf),
                     headers={"X-Webhook-Token": "s3cret-webhook-token"})
    assert ok.status_code == 202


def test_folder_watch_ingests_once_and_ignores_redrops(harness: Harness, invoice_pdf: bytes,
                                                       tmp_path: Path) -> None:
    inbox = tmp_path / "inbox"
    inbox.mkdir()
    (inbox / "inv.pdf").write_bytes(invoice_pdf)
    (inbox / "notes.txt").write_text("not a pdf")
    ids = scan_folder_once(inbox, harness.pipeline, 10_000_000)
    assert len(ids) == 1 and (inbox / "processed" / "inv.pdf").exists()
    assert (inbox / "rejected" / "notes.txt").exists()

    (inbox / "inv.pdf").write_bytes(invoice_pdf)  # same file dropped again
    assert scan_folder_once(inbox, harness.pipeline, 10_000_000) == ids
    assert harness.llm.calls == 1 and len(harness.ledger.rows()) == 1
