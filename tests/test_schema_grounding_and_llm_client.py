from __future__ import annotations

import json
from datetime import date
from decimal import Decimal

import httpx
import pytest
from pydantic import ValidationError

from invoice_workflow.evidence_grounding import (
    date_in_text,
    ground_extraction,
    normalize_text,
    number_in_text,
)
from invoice_workflow.invoice_schemas import InvoiceExtraction
from invoice_workflow.llm_invoice_extractor import GuardChatClient, parse_extraction
from invoice_workflow.pdf_text_extraction import extract_pdf_text
from invoice_workflow.retry_policy import PermanentError, TransientError

from .conftest import INVOICE_LINES, extraction, make_pdf

# ---- schema ---------------------------------------------------------------------------


def test_schema_accepts_good_output_and_normalizes() -> None:
    ex = InvoiceExtraction.model_validate(extraction(currency=" thb ", vendor_tax_id=""))
    assert ex.currency == "THB" and ex.vendor_tax_id is None
    assert ex.total == Decimal("899.87")


@pytest.mark.parametrize("bad", [
    {"currency": "BAHT"}, {"line_items": []}, {"invoice_date": "next week"},
    {"total": "1.234"}, {"confidence": 0.9},  # extra keys are rejected
])
def test_schema_rejects_bad_output(bad: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        InvoiceExtraction.model_validate(extraction(**bad))


def test_parse_extraction_handles_fences_and_flags_bad_output_as_retryable() -> None:
    fenced = "```json\n" + json.dumps(extraction()) + "\n```"
    assert parse_extraction(fenced).invoice_number == "INV-2026-0042"
    with pytest.raises(TransientError, match="not JSON"):
        parse_extraction("sorry, I cannot")
    with pytest.raises(TransientError, match="schema: currency"):
        parse_extraction(json.dumps(extraction(currency="baht")))

# ---- grounding ------------------------------------------------------------------------


def test_number_formats_and_boundaries() -> None:
    t = normalize_text("Total EUR 1.234,50 | Fee 1,234.50 | Ref 11234")
    assert number_in_text(Decimal("1234.50"), t)
    assert not number_in_text(Decimal("234.50"), t)  # part of a longer number
    assert not number_in_text(Decimal("1234"), normalize_text("Ref 11234 and 1234.50"))


def test_date_formats() -> None:
    for text in ("10 November 2026", "Nov 10, 2026", "2026-11-10", "10/11/2026"):
        assert date_in_text(date(2026, 11, 10), normalize_text(text)), text
    assert not date_in_text(date(2026, 11, 10), normalize_text("11 November 2026"))


def test_grounding_on_real_pdf_text_flags_invented_values() -> None:
    text = extract_pdf_text(make_pdf(INVOICE_LINES))
    good = ground_extraction(InvoiceExtraction.model_validate(extraction()), text)
    assert all(good.values()), [k for k, v in good.items() if not v]
    invented = ground_extraction(InvoiceExtraction.model_validate(
        extraction(invoice_number="INV-9999", total=950.0)), text)
    assert not invented["invoice_number"] and not invented["total"]


def test_pdf_without_text_layer_is_permanent() -> None:
    with pytest.raises(PermanentError, match="no text layer"):
        extract_pdf_text(make_pdf([]))
    with pytest.raises(PermanentError, match="not a PDF"):
        extract_pdf_text(b"PK\x03\x04 zip bytes")

# ---- guard client (mock transport, no network) -----------------------------------------


def client(handler: httpx.MockTransport) -> GuardChatClient:
    return GuardChatClient("http://127.0.0.1:18431/v1", "local-token-x", "gpt-4.1-mini",
                           transport=handler)


def test_guard_client_sends_json_mode_with_local_token() -> None:
    seen: dict[str, object] = {}

    def handle(req: httpx.Request) -> httpx.Response:
        seen.update(auth=req.headers["authorization"], url=str(req.url),
                    body=json.loads(req.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}],
                                         "usage": {"prompt_tokens": 9}})

    reply = client(httpx.MockTransport(handle)).complete_json([{"role": "user", "content": "x"}])
    assert reply.content == "{}" and reply.usage == {"prompt_tokens": 9}
    assert seen["auth"] == "Bearer local-token-x"
    assert seen["url"] == "http://127.0.0.1:18431/v1/chat/completions"
    body = seen["body"]
    assert isinstance(body, dict)
    assert body["model"] == "gpt-4.1-mini" and body["response_format"] == {"type": "json_object"}


@pytest.mark.parametrize(("status", "error"), [
    (429, TransientError), (502, TransientError), (403, PermanentError), (401, PermanentError)])
def test_guard_client_classifies_http_errors(status: int, error: type[Exception]) -> None:
    transport = httpx.MockTransport(lambda _r: httpx.Response(status, text="blocked"))
    with pytest.raises(error):
        client(transport).complete_json([])


def test_guard_client_connection_error_is_transient() -> None:
    def boom(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=req)

    with pytest.raises(TransientError, match="ConnectError"):
        client(httpx.MockTransport(boom)).complete_json([])
