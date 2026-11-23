from __future__ import annotations

import os
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from invoice_workflow.adapters.local_fake_adapters import QueueApprover, SqliteLedger
from invoice_workflow.adapters.telegram_approver import TelegramApprover
from invoice_workflow.app_wiring import UnconfiguredLlm, build_app
from invoice_workflow.settings import SettingsError, load_settings


def write_env(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "app.env"
    path.write_text(text, encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def test_env_file_is_read_and_process_env_wins(tmp_path: Path) -> None:
    sa = tmp_path / "sa.json"
    sa.write_text("{}")
    env_file = write_env(tmp_path, f"TELEGRAM_BOT_TOKEN=123:fake\nTELEGRAM_CHAT_ID=42\n"
                                   f"GOOGLE_SHEET_ID=sheet\nGOOGLE_SERVICE_ACCOUNT_FILE={sa}\n"
                                   "AUTO_APPROVE_THRESHOLD=250\n")
    s = load_settings({"INVOICE_WORKFLOW_ENV_FILE": str(env_file),
                       "AUTO_APPROVE_THRESHOLD": "300", "LLM_API_TOKEN_FILE": "/nonexistent"})
    assert s.telegram_enabled and s.sheets_enabled
    assert s.auto_approve_threshold == Decimal("300")
    assert "123:fake" not in s.describe() and "123:fake" not in repr(s)


def test_defaults_use_fakes_and_no_llm_token(tmp_path: Path) -> None:
    s = load_settings({"INVOICE_WORKFLOW_ENV_FILE": str(tmp_path / "missing.env"),
                       "LLM_API_TOKEN_FILE": str(tmp_path / "missing-token"),
                       "INVOICE_DB_PATH": str(tmp_path / "s.db")})
    assert not s.telegram_enabled and not s.sheets_enabled and s.llm_api_token is None
    ctx = build_app(s)
    assert isinstance(ctx.approver, QueueApprover) and isinstance(ctx.ledger, SqliteLedger)
    assert isinstance(ctx.pipeline.llm, UnconfiguredLlm)


def test_sheet_id_without_key_file_stays_on_the_local_ledger(tmp_path: Path) -> None:
    s = load_settings({"INVOICE_WORKFLOW_ENV_FILE": str(tmp_path / "none"),
                       "GOOGLE_SHEET_ID": "sheet", "INVOICE_DB_PATH": str(tmp_path / "s.db"),
                       "GOOGLE_SERVICE_ACCOUNT_FILE": str(tmp_path / "absent.json"),
                       "TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_CHAT_ID": "5"})
    ctx = build_app(s)
    assert isinstance(ctx.ledger, SqliteLedger) and isinstance(ctx.approver, TelegramApprover)


def test_decided_by_label_is_validated_and_wired(tmp_path: Path) -> None:
    base = {"INVOICE_WORKFLOW_ENV_FILE": str(tmp_path / "none"),
            "INVOICE_DB_PATH": str(tmp_path / "s.db")}
    assert load_settings(base).decided_by_label is None
    s = load_settings({**base, "DECIDED_BY_LABEL": " reviewer ",
                       "TELEGRAM_BOT_TOKEN": "1:x", "TELEGRAM_CHAT_ID": "5"})
    assert s.decided_by_label == "reviewer"
    approver = build_app(s).approver
    assert isinstance(approver, TelegramApprover) and approver._actor_label == "reviewer"
    with pytest.raises(SettingsError, match="DECIDED_BY_LABEL"):
        load_settings({**base, "DECIDED_BY_LABEL": "a b"})


def test_token_file_is_read(tmp_path: Path) -> None:
    token = write_env(tmp_path, "guard-local-token-abcdefghijklmnop\n")
    s = load_settings({"INVOICE_WORKFLOW_ENV_FILE": str(tmp_path / "none"),
                       "LLM_API_TOKEN_FILE": str(token)})
    assert s.llm_api_token == "guard-local-token-abcdefghijklmnop"


def test_currency_thresholds_override_the_flat_threshold(tmp_path: Path) -> None:
    none = str(tmp_path / "none")
    default = load_settings({"INVOICE_WORKFLOW_ENV_FILE": none})
    assert default.threshold_for("VND") == Decimal("25000000")
    assert default.threshold_for("usd") == Decimal("1000")
    s = load_settings({"INVOICE_WORKFLOW_ENV_FILE": none, "AUTO_APPROVE_THRESHOLD": "500",
                       "AUTO_APPROVE_THRESHOLDS": "jpy=150000, VND=12000000"})
    assert s.threshold_for("JPY") == Decimal("150000") and s.threshold_for("EUR") == Decimal(500)
    assert load_settings({"INVOICE_WORKFLOW_ENV_FILE": none,
                          "AUTO_APPROVE_THRESHOLDS": ","}).currency_thresholds == {}


@pytest.mark.parametrize("bad", [{"AUTO_APPROVE_THRESHOLD": "lots"},
                                 {"RETRY_ATTEMPTS": "0"}, {"AMOUNT_TOLERANCE": "-1"},
                                 {"AUTO_APPROVE_THRESHOLDS": "VND"},
                                 {"AUTO_APPROVE_THRESHOLDS": "VND=many"},
                                 {"AUTO_APPROVE_THRESHOLDS": "DOLLAR=5"},
                                 {"AUTO_APPROVE_THRESHOLDS": "VND=-1"}])
def test_malformed_settings_are_rejected(bad: dict[str, str], tmp_path: Path) -> None:
    with pytest.raises(SettingsError):
        load_settings({"INVOICE_WORKFLOW_ENV_FILE": str(tmp_path / "none"), **bad})


@pytest.mark.skipif(sys.platform == "win32", reason="file modes are POSIX-only")
def test_group_readable_env_file_is_refused(tmp_path: Path) -> None:
    path = write_env(tmp_path, "TELEGRAM_BOT_TOKEN=1:x\n")
    os.chmod(path, 0o644)
    with pytest.raises(SettingsError, match="chmod 600"):
        load_settings({"INVOICE_WORKFLOW_ENV_FILE": str(path)})
