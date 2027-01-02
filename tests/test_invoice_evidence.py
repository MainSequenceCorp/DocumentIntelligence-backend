"""Offline adversarial controls for the v3 purchase task."""

import io
import subprocess
from types import SimpleNamespace

import pytest
from pypdf import PdfWriter
from pypdf.generic import ArrayObject, DictionaryObject, NameObject, TextStringObject

from src.document_intelligence import engine
from src.document_intelligence import invoice_evidence as proof
from src.document_intelligence.purchase import ReviewRequired
from src.document_intelligence.store import Fault
from src.document_intelligence.worker import provider_failure


@pytest.mark.parametrize(
    "printed,style",
    [
        ("Ausgestellt am 8. März 2026", "de"),
        ("Issue date: March 8, 2026", "en"),
        ("Date 8 Mar. 2026", "en"),
        ("Date: 08.03.2026", "auto"),
        ("Invoice date 2026-03-08", "en"),
        ("Datum: 8. März\n2026", "auto"),
    ],
)
def test_localized_calendar_date(printed, style):
    proof.check_date("2026-03-08", printed, style)


@pytest.mark.parametrize(
    "printed", ["12/21/2026", "21/12/2026", "21. Dez. 2026", "December 21st, 2026"]
)
def test_unique_order_date(printed):
    proof.check_date("2026-12-21", printed, "auto")


@pytest.mark.parametrize(
    "value,printed",
    [
        ("2026-02-29", "29 February 2026"),
        ("2026-03-08", "08/03/2026"),
        ("2026-03-08", "8.3.26"),
        ("2026-03-08", "March 9, 2026"),
        ("2026-03-08", "08.03.2026 or 09.03.2026"),
        ("2026-03-08", "12026-03-08"),
        ("2026-03-08", "2026-03-080"),
        ("2026-03-08", "March 8, 2026 due March 9, 2026"),
    ],
)
def test_date_controls(value, printed):
    with pytest.raises(ReviewRequired):
        proof.check_date(value, printed, "auto")


@pytest.mark.parametrize(
    "printed,value,style",
    [
        ("Summe: € 1.234,56", "1234.56", "auto"),
        ("Total USD 1,234.56", "1234.56", "auto"),
        ("Summe 1\u202f234,56 EUR", "1234.56", "de"),
        ("Betrag −12,30", "-12.30", "de"),
        ("Amount 1,234", "1234", "en"),
        ("Betrag: 1.234", "1234", "de"),
    ],
)
def test_exact_decimal(printed, value, style):
    proof.check_amount(value, printed, style)


@pytest.mark.parametrize(
    "printed,value,style",
    [
        ("Summe: 1.234,56", "1234.56", "en"),
        ("Total: 1,234.56", "1234.56", "de"),
        ("Total 1,234", "1234", "auto"),
        ("Summe 1.234", "1.234", "auto"),
        ("Amount (123.45)", "123.45", "en"),
        ("Amount − 123.45", "123.45", "en"),
        ("Betrag -€ 123,45", "123.45", "auto"),
        ("Total 123.45-", "123.45", "en"),
        ("Alt 12.00 neu 14.00", "12.00", "auto"),
        ("Total USD 12.00", "12.0", "auto"),
        ("Tax 20%", "20", "en"),
        ("Total 1.23.45", "23.45", "auto"),
        ("Total 1 123.45", "123.45", "en"),
        ("Summe 1.234,56", "1234.57", "auto"),
    ],
)
def test_ambiguous_or_altered_amount(printed, value, style):
    with pytest.raises(ReviewRequired):
        proof.check_amount(value, printed, style)


def test_unique_context_preserves_original_offsets():
    page = proof.Page("Rechnung\nKopie\nRechnung\nNummer :\n A-19")
    with pytest.raises(ReviewRequired, match="citation_ambiguous"):
        page.locate(SimpleNamespace(page=1, quote="Rechnung"))
    where = page.locate(SimpleNamespace(page=1, quote="Rechnung Nummer:A-19"))
    assert page.original[where["start"] : where["end"]] == "Rechnung\nNummer :\n A-19"


@pytest.mark.parametrize(
    "printed,quote",
    [
        ("123.45", "23.45"),
        ("12.345", "12.34"),
        ("- € 12,00", "12,00"),
        ("X-1234", "1234"),
        ("1 234,56", "234,56"),
        ("Saldo 12.30", "Saldo 12.31"),
        ("Nummer 4 2", "Nummer 42"),
        ("Total: 1.200,00", "Total: 1.200"),
        ("Total: 123.00-", "Total: 123.00"),
    ],
)
def test_no_fuzzy_or_truncated_matches(printed, quote):
    with pytest.raises(ReviewRequired):
        proof.Page(printed).locate(SimpleNamespace(page=1, quote=quote))


def annotation_pdf(uri, *, action="/URI", chained=False, additional=False):
    writer = PdfWriter()
    page = writer.add_blank_page(150, 150)
    item = DictionaryObject(
        {NameObject("/S"): NameObject(action), NameObject("/URI"): TextStringObject(uri)}
    )
    if chained:
        item[NameObject("/Next")] = DictionaryObject({NameObject("/S"): NameObject("/Launch")})
    link = DictionaryObject({NameObject("/Subtype"): NameObject("/Link"), NameObject("/A"): item})
    if additional:
        link[NameObject("/AA")] = DictionaryObject()
    page[NameObject("/Annots")] = writer._add_object(ArrayObject([writer._add_object(link)]))
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest.mark.parametrize(
    "uri,options",
    [
        ("javascript:alert(1)", {}),
        ("file:///tmp/no", {}),
        ("relative", {}),
        ("https://user@example.invalid", {}),
        ("https://example.invalid", {"chained": True}),
        ("https://example.invalid", {"additional": True}),
        ("https://example.invalid", {"action": "/Launch"}),
        ("https://example.invalid", {"action": "/JavaScript"}),
    ],
)
def test_unsafe_annotations_rejected(uri, options):
    with pytest.raises(Fault, match="pdf_unsupported_content"):
        engine.decode(annotation_pdf(uri, **options))


@pytest.mark.parametrize(
    "uri", ["https://example.invalid/path", "http://example.invalid", "mailto:test@example.invalid"]
)
def test_inert_annotations_are_never_followed(uri):
    assert engine.decode(annotation_pdf(uri)) == {"media_type": "application/pdf", "page_count": 1}


@pytest.mark.parametrize(
    "error,code",
    [
        (subprocess.TimeoutExpired("private", 22), "decoder_timeout"),
        (subprocess.CalledProcessError(9, "private"), "decoder_unavailable"),
        (OSError("private"), "decoder_unavailable"),
    ],
)
def test_decoder_service_failures_are_safe(monkeypatch, error, code):
    def fail(*args, **kwargs):
        raise error

    monkeypatch.setattr(engine.subprocess, "run", fail)
    with pytest.raises(Fault) as caught:
        engine.decode(b"%PDF-")
    assert (caught.value.status, caught.value.code) == (503, code)


@pytest.mark.parametrize(
    "error,code",
    [
        ("provider_http_400", "provider_input_refused"),
        ("provider_http_403", "provider_access_denied"),
        ("provider_http_429", "provider_throttled"),
        ("provider_http_503", "provider_unavailable"),
        ("private-prompt", "provider_failed"),
    ],
)
def test_provider_diagnostics_are_closed(error, code):
    assert provider_failure(SimpleNamespace(status="failed", error_code=error)) == ("failed", code)
    assert provider_failure(SimpleNamespace(status="unknown", error_code=error)) == (
        "needs_review",
        "dispatch_unknown",
    )


@pytest.mark.parametrize(
    "line,quote,field,reason",
    [
        ("Payment due: 2026-03-08", "2026-03-08", "issue_date", "date_label_conflict"),
        ("Zahlbar bis: 8. März 2026", "8. März 2026", "issue_date", "date_label_conflict"),
        ("Subtotal: 10.00", "10.00", "total", "amount_label_conflict"),
        ("Zwischensumme: 10,00", "Zwischensumme: 10,00", "total", "amount_label_conflict"),
    ],
)
def test_conflicting_header_labels(line, quote, field, reason):
    page = proof.Page(line)
    where = page.locate(SimpleNamespace(page=1, quote=quote))
    with pytest.raises(ReviewRequired, match=reason):
        page.header_context(where, field)


@pytest.mark.parametrize(
    "name,value,quote",
    [
        ("document_number", "92", "Invoice: XY/92"),
        ("document_number", "XY", "Invoice: XY/92"),
        ("currency", "USD", "Price $12.30"),
        ("total", "1", "Row 1 Service 9.00"),
        ("total", "20", "VAT 20%"),
        ("total", "9.00", "Price 9.00, due 10.00"),
    ],
)
def test_no_fragment_or_unproven_field(name, value, quote):
    fact = engine.Value(name=name, value=value, quote=quote, page=1, bbox=[])
    with pytest.raises(ReviewRequired):
        proof.verify(fact, quote, "auto", line=name == "total")


def test_complete_tokens_only_and_overlapping_duplicates():
    page = proof.Page("Rechnung\nRechnungsnummer: 1")
    assert page.locate(SimpleNamespace(page=1, quote="Rechnung"))["start"] == 0
    with pytest.raises(ReviewRequired, match="citation_ambiguous"):
        proof.Page("A A A").locate(SimpleNamespace(page=1, quote="A A"))
