"""`invoice-workflow` command line: serve, watch a folder, resume, approvals, inspection."""

from __future__ import annotations

import argparse
import ipaddress
import json
import logging
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path

from .adapter_smoke_check import check_sheets, check_telegram
from .adapters.ports import ApprovalDecision, Approver, DecisionHandler
from .app_wiring import AppContext, build_app
from .approval_decisions import apply_decision
from .folder_watch_intake import scan_folder_once, watch_folder
from .retry_policy import TransientError
from .settings import SettingsError, load_settings

log = logging.getLogger("invoice_workflow")


def _loop(name: str, fn: Callable[[], object], idle_seconds: float) -> None:
    """Run `fn` forever; sleep `idle_seconds` between runs and after an error."""
    while True:
        try:
            fn()
        except Exception as exc:  # keep the worker alive; adapters never put secrets in errors
            log.error("%s loop error: %s: %s", name, type(exc).__name__, exc)
            time.sleep(5)
        time.sleep(idle_seconds)


def start_workers(ctx: AppContext, resume_every: float = 30) -> None:
    """Background threads: resume runnable/failed invoices, long-poll approval callbacks."""
    def poll() -> None:
        ctx.approver.poll_decisions(lambda d: apply_decision(ctx.pipeline, d), 30)
        if not ctx.settings.telegram_enabled:
            time.sleep(5)  # the fake approver returns at once
    threading.Thread(target=_loop, args=("resume", ctx.pipeline.resume_all, resume_every),
                     daemon=True).start()
    threading.Thread(target=_loop, args=("approvals", poll, 0), daemon=True).start()


POLL_RETRY_SECONDS = 5.0


def poll_approvals(approver: Approver, handle: DecisionHandler, once: bool,
                   sleep: Callable[[float], None] = time.sleep) -> None:
    """`poll-approvals`: apply button presses. Without `once` it runs until stopped, and a
    transient error (network, 429/5xx, or a 409 when another poller's getUpdates overlaps
    this one) is logged and polled again after a pause, as the `serve` worker does. Nothing
    is confirmed by a failed call, so no press is lost."""
    while True:
        try:
            n = approver.poll_decisions(handle, 30)
        except TransientError as exc:
            if once:
                raise
            log.warning("poll-approvals: %s; polling again in %.0f s", exc, POLL_RETRY_SECONDS)
            sleep(POLL_RETRY_SECONDS)
            continue
        print(f"applied {n} decision(s)")
        if once:
            return


def cmd_serve(ctx: AppContext, host: str, port: int) -> None:
    import uvicorn

    from .webhook_api import create_app

    if host != "localhost" and not ipaddress.ip_address(host).is_loopback:
        sys.exit("refusing to bind a non-loopback address")
    if not ctx.settings.webhook_token:
        # Loopback is not a boundary on a shared machine or behind a local proxy.
        sys.exit("refusing to serve without WEBHOOK_TOKEN: set it in the environment or app.env")
    start_workers(ctx)
    uvicorn.run(create_app(ctx), host=host, port=port, log_level="info")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="invoice-workflow")
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("serve", help="webhook API + background workers (loopback only)")
    s.add_argument("--host", default="127.0.0.1")
    s.add_argument("--port", type=int, default=8765)
    w = sub.add_parser("watch-folder", help="ingest PDFs dropped into a folder")
    w.add_argument("inbox", type=Path)
    w.add_argument("--once", action="store_true")
    w.add_argument("--interval", type=float, default=5.0)
    sub.add_parser("resume", help="run every runnable or due failed invoice once")
    p = sub.add_parser("poll-approvals",
                       help="apply approval callbacks (an uncollected press expires, about 150 s"
                            " per the Bot API server source)")
    p.add_argument("--once", action="store_true")
    ra = sub.add_parser("resend-approval", help="send a fresh approval card for a waiting invoice")
    ra.add_argument("invoice_id", type=int)
    d = sub.add_parser("decide", help="approve/reject manually (fake approver mode)")
    d.add_argument("invoice_id", type=int)
    d.add_argument("decision", choices=["approve", "reject"])
    d.add_argument("--actor", default="cli")
    sh = sub.add_parser("show", help="print an invoice and its audit trail")
    sh.add_argument("invoice_id", type=int)
    c = sub.add_parser("check-adapters", help="live TEST check of Sheets and Telegram")
    c.add_argument("--only", choices=["sheets", "telegram"])
    args = ap.parse_args(argv)

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    try:
        settings = load_settings()
    except SettingsError as exc:
        sys.exit(f"config error: {exc}")
    ctx = build_app(settings)
    log.info("config: %s", settings.describe())

    if args.cmd == "serve":
        cmd_serve(ctx, args.host, args.port)
    elif args.cmd == "watch-folder":
        if args.once:
            print(scan_folder_once(args.inbox, ctx.pipeline, settings.max_attachment_bytes))
        else:
            watch_folder(args.inbox, ctx.pipeline, settings.max_attachment_bytes, args.interval)
    elif args.cmd == "resume":
        for rec in ctx.pipeline.resume_all():
            print(f"invoice {rec.id}: {rec.status.value}")
    elif args.cmd == "poll-approvals":
        try:
            poll_approvals(ctx.approver, lambda dec: apply_decision(ctx.pipeline, dec), args.once)
        except TransientError as exc:
            sys.exit(f"poll-approvals: {exc}")
    elif args.cmd == "resend-approval":
        try:
            rec = ctx.pipeline.resend_approval(args.invoice_id, "cli")
        except (KeyError, ValueError) as exc:
            sys.exit(f"resend-approval: {exc}")
        print(f"invoice {rec.id}: new approval card sent ({rec.approval_ref})")
    elif args.cmd == "decide":
        print(apply_decision(ctx.pipeline, ApprovalDecision(
            args.invoice_id, args.decision == "approve", f"cli:{args.actor}")))
    elif args.cmd == "show":
        rec = ctx.store.get(args.invoice_id)
        print(json.dumps({"id": rec.id, "status": rec.status.value, "last_error": rec.last_error,
                          "decision": rec.decision_json, "ledger_ref": rec.ledger_ref,
                          "audit": ctx.store.audit_entries(rec.id)}, indent=2, default=str))
    elif args.cmd == "check-adapters":
        if args.only in (None, "sheets"):
            print(check_sheets(settings))
        if args.only in (None, "telegram"):
            print(check_telegram(settings, ctx.store))


if __name__ == "__main__":
    main()
