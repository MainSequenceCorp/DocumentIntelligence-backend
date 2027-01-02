"""Public version-one request contracts. No URLs, executable schemas or model prompts."""

from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

BASE = "/api/document-intelligence/v1/"
HEADERS = (
    "supplier_name",
    "supplier_tax_id",
    "buyer_name",
    "buyer_tax_id",
    "document_number",
    "issue_date",
    "currency",
    "subtotal",
    "tax",
    "total",
)
LINES = ("description", "quantity", "unit_price", "tax", "tax_rate", "amount_basis", "total")
INSPECTION = ("equipment_id", "inspection_date")
FIELDS = (*HEADERS, *("line_items." + f for f in LINES), *INSPECTION)
KINDS = {
    "profiles": "profile_revision",
    "policies": "policy_revision",
    "provider-bindings": "binding_revision",
}
Key = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}$")]
Ref = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,62}@v?[1-9][0-9]{0,7}$")]
Opaque = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-][a-zA-Z0-9_.:-]{0,159}$")]
Media = Literal["application/pdf", "image/png", "image/jpeg"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)

    def data(self):
        return self.model_dump(mode="json")


class EvidenceRequest(Model):
    citation_uids: list[UUID] = Field(min_length=1, max_length=32)

    @field_validator("citation_uids")
    @classmethod
    def unique(cls, value):
        if len(set(value)) != len(value):
            raise ValueError("Duplicate citation")
        return value


class Document(Model):
    external_key: Opaque


class Upload(Model):
    kind: Literal["upload"]


class ArtifactInput(Model):
    kind: Literal["artifact"]
    artifact_uid: UUID
    artifact_revision: str = Field(
        pattern=r"^sha256:[0-9a-f]{64}$",
        description="Snapshot digest. Must equal sha256 followed by a colon and content_sha256.",
    )


class Specification(Model):
    profile: Ref
    policy: Ref
    purpose: Key
    fields: list[str] = Field(min_length=1, max_length=len(FIELDS))

    @field_validator("fields")
    @classmethod
    def allowed(cls, fields):
        if len(set(fields)) != len(fields) or not set(fields) <= set(FIELDS):
            raise ValueError("Invalid field selection")
        return fields


class RunRequest(Specification):
    version_uid: UUID


class Copy(Model):
    content_sha256: str = Field(pattern="^[0-9a-f]{64}$")
    byte_length: int = Field(gt=0, strict=True)
    media_type: Media
    input: Annotated[Upload | ArtifactInput, Field(discriminator="kind")]

    @model_validator(mode="after")
    def artifact_snapshot(self):
        if (
            self.input.kind == "artifact"
            and self.input.artifact_revision != "sha256:" + self.content_sha256
        ):
            raise ValueError("Artifact snapshot revision must match the pinned digest")
        return self


class Version(Copy):
    source_revision: Opaque
    expected_head_revision: int = Field(ge=0, strict=True)
    advance_head: bool = True
    extraction: Specification | None = None


class VersionItem(Model):
    version_uid: UUID


class ArtifactItem(Copy, Document):
    source_revision: Opaque
    input: ArtifactInput
    advance_head: Literal[False] = False


class Manifest(Model):
    kind: Literal["manifest"]
    items: list[VersionItem | ArtifactItem] = Field(min_length=1, max_length=1000)


class Prefix(Model):
    kind: Literal["artifact_prefix"]
    bucket_uid: UUID
    prefix: str = Field(max_length=512, min_length=2)
    recursive: bool = False

    @field_validator("prefix")
    @classmethod
    def folder(cls, v):
        if (
            not v.endswith("/")
            or any(p in {"", ".", ".."} for p in v[:-1].split("/"))
            or any(c in v for c in "\\%:?#")
            or not v.isprintable()
        ):
            raise ValueError("Invalid prefix")
        return v


class BatchRequest(Specification):
    source: Annotated[Manifest | Prefix, Field(discriminator="kind")]


class BindingConfig(Model):
    provider: Key
    model: str = Field(pattern=r"^[\w][\w./:-]{0,119}$")
    credential_uid: UUID
    mode: Literal["native_pdf", "page_images", "native_pdf_and_images"]
    region: Key
    retention_approved: bool
    qualified: bool = False


class ProfileConfig(Model):
    template: Literal["purchase", "inspection"]
    fields: list[str] = Field(min_length=1, max_length=len(FIELDS))

    @model_validator(mode="after")
    def check_fields(self):
        allowed = set(INSPECTION if self.template == "inspection" else FIELDS) - (
            set(INSPECTION) if self.template == "purchase" else set()
        )
        if not set(self.fields) <= allowed or len(set(self.fields)) != len(self.fields):
            raise ValueError("Invalid profile")
        return self


class PolicyConfig(Model):
    profiles: list[Ref] = Field(min_length=1, max_length=20)
    binding: Ref
    purposes: list[Key] = Field(min_length=1, max_length=20)
    region: Key
    full_document: Literal[True]
    media: list[Media] = Field(min_length=1, max_length=3)
    max_bytes: int = Field(default=16777216, gt=0, le=16777216)
    max_pages: int = Field(default=100, ge=1, le=100)
    calls_per_day: int = Field(default=100, ge=1, le=10000)
    number_format: Literal["en", "de", "auto"] = "en"
    inference_content_ttl: int | None = Field(
        # Old receipt digests must remain valid when this opt-in field is absent.
        exclude_if=lambda value: value is None,
        default=None,
        ge=60,
        le=2592000,
        description="Opt in to deleting this run's dedicated Main Sequence conversation content after the given seconds.",
    )
    result_ttl: int = Field(default=86400, ge=60, le=2592000)


Config = BindingConfig | ProfileConfig | PolicyConfig
CONFIGS = {"provider-bindings": BindingConfig, "profiles": ProfileConfig, "policies": PolicyConfig}


class Draft(Model):
    key: Key
    config: Config


class Edit(Model):
    config: Config
