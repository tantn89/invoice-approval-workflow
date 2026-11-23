"""`invoice-eval`: generate the dataset, run the measured passes, re-summarize, live demo.

    invoice-eval generate [--out dataset] [--seed 20261123]
    invoice-eval run [--dataset dataset] [--results results] [--passes 2] [--run-id ID]
    invoice-eval summarize results/<run-id>        # offline, from the saved outcomes
    invoice-eval regrade results/<run-id>          # stored extractions, current rules, no LLM
    invoice-eval demo-live [--dataset dataset] [--out results/live-demo.json]
"""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import sys
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from ..datagen.seeded_dataset_plan import DEFAULT_SEED
from ..datagen.write_synthetic_dataset import MANIFEST_NAME, load_manifest, write_dataset
from ..settings import Settings, SettingsError, load_settings
from .eval_metrics import summarize
from .eval_runner import run_pass, write_json
from .eval_summary_markdown import render_summary_markdown

log = logging.getLogger("invoice_workflow.eval")


def _load(path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return data


def summarize_run(run_dir: Path) -> dict[str, Any]:
    """Recompute summary.json and summary.md from ground-truth.json and pass-*.json."""
    manifest = _load(run_dir / MANIFEST_NAME)
    pass_files = sorted(run_dir.glob("pass-*.json"), key=lambda p: int(p.stem.split("-")[1]))
    if not pass_files:
        raise FileNotFoundError(f"no pass-*.json in {run_dir}")
    summary = summarize(manifest, [_load(p) for p in pass_files])
    write_json(run_dir / "summary.json", summary)
    (run_dir / "summary.md").write_text(render_summary_markdown(summary), encoding="utf-8",
                                        newline="\n")
    return summary


def _settings() -> Settings:
    try:
        settings = load_settings()
    except SettingsError as exc:
        sys.exit(f"config error: {exc}")
    return settings


def cmd_run(dataset: Path, results: Path, passes: int, run_id: str | None) -> Path:
    from ..app_wiring import build_llm

    settings = _settings()
    if not settings.llm_api_token:
        sys.exit("LLM token not configured (LLM_API_TOKEN or LLM_API_TOKEN_FILE)")
    manifest = load_manifest(dataset)
    run_id = run_id or datetime.now(ZoneInfo(settings.timezone)).strftime("%Y%m%d-%H%M")
    run_dir = results / run_id
    if any(run_dir.glob("pass-*.json")):
        sys.exit(f"{run_dir} already has results; pick another --run-id")
    run_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(dataset / MANIFEST_NAME, run_dir / MANIFEST_NAME)
    log.info("config: %s", settings.describe())
    for n in range(1, passes + 1):
        record = run_pass(dataset, manifest, settings, build_llm(settings), n)
        write_json(run_dir / f"pass-{n}.json", record)
    summarize_run(run_dir)
    return run_dir


def cmd_demo_live(dataset: Path, out: Path) -> None:
    from ..app_wiring import build_app
    from .live_demo_run import run_live_demo

    settings = _settings()
    ctx = build_app(settings)
    log.info("config: %s", settings.describe())
    try:
        result = run_live_demo(ctx, dataset, load_manifest(dataset))
    except RuntimeError as exc:
        sys.exit(str(exc))
    result["run_at"] = datetime.now(ZoneInfo(settings.timezone)).isoformat(timespec="seconds")
    write_json(out, result)
    for r in result["invoices"]:
        print(f"{r['role']}: {r['doc_id']} -> invoice #{r['invoice_id']} {r['status']} "
              f"{','.join(r['reason_codes'])} {r['ledger_ref'] or r['approval_card'] or ''}")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="invoice-eval")
    sub = ap.add_subparsers(dest="cmd", required=True)
    g = sub.add_parser("generate", help="write the seeded PDFs and ground-truth.json")
    g.add_argument("--out", type=Path, default=Path("dataset"))
    g.add_argument("--seed", type=int, default=DEFAULT_SEED)
    r = sub.add_parser("run", help="run the passes through the real pipeline (fake ledger)")
    r.add_argument("--dataset", type=Path, default=Path("dataset"))
    r.add_argument("--results", type=Path, default=Path("results"))
    r.add_argument("--passes", type=int, default=2, choices=range(1, 6))
    r.add_argument("--run-id")
    s = sub.add_parser("summarize", help="recompute the summary from saved outcomes (offline)")
    s.add_argument("run_dir", type=Path)
    rg = sub.add_parser("regrade", help="re-grade a run's stored extractions with the current"
                                        " rules (offline, no LLM call)")
    rg.add_argument("run_dir", type=Path)
    rg.add_argument("--dataset", type=Path, default=Path("dataset"))
    rg.add_argument("--out", type=Path)
    d = sub.add_parser("demo-live", help="3 invoices through the real Sheet and Telegram")
    d.add_argument("--dataset", type=Path, default=Path("dataset"))
    d.add_argument("--out", type=Path, default=Path("results/live-demo.json"))
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    if args.cmd == "generate":
        doc = write_dataset(args.out, seed=args.seed)
        print(f"wrote {len(doc['invoices'])} invoices to {args.out}")
    elif args.cmd == "run":
        print(f"results in {cmd_run(args.dataset, args.results, args.passes, args.run_id)}")
    elif args.cmd == "summarize":
        summarize_run(args.run_dir)
        print(f"wrote {args.run_dir / 'summary.json'} and summary.md")
    elif args.cmd == "regrade":
        from .eval_offline_regrade import regrade_run

        out = args.out or args.run_dir.with_name(args.run_dir.name + "-regraded")
        regrade_run(args.run_dir, args.dataset, out, _settings())
        summarize_run(out)
        print(f"wrote re-graded passes and the summary to {out}")
    elif args.cmd == "demo-live":
        cmd_demo_live(args.dataset, args.out)


if __name__ == "__main__":
    main()
