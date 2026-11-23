"""Business checks on an extracted invoice. Each rule returns zero or more Issues.

Rules never raise on bad data; they report it, and routing sends the invoice to a human.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel

from .invoice_schemas import InvoiceExtraction, normalize_vendor


@dataclass(frozen=True)
class Issue:
    code: str
    message: str


@dataclass(frozen=True)
class ValidationContext:
    today: date
    tolerance: Decimal
    max_age_days: int
    known_vendors: frozenset[str]  # normalized names
    duplicate_sources: tuple[str, ...]  # e.g. ("ledger",) or ("invoice #12",); empty = unique
    grounding: dict[str, bool]


class KnownVendor(BaseModel):
    name: str
    tax_id: str | None = None


def load_known_vendors(path: Path) -> frozenset[str]:
    """Read `[{"name": ..., "tax_id": ...}, ...]`; a missing file means no vendor is known."""
    if not path.is_file():
        return frozenset()
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{path} must hold a JSON list of vendors")
    return frozenset(normalize_vendor(KnownVendor.model_validate(v).name) for v in raw)


def check_line_sum(ex: InvoiceExtraction, tol: Decimal) -> list[Issue]:
    issues = []
    for i, item in enumerate(ex.line_items):
        expected = item.quantity * item.unit_price
        if abs(expected - item.amount) > tol:
            issues.append(Issue("line_amount_mismatch",
                                f"line {i + 1}: {item.quantity} x {item.unit_price} = "
                                f"{expected:.2f}, invoice says {item.amount}"))
    line_sum = sum((item.amount for item in ex.line_items), Decimal("0"))
    if abs(line_sum - ex.subtotal) > tol:
        issues.append(Issue("line_sum_mismatch",
                            f"line items sum to {line_sum}, subtotal is {ex.subtotal}"))
    return issues


def check_totals(ex: InvoiceExtraction, tol: Decimal) -> list[Issue]:
    issues = []
    if ex.tax < 0 or ex.subtotal < 0 or ex.total <= 0:
        issues.append(Issue("non_positive_amount", "subtotal/tax negative or total not positive"))
    if abs(ex.subtotal + ex.tax - ex.total) > tol:
        issues.append(Issue("total_mismatch",
                            f"subtotal {ex.subtotal} + tax {ex.tax} != total {ex.total}"))
    return issues


def check_dates(ex: InvoiceExtraction, today: date, max_age_days: int) -> list[Issue]:
    issues = []
    if ex.invoice_date > today + timedelta(days=1):
        issues.append(Issue("future_invoice_date", f"invoice date {ex.invoice_date} is ahead"))
    if ex.invoice_date < today - timedelta(days=max_age_days):
        issues.append(Issue("stale_invoice_date",
                            f"invoice date {ex.invoice_date} is older than {max_age_days} days"))
    if ex.due_date is not None:
        if ex.due_date < ex.invoice_date:
            issues.append(Issue("due_before_invoice",
                                f"due date {ex.due_date} is before {ex.invoice_date}"))
        elif ex.due_date > ex.invoice_date + timedelta(days=366):
            issues.append(Issue("due_date_far", f"due date {ex.due_date} is over a year out"))
    return issues


def check_duplicate(sources: Iterable[str]) -> list[Issue]:
    found = list(sources)
    if not found:
        return []
    return [Issue("possible_duplicate",
                  f"same vendor and invoice number already in: {', '.join(found)}")]


def check_known_vendor(ex: InvoiceExtraction, known: frozenset[str]) -> list[Issue]:
    if normalize_vendor(ex.vendor_name) in known:
        return []
    return [Issue("unknown_vendor", f"vendor '{ex.vendor_name}' is not on the known list")]


def check_grounding(grounding: dict[str, bool]) -> list[Issue]:
    missing = sorted(name for name, ok in grounding.items() if not ok)
    if not missing:
        return []
    return [Issue("value_not_in_pdf", f"extracted values not found in the PDF text: "
                                      f"{', '.join(missing)}")]


def validate_invoice(ex: InvoiceExtraction, ctx: ValidationContext) -> list[Issue]:
    return [
        *check_grounding(ctx.grounding),
        *check_line_sum(ex, ctx.tolerance),
        *check_totals(ex, ctx.tolerance),
        *check_dates(ex, ctx.today, ctx.max_age_days),
        *check_duplicate(ctx.duplicate_sources),
        *check_known_vendor(ex, ctx.known_vendors),
    ]


def issues_to_json(issues: list[Issue]) -> str:
    return json.dumps([asdict(i) for i in issues])
