"""Runtime settings from environment variables and an optional private env file.

Precedence: process environment > env file (INVOICE_WORKFLOW_ENV_FILE, default
~/.config/invoice-workflow/app.env, must be chmod 600 on POSIX) > defaults.
Secrets (tokens, service-account paths) are never logged; `describe()` reports only
which adapters are active.
"""

from __future__ import annotations

import os
import stat
import sys
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from pathlib import Path

DEFAULT_ENV_FILE = "~/.config/invoice-workflow/app.env"
DEFAULT_GUARD_TOKEN_FILE = "~/.config/llm-api-guard/local-token"  # noqa: S105 - a path


class SettingsError(ValueError):
    """Raised when a setting is present but malformed, or a secret file is unsafe."""


def check_private_file(path: Path) -> None:
    """Refuse secret files that other local users can read (POSIX only)."""
    if sys.platform == "win32":
        return
    st = path.stat()
    if st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
        raise SettingsError(f"{path} must be owned by you and chmod 600")


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines; ignores blanks, comments and surrounding quotes."""
    out: dict[str, str] = {}
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key, value = key.removeprefix("export ").strip(), value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key] = value
    return out


def _merged_env(environ: dict[str, str]) -> dict[str, str]:
    path = Path(environ.get("INVOICE_WORKFLOW_ENV_FILE", DEFAULT_ENV_FILE)).expanduser()
    merged: dict[str, str] = {}
    if path.is_file():
        check_private_file(path)
        merged.update(parse_env_file(path))
    merged.update({k: v for k, v in environ.items() if v != ""})
    return merged


def _decimal(env: dict[str, str], key: str, default: str) -> Decimal:
    try:
        value = Decimal(env.get(key, default))
    except InvalidOperation as exc:
        raise SettingsError(f"{key} must be a decimal number") from exc
    if value < 0:
        raise SettingsError(f"{key} must not be negative")
    return value


def _int(env: dict[str, str], key: str, default: int, minimum: int = 0) -> int:
    try:
        value = int(env.get(key, str(default)))
    except ValueError as exc:
        raise SettingsError(f"{key} must be an integer") from exc
    if value < minimum:
        raise SettingsError(f"{key} must be >= {minimum}")
    return value


DEFAULT_CURRENCY_THRESHOLDS = "VND=25000000"


def parse_currency_thresholds(raw: str) -> dict[str, Decimal]:
    """'VND=25000000, JPY=150000' -> {'VND': Decimal('25000000'), 'JPY': ...}."""
    out: dict[str, Decimal] = {}
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        code, sep, amount = part.partition("=")
        code = code.strip().upper()
        name = "AUTO_APPROVE_THRESHOLDS"
        if not sep or len(code) != 3 or not code.isalpha():
            raise SettingsError(f"{name} entry {part!r} must look like VND=25000000")
        try:
            value = Decimal(amount.strip())
        except InvalidOperation as exc:
            raise SettingsError(f"{name} amount for {code} is not a number") from exc
        if value < 0:
            raise SettingsError(f"{name} amount for {code} must not be negative")
        out[code] = value
    return out


@dataclass(frozen=True)
class Settings:
    db_path: Path = Path("state/invoices.db")
    known_vendors_file: Path = Path("config/known-vendors.json")
    timezone: str = "Asia/Bangkok"
    auto_approve_threshold: Decimal = Decimal("1000")
    # Per-currency overrides of auto_approve_threshold (a flat 1000 is meaningless in VND).
    currency_thresholds: dict[str, Decimal] = field(
        default_factory=lambda: parse_currency_thresholds(DEFAULT_CURRENCY_THRESHOLDS))
    amount_tolerance: Decimal = Decimal("0.02")
    max_invoice_age_days: int = 365
    max_attachment_bytes: int = 10_000_000
    # Webhook request body cap, checked before the JSON is parsed (base64 adds a third).
    max_request_bytes: int = 20_000_000
    # Host header values the webhook API answers to (DNS-rebinding protection).
    allowed_hosts: tuple[str, ...] = ("127.0.0.1", "localhost")
    retry_attempts: int = 3
    retry_base_seconds: float = 1.0
    max_failed_runs: int = 3
    lease_seconds: int = 600
    llm_base_url: str = "http://127.0.0.1:18431/v1"
    llm_model: str = "gpt-4.1-mini"
    llm_timeout_seconds: float = 120.0
    llm_api_token: str | None = field(default=None, repr=False)
    webhook_token: str | None = field(default=None, repr=False)
    telegram_bot_token: str | None = field(default=None, repr=False)
    telegram_chat_id: str | None = None
    # Telegram user ids (from.id) allowed to press Approve/Reject. Empty: any member of the
    # configured chat (fine for a private chat with the bot, not for a group).
    approver_user_ids: frozenset[str] = frozenset()
    # Display name written as `telegram:<label>` instead of the approver's Telegram username.
    decided_by_label: str | None = None
    google_sheet_id: str | None = None
    google_service_account_file: Path | None = None
    google_sheet_range: str = "ledger!A:P"  # only the tab name is used; columns are fixed

    def threshold_for(self, currency: str) -> Decimal:
        """Auto-approve limit in the invoice's own currency."""
        return self.currency_thresholds.get(currency.upper(), self.auto_approve_threshold)

    @property
    def telegram_enabled(self) -> bool:
        return bool(self.telegram_bot_token and self.telegram_chat_id)

    @property
    def sheets_enabled(self) -> bool:
        sa = self.google_service_account_file
        return bool(self.google_sheet_id and sa is not None and sa.is_file())

    def describe(self) -> str:
        """Safe one-line summary: adapter choice only, never secret values."""
        return (f"approver={'telegram' if self.telegram_enabled else 'fake'} "
                f"ledger={'google-sheets' if self.sheets_enabled else 'local-sqlite'} "
                f"llm={self.llm_model}@{self.llm_base_url} "
                f"llm_token={'set' if self.llm_api_token else 'missing'} "
                f"webhook_token={'set' if self.webhook_token else 'missing'} "
                f"approvers={len(self.approver_user_ids) or 'any chat member'} "
                f"threshold={self.auto_approve_threshold} "
                f"currency_thresholds={ {k: str(v) for k, v in self.currency_thresholds.items()} }")


def _read_token_file(env: dict[str, str]) -> str | None:
    path = Path(env.get("LLM_API_TOKEN_FILE", DEFAULT_GUARD_TOKEN_FILE)).expanduser()
    if not path.is_file():
        return None
    check_private_file(path)
    return path.read_text(encoding="utf-8").strip() or None


def _label(env: dict[str, str], key: str) -> str | None:
    """Optional short display name: letters, digits, '.', '_' and '-' only."""
    value = env.get(key, "").strip()
    if not value:
        return None
    if len(value) > 32 or not all(c.isalnum() or c in "._-" for c in value):
        raise SettingsError(f"{key} must be 1-32 letters, digits, '.', '_' or '-'")
    return value


def parse_user_ids(raw: str) -> frozenset[str]:
    """'111, 222' -> {'111', '222'}: Telegram user ids are integers."""
    ids = [part.strip() for part in raw.split(",") if part.strip()]
    for value in ids:
        if not value.lstrip("-").isdigit():
            raise SettingsError("APPROVER_USER_IDS must be comma-separated Telegram user ids")
    return frozenset(ids)


def parse_hosts(raw: str) -> tuple[str, ...]:
    hosts = tuple(h.strip().lower() for h in raw.split(",") if h.strip())
    if not hosts:
        raise SettingsError("ALLOWED_HOSTS must name at least one host")
    return hosts


def load_settings(environ: dict[str, str] | None = None) -> Settings:
    env = _merged_env(dict(os.environ) if environ is None else environ)
    sa = env.get("GOOGLE_SERVICE_ACCOUNT_FILE")
    return Settings(
        db_path=Path(env.get("INVOICE_DB_PATH", "state/invoices.db")).expanduser(),
        known_vendors_file=Path(env.get("KNOWN_VENDORS_FILE", "config/known-vendors.json")),
        timezone=env.get("INVOICE_TIMEZONE", "Asia/Bangkok"),
        auto_approve_threshold=_decimal(env, "AUTO_APPROVE_THRESHOLD", "1000"),
        currency_thresholds=parse_currency_thresholds(
            env.get("AUTO_APPROVE_THRESHOLDS", DEFAULT_CURRENCY_THRESHOLDS)),
        amount_tolerance=_decimal(env, "AMOUNT_TOLERANCE", "0.02"),
        max_invoice_age_days=_int(env, "MAX_INVOICE_AGE_DAYS", 365, 1),
        max_attachment_bytes=_int(env, "MAX_ATTACHMENT_BYTES", 10_000_000, 1),
        max_request_bytes=_int(env, "MAX_REQUEST_BYTES", 20_000_000, 1024),
        allowed_hosts=parse_hosts(env.get("ALLOWED_HOSTS", "127.0.0.1,localhost")),
        retry_attempts=_int(env, "RETRY_ATTEMPTS", 3, 1),
        retry_base_seconds=float(_decimal(env, "RETRY_BASE_SECONDS", "1.0")),
        max_failed_runs=_int(env, "MAX_FAILED_RUNS", 3, 1),
        lease_seconds=_int(env, "LEASE_SECONDS", 600, 1),
        llm_base_url=env.get("LLM_BASE_URL", "http://127.0.0.1:18431/v1").rstrip("/"),
        llm_model=env.get("LLM_MODEL", "gpt-4.1-mini"),
        llm_timeout_seconds=float(_decimal(env, "LLM_TIMEOUT_SECONDS", "120")),
        llm_api_token=env.get("LLM_API_TOKEN") or _read_token_file(env),
        webhook_token=env.get("WEBHOOK_TOKEN"),
        telegram_bot_token=env.get("TELEGRAM_BOT_TOKEN"),
        telegram_chat_id=env.get("TELEGRAM_CHAT_ID"),
        approver_user_ids=parse_user_ids(env.get("APPROVER_USER_IDS", "")),
        decided_by_label=_label(env, "DECIDED_BY_LABEL"),
        google_sheet_id=env.get("GOOGLE_SHEET_ID"),
        google_service_account_file=Path(sa).expanduser() if sa else None,
        google_sheet_range=env.get("GOOGLE_SHEET_RANGE", "ledger!A:P"),
    )
