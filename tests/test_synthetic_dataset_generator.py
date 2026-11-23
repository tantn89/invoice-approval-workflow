"""The seeded generator: determinism, composition and ground-truth labels that the real
validation rules agree with."""

from __future__ import annotations

import json
from collections import Counter
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from invoice_workflow.approval_routing import route_invoice
from invoice_workflow.datagen.invoice_spec_and_formatting import format_date, format_number
from invoice_workflow.datagen.seeded_dataset_plan import LAYOUTS, build_dataset
from invoice_workflow.datagen.synthetic_vendors import KNOWN_VENDORS, UNKNOWN_VENDORS
from invoice_workflow.datagen.write_synthetic_dataset import MANIFEST_NAME, write_dataset
from invoice_workflow.evidence_grounding import ground_extraction, normalize_text
from invoice_workflow.invoice_schemas import InvoiceExtraction, normalize_vendor
from invoice_workflow.pdf_text_extraction import extract_pdf_text
from invoice_workflow.retry_policy import PermanentError
from invoice_workflow.validation_rules import (
    ValidationContext,
    compact_tax_id,
    find_instruction_text,
    load_known_vendors,
    validate_invoice,
)

from .conftest import ROOT


@pytest.fixture(scope="module")
def dataset(tmp_path_factory: pytest.TempPathFactory) -> tuple[Path, dict[str, Any]]:
    out = tmp_path_factory.mktemp("dataset")
    return out, write_dataset(out)


def _texts(folder: Path, manifest: dict[str, Any]) -> dict[str, str]:
    out = {}
    for t in manifest["invoices"]:
        if t["variant"] != "scanned":
            out[t["doc_id"]] = extract_pdf_text((folder / t["file"]).read_bytes())
    return out


def test_same_seed_gives_same_ground_truth_and_pdf_text(
        dataset: tuple[Path, dict[str, Any]], tmp_path: Path) -> None:
    first_dir, first = dataset
    second = write_dataset(tmp_path)
    assert json.dumps(first, sort_keys=True) == json.dumps(second, sort_keys=True)
    assert (first_dir / MANIFEST_NAME).read_bytes() == (tmp_path / MANIFEST_NAME).read_bytes()
    assert _texts(first_dir, first) == _texts(tmp_path, second)
    for t in first["invoices"]:  # byte-identical PDFs (fixed creation date, seeded noise)
        assert (first_dir / t["file"]).read_bytes() == (tmp_path / t["file"]).read_bytes()


def test_another_seed_gives_another_dataset() -> None:
    a, b = build_dataset(seed=1), build_dataset(seed=2)
    assert [s.extraction() for s in a.invoices] != [s.extraction() for s in b.invoices]


def test_composition_covers_layouts_currencies_lines_taxes_and_traps(
        dataset: tuple[Path, dict[str, Any]]) -> None:
    folder, manifest = dataset
    inv = manifest["invoices"]
    assert len(inv) == 40
    assert {t["layout"] for t in inv} == set(LAYOUTS)
    assert {t["extraction"]["currency"] for t in inv} == {"USD", "EUR", "GBP", "VND"}
    lines = [len(t["extraction"]["line_items"]) for t in inv]
    assert min(lines) == 1 and max(lines) == 12
    assert "0" in {t["tax_rate_percent"] for t in inv}
    assert len({t["tax_rate_percent"] for t in inv}) >= 5
    assert len({t["date_style"] for t in inv}) >= 5
    assert {t["number_style"] for t in inv} == {"us", "eu", "vn"}
    traps = Counter(trap for t in inv for trap in t["traps"])
    assert traps == {"over_threshold": 4, "line_sum_mismatch": 2, "total_mismatch": 2,
                     "due_before_invoice": 2, "unknown_vendor": 3, "duplicate": 2,
                     "scanned": 1}
    assert Counter(t["variant"] for t in inv) == {"plain": 38, "noisy": 1, "scanned": 1}
    unknown = {t["extraction"]["vendor_name"] for t in inv if not t["vendor_known"]}
    assert unknown == {v.name for v in UNKNOWN_VENDORS}
    assert sum((folder / t["file"]).stat().st_size for t in inv) < 1_000_000


def test_known_vendor_config_matches_the_generator() -> None:
    known = load_known_vendors(ROOT / "config" / "known-vendors.json")
    # Name and tax id: the generator's vendors are the source of truth for the known list.
    assert {normalize_vendor(v.name): compact_tax_id(v.tax_id) for v in KNOWN_VENDORS} == known
    assert not any(normalize_vendor(v.name) in known for v in UNKNOWN_VENDORS)


def test_perfect_extraction_is_fully_grounded_and_validates_to_the_label(
        dataset: tuple[Path, dict[str, Any]]) -> None:
    folder, manifest = dataset
    known = load_known_vendors(ROOT / "config" / "known-vendors.json")
    thresholds = {c: Decimal(v) for c, v in manifest["thresholds"].items()}
    texts = _texts(folder, manifest)
    for t in manifest["invoices"]:
        if t["variant"] == "scanned":
            with pytest.raises(PermanentError, match="no text layer"):
                extract_pdf_text((folder / t["file"]).read_bytes())
            assert t["expected"]["route"] == "dead_letter"
            continue
        ex = InvoiceExtraction.model_validate(t["extraction"])
        grounding = ground_extraction(ex, texts[t["doc_id"]])
        assert all(grounding.values()), (t["doc_id"], [k for k, v in grounding.items() if not v])
        issues = validate_invoice(ex, ValidationContext(
            today=date.fromisoformat(manifest["as_of"]), tolerance=Decimal("0.02"),
            max_age_days=365, known_vendors=known,
            duplicate_sources=("earlier",) if t["duplicate_of"] else (), grounding=grounding,
            instruction_text=tuple(find_instruction_text(normalize_text(texts[t["doc_id"]])))))
        decision = route_invoice(issues, ex.total, thresholds[ex.currency])
        codes = sorted(r.split(":", 1)[0] for r in decision.reasons)
        assert codes == sorted(t["expected"]["reasons"]), t["doc_id"]
        assert decision.route == t["expected"]["route"], t["doc_id"]


def test_duplicates_follow_their_originals(dataset: tuple[Path, dict[str, Any]]) -> None:
    _, manifest = dataset
    order = [t["doc_id"] for t in manifest["invoices"]]
    by_id = {t["doc_id"]: t for t in manifest["invoices"]}
    dups = [t for t in manifest["invoices"] if t["duplicate_of"]]
    assert len(dups) == 2
    for d in dups:
        original = by_id[d["duplicate_of"]]
        assert order.index(original["doc_id"]) < order.index(d["doc_id"])
        assert original["expected"]["route"] == "auto_approve"
        assert d["extraction"] == original["extraction"] and d["layout"] != original["layout"]
    assert by_id[dups[0]["duplicate_of"]]["extraction"]["currency"] == "USD"


@pytest.mark.parametrize(("value", "style", "places", "printed"), [
    (Decimal("1234.5"), "us", 2, "1,234.50"), (Decimal("1234.56"), "eu", 2, "1.234,56"),
    (Decimal("7324560"), "vn", 0, "7.324.560"), (Decimal("0"), "us", 2, "0.00")])
def test_number_formats(value: Decimal, style: str, places: int, printed: str) -> None:
    assert format_number(value, style, places) == printed


def test_slash_dates_are_never_ambiguous() -> None:
    assert format_date(date(2026, 11, 13), "dmy_slash") == "13/11/2026"
    assert format_date(date(2026, 11, 5), "dmy_slash") == "5 November 2026"
