"""One live end-to-end run with the real Google Sheet and Telegram approver: 3 invoices.

1. a clean small invoice from a known vendor -> auto-approved and posted to the Sheet;
2. an invoice over the threshold -> Telegram approval card;
3. a different PDF with invoice 1's vendor, number and amounts (new message) -> card, flagged
   duplicate.

Cards are left pending: decisions are applied by `invoice-workflow serve` (or
`poll-approvals`) against the same app DB, which must be running when a button is pressed:
an uncollected press expires after about 150 s (per the Bot API server source, not
measured). Repeating the command is safe: deliveries are
idempotent, so already-ingested demo invoices are reported, not processed again.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from ..adapters.google_sheets_ledger import GoogleSheetsLedger
from ..app_wiring import AppContext
from .eval_runner import outcome_record


def pick_demo_invoices(manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """(auto, needs approval, duplicate) from the dataset, USD where possible."""
    invoices = manifest["invoices"]
    by_id = {t["doc_id"]: t for t in invoices}
    dup = next(t for t in invoices if "duplicate" in t["traps"])
    original = by_id[dup["duplicate_of"]]
    over = [t for t in invoices if t["traps"] == ["over_threshold"]]
    needs = next((t for t in over if t["extraction"]["currency"] == "USD"), over[0])
    return [original, needs, dup]


def _approval_note(ref: str | None) -> str | None:
    """`telegram:<chat>:<message>` -> message id only; the chat id stays private."""
    if not ref:
        return None
    return f"telegram message {ref.rsplit(':', 1)[-1]}" if ref.startswith("telegram:") else ref


def run_live_demo(ctx: AppContext, dataset_dir: Path,
                  manifest: dict[str, Any]) -> dict[str, Any]:
    if not (ctx.settings.sheets_enabled and ctx.settings.telegram_enabled):
        raise RuntimeError("live demo needs GOOGLE_SHEET_ID + service-account file and "
                           "TELEGRAM_BOT_TOKEN + TELEGRAM_CHAT_ID")
    header_changed = False
    if isinstance(ctx.ledger, GoogleSheetsLedger):
        header_changed = ctx.ledger.ensure_tab_and_header()
    results = []
    for role, t in zip(("auto_approve", "needs_approval", "duplicate"),
                       pick_demo_invoices(manifest), strict=True):
        pdf = (dataset_dir / t["file"]).read_bytes()
        message_id = f"<demo-{t['doc_id']}@demo.synthetic.invalid>"
        rec, created = ctx.pipeline.ingest(message_id, t["sender"], t["file"], pdf, "demo")
        if created:
            rec = ctx.pipeline.process(rec.id)
        o = outcome_record(ctx.store, rec, t["doc_id"], [], 0.0)
        results.append({
            "role": role, "doc_id": t["doc_id"], "invoice_id": rec.id, "newly_ingested": created,
            "vendor": t["extraction"]["vendor_name"],
            "invoice_number": t["extraction"]["invoice_number"],
            "currency": t["extraction"]["currency"], "total": t["extraction"]["total"],
            "status": o["status"], "route": o["route"], "reason_codes": o["reason_codes"],
            "ledger_ref": rec.ledger_ref, "approval_card": _approval_note(rec.approval_ref),
            "audit_events": o["audit_events"],
        })
    return {"ledger": "google-sheets", "approver": "telegram",
            "sheet_header_updated": header_changed, "invoices": results}
