"""Pydantic models for the intake payload and the LLM extraction result."""

from __future__ import annotations

import re
from datetime import date
from decimal import Decimal
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator

Money = Annotated[Decimal, Field(max_digits=14, decimal_places=2)]
Quantity = Annotated[Decimal, Field(gt=0, max_digits=12, decimal_places=4)]


class LineItem(BaseModel):
    model_config = ConfigDict(extra="forbid")

    description: str = Field(min_length=1, max_length=500)
    quantity: Quantity
    unit_price: Money
    amount: Money


class InvoiceExtraction(BaseModel):
    """What the LLM must return. `extra="forbid"` rejects hallucinated keys."""

    model_config = ConfigDict(extra="forbid")

    vendor_name: str = Field(min_length=1, max_length=200)
    vendor_tax_id: str | None = Field(default=None, max_length=50)
    invoice_number: str = Field(min_length=1, max_length=100)
    invoice_date: date
    due_date: date | None = None
    currency: str = Field(pattern=r"^[A-Z]{3}$")
    line_items: list[LineItem] = Field(min_length=1, max_length=200)
    subtotal: Money
    tax: Money
    total: Money

    @field_validator("currency", mode="before")
    @classmethod
    def _upper_currency(cls, value: object) -> object:
        return value.strip().upper() if isinstance(value, str) else value

    @field_validator("vendor_tax_id", mode="before")
    @classmethod
    def _blank_tax_id_is_none(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value


class EmailAttachment(BaseModel):
    filename: str = Field(min_length=1, max_length=255)
    content_type: str = Field(default="application/pdf", max_length=100)
    content_base64: str = Field(min_length=1)

    @property
    def is_pdf(self) -> bool:
        return (self.content_type.lower() == "application/pdf"
                or self.filename.lower().endswith(".pdf"))


class EmailWebhookPayload(BaseModel):
    """An email-like delivery, e.g. from an inbound-mail provider or a mail rule."""

    model_config = ConfigDict(populate_by_name=True)

    message_id: str = Field(min_length=1, max_length=998)
    sender: str = Field(default="", alias="from", max_length=320)
    subject: str = Field(default="", max_length=998)
    attachments: list[EmailAttachment] = Field(default_factory=list, max_length=20)


_SPACES = re.compile(r"\s+")


def normalize_key_part(value: str) -> str:
    """Case- and spacing-insensitive form used for invoice-number duplicate keys."""
    return _SPACES.sub(" ", value).strip().casefold()


_LEGAL_SUFFIX = re.compile(r"[\s,]+(inc|llc|ltd|limited|co|corp|gmbh|plc|pte|sa)\.?$")


def normalize_vendor(name: str) -> str:
    """Vendor duplicate/known-list key: 'ACME Supplies, Inc.' equals 'Acme Supplies'."""
    n = re.sub(r"[^\w\s,.&-]", "", normalize_key_part(name))
    previous = None
    while previous != n:
        previous, n = n, _LEGAL_SUFFIX.sub("", n).strip(" ,.")
    return n
