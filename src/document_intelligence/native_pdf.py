"""Local, single-owner pilot. No public upload surface or background retries."""

import io
import json
import logging
import os
import tempfile
import unicodedata
from dataclasses import asdict, dataclass
from importlib.metadata import version
from pathlib import Path
from uuid import UUID, uuid4

import pypdf
from mainsequence.client import InferenceClient, inference_pdf_part
from mainsequence.client.exceptions import ApiError
from mainsequence.client.inference import (
    InferenceExecutionError,
    InferenceResult,
    InferenceTransportError,
)
from mainsequence.client.utils import AuthError
from pydantic import ValidationError

from .purchase import PROFILE, TASK, Extraction, ReviewRequired, sha256, validate_segments

MAX_BYTES = 16 * 1024 * 1024
MAX_PAGES = 100
MAX_CHARACTERS = 200_000
POLICY = "native-pdf-pilot@1"
SCHEMA = "document-result@v1"


@dataclass(frozen=True)
class Binding:
    provider: str
    model: str
    credential_uid: UUID
    environment_uid: UUID | None = None  # Workloads derive the Environment server-side.


def encode(value: dict) -> bytes:
    return json.dumps(value, sort_keys=True, allow_nan=False, default=str).encode()


def write_private(path: Path, value: dict) -> str:
    """Publish a complete mode-0600 file in a private run directory."""
    data = encode(value)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as out:
        out.write(data)
        out.flush()
        os.fsync(out.fileno())
        out.close()
        os.replace(out.name, path)
    return sha256(data)


def read_pdf(path: Path) -> tuple[bytes, pypdf.PdfReader]:
    with path.open("rb") as source:
        raw = source.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES or not raw.startswith(b"%PDF-"):
        raise ReviewRequired("invalid_pdf_or_size")
    # Parser warnings may quote bytes of the input.
    logging.getLogger("pypdf").setLevel(logging.CRITICAL)
    try:
        reader = pypdf.PdfReader(io.BytesIO(raw), strict=True)
        if reader.is_encrypted or not 1 <= len(reader.pages) <= MAX_PAGES:
            raise ReviewRequired("encrypted_or_page_limit")
        root = reader.root_object
        if any(key in root for key in ("/OpenAction", "/AA", "/AcroForm")) or any(
            key in root.get("/Names", {}) for key in ("/JavaScript", "/EmbeddedFiles")
        ):
            raise ReviewRequired("unsupported_pdf_features")
    except ReviewRequired:
        raise
    except Exception:
        raise ReviewRequired("unreadable_pdf") from None
    return raw, reader


def page_texts(reader: pypdf.PdfReader) -> list[str]:
    """Only for verifying model citations after inference and on evidence reads."""
    pages = []
    remaining = MAX_CHARACTERS
    for page in reader.pages:
        try:
            text = unicodedata.normalize("NFC", page.extract_text())
        except Exception:
            raise ReviewRequired("unreadable_evidence") from None
        text = text.replace("\r\n", "\n").replace("\r", "\n")
        remaining -= len(text)
        if remaining < 0:
            raise ReviewRequired("evidence_text_limit")
        pages.append(text)
    return pages


def validated_payload(
    response: InferenceResult, receipt: dict, reader: pypdf.PdfReader, binding: Binding
) -> dict:
    recorded = response.input or {}
    messages = recorded.get("messages")
    if not isinstance(messages, list):
        raise ReviewRequired("recorded_request_mismatch")
    parts = []
    for message in messages:
        if not isinstance(message, dict):
            raise ReviewRequired("recorded_request_mismatch")
        content = message.get("content")
        if isinstance(content, str):
            continue
        if not isinstance(content, list) or not all(isinstance(p, dict) for p in content):
            raise ReviewRequired("recorded_request_mismatch")
        parts.extend(p for p in content if p.get("type") != "text")
    descriptor = dict(
        type="document",
        media_type="application/pdf",
        bytes=receipt["byte_length"],
        sha256=receipt["content_sha256"],
    )
    if (
        parts != [descriptor]
        or response.provider != binding.provider
        or response.model != binding.model
        or response.model_provider_credential_uid != str(binding.credential_uid)
    ):
        raise ReviewRequired("recorded_request_mismatch")
    if not response.content_available or not response.output:
        raise ReviewRequired("output_unavailable")
    reply = Extraction.model_validate(response.output.get("content"))
    pages = page_texts(reader)
    segments = validate_segments(reply, pages, receipt["content_sha256"])
    return {
        "schema_version": SCHEMA,
        **{
            key: receipt[key]
            for key in ("document_uid", "version_uid", "run_uid", "content_sha256", "page_count")
        },
        "segments": segments,
        "warning_codes": sorted({w for s in segments for w in s["warning_codes"]}),
        "provenance": {
            "profile": PROFILE,
            "policy": POLICY,
            "task_version": "purchase-headers@1",
            "settings_digest": receipt["settings_digest"],
            "provider": response.provider,
            "model": response.model,
            "request_uid": response.request_uid,
            "conversation_uid": response.conversation_uid,
            "sdk_version": version("mainsequence"),
            "decoder": f"pypdf/{pypdf.__version__}",
            "usage": response.usage,
            "pages": [
                dict(page=n, method="native_pdf", text_sha256=sha256(text.encode()))
                for n, text in enumerate(pages, 1)
            ],
        },
    }


def extract(path: Path, run_dir: Path, binding: Binding) -> dict:
    """Claim a new run directory before sending. Never resubmit an existing run."""
    raw, reader = read_pdf(path)
    client = InferenceClient(organization_environment_uid=binding.environment_uid)
    schema = Extraction.model_json_schema()
    request = dict(
        provider=binding.provider,
        model=binding.model,
        model_provider_credential_uid=binding.credential_uid,
        messages=[
            {"role": "system", "content": TASK},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": f"Read all {len(reader.pages)} pages of this PDF."},
                    inference_pdf_part(raw),
                ],
            },
        ],
        response_schema=schema,
    )
    run_dir.mkdir(mode=0o700, exist_ok=False)
    receipt_path = run_dir / "receipt.json"
    receipt = dict(
        run_uid=str(uuid4()),
        document_uid=str(uuid4()),
        version_uid=str(uuid4()),
        content_sha256=sha256(raw),
        byte_length=len(raw),
        page_count=len(reader.pages),
        settings_digest=sha256(
            encode(
                dict(
                    binding=asdict(binding),
                    task=TASK,
                    policy=POLICY,
                    profile=PROFILE,
                    schema=schema,
                )
            )
        ),
        request_digest=sha256(encode(request)),
        status="dispatching",
    )
    receipt["idempotency_key"] = "document-" + receipt["run_uid"]
    write_private(receipt_path, receipt)
    try:
        response = client.complete(**request, idempotency_key=receipt["idempotency_key"])
    except InferenceExecutionError as exc:
        receipt.update(
            status="dispatch_unknown" if exc.result.status == "unknown" else "failed",
            request_uid=exc.result.request_uid,
            error_code=exc.result.error_code,
        )
    except InferenceTransportError:
        receipt.update(status="dispatch_unknown", error_code="transport_error")
    except AuthError:
        receipt.update(status="failed", error_code="authentication_required")
    except ApiError as exc:
        definitive = exc.status_code is not None and 400 <= exc.status_code < 500
        receipt.update(
            status="failed" if definitive else "dispatch_unknown",
            error_code=f"platform_http_{exc.status_code}",
        )
    else:
        receipt.update(request_uid=response.request_uid, conversation_uid=response.conversation_uid)
        if response.status != "completed":
            receipt.update(status="dispatch_unknown", error_code="inference_incomplete")
        else:
            receipt.update(status="validating")
            write_private(receipt_path, receipt)
            try:
                payload = validated_payload(response, receipt, reader, binding)
            except (ReviewRequired, ValidationError) as exc:
                reason = str(exc) if isinstance(exc, ReviewRequired) else "schema_invalid"
                receipt.update(status="needs_review", error_code=reason)
            else:
                digest = write_private(run_dir / "result.json", payload)
                receipt.update(
                    payload_digest=digest,
                    status="needs_review" if payload["warning_codes"] else "completed",
                )
    write_private(receipt_path, receipt)
    return receipt


def read_result(run_dir: Path) -> dict:
    receipt = json.loads((run_dir / "receipt.json").read_bytes())
    if not receipt.get("payload_digest") or receipt["status"] not in ("completed", "needs_review"):
        raise ReviewRequired("result_unavailable")
    data = (run_dir / "result.json").read_bytes()
    if sha256(data) != receipt["payload_digest"]:
        raise ReviewRequired("result_digest_mismatch")
    return json.loads(data)


def evidence(path: Path, run_dir: Path, citation_uid: str) -> str:
    result = read_result(run_dir)
    raw, reader = read_pdf(path)
    if sha256(raw) != result["content_sha256"]:
        raise ReviewRequired("original_changed")
    for segment in result["segments"]:
        for item in (segment, *segment["fields"].values()):
            for cite in item["citations"]:
                if cite["citation_uid"] == citation_uid:
                    index = cite["page"] - 1
                    text = page_texts(reader)[index]
                    if sha256(text.encode()) != result["provenance"]["pages"][index]["text_sha256"]:
                        raise ReviewRequired("evidence_changed")
                    return text[cite["start"] : cite["end"]]
    raise ReviewRequired("unknown_citation")
