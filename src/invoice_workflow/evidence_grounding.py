"""Check that every extracted value literally appears in the PDF text.

An LLM can return a well-formed but invented value; the schema cannot catch that. Each field
is searched in the text in the usual print formats (1,234.50 / 1.234,50, several date styles),
and the per-field result is the extraction's confidence signal: grounded (1.0) or not (0.0).

Thousands grouped with a no-break, narrow no-break or thin space (French style 1 234,50) are
one number: the space between two digits becomes GROUP_SPACE, so neither `234,50` nor `1`
can be grounded by a part of it. An ordinary space always separates two numbers (a table row
"2 617,25" is quantity 2 and unit price 617,25), so an amount printed with ordinary spaces as
group separators is not grounded and goes to a human.
"""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal

from .invoice_schemas import InvoiceExtraction

CURRENCY_SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "THB": "฿", "JPY": "¥", "VND": "₫",
                    "INR": "₹", "AUD": "$", "CAD": "$", "SGD": "$"}
MONTHS = ["January", "February", "March", "April", "May", "June", "July", "August",
          "September", "October", "November", "December"]


GROUP_SPACE = "\N{NARROW NO-BREAK SPACE}"  # canonical digit-group space after normalization
_DIGIT_GROUP_SPACE = re.compile(
    r"(?<=\d)[\N{NO-BREAK SPACE}\N{NARROW NO-BREAK SPACE}\N{THIN SPACE}](?=\d)")
_OTHER_WHITESPACE = re.compile(r"[^\S\N{NARROW NO-BREAK SPACE}]+")


def normalize_text(text: str) -> str:
    """Casefold and collapse whitespace; a no-break/narrow/thin space between two digits is
    kept as GROUP_SPACE (a thousands separator), any other whitespace becomes one space."""
    grouped = _DIGIT_GROUP_SPACE.sub(GROUP_SPACE, text)
    return _OTHER_WHITESPACE.sub(" ", grouped).strip(" ").casefold()


def _group(int_part: str, sep: str) -> str:
    out: list[str] = []
    while len(int_part) > 3:
        out.insert(0, int_part[-3:])
        int_part = int_part[:-3]
    out.insert(0, int_part)
    return sep.join(out)


def number_variants(value: Decimal, places: int = 2) -> set[str]:
    """Print forms of a number: 1234.5 -> 1234.50, 1,234.50, 1.234,50, 1234,50 (+ 1234.5)."""
    value = abs(value)
    fixed = f"{value:.{places}f}"
    int_part, frac = fixed.split(".") if "." in fixed else (fixed, "")
    variants = {fixed, f"{_group(int_part, ',')}.{frac}" if frac else _group(int_part, ",")}
    if frac:
        variants |= {f"{int_part},{frac}", f"{_group(int_part, '.')},{frac}",
                     f"{_group(int_part, GROUP_SPACE)},{frac}"}
    plain = format(value.normalize(), "f")
    variants.add(plain)
    if value == value.to_integral_value():
        whole = str(int(value))
        variants |= {whole, _group(whole, ","), _group(whole, ".")}
    return variants


def number_in_text(value: Decimal, text: str, places: int = 2) -> bool:
    for v in number_variants(value, places):
        # Not part of a longer number on either side (1234 must not match 11234 or 1234.50,
        # and 234,50 must not match the tail of the grouped 1 234,50).
        if re.search(rf"(?<![\d.,{GROUP_SPACE}]){re.escape(v)}(?!\d|[.,{GROUP_SPACE}]\d)", text):
            return True
    return False


def date_variants(d: date) -> set[str]:
    m, mon = MONTHS[d.month - 1], MONTHS[d.month - 1][:3]
    dd, mm, y = f"{d.day:02d}", f"{d.month:02d}", d.year
    forms = {
        f"{y}-{mm}-{dd}", f"{dd}/{mm}/{y}", f"{mm}/{dd}/{y}", f"{dd}.{mm}.{y}", f"{dd}-{mm}-{y}",
        f"{d.day}/{d.month}/{y}", f"{d.month}/{d.day}/{y}", f"{y}/{mm}/{dd}",
    }
    for day in {dd, str(d.day)}:
        forms |= {f"{day} {m} {y}", f"{day} {mon} {y}", f"{m} {day}, {y}", f"{mon} {day}, {y}",
                  f"{day}-{mon}-{y}", f"{mon} {day} {y}", f"{day} {mon}. {y}"}
    return {f.casefold() for f in forms}


def date_in_text(d: date, text: str) -> bool:
    return any(v in text for v in date_variants(d))


def string_in_text(value: str, text: str) -> bool:
    return normalize_text(value) in text


def identifier_in_text(value: str, text: str) -> bool:
    """IDs may be printed with other separators: also compare alphanumerics only (>= 4)."""
    if string_in_text(value, text):
        return True
    compact = re.sub(r"[\W_]", "", value.casefold())
    return len(compact) >= 4 and compact in re.sub(r"[\W_]", "", text)


def currency_in_text(code: str, text: str) -> bool:
    if re.search(rf"\b{code.casefold()}\b", text):
        return True
    symbol = CURRENCY_SYMBOLS.get(code)
    return symbol is not None and symbol in text


def ground_extraction(ex: InvoiceExtraction, pdf_text: str) -> dict[str, bool]:
    """Map each field path (e.g. `line_items[1].amount`) to whether it appears in the text."""
    t = normalize_text(pdf_text)
    found: dict[str, bool] = {
        "vendor_name": string_in_text(ex.vendor_name, t),
        "invoice_number": identifier_in_text(ex.invoice_number, t),
        "invoice_date": date_in_text(ex.invoice_date, t),
        "currency": currency_in_text(ex.currency, t),
        "subtotal": number_in_text(ex.subtotal, t),
        "tax": number_in_text(ex.tax, t),
        "total": number_in_text(ex.total, t),
    }
    if ex.vendor_tax_id is not None:
        found["vendor_tax_id"] = identifier_in_text(ex.vendor_tax_id, t)
    if ex.due_date is not None:
        found["due_date"] = date_in_text(ex.due_date, t)
    for i, item in enumerate(ex.line_items):
        found[f"line_items[{i}].description"] = string_in_text(item.description, t)
        found[f"line_items[{i}].quantity"] = number_in_text(item.quantity, t, places=0) or \
            number_in_text(item.quantity, t)
        found[f"line_items[{i}].unit_price"] = number_in_text(item.unit_price, t)
        found[f"line_items[{i}].amount"] = number_in_text(item.amount, t)
    return found


def field_confidence(grounding: dict[str, bool]) -> dict[str, float]:
    return {name: 1.0 if ok else 0.0 for name, ok in grounding.items()}
