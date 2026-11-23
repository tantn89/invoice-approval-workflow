"""FastAPI service: email webhook intake and read-only invoice status.

Bind it to loopback (the CLI does). When WEBHOOK_TOKEN is set, callers must send it in the
X-Webhook-Token header. Duplicate deliveries answer 202 with `duplicate: true` and do nothing.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException

from .app_wiring import AppContext
from .invoice_schemas import EmailWebhookPayload
from .pdf_text_extraction import looks_like_pdf


def decode_attachment(content_base64: str, max_bytes: int) -> bytes:
    # base64 is 4/3 of the payload: reject oversize input before decoding it.
    if len(content_base64) > max_bytes * 4 // 3 + 8:
        raise HTTPException(413, "attachment too large")
    try:
        data = base64.b64decode(content_base64, validate=True)
    except (binascii.Error, ValueError):
        raise HTTPException(422, "attachment is not valid base64") from None
    if not looks_like_pdf(data):
        raise HTTPException(422, "attachment is not a PDF")
    return data


def create_app(ctx: AppContext) -> FastAPI:
    app = FastAPI(title="invoice-approval-workflow", version="0.1.0")
    settings, pipeline, store = ctx.settings, ctx.pipeline, ctx.store

    def check_token(token: str | None) -> None:
        if settings.webhook_token and not hmac.compare_digest(
                (token or "").encode(), settings.webhook_token.encode()):
            raise HTTPException(401, "missing or wrong X-Webhook-Token")

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/webhooks/email", status_code=202)
    def email_webhook(payload: EmailWebhookPayload, background: BackgroundTasks,
                      x_webhook_token: str | None = Header(default=None)) -> dict[str, Any]:
        check_token(x_webhook_token)
        pdfs = [a for a in payload.attachments if a.is_pdf]
        if not pdfs:
            raise HTTPException(422, "no PDF attachment")
        # Decode everything first so a bad attachment rejects the delivery as a whole.
        decoded = [(a.filename, decode_attachment(a.content_base64,
                                                  settings.max_attachment_bytes)) for a in pdfs]
        results = []
        for filename, data in decoded:
            rec, created = pipeline.ingest(payload.message_id, payload.sender, filename, data,
                                           actor="webhook:email")
            if created:
                background.add_task(pipeline.process, rec.id)
            results.append({"invoice_id": rec.id, "status": rec.status.value,
                            "duplicate": not created})
        return {"invoices": results,
                "skipped": [a.filename for a in payload.attachments if not a.is_pdf]}

    @app.get("/invoices/{invoice_id}")
    def get_invoice(invoice_id: int) -> dict[str, Any]:
        try:
            rec = store.get(invoice_id)
        except KeyError:
            raise HTTPException(404, "invoice not found") from None
        return {
            "id": rec.id, "status": rec.status.value, "filename": rec.filename,
            "extraction": json.loads(rec.extraction_json) if rec.extraction_json else None,
            "issues": json.loads(rec.validation_json) if rec.validation_json else None,
            "decision": json.loads(rec.decision_json) if rec.decision_json else None,
            "decided_by": rec.decided_by, "ledger_ref": rec.ledger_ref,
            "failed_runs": rec.failed_runs, "last_error": rec.last_error,
            "dead_letter_reason": rec.dead_letter_reason,
            "audit": [{k: e[k] for k in ("ts", "event", "from_status", "to_status", "actor")}
                      for e in store.audit_entries(rec.id)],
        }

    return app
