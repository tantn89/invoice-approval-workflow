"""Compose the pipeline from settings: real adapters when configured, local fakes otherwise."""

from __future__ import annotations

from dataclasses import dataclass

from .adapters.google_sheets_ledger import GoogleSheetsLedger, service_account_session
from .adapters.local_fake_adapters import QueueApprover, SqliteLedger
from .adapters.ports import Approver, Ledger, LlmClient, LlmReply
from .adapters.telegram_approver import TelegramApprover
from .invoice_pipeline import InvoicePipeline
from .invoice_state_store import InvoiceStateStore
from .llm_invoice_extractor import GuardChatClient
from .retry_policy import TransientError
from .settings import Settings
from .validation_rules import load_known_vendors


class UnconfiguredLlm:
    """Placeholder when no guard token is set: invoices wait in `failed` instead of being
    dead-lettered, and run once the token is configured."""

    def complete_json(self, messages: list[dict[str, str]]) -> LlmReply:
        raise TransientError("LLM token not configured (LLM_API_TOKEN or LLM_API_TOKEN_FILE)")


@dataclass
class AppContext:
    settings: Settings
    store: InvoiceStateStore
    pipeline: InvoicePipeline
    ledger: Ledger
    approver: Approver


def build_ledger(settings: Settings) -> Ledger:
    if settings.sheets_enabled and settings.google_service_account_file is not None:
        session = service_account_session(settings.google_service_account_file)
        return GoogleSheetsLedger(session, settings.google_sheet_id or "",
                                  settings.google_sheet_range)
    return SqliteLedger(settings.db_path)


def build_approver(settings: Settings, store: InvoiceStateStore) -> Approver:
    if settings.telegram_enabled:
        return TelegramApprover(settings.telegram_bot_token or "", settings.telegram_chat_id or "",
                                store.get_kv, store.set_kv,
                                actor_label=settings.decided_by_label,
                                allowed_user_ids=settings.approver_user_ids)
    return QueueApprover()


def build_llm(settings: Settings) -> LlmClient:
    if not settings.llm_api_token:
        return UnconfiguredLlm()
    return GuardChatClient(settings.llm_base_url, settings.llm_api_token, settings.llm_model,
                           settings.llm_timeout_seconds)


def build_app(settings: Settings, llm: LlmClient | None = None, ledger: Ledger | None = None,
              approver: Approver | None = None) -> AppContext:
    store = InvoiceStateStore(settings.db_path)
    ledger = ledger or build_ledger(settings)
    approver = approver or build_approver(settings, store)
    pipeline = InvoicePipeline(store, llm or build_llm(settings), ledger, approver, settings,
                               load_known_vendors(settings.known_vendors_file))
    return AppContext(settings, store, pipeline, ledger, approver)
