"""Assemble the four n8n workflows from native node definitions and the Code sources in
`n8n/code/*.js`, ready for `n8n import:workflow --separate --input n8n/import/`.

The committed artifact is n8n's own export (`n8n/workflows/`); this builder is how the JSON
was authored, and a test keeps the Code nodes in the export identical to `n8n/code/`.
Credentials are referenced by fixed id and name only. Deployment-specific values (sheet id,
chat id, bot token for getUpdates) are read from the n8n process environment at run time.

    python -m invoice_workflow.n8n_support.n8n_workflow_builder [--out n8n/import]
"""

from __future__ import annotations

import argparse
import itertools
import json
import uuid
from pathlib import Path
from typing import Any

from .n8n_setup_cli import CREDENTIALS, REPO_ROOT, WORKFLOW_IDS
from .n8n_sheet_tabs import CLAIMS_TAB, DEAD_LETTER_TAB, LEDGER_TAB, PROCESSED_TAB

CODE_DIR = REPO_ROOT / "n8n" / "code"
NS = uuid.UUID("7d3f8a52-4c1e-4b8e-9a51-2f6c0d1e9b77")
GUARD_URL = "http://127.0.0.1:18431/v1/chat/completions"
INTAKE_PATH = "invoice-intake"
SHEET_ID = "={{ $env.INVOICE_SHEET_ID }}"
CHAT_ID = "={{ $env.TELEGRAM_CHAT_ID }}"

Node = dict[str, Any]


def _cred(key: str) -> dict[str, dict[str, str]]:
    cid, name, ctype = CREDENTIALS[key]
    return {ctype: {"id": cid, "name": name}}


def code_source(name: str) -> str:
    # LF always, so a CRLF checkout on Windows builds the same JSON n8n exported.
    return (CODE_DIR / f"{name}.js").read_text(encoding="utf-8").replace("\r\n", "\n")


class Flow:
    """Collects nodes and connections for one workflow."""

    def __init__(self, key: str, name: str) -> None:
        self.key, self.name = key, name
        self.nodes: list[Node] = []
        self.connections: dict[str, dict[str, list[list[dict[str, Any]]]]] = {}

    def add(self, name: str, ntype: str, version: float, params: dict[str, Any],
            pos: tuple[int, int], **extra: Any) -> str:
        node: Node = {"parameters": params, "id": str(uuid.uuid5(NS, f"{self.key}/{name}")),
                      "name": name, "type": ntype, "typeVersion": version,
                      "position": [pos[0] * 240, pos[1] * 200]}
        node.update(extra)
        self.nodes.append(node)
        return name

    def code(self, name: str, source: str, pos: tuple[int, int], each: bool = False) -> str:
        params: dict[str, Any] = {"jsCode": code_source(source)}
        if each:
            params = {"mode": "runOnceForEachItem", **params}
        return self.add(name, "n8n-nodes-base.code", 2, params, pos)

    def sheet(self, name: str, operation: str, tab: str, pos: tuple[int, int],
              match: str | None = None, retry: bool = True, **extra: Any) -> str:
        """A Google Sheets node. Reads, updates and claim/dead-letter appends retry on
        failure (3 tries); a ledger append does not (`retry=False`): its retry is a later run
        that looks the idempotency key up first, so a write that committed before an error is
        never appended twice."""
        if retry:
            extra = {"retryOnFail": True, "maxTries": 3, "waitBetweenTries": 2000, **extra}
        params: dict[str, Any] = {
            "authentication": "serviceAccount", "operation": operation,
            "documentId": {"__rl": True, "mode": "id", "value": SHEET_ID},
            "sheetName": {"__rl": True, "mode": "name", "value": tab},
        }
        if operation != "read":
            params["columns"] = {"mappingMode": "autoMapInputData", "value": {},
                                 "matchingColumns": [match] if match else [], "schema": []}
            params["options"] = {"cellFormat": "RAW", "handlingExtraData": "error"}
        else:
            params["options"] = {}
        return self.add(name, "n8n-nodes-base.googleSheets", 4.7, params, pos,
                        credentials=_cred("sheets"), **extra)

    def link(self, src: str, dst: str, output: int = 0) -> None:
        outs = self.connections.setdefault(src, {"main": []})["main"]
        while len(outs) <= output:
            outs.append([])
        outs[output].append({"node": dst, "type": "main", "index": 0})

    def chain(self, *names: str) -> None:
        for a, b in itertools.pairwise(names):
            self.link(a, b)

    def document(self, settings: dict[str, Any]) -> dict[str, Any]:
        return {"id": WORKFLOW_IDS[self.key], "name": self.name, "active": False,
                "nodes": self.nodes, "connections": self.connections,
                "settings": {"executionOrder": "v1", "timezone": "Asia/Bangkok", **settings},
                "pinData": {}, "tags": []}


def _if_true(name: str, left: str, flow: Flow, pos: tuple[int, int]) -> str:
    return flow.add(name, "n8n-nodes-base.if", 2.2, {
        "conditions": {
            "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "loose",
                        "version": 2},
            "conditions": [{"id": str(uuid.uuid5(NS, f"{flow.key}/{name}/c")),
                            "leftValue": left, "rightValue": "",
                            "operator": {"type": "boolean", "operation": "true",
                                         "singleValue": True}}],
            "combinator": "and"},
        "options": {}}, pos)


def _switch(name: str, field: str, values: list[str], flow: Flow, pos: tuple[int, int]) -> str:
    rules = [{"conditions": {
        "options": {"caseSensitive": True, "leftValue": "", "typeValidation": "strict",
                    "version": 2},
        "conditions": [{"id": str(uuid.uuid5(NS, f"{flow.key}/{name}/{v}")),
                        "leftValue": f"={{{{ $json.{field} }}}}", "rightValue": v,
                        "operator": {"type": "string", "operation": "equals"}}],
        "combinator": "and"}, "renameOutput": True, "outputKey": v} for v in values]
    return flow.add(name, "n8n-nodes-base.switch", 3.2,
                    {"rules": {"values": rules}, "options": {}}, pos)


def intake_workflow() -> dict[str, Any]:
    f = Flow("intake", "Invoice intake (n8n)")
    f.add("Email webhook", "n8n-nodes-base.webhook", 2, {
        "httpMethod": "POST", "path": INTAKE_PATH, "authentication": "headerAuth",
        "responseMode": "responseNode", "options": {}}, (0, 1),
        webhookId=str(uuid.uuid5(NS, "intake/webhook")), credentials=_cred("webhook"))
    f.code("Decode email payload", "decode-email-payload", (1, 1))
    _if_true("Payload valid?", "={{ $json.ok }}", f, (2, 1))
    f.add("Reject payload", "n8n-nodes-base.respondToWebhook", 1.1, {
        "respondWith": "json", "responseBody": "={{ { error: $json.error } }}",
        "options": {"responseCode": "={{ $json.status }}"}}, (3, 2))
    f.sheet("Read deliveries", "read", PROCESSED_TAB, (3, 1),
            alwaysOutputData=True, executeOnce=True)
    f.code("Check delivery", "check-delivery", (4, 1))
    _if_true("Has new delivery?", "={{ $json.claimed !== false }}", f, (5, 1))
    f.code("Delivery claim row", "claim-row", (6, 0), each=True)
    f.sheet("Append claims", "append", CLAIMS_TAB, (7, 0))
    f.sheet("Read claims", "read", CLAIMS_TAB, (8, 0), alwaysOutputData=True, executeOnce=True)
    f.code("Confirm claim", "confirm-delivery-claim", (9, 0))
    _if_true("Claimed?", "={{ $json.claimed !== false }}", f, (10, 0))
    f.add("Extract PDF text", "n8n-nodes-base.extractFromFile", 1,
          {"operation": "pdf", "binaryPropertyName": "data", "options": {}}, (11, 0))
    f.code("Claim row", "claim-delivery-row", (12, 0), each=True)
    f.sheet("Claim delivery", "appendOrUpdate", PROCESSED_TAB, (13, 0), match="idempotency_key")
    # Answered only after the claim is recorded: if n8n stops after this, the delivery is in
    # n8n_processed as `received`, and a re-send reopens it once that row is stale.
    f.add("Acknowledge delivery", "n8n-nodes-base.respondToWebhook", 1.1, {
        "respondWith": "json",
        "responseBody": "={{ $json.ack || $('Confirm claim').first().json.ack }}",
        "options": {"responseCode": 202}}, (14, 1))
    _if_true("Proceed?", "={{ $json.status === 'received' }}", f, (15, 1))
    f.code("Build LLM request", "build-llm-request", (0, 4), each=True)
    f.add("Guard chat completion", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": GUARD_URL, "authentication": "genericCredentialType",
        "genericAuthType": "httpHeaderAuth", "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.request) }}", "options": {"timeout": 120000}},
        (1, 4), credentials=_cred("guard"), retryOnFail=True, maxTries=3,
        waitBetweenTries=3000)
    f.code("Schema and grounding check", "schema-and-grounding-check", (2, 4), each=True)
    f.sheet("Read ledger", "read", LEDGER_TAB, (3, 4), alwaysOutputData=True,
            executeOnce=True)
    f.add("Restore extractions", "n8n-nodes-base.code", 2, {"jsCode": (
        "// Continue with the checked extractions (Read ledger replaced the items).\n"
        "return $('Schema and grounding check').all();\n")}, (4, 4))
    f.code("Validate and route", "validate-and-route", (5, 4))
    _switch("Route", "route", ["auto_approve", "needs_approval", "already_in_ledger"], f,
            (6, 4))
    f.add("Ledger row", "n8n-nodes-base.code", 2, {
        "mode": "runOnceForEachItem", "jsCode": "return { json: $json.ledger_row };\n"},
        (7, 3))
    f.sheet("Append ledger row", "append", LEDGER_TAB, (8, 3), retry=False)
    f.add("Send approval card", "n8n-nodes-base.telegram", 1.2, {
        "chatId": CHAT_ID, "text": "={{ $json.card_text }}", "replyMarkup": "inlineKeyboard",
        "inlineKeyboard": {"rows": [{"row": {"buttons": [
            {"text": "Approve",
             "additionalFields": {"callback_data": "={{ 'n8n:approve:' + $json.approval_id }}"}},
            {"text": "Reject",
             "additionalFields": {"callback_data": "={{ 'n8n:reject:' + $json.approval_id }}"}},
        ]}}]},
        "additionalFields": {"appendAttribution": False, "parse_mode": "HTML"}}, (7, 4),
        credentials=_cred("telegram"), retryOnFail=True, maxTries=3, waitBetweenTries=2000)
    f.code("Outcome row", "outcome-row", (9, 4), each=True)
    f.sheet("Record outcome", "update", PROCESSED_TAB, (10, 4), match="idempotency_key")

    f.chain("Email webhook", "Decode email payload", "Payload valid?", "Read deliveries",
            "Check delivery", "Has new delivery?", "Delivery claim row", "Append claims",
            "Read claims", "Confirm claim", "Claimed?", "Extract PDF text", "Claim row",
            "Claim delivery", "Acknowledge delivery", "Proceed?", "Build LLM request",
            "Guard chat completion", "Schema and grounding check", "Read ledger",
            "Restore extractions", "Validate and route", "Route")
    f.link("Payload valid?", "Reject payload", 1)
    f.link("Has new delivery?", "Acknowledge delivery", 1)  # every delivery is a duplicate
    f.link("Claimed?", "Acknowledge delivery", 1)  # another execution won every claim
    f.link("Route", "Ledger row", 0)
    f.link("Route", "Send approval card", 1)
    f.link("Route", "Outcome row", 2)
    f.chain("Ledger row", "Append ledger row", "Outcome row")
    f.chain("Send approval card", "Outcome row", "Record outcome")
    # Successful runs are not stored: their data holds the webhook's X-Webhook-Token header
    # and the PDF. Failed runs are (for the dead-letter trail), and are pruned after 7 days.
    return f.document({"errorWorkflow": WORKFLOW_IDS["errors"],
                       "saveDataSuccessExecution": "none", "saveManualExecutions": True})


def poller_workflow() -> dict[str, Any]:
    f = Flow("poller", "Invoice approval poller (n8n)")
    f.add("Every 20 seconds", "n8n-nodes-base.scheduleTrigger", 1.2,
          {"rule": {"interval": [{"field": "seconds", "secondsInterval": 20}]}}, (0, 1))
    f.add("Poll settings", "n8n-nodes-base.set", 3.4, {"assignments": {"assignments": [
        {"id": str(uuid.uuid5(NS, "poller/chat")), "name": "chat_id", "value": CHAT_ID,
         "type": "string"},
        {"id": str(uuid.uuid5(NS, "poller/approvers")), "name": "approver_user_ids",
         "value": "={{ $env.APPROVER_USER_IDS || '' }}", "type": "string"}]},
        "options": {}}, (1, 1))
    f.code("Poll state", "poll-state", (2, 1))
    f.add("Get updates", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST",
        # The Telegram node has no getUpdates operation; the token comes from the process env.
        "url": "=https://api.telegram.org/bot{{ $env.TELEGRAM_BOT_TOKEN }}/getUpdates",
        "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.request) }}",
        "options": {"timeout": 15000, "response": {"response": {"neverError": True}}}},
        (3, 1), onError="continueRegularOutput")
    f.code("Pick n8n decisions", "pick-n8n-decisions", (4, 1))
    f.sheet("Read deliveries", "read", PROCESSED_TAB, (5, 1), alwaysOutputData=True,
            executeOnce=True)
    f.sheet("Read ledger", "read", LEDGER_TAB, (6, 1), alwaysOutputData=True,
            executeOnce=True)
    f.code("Apply decision", "apply-decision", (7, 1))
    f.code("Decision claim row", "claim-row", (8, 1), each=True)
    f.sheet("Append decision claims", "append", CLAIMS_TAB, (9, 1))
    f.sheet("Read decision claims", "read", CLAIMS_TAB, (10, 1), alwaysOutputData=True,
            executeOnce=True)
    f.code("Confirm decision", "confirm-decision-claim", (11, 1))
    _switch("Action", "action", ["write", "record", "reply"], f, (12, 1))
    f.add("Decided ledger row", "n8n-nodes-base.code", 2, {
        "mode": "runOnceForEachItem", "jsCode": "return { json: $json.ledger_row };\n"},
        (13, 0))
    f.sheet("Append decided row", "append", LEDGER_TAB, (14, 0), retry=False)
    f.code("Decision outcome row", "decision-outcome-row", (15, 1), each=True)
    f.sheet("Record decision", "update", PROCESSED_TAB, (16, 1), match="idempotency_key")
    f.code("Card reply", "card-reply", (17, 2), each=True)
    f.code("Save poll state", "save-poll-state", (18, 2))
    f.add("Answer button", "n8n-nodes-base.telegram", 1.2, {
        "resource": "callback", "operation": "answerQuery", "queryId": "={{ $json.query_id }}",
        "additionalFields": {"text": "={{ $json.toast }}"}}, (19, 2),
        credentials=_cred("telegram"), onError="continueRegularOutput")
    f.add("Close card", "n8n-nodes-base.telegram", 1.2, {
        "resource": "message", "operation": "editMessageText", "messageType": "message",
        "chatId": CHAT_ID, "messageId": "={{ $('Card reply').item.json.message_id }}",
        "text": "={{ $('Card reply').item.json.card_text }}", "additionalFields": {}},
        (20, 2), credentials=_cred("telegram"), onError="continueRegularOutput")

    f.chain("Every 20 seconds", "Poll settings", "Poll state", "Get updates",
            "Pick n8n decisions", "Read deliveries", "Read ledger", "Apply decision",
            "Decision claim row", "Append decision claims", "Read decision claims",
            "Confirm decision", "Action")
    # A `defer` item (another run holds the claim) matches no output and is not committed.
    f.link("Action", "Decided ledger row", 0)
    f.link("Action", "Decision outcome row", 1)
    f.link("Action", "Card reply", 2)
    f.chain("Decided ledger row", "Append decided row", "Decision outcome row",
            "Record decision", "Card reply", "Save poll state", "Answer button", "Close card")
    # Idle ticks are not stored; errors are, and go to the error workflow.
    return f.document({"errorWorkflow": WORKFLOW_IDS["errors"],
                       "saveDataSuccessExecution": "none", "saveManualExecutions": True})


def error_workflow() -> dict[str, Any]:
    f = Flow("errors", "Invoice error handler (n8n)")
    f.add("On workflow error", "n8n-nodes-base.errorTrigger", 1, {}, (0, 1))
    f.sheet("Read deliveries", "read", PROCESSED_TAB, (1, 1), alwaysOutputData=True,
            executeOnce=True)
    f.code("Dead-letter record", "dead-letter-record", (2, 1))
    f.add("Dead-letter row", "n8n-nodes-base.code", 2, {
        "mode": "runOnceForEachItem", "jsCode": "return { json: $json.dead_letter };\n"},
        (3, 0))
    f.sheet("Append dead letter", "append", DEAD_LETTER_TAB, (4, 0))
    _if_true("Delivery claimed?", "={{ $json.delivery_update !== null }}", f, (3, 2))
    f.add("Delivery dead-letter row", "n8n-nodes-base.code", 2, {
        "mode": "runOnceForEachItem", "jsCode": "return { json: $json.delivery_update };\n"},
        (4, 2))
    f.sheet("Mark delivery dead-lettered", "update", PROCESSED_TAB, (5, 2),
            match="idempotency_key")
    f.chain("On workflow error", "Read deliveries", "Dead-letter record", "Dead-letter row",
            "Append dead letter")
    f.link("Dead-letter record", "Delivery claimed?")
    f.chain("Delivery claimed?", "Delivery dead-letter row", "Mark delivery dead-lettered")
    return f.document({"saveDataSuccessExecution": "all"})


def folder_workflow() -> dict[str, Any]:
    f = Flow("folder", "Invoice folder intake (n8n)")
    f.add("New PDF in inbox", "n8n-nodes-base.localFileTrigger", 1, {
        "triggerOn": "folder", "path": "={{ $env.N8N_USER_FOLDER }}/files/invoice-inbox",
        "events": ["add"],
        "options": {"awaitWriteFinish": True, "depth": 0}},
        (0, 1))
    f.add("Read PDF", "n8n-nodes-base.readWriteFile", 1,
          {"operation": "read", "fileSelector": "={{ $json.path }}", "options": {}}, (1, 1))
    f.code("Folder delivery", "folder-delivery", (2, 1))
    f.add("Post to intake webhook", "n8n-nodes-base.httpRequest", 4.2, {
        "method": "POST", "url": f"http://127.0.0.1:5678/webhook/{INTAKE_PATH}",
        "authentication": "genericCredentialType", "genericAuthType": "httpHeaderAuth",
        "sendBody": True, "specifyBody": "json",
        "jsonBody": "={{ JSON.stringify($json.payload) }}", "options": {"timeout": 30000}},
        (3, 1), credentials=_cred("webhook"))
    f.chain("New PDF in inbox", "Read PDF", "Folder delivery", "Post to intake webhook")
    return f.document({"errorWorkflow": WORKFLOW_IDS["errors"],
                       "saveDataSuccessExecution": "all"})


def build_all() -> dict[str, dict[str, Any]]:
    return {"intake": intake_workflow(), "poller": poller_workflow(),
            "errors": error_workflow(), "folder": folder_workflow()}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="n8n-workflow-builder")
    ap.add_argument("--out", type=Path, default=REPO_ROOT / "n8n" / "import")
    args = ap.parse_args(argv)
    args.out.mkdir(parents=True, exist_ok=True)
    for doc in build_all().values():
        path = args.out / f"{doc['id']}.json"
        path.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n", encoding="utf-8",
                        newline="\n")
        print(f"wrote {path}")


if __name__ == "__main__":
    main()
