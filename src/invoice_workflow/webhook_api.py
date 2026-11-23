"""FastAPI service: email webhook intake and invoice status.

Bind it to loopback (the CLI does, and `serve` refuses to start without WEBHOOK_TOKEN).
Callers send the token in the X-Webhook-Token header, for the webhook and for the status
endpoint alike. Requests whose Host header is not an allowed host are refused (DNS
rebinding), and a body over MAX_REQUEST_BYTES is refused before it is parsed. Duplicate
deliveries answer 202 with `duplicate: true` and do nothing.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
from typing import Any

from fastapi import BackgroundTasks, FastAPI, Header, HTTPException
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.types import ASGIApp, Message, Receive, Scope, Send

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


class BodySizeLimit:
    """Refuse a request body larger than `max_bytes` with 413: by Content-Length when sent,
    otherwise by counting the streamed chunks, before the app reads the whole body."""

    def __init__(self, app: ASGIApp, max_bytes: int) -> None:
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        length = dict(scope.get("headers") or []).get(b"content-length")
        if length is not None and (not length.isdigit() or int(length) > self.max_bytes):
            await self._too_large(send)
            return
        seen = 0
        body: list[bytes] = []
        while True:  # buffer up to the cap, then replay the chunks to the app
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            chunk = message.get("body", b"")
            seen += len(chunk)
            if seen > self.max_bytes:
                await self._too_large(send)
                return
            body.append(chunk)
            if not message.get("more_body", False):
                break
        index = 0

        async def replay() -> Message:
            nonlocal index
            if index < len(body):
                index += 1
                return {"type": "http.request", "body": body[index - 1],
                        "more_body": index < len(body)}
            return await receive()

        await self.app(scope, replay, send)

    @staticmethod
    async def _too_large(send: Send) -> None:
        payload = json.dumps({"detail": "request body too large"}).encode()
        await send({"type": "http.response.start", "status": 413,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length", str(len(payload)).encode())]})
        await send({"type": "http.response.body", "body": payload})


def create_app(ctx: AppContext) -> FastAPI:
    app = FastAPI(title="invoice-approval-workflow", version="0.1.0")
    settings, pipeline, store = ctx.settings, ctx.pipeline, ctx.store
    # Added last runs first: the Host check, then the body cap, then the routes.
    app.add_middleware(BodySizeLimit, max_bytes=settings.max_request_bytes)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))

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
    def get_invoice(invoice_id: int,
                    x_webhook_token: str | None = Header(default=None)) -> dict[str, Any]:
        check_token(x_webhook_token)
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
