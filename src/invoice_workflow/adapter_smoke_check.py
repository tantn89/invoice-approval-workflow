"""Live check of the real adapters with clearly marked TEST data. Prints outcomes, no secrets.

- Sheets: ensure the tab and header, append one TEST row, find it, delete it.
- Telegram: send one TEST approval card, then poll callbacks once WITHOUT applying them.

Known limitation: the Telegram poll shares the app's update offset (same kv key). A real
Approve/Reject pressed while the smoke check polls is consumed here and NOT applied; press it
again, or run the smoke check only when no approval card is pending.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime

from .adapters.google_sheets_ledger import GoogleSheetsLedger, service_account_session
from .adapters.ports import ApprovalDecision, ApprovalRequest, LedgerRow
from .adapters.telegram_approver import TelegramApprover
from .invoice_state_store import InvoiceStateStore
from .retry_policy import PermanentError, TransientError
from .settings import Settings

SMOKE_OFFSET_KEY = "telegram_update_offset"


def check_sheets(settings: Settings) -> str:
    if not settings.sheets_enabled or settings.google_service_account_file is None:
        return "SKIP sheets: GOOGLE_SHEET_ID or service-account file not configured"
    ledger = GoogleSheetsLedger(service_account_session(settings.google_service_account_file),
                                settings.google_sheet_id or "", settings.google_sheet_range)
    try:
        changed = ledger.ensure_tab_and_header()
        key = f"TEST-smoke-{datetime.now(UTC):%Y%m%dT%H%M%S}"
        row = LedgerRow(datetime.now(UTC).isoformat(timespec="seconds"), key, 0,
                        "TEST ROW - adapter smoke check", "", "TEST-0001", "2026-11-23", "",
                        "USD", "0.00", "0.00", "0.00", "smoke-check", 0)
        ref = ledger.append(row)
        found = ledger.find_by_idempotency_key(key)
        match = re.search(r"!A?(\d+)", found or "")
        if found is None or match is None:
            return f"FAIL sheets: appended ({ref}) but lookup did not find the TEST row"
        ledger.delete_row(int(match.group(1)))
        gone = ledger.find_by_idempotency_key(key) is None
    except (TransientError, PermanentError) as exc:
        return f"FAIL sheets: {exc}"
    return (f"PASS sheets: header {'written' if changed else 'present'}, TEST row appended "
            f"at {found}, found by key, {'deleted' if gone else 'NOT deleted'}")


def check_telegram(settings: Settings, store: InvoiceStateStore) -> str:
    if not settings.telegram_enabled:
        return "SKIP telegram: TELEGRAM_BOT_TOKEN or TELEGRAM_CHAT_ID not configured"
    approver = TelegramApprover(settings.telegram_bot_token or "", settings.telegram_chat_id or "",
                                get_offset=lambda: store.get_kv(SMOKE_OFFSET_KEY),
                                set_offset=lambda v: store.set_kv(SMOKE_OFFSET_KEY, v))
    seen: list[ApprovalDecision] = []

    def record_only(decision: ApprovalDecision) -> str:
        seen.append(decision)
        return "TEST card: decision received, nothing applied."

    try:
        ref = approver.request_approval(ApprovalRequest(
            0, "TEST - adapter smoke check", "TEST-0001", "USD", "0.00", "",
            ["smoke test: buttons are not wired to a real invoice"]))
        handled = approver.poll_decisions(record_only, timeout_seconds=2)
    except (TransientError, PermanentError) as exc:
        return f"FAIL telegram: {exc}"
    return (f"PASS telegram: TEST card sent ({ref.split(':')[0]}), callback poll ok, "
            f"{handled} decision(s) seen: {[(d.invoice_id, d.approve) for d in seen]}")
