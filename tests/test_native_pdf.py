"""Exercise the installed SDK, intercepting only its HTTP transport."""

import base64
import hashlib
import json
from contextlib import nullcontext
from unittest.mock import Mock
from uuid import uuid4

import pytest
import requests
from check_invoice import check_invoice
from mainsequence.client import inference
from pypdf import PdfWriter
from sample_invoice import invoice

from src.document_intelligence.native_pdf import (
    MAX_BYTES,
    Binding,
    evidence,
    extract,
    read_result,
)
from src.document_intelligence.purchase import Extraction, ReviewRequired, validate_segments


@pytest.fixture
def pdf(tmp_path):
    path = tmp_path / "input.pdf"
    path.write_bytes(invoice())
    return path


@pytest.fixture
def binding():
    return Binding("openai-codex", "test-model", uuid4(), uuid4())


@pytest.fixture
def run_dir(tmp_path):
    return tmp_path / "private"


@pytest.fixture
def answer():
    return {
        "segments": [
            {
                "first_page": 1,
                "last_page": 9,
                "classification": "supplier_invoice",
                "evidence": {"page": 1, "quote": "Supplier invoice"},
                "fields": [
                    dict(
                        name="document_number",
                        value="AFS-008461",
                        page=1,
                        quote="Invoice number: AFS-008461",
                    ),
                    dict(name="currency", value="USD", page=9, quote="Currency: USD"),
                    dict(name="subtotal", value="840.00", page=9, quote="Subtotal: 840.00"),
                    dict(name="tax", value="67.20", page=9, quote="Tax: 67.20"),
                    dict(name="total", value="907.20", page=9, quote="Total: 907.20"),
                ],
            }
        ]
    }


@pytest.fixture
def transport(monkeypatch, pdf, run_dir, answer, binding):
    session = Mock()
    monkeypatch.setattr(inference.utils, "build_session", lambda **kw: nullcontext(session))
    monkeypatch.setattr(inference.utils.loaders, "refresh_headers", lambda **kw: {})
    monkeypatch.setattr(inference.utils, "API_ENDPOINT", "https://example.invalid/api/v1")
    raw = pdf.read_bytes()
    descriptor = dict(
        type="document",
        media_type="application/pdf",
        bytes=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
    )
    response = dict(
        request_uid=str(uuid4()),
        conversation_uid=str(uuid4()),
        sequence=1,
        provider=binding.provider,
        model=binding.model,
        error_code="",
        status="completed",
        model_provider_credential_uid=str(binding.credential_uid),
        content_available=True,
        input={"messages": [{"role": "user", "content": [descriptor]}]},
        output={"content": answer},
        usage={"complete": False},
    )
    session.request.return_value = Mock(status_code=200)
    session.request.return_value.json.return_value = response
    return session.request, response


def test_native_pdf_sdk_to_private_result(pdf, run_dir, binding, transport, caplog):
    post, response = transport
    receipt = extract(pdf, run_dir, binding)
    assert receipt["status"] == "completed"
    assert receipt["request_uid"] == response["request_uid"]
    post.assert_called_once()
    assert post.call_args.args == ("POST", "https://example.invalid/api/v1/inference/completions/")
    sent = post.call_args.kwargs
    assert sent["params"] == {"organization_environment_uid": str(binding.environment_uid)}
    assert sent["headers"]["Idempotency-Key"] == receipt["idempotency_key"]
    body = sent["json"]
    assert "conversation_uid" not in body
    assert body["model_provider_credential_uid"] == str(binding.credential_uid)
    assert body["response_schema"] == Extraction.model_json_schema()
    system, user = body["messages"]
    question, document = user["content"]
    assert document == {
        "type": "document",
        "media_type": "application/pdf",
        "data": base64.b64encode(pdf.read_bytes()).decode(),
    }
    assert (run_dir.stat().st_mode & 0o777) == 0o700
    for name in ("receipt.json", "result.json"):
        assert ((run_dir / name).stat().st_mode & 0o777) == 0o600
    for private in ("AFS-008461", "907.20", document["data"]):
        assert private not in system["content"] + question["text"] + caplog.text + json.dumps(
            receipt
        )
    check_invoice(pdf, run_dir)
    with pytest.raises(FileExistsError):
        extract(pdf, run_dir, binding)
    with pytest.raises(ReviewRequired, match="unknown_citation"):
        evidence(pdf, run_dir, str(uuid4()))
    pdf.write_bytes(pdf.read_bytes() + b"\n")
    with pytest.raises(ReviewRequired, match="original_changed"):
        evidence(pdf, run_dir, str(uuid4()))
    (run_dir / "result.json").write_bytes(b"{}")
    with pytest.raises(ReviewRequired, match="digest_mismatch"):
        read_result(run_dir)
    post.assert_called_once()


@pytest.mark.parametrize("problem", ["empty", "damaged", "encrypted", "too_many_pages", "oversize"])
def test_input_limits_before_dispatch(pdf, run_dir, binding, transport, problem):
    if problem in ("encrypted", "too_many_pages"):
        writer = PdfWriter()
        for _ in range(101 if problem == "too_many_pages" else 1):
            writer.add_blank_page(100, 100)
        if problem == "encrypted":
            writer.encrypt("sample")
        writer.write(pdf)
    else:
        pdf.write_bytes(
            {"empty": b"", "damaged": b"%PDF-1.6", "oversize": b"%PDF-" + bytes(MAX_BYTES)}[problem]
        )
    with pytest.raises(ReviewRequired):
        extract(pdf, run_dir, binding)
    transport[0].assert_not_called()
    assert not run_dir.exists()


@pytest.mark.parametrize(
    "problem",
    [
        "missing_page",
        "wrong_page",
        "unknown_key",
        "duplicate_field",
        "fabricated_value",
        "bad_quote",
        "bad_digest",
        "unavailable",
        "wrong_model",
        "incomplete",
        "wrong_credential",
        "partial_decimal",
        "partial_identifier",
        "malformed_descriptor",
        "negative_amount",
    ],
)
def test_bad_result_never_published(pdf, run_dir, binding, transport, problem):
    post, response = transport
    segment = response["output"]["content"]["segments"][0]
    fact = segment["fields"][-1]
    if problem == "missing_page":
        segment["first_page"] = 2
    elif problem == "wrong_page":
        fact["page"] = 8
    elif problem == "unknown_key":
        fact["extra"] = "bad"
    elif problem == "duplicate_field":
        segment["fields"].append(fact)
    elif problem == "fabricated_value":
        fact["value"] = "7.20"
    elif problem == "bad_quote":
        fact["quote"] = "Not there: 907.20"
    elif problem == "bad_digest":
        response["input"]["messages"][0]["content"][0]["sha256"] = "f" * 64
    elif problem == "unavailable":
        response["content_available"] = False
    elif problem == "wrong_model":
        response["model"] = "different"
    elif problem == "wrong_credential":
        response["model_provider_credential_uid"] = str(uuid4())
    elif problem == "partial_decimal":
        fact.update(value="907", quote="Total: 907")
    elif problem == "partial_identifier":
        segment["fields"][0].update(value="008461", quote="008461")
    elif problem == "malformed_descriptor":
        response["input"]["messages"] = [None]
    elif problem == "negative_amount":
        fact.update(value="-907.20")
    else:
        response["status"] = "dispatching"
    receipt = extract(pdf, run_dir, binding)
    assert receipt["status"] in ("needs_review", "dispatch_unknown")
    assert not (run_dir / "result.json").exists()
    post.assert_called_once()


def test_missing_fact_is_omitted_and_flagged(pdf, run_dir, binding, transport):
    post, response = transport
    response["output"]["content"]["segments"][0]["fields"].pop()
    receipt = extract(pdf, run_dir, binding)
    assert receipt["status"] == "needs_review"
    payload = read_result(run_dir)
    assert payload["warning_codes"] == ["missing_total"]
    assert "total" not in payload["segments"][0]["fields"]
    post.assert_called_once()


def test_ambiguous_evidence_is_not_published(pdf, run_dir, binding, transport):
    post, response = transport
    segment = response["output"]["content"]["segments"][0]
    segment["evidence"] = {"page": 9, "quote": "Invoice"}
    # Page 9 has two occurrences of 9 in the footer.
    segment["fields"][-1].update(value="9", quote="9")
    receipt = extract(pdf, run_dir, binding)
    assert receipt["error_code"] == "citation_unverified"
    assert not (run_dir / "result.json").exists()
    post.assert_called_once()


@pytest.mark.parametrize("failure", ["timeout", "refused"])
def test_no_retry_or_fallback(pdf, run_dir, binding, transport, failure):
    post, response = transport
    if failure == "timeout":
        post.side_effect = requests.Timeout()
    else:
        post.return_value.status_code = 502
        response.update(status="failed", error_code="provider_http_400")
    receipt = extract(pdf, run_dir, binding)
    assert receipt["status"] == ("dispatch_unknown" if failure == "timeout" else "failed")
    assert json.loads((run_dir / "receipt.json").read_bytes()) == receipt
    post.assert_called_once()
    assert not (run_dir / "result.json").exists()


def test_arithmetic_does_not_replace_a_printed_amount(answer):
    segment = answer["segments"][0]
    segment["last_page"] = 1
    for f in segment["fields"]:
        f["page"] = 1
    text = "Supplier invoice\n" + "\n".join(f["quote"] for f in segment["fields"])
    text = text.replace("907.20", "907.21")
    segment["fields"][-1].update(value="907.21", quote="Total: 907.21")
    (out,) = validate_segments(Extraction.model_validate(answer), [text], "a" * 64)
    assert out["warning_codes"] == ["amount_mismatch"]
    assert out["fields"]["total"]["value"] == "907.21"
