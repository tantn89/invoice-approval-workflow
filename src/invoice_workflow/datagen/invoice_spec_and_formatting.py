"""Data model of one synthetic invoice plus the number and date print formats it uses.

The spec is the ground truth: every value is printed from it, so the expected extraction is
exact. Money is Decimal throughout; nothing is computed in floating point.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]

# Number styles: "us" 1,234.56 | "eu" 1.234,56 | "vn" 1.234.000 (no minor unit).
NUMBER_STYLES = ("us", "eu", "vn")
# Date styles. "dmy_slash" (13/11/2026) is used only when the day is > 12, so the printed
# date is never ambiguous; otherwise it falls back to "long".
DATE_STYLES = ("iso", "long", "us_long", "short", "dotted", "dmy_slash")


@dataclass(frozen=True)
class Vendor:
    name: str
    tax_id: str | None
    tax_label: str
    currency: str
    address: tuple[str, ...]
    email_domain: str
    number_format: str  # str.format pattern with {n} (and optional {yy})
    catalog: tuple[str, ...]
    locale: str  # "us" | "gb" | "de" | "fr" | "vn": labels and default formats
    known: bool


@dataclass(frozen=True)
class Line:
    description: str
    quantity: Decimal
    unit_price: Decimal
    amount: Decimal


@dataclass(frozen=True)
class InvoiceSpec:
    doc_id: str
    vendor: Vendor
    invoice_number: str
    invoice_date: date
    due_date: date | None
    lines: tuple[Line, ...]
    subtotal: Decimal
    tax_rate: Decimal  # percent, e.g. Decimal("19")
    tax: Decimal
    total: Decimal
    layout: str
    number_style: str
    date_style: str
    variant: str  # "plain" | "noisy" | "scanned"
    traps: tuple[str, ...]
    expected_route: str  # "auto_approve" | "needs_approval" | "dead_letter"
    expected_reasons: tuple[str, ...]  # issue codes and/or amount_over_threshold
    duplicate_of: str | None = None

    @property
    def currency(self) -> str:
        return self.vendor.currency

    @property
    def filename(self) -> str:
        return f"{self.doc_id}.pdf"

    @property
    def message_id(self) -> str:
        return f"<{self.doc_id}@eval.synthetic.invalid>"

    @property
    def sender(self) -> str:
        return f"billing@{self.vendor.email_domain}"

    def extraction(self) -> dict[str, Any]:
        """The exact InvoiceExtraction a perfect extractor returns (amounts as strings)."""
        return {
            "vendor_name": self.vendor.name, "vendor_tax_id": self.vendor.tax_id,
            "invoice_number": self.invoice_number,
            "invoice_date": self.invoice_date.isoformat(),
            "due_date": self.due_date.isoformat() if self.due_date else None,
            "currency": self.currency,
            "line_items": [{"description": li.description, "quantity": str(li.quantity),
                            "unit_price": str(li.unit_price), "amount": str(li.amount)}
                           for li in self.lines],
            "subtotal": str(self.subtotal), "tax": str(self.tax), "total": str(self.total),
        }

    def ground_truth(self) -> dict[str, Any]:
        return {
            "doc_id": self.doc_id, "file": self.filename, "message_id": self.message_id,
            "sender": self.sender, "layout": self.layout, "number_style": self.number_style,
            "date_style": self.date_style, "variant": self.variant,
            "vendor_known": self.vendor.known, "tax_rate_percent": str(self.tax_rate),
            "traps": list(self.traps), "duplicate_of": self.duplicate_of,
            "expected": {"route": self.expected_route, "reasons": list(self.expected_reasons)},
            "extraction": self.extraction(),
        }


def money_places(currency: str) -> int:
    return 0 if currency == "VND" else 2


def quantize_money(value: Decimal, currency: str) -> Decimal:
    exp = Decimal(1).scaleb(-money_places(currency))
    return value.quantize(exp, rounding=ROUND_HALF_UP)


def _group(digits: str, sep: str) -> str:
    parts: list[str] = []
    while len(digits) > 3:
        parts.insert(0, digits[-3:])
        digits = digits[:-3]
    parts.insert(0, digits)
    return sep.join(parts)


def format_number(value: Decimal, style: str, places: int = 2) -> str:
    """Print `value` with grouping in the given style; `places` decimals (0 for VND)."""
    sign = "-" if value < 0 else ""
    fixed = f"{abs(value):.{places}f}"
    whole, _, frac = fixed.partition(".")
    if style == "us":
        body = _group(whole, ",") + (f".{frac}" if frac else "")
    elif style in ("eu", "vn"):
        body = _group(whole, ".") + (f",{frac}" if frac else "")
    else:
        raise ValueError(f"unknown number style {style}")
    return sign + body


def format_money(value: Decimal, style: str, currency: str) -> str:
    return format_number(value, style, money_places(currency))


def format_quantity(qty: Decimal, style: str) -> str:
    """Whole quantities print without decimals; fractional ones with two (2.50 / 2,50)."""
    if qty == qty.to_integral_value():
        return str(int(qty))
    return format_number(qty, "us" if style == "us" else "eu", 2)


def format_date(d: date, style: str) -> str:
    month = MONTHS[d.month - 1]
    if style == "iso":
        return d.isoformat()
    if style == "long" or (style == "dmy_slash" and d.day <= 12):
        return f"{d.day} {month} {d.year}"
    if style == "us_long":
        return f"{month} {d.day}, {d.year}"
    if style == "short":
        return f"{d.day:02d} {month[:3]} {d.year}"
    if style == "dotted":
        return f"{d.day:02d}.{d.month:02d}.{d.year}"
    if style == "dmy_slash":
        return f"{d.day:02d}/{d.month:02d}/{d.year}"
    raise ValueError(f"unknown date style {style}")


def format_rate(rate: Decimal, style: str) -> str:
    text = format(rate.normalize(), "f")
    return text.replace(".", ",") if style != "us" else text
