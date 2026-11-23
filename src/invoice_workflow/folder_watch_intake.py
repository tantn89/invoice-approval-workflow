"""Folder-watch intake adapter: every PDF dropped in a folder becomes one delivery.

The message id is `folder:<file name>`, so re-dropping the same file (same bytes) is a no-op.
Handled files move to `processed/`; files that are not PDFs move to `rejected/`.
"""

from __future__ import annotations

import logging
import shutil
import time
from pathlib import Path

from .invoice_pipeline import InvoicePipeline
from .pdf_text_extraction import looks_like_pdf

log = logging.getLogger(__name__)


def _move(path: Path, folder: str) -> None:
    target_dir = path.parent / folder
    target_dir.mkdir(exist_ok=True)
    target = target_dir / path.name
    if target.exists():  # keep both copies; the DB already tells them apart
        target = target_dir / f"{path.stem}-{time.time_ns()}{path.suffix}"
    shutil.move(str(path), target)


def scan_folder_once(inbox: Path, pipeline: InvoicePipeline, max_bytes: int) -> list[int]:
    """Ingest and process every PDF in `inbox`; returns the invoice ids it touched."""
    ids: list[int] = []
    for path in sorted(inbox.glob("*")):
        if not path.is_file() or path.name.startswith("."):
            continue
        data = path.read_bytes()
        if len(data) > max_bytes or not looks_like_pdf(data):
            log.warning("skipping %s: not a PDF or too large", path.name)
            _move(path, "rejected")
            continue
        rec, created = pipeline.ingest(f"folder:{path.name}", "", path.name, data,
                                       actor="folder-watch")
        final = pipeline.process(rec.id) if created else rec
        log.info("%s -> invoice %s (%s%s)", path.name, rec.id, final.status.value,
                 "" if created else ", duplicate")
        _move(path, "processed")
        ids.append(rec.id)
    return ids


def watch_folder(inbox: Path, pipeline: InvoicePipeline, max_bytes: int,
                 interval_seconds: float = 5.0) -> None:
    inbox.mkdir(parents=True, exist_ok=True)
    log.info("watching %s every %.0fs", inbox, interval_seconds)
    while True:
        scan_folder_once(inbox, pipeline, max_bytes)
        time.sleep(interval_seconds)
