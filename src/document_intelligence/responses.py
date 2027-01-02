"""Versioned read models shared by OpenAPI and the worker publication boundary."""

from typing import Literal
from uuid import UUID

from .contracts import Config, Media, Model, ProfileConfig


class TextEvidence(Model):
    citation_uid: UUID
    media_type: Literal["text/plain"]
    text: str


class VisualEvidence(Model):
    citation_uid: UUID
    media_type: Literal["image/png"]
    png_base64: str


class EvidenceBatch(Model):
    items: list[TextEvidence | VisualEvidence]


class Failure(Model):
    code: str
    retryable: bool
    request_uid: UUID


class AvailablePolicy(Model):
    ref: str
    profiles: list[str]
    purposes: list[str]
    media: list[Media]
    max_pages: int
    max_bytes: int
    number_format: Literal["en", "de", "auto"] = "en"
    mode: str


class Capabilities(Model):
    api_version: Literal[1]
    roles: list[str]
    profiles: dict[str, ProfileConfig]
    policies: list[AvailablePolicy]
    result_versions: list[str]
    inputs: list[str]
    max_pdf_pages: int
    max_images: int
    max_bytes: int


class PageOf[T](Model):
    items: list[T]
    next_cursor: UUID | None
    last_cursor: UUID | None


class Head(Model):
    document_uid: UUID
    head_revision: int
    head_version_uid: UUID | None


class Registered(Head):
    version_uid: UUID


class Restaged(Model):
    document_uid: UUID
    version_uid: UUID
    copy_uid: UUID


class History(Model):
    document_uid: UUID
    version_uid: UUID
    source_revision: str
    byte_length: int
    media_type: Media
    content_sha256: str
    page_count: int
    implicit_run_uid: UUID | None


class RunStatus(Model):
    run_uid: UUID
    batch_uid: UUID
    version_uid: UUID
    status: Literal[
        "queued",
        "running",
        "retry_wait",
        "waiting_provider",
        "completed",
        "cancelled",
        "failed",
        "expired",
        "needs_review",
    ]
    stage: str
    attempt_count: int
    purpose: str
    profile: str
    policy: str
    fields: list[str]
    warning_codes: list[str]
    error_code: str | None
    result_available: bool
    retry_after: int | None
    created: int
    preview: bool


class Launch(Model):
    status_url: str
    results_url: str
    job_uid: UUID | None
    job_run_uid: UUID | None


class Accepted(RunStatus, Launch):
    pass


class AcceptedVersion(Accepted, Registered):
    pass


class Batch(Launch):
    batch_uid: UUID
    status: str
    total: int | None
    coverage: Literal["pending", "partial", "complete"]
    created: int
    error_code: str | None
    retry_after: int | None
    storage: dict[str, str]


class Item(Model):
    item_uid: UUID
    ordinal: int
    reused: bool
    version_uid: UUID | None
    run_uid: UUID | None
    status: str
    error_code: str | None
    publication_sequence: int | None
    result_url: str | None


class Progress(Batch):
    finished: int
    counts: dict[str, int]
    job_runs: list[UUID]
    published: int
    single_item: Item | None


class Citation(Model):
    citation_uid: UUID
    page: int
    start: int | None
    end: int | None
    bbox: tuple[float, float, float, float] | None


class Fact(Model):
    value: str
    confidence: float | None
    citations: list[Citation]


class Segment(Model):
    segment_id: str
    pages: list[int]
    classification: Literal[
        "supplier_invoice",
        "credit_note",
        "purchase_receipt",
        "inspection",
        "unrelated",
        "uncertain",
    ]
    confidence: float | None
    citations: list[Citation]
    fields: dict[str, Fact]
    line_items: list[dict[str, Fact]]
    warning_codes: list[str]


class PageSource(Model):
    page: int
    method: Literal["native_pdf", "page_images"]
    render: dict[str, int | str] | None
    text_sha256: str | None
    image_sha256: str | None


class Provenance(Model):
    request_uid: UUID
    conversation_uid: UUID
    provider: str
    model: str
    sdk_version: str
    settings_digest: str
    task_version: str
    profile: str
    policy: str
    usage: dict
    decoder: str
    pages: list[PageSource]


class Result(Model):
    schema_version: Literal["document-result@v1"]
    document_uid: UUID
    version_uid: UUID
    run_uid: UUID
    content_sha256: str
    page_count: int
    segments: list[Segment]
    warning_codes: list[str]
    provenance: Provenance


class Configuration(Model):
    uid: UUID
    state: Literal["draft", "published", "disabled", "revoked"]
    revision: int
    ref: str
    config: Config
    number: int


class BindingCheck(Model):
    available: bool
    native_pdf_qualified_by_operator: bool | None = None
    provider_call: Literal[False]


class Summary(Model):
    states: dict[str, int]
    tokens: int
    unresolved: int
    failed_cleanup: int
    oldest_wait_seconds: int
