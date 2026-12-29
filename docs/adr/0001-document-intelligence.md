# ADR 0001 · DocumentIntelligence as a MainSequence service

**29 December 2026 · Architecture agreed · Implementation pending**

This decision supersedes the standalone extraction library proposal at
`cba064f` in the former GitHub-only repository. The public integration is an
authenticated API. This ADR describes proposed contracts and acceptance
criteria. No service, provider, storage grant or deployment is assumed live.

## Decision and ownership

Run DocumentIntelligence as a standalone service in
[`MainSequenceCorp/DocumentIntelligence-backend`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend).
MainSequence initialized this private `python_vite` repository on `main`
at [`6617280`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/commit/6617280965bc7804a37a491aec492d225ea87274).
The scaffold provides a [FastAPI entry point](../../api/app/main.py),
a [Python package](../../src/) and a [Vite + React site](../../web/).
There are no extraction endpoints or deployment workflows in that revision.

Implement processing in `src/`, separately executable workers in `jobs/` and
the administration site in `web/`. Keep the workspace, dependency locks,
application storage, release identities and operational policies independent
from ERP and the connectors. Deployments require a separate release decision.

A library in each connector duplicates provider administration, native
decoders, retry handling, cost accounting and audit controls. A service adds
a network hop, a recipient of private documents and a shared failure domain.
Accept those costs in exchange for centralized processing policy, independent
scaling and one versioned contract. Limit the impact of outages with durable
queues and caller quotas. Keep a testable internal engine. A future client
SDK may wrap HTTP, polling and retries without executing extraction.

| Owner | Responsibility |
| --- | --- |
| Calling application | Source permissions, document identity and revisions, unchanged originals, business purpose, destination and final review decisions |
| DocumentIntelligence | Authorized ingestion, versioned extraction requests, OCR and model routing, segmentation, validation, provenance, usage and retention |
| MainSequence platform | Workload and user identities, Environment, model catalog and authorized credentials, recorded inference, Artifacts and deployment infrastructure |
| Finance when it is the consumer | Supplier and buyer resolution, duplicate obligations, linking deliveries, drafts, posting and payments |

Google Drive is the first proposed source. Its connector retains folder
discovery, OAuth, permission checks, revision tracking and scheduling.
The service never receives a Drive grant. Other applications can call the
same API without installing ERPConnectorBase or supplying ERP identifiers.

```mermaid
flowchart TD
    Caller[Authorized application] --> Ref[Artifact reference or authenticated upload]
    Ref --> Gate{Access, version and digest verified?}
    Gate -->|No| Reject[Reject before inference]
    Gate -->|Yes| Queue[Record immutable version and enqueue extraction]
    Admin[Configuration site or authorized API client] --> Policy[Published profile and processing policy]
    Policy --> Queue
    Queue --> Read[Worker checks authorization and bounded input]
    Read --> Text[Text and layout extraction]
    Text -->|Insufficient text| OCR[Approved OCR provider]
    Text -->|Usable text| Classify[Classify and extract requested fields]
    OCR --> Classify
    Classify -->|Model required| AI[Approved model or specialized extractor]
    Classify -->|Sufficient local evidence| Validate[Check schema and citations]
    AI --> Validate
    Validate --> Result[Versioned result or review reasons]
    Result --> Caller
    classDef model fill:#ff982e,stroke:#9a4800,color:#18120c
    class OCR,AI model
```

## Document versions and automatic submission

The calling system remains authoritative for its document history. For
example, ERP can keep the original and the current version pointer in its
own system of record. Commit a durable outbox entry with each new source
revision. A dispatcher submits that exact revision through the API, persists
the returned version and extraction IDs, and retries transient failures
until acknowledged.
Resolve conflicts against the source before retrying a version update.
No administrator needs to open the website for an individual document.
Use a stable opaque external document key, an immutable source revision and
a SHA-256 digest of the original bytes. Different document versions and
different extraction runs have separate identities.

All operations below are proposed under `/api/document-intelligence/v1/`.
Derive organization, Environment and caller from authenticated context.
Require a scoped workload grant for unattended operation and an authorized
person for interactive use. Resolve delegated owner and purpose when applicable.
Caller-supplied labels cannot select another tenant or expand access.

| Operation | Contract |
| --- | --- |
| `POST documents/` | Resolve or create a logical document by caller-scoped external key. Return a UUID, nullable head version and concurrency token. |
| `POST documents/{uid}/versions/` | Register a revision with source revision, expected head, digest, byte length, media type and one input. Optionally request extraction in the same operation. Return the version UUID, new head token and optional extraction UUID. |
| `GET documents/{uid}/versions/` | Page through permitted immutable versions and their processing states. Recover a submitted revision by source key. |
| `POST extractions/` | Select a document version, published profile and policy versions, requested fields and purpose. Return 202 and an extraction UUID. A new run can use the same bytes with a new approved policy. |
| `GET extractions/{uid}/` and `GET extractions/{uid}/result/` | Return status and retry guidance, then the authorized result and provenance. An expired result is explicit. |
| `POST extractions/{uid}/cancel/` | Stop future stages where possible and report already dispatched work. Cancellation cannot recall data already sent to a provider. |

**Preferred input.** Supply a MainSequence Artifact UID and immutable revision
when available. Require a short-lived, read-only authorization for this
specific object, caller and purpose. An identifier alone grants nothing.
Confirm the caller may supply it and the worker may read it. Recheck access,
length, digest and type before processing. If the underlying Artifact can
change, pin verified bytes in private temporary storage before accepting
the version. Reject changes or unresolved authorization. Verify these
platform capabilities before enabling reference intake.

**Alternative input.** Accept an authenticated multipart upload of metadata
and one original file. Stream to isolated staging with the same limits and
integrity checks. A failed transfer creates no processable version. Sweep
orphaned uploads. Neither input accepts arbitrary URLs, local paths or
cloud account credentials. Never replace an original with a rendering.

For mutations require an idempotency key scoped to caller and operation.
The same key and payload recover the original outcome, even after the head
advances. Conflicting reuse returns 409. Equal source revision and digest
return the existing version.
A changed digest under the same revision is a conflict. An expected-head
mismatch requires a fresh read and source comparison. Never advance the
head simply because an older message arrived late. Commit the version,
head change, operation record and optional queue entry atomically after
verifying the input. Preserve previous versions.

For example, ERP publishes invoice A-104 revision 7 by Artifact reference.
It loses the response and retries with the same key. One version and one
run exist. Revision 8 is then uploaded through the API. If revision 7
finishes later, ERP records the historical result and applies only the
result matching its current source revision and digest. A new extraction
profile can reprocess revision 8 without generating revision 9.

## Configuration through the site and API

The static site is an administrative client of the same versioned API.
Authorized service clients can provision and update configuration through
that API without browser automation. Ordinary extraction authority grants
no policy editing rights.

- **Profiles** define what to extract. Create a draft, validate it on
  approved examples and publish an immutable revision. The initial
  `purchase-documents@v1` profile classifies supplier invoices, purchase
  receipts, credit notes, unrelated and uncertain material. Define typed
  headers, ordered lines, optionality, constraints and required citations.
  Support trusted custom profiles. Requests can select approved subsets
  of fields. Reject unknown keys, executable code and arbitrary prompts.
- **Processing policies** define how to extract. Record eligible callers,
  provider bindings, permitted regions and purposes, supported media,
  languages, OCR and vision choices, thresholds, limits, spend, retention
  and explicit fallback order. Resolve a published revision at acceptance
  and pin it for the run. Revocation overrides a pinned selection.
- **Provider bindings** distinguish OCR, specialized document extraction
  and AI inference. Reuse the MainSequence model catalog, exact authorized
  credential identity and recorded inference API. A connector's grant does
  not transfer to the service. Check the actual executing worker before
  touching document content. Use protected secret references for external
  processors. Never expose a credential to the site, document or result.
  An external processor or region change requires explicit policy approval.

Expose scoped list, read and create operations for `profiles/`, `policies/`
and `provider-bindings/`. Use version-checked draft edits and explicit
publish or disable actions. Record the actor and effective revision.
Validate authorization and a content-free capability check before enabling
a binding. A failed check blocks affected runs. Never silently substitute
another provider or credential.

## Processing, evidence and recovery

Workers claim bounded jobs with expiring leases and version guards.
Validate the file signature, decoder, dimensions, page limits and deadline
inside an isolated decoder. Prefer usable embedded text. Apply approved OCR,
layout extraction or vision where needed. Treat documents as untrusted
evidence. Disable model tools and external resource retrieval. Meter calls,
pages, tokens, latency and cost per caller. Recheck access and budget before
every external dispatch.

Produce `document-result@v1` with the run and version UUIDs, original digest,
profile and policy revisions, page count, ordered segments, warnings and
processing provenance. Each segment includes a stable ID from the digest
and page bounds, one-based pages, classification, nullable confidence,
typed fields, ordered lines and citations. Cite normalized text offsets or
upright page rectangles. Preserve printed identifiers, ISO dates, decimal
strings and currency. Missing facts remain absent. Never invent a receipt
number or a buyer. Validate citations, coverage and arithmetic separately
from inference. Ambiguous boundaries, unsupported evidence and conflicting
totals require review. Keep mixed packets private until the caller can
safely handle each segment.

Use separate adapters for local operations, synchronous providers and
asynchronous providers. Persist the provider request identity before
dispatch. Reconcile uncertain outcomes before retrying. Poll an existing
provider job instead of paying to start it again. Retry transient failures
with a bounded delay. Require review when prior execution cannot be resolved.
Keep processing unrelated documents.

Cache reuse is optional and requires identical authorization scope, purpose,
digest, requested fields, profile, processing versions and permitted retention.
Check current access on every read. A cache hit cannot decide whether to book a
second invoice. If Gmail and Drive deliver A-104, each source retains its own
delivery identity. Finance determines whether the copies describe one bill.

## Persistent records and lifecycle

Use independent application-owned MetaTables and migrations. Every row has
a UUID, organization and Environment scope, creation time and revision.
Fence mutable writes by expected revision. Enforce scoped foreign keys.
An initial migration will create empty service tables with the constraints
below. No existing consumer data is imported automatically.

| Record | Identity, required fields and lifecycle |
| --- | --- |
| Document | Unique pair of caller ID and external key string within the organization and Environment. Nullable head version UUID until the first verified input. One document has many versions. |
| DocumentVersion | Unique pair of document UUID and source revision string. Immutable digest, length, media type, input kind and source provenance. Temporary storage reference and expiry may be null after cleanup. |
| Profile, Policy, ProviderBinding | Each has a unique scoped pair of logical key and positive revision. Typed configuration and state draft, active or disabled. Published settings are immutable. Secret references are opaque and access controlled. |
| Extraction | One version UUID, profile and policy revision IDs, caller, purpose, field selection, budget and status. States include queued, running, waiting for provider, completed, needs review, failed, cancelled and expired. Lease and result references are nullable. |
| Attempt and Result | Multiple attempts per extraction with stage, request key, nullable remote job ID, usage, timestamps and safe outcome. At most one immutable final result per extraction. A rerun creates a new extraction. |
| Operation and audit | Unique caller, operation and idempotency key, payload digest and outcome reference. Append-only policy and access events record actors and time without document contents. |

Apply independent retention to temporary bytes, results, provider copies,
audit records and recorded inference history. Never log originals, prompts,
raw OCR, identifiers from filenames, signed addresses or secrets. Expired
bytes require a newly authorized copy with the same digest for reprocessing.
Keep accepted business records independent of service cleanup.

## Adoption and verification

1. Verify the MainSequence Artifact permission model, API and worker identity,
   exact model authorization, provider retention and deletion behavior before
   any live document. Use isolated synthetic data for initial verification.
2. Exercise an Artifact and a direct upload through the API with no browser.
   Reject cross-tenant access, a revoked grant, a changed digest, a stale
   head, a repeated key with different bytes and malformed uploads.
3. Race revisions, retry lost replies and interrupt a leased worker. Verify
   no duplicate provider dispatch on a recoverable retry, no stale result
   replaces the latest revision and an unrelated item still completes.
4. Verify configuration publication through the API and site, denied edits,
   budget exhaustion, mixed PDFs, unreadable scans, numberless receipts and
   provider outages. Compare evidence to the exact original.
5. Enable Google Drive first after contracts are published and verified.
   Existing consumers retain their prior path until explicitly migrated.
   To roll back, stop intake and dispatch, reconcile in-flight operations
   and preserve version history and authorized result retrieval. No change
   to ERP data, connector grants or payment state is part of rollback.
