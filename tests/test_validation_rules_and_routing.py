from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Any

import pytest

from invoice_workflow.approval_routing import route_invoice
from invoice_workflow.invoice_schemas import InvoiceExtraction, normalize_vendor
from invoice_workflow.validation_rules import (
    Issue,
    ValidationContext,
    load_known_vendors,
    validate_invoice,
)

from .conftest import ROOT, extraction

KNOWN = load_known_vendors(ROOT / "config" / "known-vendors.json")


def ctx(**kw: Any) -> ValidationContext:
    base: dict[str, Any] = {"today": date(2026, 11, 23), "tolerance": Decimal("0.02"),
                            "max_age_days": 365, "known_vendors": KNOWN,
                            "duplicate_sources": (), "grounding": {"total": True}}
    return ValidationContext(**{**base, **kw})


def codes(ex: dict[str, Any], **kw: Any) -> list[str]:
    return [i.code for i in validate_invoice(InvoiceExtraction.model_validate(ex), ctx(**kw))]


def test_clean_invoice_has_no_issues() -> None:
    assert codes(extraction()) == []


def test_line_sum_must_match_subtotal_within_tolerance() -> None:
    assert codes(extraction(subtotal=841.01, total=899.88)) == []  # within 0.02
    assert "line_sum_mismatch" in codes(extraction(subtotal=850.0, total=908.87))


def test_line_amount_must_equal_qty_times_unit_price() -> None:
    ex = extraction()
    ex["line_items"][0]["amount"] = 700.0
    assert "line_amount_mismatch" in codes(ex)


def test_subtotal_plus_tax_must_equal_total() -> None:
    assert "total_mismatch" in codes(extraction(total=999.87))


@pytest.mark.parametrize(("overrides", "code"), [
    ({"invoice_date": "2026-12-30", "due_date": None}, "future_invoice_date"),
    ({"invoice_date": "2024-01-01", "due_date": None}, "stale_invoice_date"),
    ({"due_date": "2026-11-01"}, "due_before_invoice"),
    ({"due_date": "2028-01-01"}, "due_date_far"),
])
def test_date_sanity(overrides: dict[str, Any], code: str) -> None:
    assert code in codes(extraction(**overrides))


def test_duplicate_and_unknown_vendor() -> None:
    assert codes(extraction(), duplicate_sources=("ledger",)) == ["possible_duplicate"]
    assert codes(extraction(vendor_name="Shady Shell Corp")) == ["unknown_vendor"]


def test_vendor_names_normalize_across_suffixes_and_case() -> None:
    assert normalize_vendor("SIAM CLOUD HOSTING Co., Ltd.") == normalize_vendor(
        "Siam Cloud Hosting")
    assert normalize_vendor("Siam Cloud Hosting") in KNOWN


def test_ungrounded_values_are_reported() -> None:
    assert codes(extraction(), grounding={"total": False, "vendor_name": True}) == [
        "value_not_in_pdf"]


def test_route_auto_approves_only_clean_and_below_threshold() -> None:
    assert route_invoice([], Decimal("999.99"), Decimal("1000")).route == "auto_approve"
    at_limit = route_invoice([], Decimal("1000"), Decimal("1000"))
    assert at_limit.route == "needs_approval"
    assert at_limit.reasons[0].startswith("amount_over_threshold")


def test_route_lists_every_issue_as_a_reason() -> None:
    issues = [Issue("unknown_vendor", "x"), Issue("total_mismatch", "y")]
    decision = route_invoice(issues, Decimal("10"), Decimal("1000"))
    assert decision.route == "needs_approval"
    assert decision.reasons == ["unknown_vendor: x", "total_mismatch: y"]
