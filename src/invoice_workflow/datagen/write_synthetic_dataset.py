"""Write the planned invoices as PDFs plus `ground-truth.json` (the manifest) to a folder."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

from .invoice_pdf_layouts import render_invoice_pdf
from .seeded_dataset_plan import DEFAULT_AS_OF, DEFAULT_SEED, DatasetPlan, build_dataset

MANIFEST_NAME = "ground-truth.json"


def manifest(plan: DatasetPlan, pdf_sha256: dict[str, str]) -> dict[str, Any]:
    return {
        "generator": "invoice_workflow.datagen", "seed": plan.seed,
        "as_of": plan.as_of.isoformat(),
        "thresholds": {c: str(v) for c, v in plan.thresholds.items()},
        "invoices": [{**s.ground_truth(), "pdf_sha256": pdf_sha256[s.doc_id]}
                     for s in plan.invoices],
    }


def write_dataset(out_dir: Path, seed: int = DEFAULT_SEED, as_of: date = DEFAULT_AS_OF,
                  default_threshold: Decimal = Decimal(1000),
                  currency_thresholds: dict[str, Decimal] | None = None) -> dict[str, Any]:
    """Generate every PDF and the manifest; returns the manifest. Overwrites same names."""
    plan = build_dataset(seed, as_of, default_threshold, currency_thresholds)
    out_dir.mkdir(parents=True, exist_ok=True)
    hashes: dict[str, str] = {}
    for spec in plan.invoices:
        data = render_invoice_pdf(spec)
        (out_dir / spec.filename).write_bytes(data)
        hashes[spec.doc_id] = hashlib.sha256(data).hexdigest()
    doc = manifest(plan, hashes)
    (out_dir / MANIFEST_NAME).write_text(json.dumps(doc, indent=2, ensure_ascii=False) + "\n",
                                         encoding="utf-8", newline="\n")  # same bytes on any OS
    return doc


def load_manifest(dataset_dir: Path) -> dict[str, Any]:
    path = dataset_dir / MANIFEST_NAME
    if not path.is_file():
        raise FileNotFoundError(f"{path} not found; run `invoice-eval generate` first")
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data.get("invoices"), list):
        raise ValueError(f"{path} has no invoice list")
    return data
