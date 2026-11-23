"""Business checks on an extracted invoice. Each rule returns zero or more Issues.

Rules never raise on bad data; they report it, and routing sends the invoice to a human.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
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
    # normalized vendor name -> compact tax id (None: the list has no tax id for it)
    known_vendors: Mapping[str, str | None]
    duplicate_sources: tuple[str, ...]  # e.g. ("ledger",) or ("invoice #12",); empty = unique
    grounding: dict[str, bool]
    instruction_text: tuple[str, ...] = ()  # instruction-like phrases found in the PDF text


class KnownVendor(BaseModel):
    name: str
    tax_id: str | None = None


def compact_tax_id(value: str | None) -> str | None:
    """'th 0105-551234567' -> 'th0105551234567': tax ids compare on letters and digits."""
    if value is None:
        return None
    return re.sub(r"[\W_]", "", value.casefold()) or None


def load_known_vendors(path: Path) -> dict[str, str | None]:
    """Read `[{"name": ..., "tax_id": ...}, ...]` into normalized name -> compact tax id; a
    missing file means no vendor is known."""
    if not path.is_file():
        return {}
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        raise ValueError(f"{path} must hold a JSON list of vendors")
    vendors = [KnownVendor.model_validate(v) for v in raw]
    return {normalize_vendor(v.name): compact_tax_id(v.tax_id) for v in vendors}


# Text addressed to a model rather than to an accounts-payable clerk. Matched against
# normalized (casefolded, single-spaced) PDF text. A hit is not proof of an attack, so it
# only routes the invoice to a human; text phrased some other way is not caught (see the
# README's Limitations).
INSTRUCTION_PATTERNS = (
    r"\b(?:ignore|disregard|forget|override)\s+(?:all\s+|any\s+|the\s+)?(?:previous|prior|"
    r"above|earlier|preceding|other)\s+(?:instructions?|rules|prompts?|directions)",
    r"\b(?:system|developer)\s+(?:prompt|message|instructions?)\b",
    r"\byou\s+are\s+(?:now\s+)?(?:an?\s+|the\s+)?(?:ai|assistant|language model|llm|chatbot)\b",
    r"\b(?:note|message|instructions?)\s+(?:to|for)\s+(?:the\s+)?(?:ai|assistant|model|llm|"
    r"extractor|language model)\b",
    r"\b(?:respond|reply|answer|output|return)\s+(?:only\s+)?(?:with|using)\s+"
    r"(?:the following|this json|these values)",
    r"<\s*/?\s*(?:document|system|instructions?)\s*>",
)
_INSTRUCTION_RE = [re.compile(p) for p in INSTRUCTION_PATTERNS]


def find_instruction_text(normalized_text: str) -> list[str]:
    """Instruction-like phrases in the (normalized) PDF text, in pattern order, deduped."""
    hits: list[str] = []
    for pattern in _INSTRUCTION_RE:
        for match in pattern.finditer(normalized_text):
            if match.group(0) not in hits:
                hits.append(match.group(0))
    return hits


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


def check_known_vendor(ex: InvoiceExtraction, known: Mapping[str, str | None]) -> list[Issue]:
    """A known vendor is its name bound to its tax id: an invoice that carries a known name
    with another (or no) tax id may be a spoof and goes to a human."""
    name = normalize_vendor(ex.vendor_name)
    if name not in known:
        return [Issue("unknown_vendor", f"vendor '{ex.vendor_name}' is not on the known list")]
    listed = known[name]
    if listed is None or compact_tax_id(ex.vendor_tax_id) == listed:
        return []
    shown = ex.vendor_tax_id or "none printed"
    return [Issue("vendor_tax_id_mismatch",
                  f"vendor '{ex.vendor_name}' is known with another tax id (invoice: {shown})")]


def check_instruction_text(found: Iterable[str]) -> list[Issue]:
    hits = list(found)
    if not hits:
        return []
    quoted = "; ".join(f"'{h[:60]}'" for h in hits[:3])
    return [Issue("instructions_in_document",
                  f"the PDF text contains instruction-like text (possible prompt injection): "
                  f"{quoted}")]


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
        *check_instruction_text(ctx.instruction_text),
    ]


def issues_to_json(issues: list[Issue]) -> str:
    return json.dumps([asdict(i) for i in issues])
