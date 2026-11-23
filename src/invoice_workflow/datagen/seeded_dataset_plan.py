"""Plan the ~40 invoices from one seed: roles (clean or a trap), vendors, lines, dates, layout.

Everything comes from `random.Random(seed)` and Decimal arithmetic, so the same seed gives
the same specs on every machine. Each trap is labelled with the validation outcome it must
produce; a clean invoice is auto-approved unless its total reaches the currency threshold.
"""

from __future__ import annotations

import random
from dataclasses import dataclass, replace
from datetime import date, timedelta
from decimal import Decimal

from .invoice_spec_and_formatting import InvoiceSpec, Line, Vendor, quantize_money
from .synthetic_vendors import (
    DATE_STYLES_BY_LOCALE,
    KNOWN_VENDORS,
    NUMBER_STYLE_BY_LOCALE,
    TAX_RATES,
    UNKNOWN_VENDORS,
)

DEFAULT_SEED = 20261123
DEFAULT_AS_OF = date(2026, 11, 23)
LAYOUTS = ("table", "letter", "two_column", "totals_top", "european")

# Trap role -> the reason codes routing must report for it.
TRAP_REASONS: dict[str, tuple[str, ...]] = {
    "line_sum_mismatch": ("line_sum_mismatch",),
    "total_mismatch": ("total_mismatch",),
    "due_before_invoice": ("due_before_invoice",),
    "duplicate": ("possible_duplicate",),
    "unknown_vendor": ("unknown_vendor",),
    "over_threshold": ("amount_over_threshold",),
}
ROLE_COUNTS: dict[str, int] = {
    "clean": 23, "over_threshold": 4, "line_sum_mismatch": 2, "total_mismatch": 2,
    "due_before_invoice": 2, "unknown_vendor": 3, "noisy": 1, "scanned": 1, "duplicate": 2,
}


@dataclass(frozen=True)
class DatasetPlan:
    seed: int
    as_of: date
    thresholds: dict[str, Decimal]  # per currency, as routing applies them
    invoices: tuple[InvoiceSpec, ...]


def _lines(rng: random.Random, vendor: Vendor, count: int, target_subtotal: Decimal) -> list[Line]:
    """`count` distinct catalog lines whose amounts add up to roughly `target_subtotal`."""
    items = rng.sample(vendor.catalog, min(count, len(vendor.catalog)))
    weights = [rng.uniform(0.5, 2.0) for _ in items]
    total_w = sum(weights)
    lines = []
    for item, w in zip(items, weights, strict=True):
        share = target_subtotal * Decimal(str(round(w / total_w, 4)))
        if "hour" in item:
            qty = Decimal(rng.choice(["1.5", "2.5", "3", "4.5", "6"]))
        else:
            qty = Decimal(rng.choice([1, 1, 2, 3, 4, 5, 6, 10, 12, 20]))
        price = quantize_money(share / qty, vendor.currency)
        if vendor.currency == "VND":
            price = max(Decimal(1000), (price / 100).quantize(Decimal(1)) * 100)
        price = max(price, Decimal("0.50"))
        lines.append(Line(item, qty, price, quantize_money(qty * price, vendor.currency)))
    return lines


def _invoice_number(rng: random.Random, vendor: Vendor, used: set[str]) -> str:
    while True:
        number = vendor.number_format.format(n=rng.randint(100, 99999), yy="26")
        if number not in used:
            used.add(number)
            return number


def _roles(rng: random.Random) -> list[str]:
    """Shuffle every role but `duplicate`; duplicates go near the end, after originals."""
    roles = [r for r, n in ROLE_COUNTS.items() if r != "duplicate" for _ in range(n)]
    rng.shuffle(roles)
    for position in (len(roles) - 8, len(roles)):  # e.g. slots 30 and 39 of 40
        roles.insert(position, "duplicate")
    return roles


def _spec(rng: random.Random, idx: int, role: str, vendor: Vendor, line_count: int,
          as_of: date, threshold: Decimal, used_numbers: set[str]) -> InvoiceSpec:
    cur = vendor.currency
    factor = rng.uniform(1.2, 3.5) if role == "over_threshold" else rng.uniform(0.08, 0.7)
    rate = Decimal(rng.choice(TAX_RATES[cur]))
    target = threshold * Decimal(str(round(factor, 3))) / (1 + rate / 100)
    lines = _lines(rng, vendor, line_count, target)
    subtotal = sum((li.amount for li in lines), Decimal(0))
    unit = Decimal(1000) if cur == "VND" else Decimal(1)
    if role == "line_sum_mismatch":  # printed subtotal disagrees with the lines
        subtotal += unit * rng.choice([-30, -12, 15, 40])
    tax = quantize_money(subtotal * rate / 100, cur)
    total = subtotal + tax
    if role == "total_mismatch":  # printed total disagrees with subtotal + tax
        total += unit * rng.choice([-25, 10, 50, 100])
    inv_date = as_of - timedelta(days=rng.randint(3, 110))
    due: date | None = inv_date + timedelta(days=rng.choice([14, 30, 30, 45, 60]))
    if role == "due_before_invoice":
        due = inv_date - timedelta(days=rng.randint(5, 20))
    elif rng.random() < 0.15:
        due = None
    # German/French vendors mostly use their own `european` layout (local labels).
    european = vendor.locale in ("de", "fr") and rng.random() < 0.6
    layout = "european" if european else rng.choice(LAYOUTS[:-1])
    variant = {"noisy": "noisy", "scanned": "scanned"}.get(role, "plain")
    traps = () if role in ("clean", "noisy") else (role,)
    reasons: tuple[str, ...]
    if role == "scanned":
        route, reasons = "dead_letter", ("no_text_layer",)
    else:
        reasons = TRAP_REASONS.get(role, ())
        if total >= threshold and "amount_over_threshold" not in reasons:
            reasons = (*reasons, "amount_over_threshold")
        route = "needs_approval" if reasons else "auto_approve"
    return InvoiceSpec(
        doc_id=f"inv-{idx:03d}", vendor=vendor,
        invoice_number=_invoice_number(rng, vendor, used_numbers), invoice_date=inv_date,
        due_date=due, lines=tuple(lines), subtotal=subtotal, tax_rate=rate, tax=tax, total=total,
        layout="table" if variant == "scanned" else layout,
        number_style=NUMBER_STYLE_BY_LOCALE[vendor.locale],
        date_style=rng.choice(DATE_STYLES_BY_LOCALE[vendor.locale]), variant=variant,
        traps=traps, expected_route=route, expected_reasons=reasons)


def _duplicate(rng: random.Random, idx: int, original: InvoiceSpec) -> InvoiceSpec:
    """Same vendor, number and amounts re-sent as a new message, in another layout."""
    layouts = [lay for lay in LAYOUTS if lay != original.layout
               and (lay != "european" or original.vendor.locale in ("de", "fr"))]
    return replace(original, doc_id=f"inv-{idx:03d}", layout=rng.choice(layouts),
                   traps=("duplicate",), duplicate_of=original.doc_id,
                   expected_route="needs_approval",
                   expected_reasons=("possible_duplicate", *original.expected_reasons))


def build_dataset(seed: int = DEFAULT_SEED, as_of: date = DEFAULT_AS_OF,
                  default_threshold: Decimal = Decimal(1000),
                  currency_thresholds: dict[str, Decimal] | None = None) -> DatasetPlan:
    rng = random.Random(seed)
    overrides = currency_thresholds if currency_thresholds is not None else {
        "VND": Decimal(25_000_000)}
    thresholds = {c: overrides.get(c, default_threshold) for c in ("USD", "EUR", "GBP", "VND")}
    roles = _roles(rng)
    line_counts = [n for n in range(1, 13) for _ in range(4)]
    rng.shuffle(line_counts)
    known = list(KNOWN_VENDORS)
    rng.shuffle(known)
    unknown_cycle = [UNKNOWN_VENDORS[i % len(UNKNOWN_VENDORS)] for i in range(len(roles))]
    used: set[str] = set()
    specs: list[InvoiceSpec] = []
    k = u = d = 0
    for idx, role in enumerate(roles, start=1):
        if role == "duplicate":
            specs.append(_duplicate(rng, idx, _pick_original(specs, d)))
            d += 1
            continue
        if role == "unknown_vendor":
            vendor, u = unknown_cycle[u], u + 1
        else:
            vendor, k = known[k % len(known)], k + 1
        specs.append(_spec(rng, idx, role, vendor, line_counts[idx - 1], as_of,
                           thresholds[vendor.currency], used))
    return DatasetPlan(seed, as_of, thresholds, tuple(specs))


def _pick_original(specs: list[InvoiceSpec], which: int) -> InvoiceSpec:
    """The first duplicate copies an auto-approved USD invoice (used in the live demo); the
    second copies an auto-approved invoice in another currency."""
    clean = [s for s in specs if s.expected_route == "auto_approve" and not s.traps
             and s.variant == "plain" and s.duplicate_of is None]
    pool = [s for s in clean if (s.currency == "USD") == (which == 0)] or clean
    return pool[0]
