"""The committed n8n exports: they load, use native nodes, reference credentials by id only,
embed no secret or instance data, and their Code nodes match n8n/code/ and the builder."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from invoice_workflow.adapters.ports import LEDGER_COLUMNS
from invoice_workflow.adapters.telegram_approver import N8N_CALLBACK_PREFIX
from invoice_workflow.n8n_support.n8n_setup_cli import (
    CREDENTIALS,
    VOLATILE_EXPORT_KEYS,
    WORKFLOW_IDS,
    rule_vars,
    scrub_export,
)
from invoice_workflow.n8n_support.n8n_sheet_tabs import (
    CLAIMS_TAB,
    DEAD_LETTER_TAB,
    LEDGER_TAB,
    PROCESSED_TAB,
    SheetTabs,
    column_letter,
)
from invoice_workflow.n8n_support.n8n_workflow_builder import build_all
from invoice_workflow.settings import DEFAULT_CURRENCY_THRESHOLDS, Settings
from invoice_workflow.validation_rules import INSTRUCTION_PATTERNS

ROOT = Path(__file__).resolve().parents[1]
EXPORT_DIR = ROOT / "n8n" / "workflows"
EXPORTS = {p.stem: json.loads(p.read_text(encoding="utf-8"))
           for p in sorted(EXPORT_DIR.glob("*.json"))}
BY_KEY = {key: EXPORTS[wid] for key, wid in WORKFLOW_IDS.items()}


def nodes(doc: dict[str, Any], ntype: str | None = None) -> list[dict[str, Any]]:
    return [n for n in doc["nodes"] if ntype is None or n["type"] == ntype]


def test_every_workflow_is_exported_with_its_fixed_id() -> None:
    assert set(EXPORTS) == set(WORKFLOW_IDS.values())
    for wid, doc in EXPORTS.items():
        assert doc["id"] == wid and doc["active"] is False
        names = {n["name"] for n in doc["nodes"]}
        for src in doc["connections"]:  # every connection joins existing nodes
            assert src in names
            for outs in doc["connections"][src]["main"]:
                assert all(c["node"] in names for c in outs)


@pytest.mark.parametrize(("key", "required"), [
    ("intake", {"webhook", "respondToWebhook", "extractFromFile", "httpRequest", "code",
                "googleSheets", "if", "switch", "telegram"}),
    ("poller", {"scheduleTrigger", "httpRequest", "code", "googleSheets", "switch",
                "telegram", "set"}),
    ("errors", {"errorTrigger", "code", "googleSheets", "if"}),
    ("folder", {"localFileTrigger", "readWriteFile", "code", "httpRequest"}),
])
def test_workflows_are_built_from_native_n8n_nodes(key: str, required: set[str]) -> None:
    types = {n["type"] for n in BY_KEY[key]["nodes"]}
    assert all(t.startswith("n8n-nodes-base.") for t in types)
    assert {t.removeprefix("n8n-nodes-base.") for t in types} == required


def test_credentials_are_referenced_by_id_and_name_only() -> None:
    known = {cid: (name, ctype) for cid, name, ctype in CREDENTIALS.values()}
    seen = set()
    for doc in EXPORTS.values():
        for node in nodes(doc):
            for ctype, ref in (node.get("credentials") or {}).items():
                assert set(ref) == {"id", "name"}
                assert known[ref["id"]] == (ref["name"], ctype)
                seen.add(ref["id"])
    assert seen == set(known)


SECRET_PATTERNS = [
    r"\d{6,}:[A-Za-z0-9_-]{30,}",         # Telegram bot token
    r"PRIVATE KEY",                        # service-account key
    r"Bearer\s+[A-Za-z0-9._-]{16,}",       # guard token
    r"[\w.+-]+@[\w-]+\.(local|com|org)\b",  # e-mail (owner account)
    r"\b1[A-Za-z0-9_-]{40,}\b",            # Google spreadsheet id
]


@pytest.mark.parametrize("wid", sorted(WORKFLOW_IDS.values()))
def test_exports_embed_no_secret_or_instance_data(wid: str) -> None:
    doc = EXPORTS[wid]
    text = json.dumps(doc)
    for pattern in SECRET_PATTERNS:
        assert not re.search(pattern, text), pattern
    assert not set(VOLATILE_EXPORT_KEYS) & set(doc)
    assert "instanceId" not in (doc.get("meta") or {})
    for node in nodes(doc, "n8n-nodes-base.googleSheets"):
        assert node["parameters"]["documentId"]["value"] == "={{ $env.INVOICE_SHEET_ID }}"
    for node in nodes(doc, "n8n-nodes-base.telegram"):
        if "chatId" in node["parameters"]:
            assert node["parameters"]["chatId"] == "={{ $env.TELEGRAM_CHAT_ID }}"


def test_exported_nodes_match_the_builder_and_code_sources() -> None:
    built = build_all()
    for key, doc in BY_KEY.items():
        exported = {n["name"]: n for n in doc["nodes"]}
        for node in built[key]["nodes"]:
            got = exported[node["name"]]
            assert (got["type"], got["typeVersion"]) == (node["type"], node["typeVersion"])
            if node["type"] == "n8n-nodes-base.code":
                assert got["parameters"]["jsCode"] == node["parameters"]["jsCode"], node["name"]
        assert doc["connections"] == built[key]["connections"]


def test_sheet_nodes_use_the_shared_ledger_and_n8n_tabs() -> None:
    tabs = {n["parameters"]["sheetName"]["value"] for doc in EXPORTS.values()
            for n in nodes(doc, "n8n-nodes-base.googleSheets")}
    assert tabs == {LEDGER_TAB, PROCESSED_TAB, CLAIMS_TAB, DEAD_LETTER_TAB}
    for doc in EXPORTS.values():
        for n in nodes(doc, "n8n-nodes-base.googleSheets"):
            p = n["parameters"]
            assert p["authentication"] == "serviceAccount"
            if p["operation"] in ("update", "appendOrUpdate"):
                assert p["columns"]["matchingColumns"] == ["idempotency_key"]
            if p["sheetName"]["value"] == CLAIMS_TAB and p["operation"] != "read":
                assert p["operation"] == "append"  # claims are append-only


def test_sheet_calls_retry_except_ledger_appends() -> None:
    """A ledger append is never retried inside a run: a write that committed before an error
    would be written twice. Its retry is the next run, which looks the key up first."""
    for doc in EXPORTS.values():
        for n in nodes(doc, "n8n-nodes-base.googleSheets"):
            p = n["parameters"]
            ledger_append = p["operation"] == "append" and p["sheetName"]["value"] == LEDGER_TAB
            assert n.get("retryOnFail", False) is not ledger_append, n["name"]


def test_intake_answers_after_the_claim_and_stores_no_successful_run() -> None:
    doc = BY_KEY["intake"]
    order = ["Check delivery", "Append claims", "Read claims", "Confirm claim",
             "Claim delivery", "Acknowledge delivery", "Build LLM request"]
    chain, node = [], "Email webhook"
    while node in doc["connections"]:  # follow the first output of each node
        node = doc["connections"][node]["main"][0][0]["node"]
        chain.append(node)
    assert [n for n in chain if n in order] == order
    assert doc["settings"]["saveDataSuccessExecution"] == "none"  # token header + PDF
    assert BY_KEY["poller"]["settings"]["saveDataSuccessExecution"] == "none"


def test_poll_state_is_saved_only_after_the_decision_writes() -> None:
    conns = BY_KEY["poller"]["connections"]
    assert conns["Card reply"]["main"][0][0]["node"] == "Save poll state"
    assert conns["Record decision"]["main"][0][0]["node"] == "Card reply"
    assert "state.offset" not in _code("poller", "Pick n8n decisions").split(
        "if (!decisions.length)")[0]  # a decision tick commits nothing before the writes


def _code(key: str, name: str) -> str:
    node = next(n for n in BY_KEY[key]["nodes"] if n["name"] == name)
    return str(node["parameters"]["jsCode"])


def test_validation_constants_match_the_code_first_build() -> None:
    js = _code("intake", "Validate and route")
    vendors = json.loads((ROOT / "config" / "known-vendors.json").read_text(encoding="utf-8"))
    listed = re.search(r"KNOWN_VENDORS = \[(.*?)\];", js, re.S)
    assert listed is not None
    pairs = re.findall(r"\['([^']+)', '([^']+)'\]", listed.group(1))
    assert pairs == [(v["name"], v["tax_id"]) for v in vendors]
    # The env defaults equal the Python defaults; write-runtime-vars sets the live values.
    defaults = Settings()
    expected = {"AUTO_APPROVE_THRESHOLD": str(defaults.auto_approve_threshold),
                "AUTO_APPROVE_THRESHOLDS": DEFAULT_CURRENCY_THRESHOLDS,
                "AMOUNT_TOLERANCE": str(defaults.amount_tolerance),
                "MAX_INVOICE_AGE_DAYS": str(defaults.max_invoice_age_days),
                "INVOICE_TIMEZONE": defaults.timezone}
    for name, value in expected.items():
        assert f"{name}: '{value}'," in js, name
    assert set(expected) | {"APPROVER_USER_IDS"} == set(rule_vars(defaults))
    for column in LEDGER_COLUMNS:  # the ledger row carries every ledger column
        assert re.search(rf"\b{column}:", js), column
    assert "source: 'n8n'" in js


def test_instruction_patterns_match_the_code_first_build() -> None:
    js = _code("intake", "Schema and grounding check")
    listed = re.search(r"const INSTRUCTION_PATTERNS = (\[.*?\]);", js, re.S)
    assert listed is not None
    assert json.loads(listed.group(1)) == list(INSTRUCTION_PATTERNS)


def test_runtime_vars_carry_the_rule_settings() -> None:
    s = Settings(approver_user_ids=frozenset({"22", "11"}))
    assert rule_vars(s) == {
        "AUTO_APPROVE_THRESHOLD": "1000", "AUTO_APPROVE_THRESHOLDS": "VND=25000000",
        "AMOUNT_TOLERANCE": "0.02", "MAX_INVOICE_AGE_DAYS": "365",
        "INVOICE_TIMEZONE": "Asia/Bangkok", "APPROVER_USER_IDS": "11,22"}


def test_approval_buttons_carry_the_n8n_callback_prefix() -> None:
    card = next(n for n in BY_KEY["intake"]["nodes"] if n["name"] == "Send approval card")
    buttons = card["parameters"]["inlineKeyboard"]["rows"][0]["row"]["buttons"]
    data = [b["additionalFields"]["callback_data"] for b in buttons]
    assert data == [f"={{{{ '{N8N_CALLBACK_PREFIX}approve:' + $json.approval_id }}}}",
                    f"={{{{ '{N8N_CALLBACK_PREFIX}reject:' + $json.approval_id }}}}"]
    assert "n8n:(approve|reject)" in _code("poller", "Pick n8n decisions")


def test_scrub_export_removes_instance_state() -> None:
    raw = {"id": "W1", "name": "x", "active": True, "nodes": [], "connections": {},
           "shared": [{"project": {"name": "Owner <owner@example.local>"}}],
           "staticData": {"global": {"offset": 5}}, "meta": {"instanceId": "abc"},
           "createdAt": "t", "updatedAt": "t", "versionId": "v"}
    out = scrub_export(raw)
    assert out == {"id": "W1", "name": "x", "active": False, "nodes": [], "connections": {},
                   "meta": None, "versionId": "v"}


class FakeSession:
    """In-memory Sheets values API: enough for tab creation, header writes and backfill."""

    def __init__(self, tabs: dict[str, list[list[str]]]) -> None:
        self.tabs = tabs

    def request(self, method: str, url: str, **kwargs: Any) -> Any:
        path = url.split("/spreadsheets/sheet-id", 1)[1]
        body: Any = {}
        if method == "GET" and path == "":
            body = {"sheets": [{"properties": {"title": t}} for t in self.tabs]}
        elif method == "POST" and path == ":batchUpdate":
            self.tabs[kwargs["json"]["requests"][0]["addSheet"]["properties"]["title"]] = []
        elif path.startswith("/values/"):
            a1 = path.removeprefix("/values/").replace("%21", "!").replace("%3A", ":")
            tab, _, rng = a1.partition("!")
            rows = self.tabs[tab]
            if method == "GET":
                header_only = re.fullmatch(r"[A-Z]+1:[A-Z]+1", rng) is not None
                body = {"values": rows[:1] if header_only else rows}
            else:  # PUT one cell or the header row
                start = re.match(r"([A-Z]+)(\d+)", rng)
                assert start is not None
                col, row = ord(start.group(1)[0]) - ord("A"), int(start.group(2)) - 1
                while len(rows) <= row:
                    rows.append([])
                values = kwargs["json"]["values"][0]
                target = rows[row]
                while len(target) < col + len(values):
                    target.append("")
                target[col:col + len(values)] = values

        class Resp:
            status_code = 200

            def json(self) -> Any:
                return body
        return Resp()


def test_prepare_sheet_adds_tabs_header_and_backfills_code_first_rows() -> None:
    old_header = list(LEDGER_COLUMNS[:-1])
    old_row = ["2026-11-23T09:56:00+00:00", "k1", "1", "Acme"] + [""] * 10 + ["posted"]
    fake = FakeSession({"ledger": [old_header, old_row]})
    result = SheetTabs(fake, "sheet-id").prepare()  # type: ignore[arg-type]
    assert result["ledger_header_changed"] and result["ledger_rows_backfilled"] == 1
    assert fake.tabs["ledger"][0] == list(LEDGER_COLUMNS)
    assert fake.tabs["ledger"][1][-1] == "code-first"
    assert fake.tabs[PROCESSED_TAB][0][0] == "idempotency_key"
    assert fake.tabs[DEAD_LETTER_TAB][0][0] == "failed_at"
    assert fake.tabs[CLAIMS_TAB][0] == ["claim_key", "execution_id", "claimed_at"]
    assert SheetTabs(fake, "sheet-id").prepare()["ledger_rows_backfilled"] == 0  # idempotent


def test_column_letters() -> None:
    assert [column_letter(i) for i in (0, 15, 25, 26)] == ["A", "P", "Z", "AA"]
