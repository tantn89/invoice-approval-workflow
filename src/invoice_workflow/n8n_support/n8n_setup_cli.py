"""`invoice-n8n`: set up the loopback n8n instance from the app's own settings.

    invoice-n8n write-runtime-vars   # ~/.config/invoice-workflow/n8n-runtime.vars (600):
                                     # bot token, chat id, sheet id and the rule settings
    invoice-n8n prepare-sheet        # ledger header (A..P), n8n_processed, n8n_dead_letter
    invoice-n8n bootstrap-owner      # owner account + API key; JSON on stdout for the vault
    invoice-n8n import-credentials   # guard, Telegram, Sheets, webhook token -> n8n (encrypted)
    invoice-n8n import-workflows     # build + import + activate, keeping the poller offset
    invoice-n8n activate             # activate the exported workflows via the public API
    invoice-n8n export               # n8n export:workflow -> n8n/workflows/, instance state removed
    invoice-n8n live-run             # seeded invoices through the live instance (n8n_live_run)

Secret values are read with `load_settings()` (app.env, 600 enforced) and handed to n8n only
through a 600 temp file that is deleted right after `n8n import:credentials`, or through the
REST API. Nothing here prints a secret, except `bootstrap-owner`, whose stdout is meant to be
captured straight into the Windows vault (see n8n/README.md).
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path
from typing import Any

import httpx

from ..settings import Settings, SettingsError, check_private_file, load_settings

CONFIG_DIR = Path("~/.config/invoice-workflow").expanduser()
RUNTIME_VARS_FILE = CONFIG_DIR / "n8n-runtime.vars"
WEBHOOK_TOKEN_FILE = CONFIG_DIR / "n8n-webhook-token"
API_KEY_FILE = CONFIG_DIR / "n8n-api-key"
N8N_URL = "http://127.0.0.1:5678"
OWNER_EMAIL = "owner@invoice-demo.local"
REPO_ROOT = Path(__file__).resolve().parents[3]
N8N_CLI = REPO_ROOT / "n8n" / "deploy" / "n8n-cli.sh"

# Fixed ids, so the committed workflow JSON references credentials and workflows by id.
CREDENTIALS = {
    "guard": ("InvGuardBearer01", "Invoice guard bearer token", "httpHeaderAuth"),
    "telegram": ("InvTelegramBot01", "Invoice Telegram bot", "telegramApi"),
    "sheets": ("InvSheetsSvcAcc1", "Invoice Sheets service account", "googleApi"),
    "webhook": ("InvWebhookToken1", "Invoice webhook token", "httpHeaderAuth"),
}
WORKFLOW_IDS = {
    "intake": "InvoiceIntake001",
    "poller": "InvoicePoller001",
    "errors": "InvoiceErrors001",
    "folder": "InvoiceFolder001",
}


def write_private(path: Path, text: str) -> None:
    """Create or replace a chmod 600 file without a world-readable window."""
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    os.replace(tmp, path)


def read_private(path: Path) -> str:
    check_private_file(path)
    return path.read_text(encoding="utf-8").strip()


def _settings() -> Settings:
    try:
        return load_settings()
    except SettingsError as exc:
        sys.exit(f"config error: {exc}")


def _require(value: str | None, name: str) -> str:
    if not value:
        sys.exit(f"{name} is not configured in app.env")
    if any(c in value for c in "\"\n\r\\"):
        sys.exit(f"{name} has characters an environment file cannot hold")
    return value


def rule_vars(s: Settings) -> dict[str, str]:
    """The validation and approval settings the n8n Code nodes read from `$env`, taken from
    the same settings loader as the Python build, so both builds apply the same rules."""
    thresholds = ",".join(f"{code}={amount}" for code, amount
                          in sorted(s.currency_thresholds.items()))
    return {
        "AUTO_APPROVE_THRESHOLD": str(s.auto_approve_threshold),
        "AUTO_APPROVE_THRESHOLDS": thresholds,
        "AMOUNT_TOLERANCE": str(s.amount_tolerance),
        "MAX_INVOICE_AGE_DAYS": str(s.max_invoice_age_days),
        "INVOICE_TIMEZONE": s.timezone,
        "APPROVER_USER_IDS": ",".join(sorted(s.approver_user_ids)),
    }


def cmd_write_runtime_vars(s: Settings) -> None:
    values = {
        "TELEGRAM_BOT_TOKEN": _require(s.telegram_bot_token, "TELEGRAM_BOT_TOKEN"),
        "TELEGRAM_CHAT_ID": _require(s.telegram_chat_id, "TELEGRAM_CHAT_ID"),
        "INVOICE_SHEET_ID": _require(s.google_sheet_id, "GOOGLE_SHEET_ID"),
        **{k: _require(v, k) if v else "" for k, v in rule_vars(s).items()},
    }
    write_private(RUNTIME_VARS_FILE, "".join(f'{k}="{v}"\n' for k, v in values.items()))
    print(f"wrote {RUNTIME_VARS_FILE} (600): {', '.join(values)}")


def cmd_prepare_sheet(s: Settings) -> None:
    from ..adapters.google_sheets_ledger import service_account_session
    from .n8n_sheet_tabs import SheetTabs

    if not (s.sheets_enabled and s.google_service_account_file and s.google_sheet_id):
        sys.exit("GOOGLE_SHEET_ID and GOOGLE_SERVICE_ACCOUNT_FILE are required")
    tabs = SheetTabs(service_account_session(s.google_service_account_file), s.google_sheet_id)
    print(json.dumps(tabs.prepare()))


def webhook_token() -> str:
    if WEBHOOK_TOKEN_FILE.is_file():
        return read_private(WEBHOOK_TOKEN_FILE)
    token = secrets.token_urlsafe(32)
    write_private(WEBHOOK_TOKEN_FILE, token + "\n")
    return token


def credential_documents(s: Settings) -> list[dict[str, Any]]:
    """The four n8n credentials in `n8n import:credentials` format (plain `data`; n8n
    encrypts it with the instance key on import)."""
    sa_file = s.google_service_account_file
    if sa_file is None or not sa_file.is_file():
        sys.exit("GOOGLE_SERVICE_ACCOUNT_FILE is missing")
    check_private_file(sa_file)
    sa = json.loads(sa_file.read_text(encoding="utf-8"))
    data: dict[str, dict[str, Any]] = {
        "guard": {"name": "Authorization",
                  "value": f"Bearer {_require(s.llm_api_token, 'guard token')}"},
        "telegram": {"accessToken": _require(s.telegram_bot_token, "TELEGRAM_BOT_TOKEN"),
                     "baseUrl": "https://api.telegram.org"},
        "sheets": {"email": sa["client_email"], "privateKey": sa["private_key"],
                   "inpersonate": False, "httpNode": False},
        "webhook": {"name": "X-Webhook-Token", "value": webhook_token()},
    }
    return [{"id": cid, "name": name, "type": ctype, "data": data[key]}
            for key, (cid, name, ctype) in CREDENTIALS.items()]


def run_n8n_cli(*args: str) -> str:
    proc = subprocess.run([str(N8N_CLI), *args], capture_output=True, text=True,  # noqa: S603
                          timeout=300, check=False)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout)[-800:]
        sys.exit(f"n8n {args[0]} failed ({proc.returncode}): {tail}")
    return proc.stdout


def cmd_import_credentials(s: Settings) -> None:
    docs = credential_documents(s)
    tmp_dir = Path(tempfile.mkdtemp(prefix="n8n-cred-"))  # 0700
    try:
        tmp = tmp_dir / "credentials.json"
        write_private(tmp, json.dumps(docs))
        run_n8n_cli("import:credentials", f"--input={tmp}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    print("imported credentials: " + ", ".join(name for _, name, _ in CREDENTIALS.values()))


class N8nSession:
    """Cookie session against n8n's internal REST API (owner setup and API key only)."""

    def __init__(self, base: str = N8N_URL) -> None:
        self._http = httpx.Client(base_url=base, timeout=30,
                                  headers={"browser-id": str(uuid.uuid4())})

    def post(self, path: str, body: dict[str, Any]) -> Any:
        resp = self._http.post(path, json=body)
        if resp.status_code >= 400:  # n8n error bodies never echo the password
            sys.exit(f"n8n {path}: HTTP {resp.status_code} {resp.text[:300]}")
        return resp.json().get("data")

    def get(self, path: str) -> Any:
        resp = self._http.get(path)
        if resp.status_code >= 400:
            sys.exit(f"n8n {path}: HTTP {resp.status_code} {resp.text[:300]}")
        return resp.json().get("data")


def generate_password() -> str:
    """n8n requires 8-64 characters with a digit and an uppercase letter."""
    return f"Iv{secrets.token_urlsafe(24)}7"


def cmd_bootstrap_owner() -> None:
    if API_KEY_FILE.exists():
        sys.exit(f"{API_KEY_FILE} exists: the owner was already bootstrapped")
    password = generate_password()
    n8n = N8nSession()
    n8n.post("/rest/owner/setup", {"email": OWNER_EMAIL, "firstName": "Invoice",
                                   "lastName": "Owner", "password": password})
    n8n.post("/rest/login", {"emailOrLdapLoginId": OWNER_EMAIL, "password": password})
    scopes = n8n.get("/rest/api-keys/scopes") or []
    created = n8n.post("/rest/api-keys", {"label": "invoice-workflow automation",
                                          "expiresAt": None, "scopes": scopes})
    api_key = created.get("rawApiKey") or created.get("apiKey")
    if not api_key:
        sys.exit("n8n returned no API key")
    write_private(API_KEY_FILE, api_key + "\n")
    # Captured by the caller into the vault; never shown on a terminal.
    sys.stdout.write(json.dumps({"owner_email": OWNER_EMAIL, "owner_password": password,
                                 "api_key": api_key}))


def public_api() -> httpx.Client:
    return httpx.Client(base_url=f"{N8N_URL}/api/v1", timeout=30,
                        headers={"X-N8N-API-KEY": read_private(API_KEY_FILE)})


def cmd_activate() -> None:
    with public_api() as api:
        for key in ("errors", "intake", "poller", "folder"):
            wid = WORKFLOW_IDS[key]
            resp = api.post(f"/workflows/{wid}/activate")
            state = "active" if resp.status_code == 200 and resp.json().get("active") else \
                f"HTTP {resp.status_code} {resp.text[:200]}"
            print(f"{key} ({wid}): {state}")


# Instance state in an n8n export: the owner project (with the owner e-mail), the poller's
# Telegram offset, the instance id and timestamps. None of it belongs in the repository.
VOLATILE_EXPORT_KEYS = ("shared", "staticData", "createdAt", "updatedAt", "versionCounter",
                        "triggerCount", "activeVersionId", "versionMetadata")


def scrub_export(doc: dict[str, Any]) -> dict[str, Any]:
    out = {k: v for k, v in doc.items() if k not in VOLATILE_EXPORT_KEYS}
    meta = {k: v for k, v in (out.get("meta") or {}).items() if k != "instanceId"}
    out["meta"] = meta or None
    out["active"] = False  # activate after import with `invoice-n8n activate`
    return out


def poller_static_data() -> Any:
    """The live poller's static data (Telegram offset and handled ids), read with the n8n
    CLI; None when the workflow does not exist yet."""
    tmp_dir = Path(tempfile.mkdtemp(prefix="n8n-static-"))
    try:
        proc = subprocess.run([str(N8N_CLI), "export:workflow",  # noqa: S603
                               f"--id={WORKFLOW_IDS['poller']}", f"--output={tmp_dir}/p.json"],
                              capture_output=True, text=True, timeout=300, check=False)
        path = tmp_dir / "p.json"
        if proc.returncode != 0 or not path.is_file():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        doc = data[0] if isinstance(data, list) else data
        return doc.get("staticData")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def cmd_import_workflows() -> None:
    """Build the workflows, carry the poller's saved offset over, import and activate. A
    plain import would replace the poller's static data, and the poller would then confirm
    (delete) queued presses of the code-first build from offset 0."""
    from .n8n_workflow_builder import build_all

    with public_api() as api:  # stop the poller first, so its offset cannot move meanwhile
        for wid in WORKFLOW_IDS.values():
            api.post(f"/workflows/{wid}/deactivate")
    static = poller_static_data()
    tmp_dir = Path(tempfile.mkdtemp(prefix="n8n-import-"))
    try:
        for key, doc in build_all().items():
            if key == "poller" and static:
                doc = {**doc, "staticData": static}
            (tmp_dir / f"{doc['id']}.json").write_text(json.dumps(doc), encoding="utf-8")
        run_n8n_cli("import:workflow", "--separate", f"--input={tmp_dir}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)
    offset = static.get("global", {}).get("offset") if isinstance(static, dict) else None
    print(f"imported {len(WORKFLOW_IDS)} workflows; poller offset kept: {offset}")
    cmd_activate()


def cmd_export(out_dir: Path) -> None:
    tmp_dir = Path(tempfile.mkdtemp(prefix="n8n-export-"))
    try:
        run_n8n_cli("export:workflow", "--all", "--separate", f"--output={tmp_dir}/")
        out_dir.mkdir(parents=True, exist_ok=True)
        for src in sorted(tmp_dir.glob("*.json")):
            doc = scrub_export(json.loads(src.read_text(encoding="utf-8")))
            dst = out_dir / f"{doc['id']}.json"
            dst.write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
                           encoding="utf-8", newline="\n")
            print(f"exported {doc['name']} -> {dst}")
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="invoice-n8n")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("write-runtime-vars", "prepare-sheet", "bootstrap-owner",
                 "import-credentials", "import-workflows", "activate"):
        sub.add_parser(name)
    exp = sub.add_parser("export", help="n8n export:workflow, minus instance state")
    exp.add_argument("--out", type=Path, default=REPO_ROOT / "n8n" / "workflows")
    live = sub.add_parser("live-run", help="seeded invoices through the live n8n instance")
    live.add_argument("--dataset", type=Path, default=Path("dataset"))
    live.add_argument("--out", type=Path, default=Path("results/n8n-live.json"))
    live.add_argument("--steps", help="comma-separated 1-based steps of the plan (default: all)")
    args = ap.parse_args(argv)
    if args.cmd == "export":
        cmd_export(args.out)
        return
    if args.cmd == "live-run":
        from .n8n_live_run import run_live

        steps = [int(s) for s in args.steps.split(",")] if args.steps else None
        run_live(args.dataset, args.out, steps)
        return
    if args.cmd == "write-runtime-vars":
        cmd_write_runtime_vars(_settings())
    elif args.cmd == "prepare-sheet":
        cmd_prepare_sheet(_settings())
    elif args.cmd == "bootstrap-owner":
        cmd_bootstrap_owner()
    elif args.cmd == "import-credentials":
        cmd_import_credentials(_settings())
    elif args.cmd == "import-workflows":
        cmd_import_workflows()
    elif args.cmd == "activate":
        cmd_activate()


if __name__ == "__main__":
    main()
