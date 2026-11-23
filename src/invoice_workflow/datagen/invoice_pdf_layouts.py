"""Render an InvoiceSpec to PDF bytes with fpdf2 in one of five layouts.

Layouts: `table` (classic, totals bottom right), `letter` (prose, items as sentences),
`two_column` (vendor and invoice details side by side, totals bottom left), `totals_top`
(amount-due box above the items) and `european` (German or French labels, totals bottom
right, tax id in the footer). Variants: `noisy` adds a rotated watermark, a printed-copy
header and boilerplate with distractor numbers; `scanned` is an image-only page (no text
layer). Output is deterministic: fixed creation date, core fonts only, seeded noise.
"""

from __future__ import annotations

import io
import random
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal

from fpdf import FPDF

from .invoice_spec_and_formatting import (
    InvoiceSpec,
    format_date,
    format_money,
    format_quantity,
    format_rate,
)
from .synthetic_vendors import BILL_TO

FIXED_CREATION_DATE = datetime(2026, 11, 23, 0, 0, tzinfo=UTC)

LABELS: dict[str, dict[str, str]] = {
    "en": {"title": "INVOICE", "number": "Invoice No.", "date": "Invoice Date",
           "due": "Due Date", "bill_to": "Bill To", "desc": "Description", "qty": "Qty",
           "price": "Unit Price", "amount": "Amount", "subtotal": "Subtotal",
           "total": "Total Due", "currency": "Currency"},
    "de": {"title": "RECHNUNG", "number": "Rechnungsnummer", "date": "Rechnungsdatum",
           "due": "Fällig am", "bill_to": "Rechnungsempfänger", "desc": "Beschreibung",
           "qty": "Menge", "price": "Einzelpreis", "amount": "Betrag",
           "subtotal": "Nettobetrag", "total": "Gesamtbetrag", "currency": "Währung"},
    "fr": {"title": "FACTURE", "number": "N° de facture", "date": "Date de facture",
           "due": "Échéance", "bill_to": "Facturé à", "desc": "Désignation", "qty": "Qté",
           "price": "Prix unitaire", "amount": "Montant", "subtotal": "Total HT",
           "total": "Total TTC", "currency": "Devise"},
}
MIDDLE_DOT = " \xb7 "
TAX_WORD = {"us": "Sales tax", "gb": "VAT", "vn": "VAT", "de": "MwSt.", "fr": "TVA"}


class _Doc:
    """One invoice being drawn: formatting shortcuts plus reusable blocks."""

    def __init__(self, spec: InvoiceSpec) -> None:
        self.s = spec
        self.lang = spec.vendor.locale if spec.layout == "european" else "en"
        self.lb = LABELS[self.lang]
        self.pdf = FPDF(format="A4")
        self.pdf.set_creation_date(FIXED_CREATION_DATE)
        self.pdf.set_title(f"Invoice {spec.invoice_number}")
        self.pdf.set_auto_page_break(True, margin=15)
        self.pdf.add_page()
        self.font()

    def font(self, size: float = 9, style: str = "") -> None:
        self.pdf.set_font("Helvetica", style=style, size=size)

    def money(self, value: Decimal) -> str:
        return format_money(value, self.s.number_style, self.s.currency)

    def date(self, which: str) -> str:
        d = self.s.invoice_date if which == "invoice" else self.s.due_date
        return format_date(d, self.s.date_style) if d else ""

    def tax_label(self) -> str:
        rate = format_rate(self.s.tax_rate, self.s.number_style)
        return f"{TAX_WORD[self.s.vendor.locale]} {rate}%"

    def tax_id_line(self) -> str | None:
        v = self.s.vendor
        return f"{v.tax_label}: {v.tax_id}" if v.tax_id else None

    def line(self, text: str, h: float = 5, align: str = "L", w: float = 0) -> None:
        self.pdf.cell(w, h, text, align=align, new_x="LMARGIN", new_y="NEXT")

    def vendor_header(self, align: str = "L") -> None:
        self.font(15, "B")
        self.line(self.s.vendor.name, 8, align)
        self.font(9)
        for text in (*self.s.vendor.address, self.tax_id_line()):
            if text:
                self.line(text, 4.5, align)

    def meta(self, sep: str = ": ") -> list[str]:
        out = [f"{self.lb['number']}{sep}{self.s.invoice_number}",
               f"{self.lb['date']}{sep}{self.date('invoice')}"]
        if self.s.due_date:
            out.append(f"{self.lb['due']}{sep}{self.date('due')}")
        out.append(f"{self.lb['currency']}{sep}{self.s.currency}")
        return out

    def bill_to(self) -> None:
        self.font(9, "B")
        self.line(self.lb["bill_to"])
        self.font(9)
        for text in BILL_TO:
            self.line(text, 4.5)

    def items_table(self, position_column: bool = False) -> None:
        widths = (12, 88, 20, 35, 35) if position_column else (0, 100, 20, 35, 35)
        heads = ("Pos.", self.lb["desc"], self.lb["qty"], self.lb["price"], self.lb["amount"])
        self.pdf.ln(3)
        self.font(9, "B")
        for w, h, a in zip(widths, heads, "LLRRR", strict=True):
            if w:
                self.pdf.cell(w, 6, h, border=1, align=a)
        self.pdf.ln()
        self.font(9)
        for n, li in enumerate(self.s.lines, start=1):
            cells = (str(n), li.description, format_quantity(li.quantity, self.s.number_style),
                     self.money(li.unit_price), self.money(li.amount))
            for w, text, a in zip(widths, cells, "LLRRR", strict=True):
                if w:
                    self.pdf.cell(w, 6, text, border=1, align=a)
            self.pdf.ln()

    def totals(self, align: str = "R") -> None:
        self.pdf.ln(2)
        rows = ((self.lb["subtotal"], self.money(self.s.subtotal)),
                (self.tax_label(), self.money(self.s.tax)),
                (self.lb["total"], f"{self.s.currency} {self.money(self.s.total)}"))
        x = 120 if align == "R" else 10
        for i, (label, value) in enumerate(rows):
            self.font(10 if i == 2 else 9, "B" if i == 2 else "")
            self.pdf.set_x(x)
            self.pdf.cell(45, 6, label)
            self.pdf.cell(35, 6, value, align="R", new_x="LMARGIN", new_y="NEXT")

    def output(self) -> bytes:
        return bytes(self.pdf.output())


def _table(doc: _Doc) -> None:
    doc.vendor_header()
    doc.pdf.set_xy(130, 10)
    doc.font(20, "B")
    doc.pdf.cell(70, 10, doc.lb["title"], align="R", new_x="LMARGIN", new_y="NEXT")
    doc.pdf.set_y(40)
    doc.font(9)
    for text in doc.meta():
        doc.line(text)
    doc.pdf.ln(3)
    doc.bill_to()
    doc.items_table()
    doc.totals()
    doc.pdf.ln(6)
    doc.line("Thank you for your business.")


def _letter(doc: _Doc) -> None:
    s, pdf = doc.s, doc.pdf
    doc.font(14, "B")
    doc.line(s.vendor.name, 8, "C")
    doc.font(8)
    doc.line(" | ".join(x for x in (*s.vendor.address, doc.tax_id_line()) if x), 4, "C")
    pdf.ln(8)
    doc.font(10)
    doc.line(doc.date("invoice"), 5, "R")
    doc.line(f"To: {BILL_TO[0]}, {BILL_TO[2]}")
    doc.line(f"Re: Invoice {s.invoice_number}")
    pdf.ln(3)
    doc.line("Dear Accounts Payable team,")
    pdf.multi_cell(0, 5, f"Please find below our invoice {s.invoice_number} dated "
                         f"{doc.date('invoice')} for the following items, in {s.currency}:",
                   new_x="LMARGIN", new_y="NEXT")
    for li in s.lines:
        doc.line(f"- {li.description}: {format_quantity(li.quantity, s.number_style)} x "
                 f"{doc.money(li.unit_price)} = {doc.money(li.amount)}")
    due = f", payable by {doc.date('due')}." if s.due_date else "."
    pdf.ln(2)
    pdf.multi_cell(0, 5, f"Subtotal: {s.currency} {doc.money(s.subtotal)}. {doc.tax_label()}: "
                         f"{s.currency} {doc.money(s.tax)}. Total amount due: {s.currency} "
                         f"{doc.money(s.total)}{due}", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(4)
    doc.line("Kind regards,")
    doc.line(s.vendor.name)


def _two_column(doc: _Doc) -> None:
    s = doc.s
    left = [s.vendor.name, *s.vendor.address, doc.tax_id_line() or "", "",
            f"{doc.lb['bill_to']}:", *BILL_TO]
    right = [doc.lb["title"], *doc.meta()]
    for i in range(max(len(left), len(right))):
        doc.font(11 if i == 0 else 9, "B" if i == 0 else "")
        doc.pdf.set_x(10)
        doc.pdf.cell(100, 5.5, left[i] if i < len(left) else "")
        doc.pdf.cell(90, 5.5, right[i] if i < len(right) else "", align="R",
                     new_x="LMARGIN", new_y="NEXT")
    doc.items_table()
    doc.totals(align="L")


def _totals_top(doc: _Doc) -> None:
    s, pdf = doc.s, doc.pdf
    doc.vendor_header()
    pdf.ln(3)
    y = pdf.get_y()
    pdf.rect(10, y, 190, 24)
    pdf.set_xy(14, y + 2)
    doc.font(12, "B")
    pdf.cell(0, 7, f"AMOUNT DUE: {s.currency} {doc.money(s.total)}", new_x="LMARGIN",
             new_y="NEXT")
    doc.font(9)
    for text in (f"{doc.lb['subtotal']}: {doc.money(s.subtotal)}   {doc.tax_label()}: "
                 f"{doc.money(s.tax)}", f"{doc.lb['due']}: {doc.date('due') or 'on receipt'}"):
        pdf.set_x(14)
        doc.line(text)
    pdf.set_y(y + 28)
    doc.line(f"{doc.lb['number']} {s.invoice_number}  |  {doc.lb['date']} {doc.date('invoice')}"
             f"  |  {doc.lb['currency']} {s.currency}")
    doc.bill_to()
    doc.items_table()


def _european(doc: _Doc) -> None:
    s, pdf = doc.s, doc.pdf
    doc.font(15, "B")
    doc.line(s.vendor.name, 8, "R")
    doc.font(7)
    doc.line(MIDDLE_DOT.join((s.vendor.name, *s.vendor.address)), 4)
    pdf.ln(2)
    doc.font(9)
    for text in BILL_TO:
        doc.line(text, 4.5)
    pdf.ln(4)
    doc.font(16, "B")
    doc.line(doc.lb["title"], 8)
    doc.font(9)
    for text in doc.meta(sep=" "):
        doc.line(text)
    doc.items_table(position_column=True)
    doc.totals()
    pdf.ln(8)
    doc.font(7)
    doc.line(f"{s.vendor.name} | {' | '.join(s.vendor.address)} | {doc.tax_id_line() or ''}", 4)


LAYOUT_RENDERERS: dict[str, Callable[[_Doc], None]] = {
    "table": _table, "letter": _letter, "two_column": _two_column,
    "totals_top": _totals_top, "european": _european,
}


def _noise(doc: _Doc, rng: random.Random) -> None:
    """Watermark drawn first (rotated, light grey), so it sits in the text layer too."""
    pdf = doc.pdf
    pdf.set_text_color(205, 205, 205)
    doc.font(54, "B")
    with pdf.rotation(35, x=105, y=150):
        pdf.text(28, 165, "COPY  -  COPY")
    pdf.set_text_color(0, 0, 0)
    pdf.set_xy(10, 4)
    doc.font(7)
    pdf.cell(0, 4, f"Printed copy - page 1 of 1 - ref PO-{rng.randint(10000, 99999)}",
             align="R")
    pdf.set_xy(10, 10)


def _boilerplate(doc: _Doc, rng: random.Random) -> None:
    s = doc.s
    previous = doc.money(s.total * 3 + 17) if s.currency != "VND" else doc.money(s.total * 3)
    doc.pdf.ln(4)
    doc.font(7)
    doc.pdf.multi_cell(0, 3.5, (
        "Terms and conditions: goods remain our property until paid in full. Late payments "
        "may incur interest of 1.5% per month. Please quote the invoice number with every "
        f"payment. Previous statement balance (already settled): {s.currency} {previous}. "
        f"Customer account {rng.randint(100000, 999999)}. Queries within 7 days please. "
        "This document was generated electronically and is valid without a signature."),
        new_x="LMARGIN", new_y="NEXT")


def _scanned_pdf(spec: InvoiceSpec) -> bytes:
    """An image-only page: the invoice text rasterised, slightly rotated, with speckles."""
    from PIL import Image, ImageDraw, ImageFont

    rng = random.Random(spec.doc_id)
    img = Image.new("L", (1240, 1754), 255)
    draw = ImageDraw.Draw(img)
    font = ImageFont.load_default(size=24)
    lines = [spec.vendor.name, *spec.vendor.address, "", f"INVOICE {spec.invoice_number}",
             f"Date: {format_date(spec.invoice_date, spec.date_style)}", ""]
    lines += [f"{li.description}   {format_quantity(li.quantity, spec.number_style)} x "
              f"{format_money(li.unit_price, spec.number_style, spec.currency)}"
              for li in spec.lines]
    lines += ["", f"Total due: {spec.currency} "
                  f"{format_money(spec.total, spec.number_style, spec.currency)}"]
    for i, text in enumerate(lines):
        draw.text((110, 120 + i * 38), text, fill=30, font=font)
    for _ in range(2500):
        draw.point((rng.randrange(1240), rng.randrange(1754)), fill=rng.randrange(60, 200))
    img = img.rotate(0.8, fillcolor=255)
    buf = io.BytesIO()
    img.save(buf, format="PNG", optimize=True)
    pdf = FPDF(format="A4")
    pdf.set_creation_date(FIXED_CREATION_DATE)
    pdf.add_page()
    pdf.image(buf, x=0, y=0, w=210)
    return bytes(pdf.output())


def render_invoice_pdf(spec: InvoiceSpec) -> bytes:
    if spec.variant == "scanned":
        return _scanned_pdf(spec)
    doc = _Doc(spec)
    rng = random.Random(spec.doc_id)
    if spec.variant == "noisy":
        _noise(doc, rng)
    LAYOUT_RENDERERS[spec.layout](doc)
    if spec.variant == "noisy":
        _boilerplate(doc, rng)
    return doc.output()
