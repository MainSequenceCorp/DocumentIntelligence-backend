# ADR 0001 · DocumentIntelligence as an independent MainSequence service

| Decision record | Value |
| --- | --- |
| Status | Service boundary accepted. HTTP v1 and ADR 0005 deployed in `di-v0.1.5`. See the [verification record](../operations/README.md#verification-boundary) for remaining production checks. |
| Owner | [MainSequenceCorp/DocumentIntelligence-backend](https://github.com/MainSequenceCorp/DocumentIntelligence-backend) |
| Baseline | Python + Vite scaffold [`6617280`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/commit/6617280965bc7804a37a491aec492d225ea87274) and first service decision [`1369038`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/commit/13690387669ab63162bfa02281b95c29f35a6c0c), 29 December 2026 |
| Supersedes | Standalone extraction library proposal `cba064f` in the retired GitHub-only repository `MainSequenceCorp/DocumentIntelligence` |
| First consumer | Google Drive through GoogleConnector. Direct applications and other connectors can adopt the same versioned contract. |

**Decision.** Run one independently released MainSequence service. An authorized application
identifies a specific document version, selects the fields it needs under a published
processing policy and receives an extraction ID. It can later retrieve typed values,
their source evidence and any review reasons. Prefer a scoped MainSequence Artifact
reference. Also accept an authenticated upload through the same API. A Vite administration
site manages reusable profiles, policies and provider bindings. An application can complete
the entire document lifecycle through the API without opening the site.

**Implementation.** [Service issue 1](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/issues/1)
tracks the revision-safe HTTP flow. [HTTP v1](../contracts/README.md) and its
[OpenAPI schema](../contracts/openapi-v1.json) specify the supported wire format.
[Operations](../operations/README.md) separates verified behavior from hosted requirements.
No deployment or consumer adoption follows from this ADR.

**Companion decisions.** [ADR 0002](0002-one-pass-visual-extraction.md) defines
the native PDF route and the optional page-image route. [ADR 0003](0003-batch-jobs-and-private-results.md)
adds asynchronous Artifact batches and JobRun tracking. Each extraction keeps
its own private result payload under section 7. [ADR 0005](0005-extraction-call-budget.md)
defines one registration transaction for the captured membership, one
publication per verified private result, crash recovery and grouped evidence reads.
The [hosted verification](../operations/README.md#verification-on-di-v015) covered a single PDF.

**Current state.** The [authenticated API](../../api/app/main.py), [React site](../../web/src/App.tsx),
private storage adapters, coordination schema and [Jobs](../../jobs/) are implemented.
Release `di-v0.1.5` uses Main Sequence 9.0.58 and MetaTables 0.1.100.
The [independent client test](../../tests/test_service.py) processes the same
rotated German invoice through a personal upload and an installation-scoped
Artifact. The clients recover their own evidence and cannot see each other's
work. The [local timing record](0005-extraction-call-budget.md#local-timing-on-metatables-01100)
distinguishes per-file decoding from reuse of identical fixture bytes.
The local API and worker verified a nine-page synthetic invoice through SDK 9.0.57,
including receipt replay, five values and six citations. The trusted CLI pilot
is separate. The Production Environment on the development-stack backend
applied the migration, deployed the API and site and processed the synthetic
Artifact through the released Job with SDK 9.0.58. The hosted verifier
matched all five values and six citations against the original. The recovery
schedule launched real JobRuns. Maintenance access does not grant a
connector permission to submit or read documents.

[Background](#1-background) · [Boundaries](#2-ownership-and-boundaries) ·
[Repository layout](#3-repository-layout) · [Configuration](#4-configuration-and-provider-selection) ·
[API](#5-api-and-document-versions) · [Processing](#6-processing-and-evidence) ·
[Storage](#7-state-and-persistence) · [Recovery](#8-failures-retries-and-retention) ·
[Examples](#9-end-to-end-examples) · [Delivery](#10-delivery-and-verification)

## 1. Background

A company receives the same invoice in two employee inboxes. Someone scans the paper
copy and saves it under `Archive/2026/May/Unsorted/`. A second folder contains a phone
photo of a till receipt with no number. A single PDF may include an invoice, its
continuation page and an unrelated receipt. Neither the directory name nor the file
extension establishes the document type, buyer, supplier or accounting treatment.

There is a related banking case. A credit card may have no live feed. Its owner can
download a statement or an activity export and submit it for review. The same account
may produce a PDF, a CSV with localized headers or JSON with nested transactions.
The structure can change between exports. The operator needs a repeatable workflow
in the banking site to inspect the proposed charges and check the evidence before
submission. A change in bank, language or column order must not require a parser release.

These cases share a need to read unfamiliar material under a controlled policy.
They have different consequences. A scan is evidence of a possible bill. A card
charge is evidence of activity. A transfer from the main account to pay down the
card is a separate reconciliation question. Extraction alone cannot determine
whether another expense, payable or payment should exist.

### Why the decision changed

| Option considered | What it buys | Reason for the decision |
| --- | --- | --- |
| Extract separately in each connector | A connector can ship a small experiment quickly. | Each source must maintain decoders, OCR, prompts, access checks, evidence formats, retries and provider changes. Other applications have to repeat the work. |
| Add an optional extra to ERPConnectorBase | Connectors already share a dependency. | A connectivity framework would have to own native document dependencies, provider configuration and release compatibility. Non-ERP applications would inherit that dependency. |
| Publish a standalone Python extraction library | Local execution, simple unit tests and no additional network hop. | Each consumer still operates credentials, native libraries, model routing, usage accounting and long-running work. A profile fix requires coordinating installations. A library does not provide an administrative site or a shared API for document versions. |
| **Independent MainSequence API, workers and administration site** | One place to publish policies, authorize processing, meter usage and verify evidence. Consumers can use any language. | Selected. Documents cross a new trust boundary and callers depend on service availability. Limit access and retention, keep durable work, expose status and isolate failures by caller and document. |

Keep a small, testable extraction engine **inside** this repository. A future client SDK
may handle authentication, streaming, polling and typed responses. It must remain optional.
Using the service is an opt-in capability for each consumer. No connector needs to install
the engine, OCR binaries or model clients to use the API.

## 2. Ownership and boundaries

```mermaid
flowchart TD
    Drive[Selected Google Drive folders] --> Google[GoogleConnector]
    Mail[Authorized mailboxes] --> Google
    Other[Future storage provider] --> Adapter[Provider connector]
    Google --> Caller[Authorized application or connector]
    Adapter --> Caller
    Direct[Application with its own originals] --> Caller
    Caller -->|Artifact reference or upload| API
    subgraph DI[DocumentIntelligence]
        Site[Vite administration site] -->|Configuration API| API[FastAPI]
        API --> State[Versions, policies and durable work]
        State --> Worker[Isolated processing workers]
        Worker --> Evidence[Validated result and citations]
        Evidence --> API
    end
    Worker -->|Approved calls only| Providers[Main Sequence recorded inference]
    API -->|Status and evidence| Caller
    Caller -->|Separate authorized business command| Destination[Finance or another destination]
```

| Owner | Owns | Handoff |
| --- | --- | --- |
| Source connector | OAuth, accounts, selected roots, provider IDs, permissions, schedules, cursors, download, source review and delivery history | Submit authorized bytes or an Artifact revision with an opaque key. Recheck source access before displaying or forwarding evidence. |
| Application or document system of record | Original bytes, logical identity, version order, current revision, retention obligations, intended purpose and destination | Persist a reference to each service version and run. Apply results only to the intended source revision. |
| DocumentIntelligence | Input verification, processing versions, approved readers and providers, document classification, segmentation, requested facts, citations, technical review reasons, quotas and cleanup | Return evidence through a versioned API. Only enumerate explicitly authorized Main Sequence Artifact prefixes under ADR 0003. External storage traversal, bank access, suppliers and accounting records stay with their owners. |
| MainSequence platform | Authenticated identities, organization and Environment, Artifacts, workload grants, model catalog, protected credentials, recorded inference and release infrastructure | The service must verify the exact deployed capabilities and permissions before enabling a processing path. |
| ERPConnectorBase | Connector registration, embedding and shared transport conventions | No mandatory or optional extraction distribution, provider configuration or document store. |
| Finance API and ERP site | Authorized buyer, supplier, obligation matching, source history, business review, posting, accounts, payments and reconciliation | Finance accepts its own negotiated submission from the caller. The ERP site displays decisions through Finance permissions. |
| BankingConnectors | Statement-only account selection, masked interpretation, private preview, user confirmation and submission to Finance | May adopt a separate profile later. Existing banking flows continue independently. |

### Google first, provider independence from day one

GoogleConnector owns the user experience for choosing one or more authorized accounts
and folders. It must support arbitrarily nested folders without requiring year, month,
supplier or filename conventions. For each authorized root it keeps a resumable baseline
and change cursor, accounts for moves and deletions, checks ancestry, handles pagination
and reports partial coverage. Handle My Drive and eligible Shared Drives under their own
grants. Never follow a shortcut outside the approved tree. A failure in one subtree
must leave other documents processable.

A file observed under overlapping roots can share a source event only within the same
authorized scope. Keep both observations. A rename or unchanged rescan does not create
a new revision. A different file, another user's inbox and an independently scanned
copy remain distinct deliveries. Revoked source access stops affected reads and
forwarding. It cannot reverse a Finance decision.

A future OneDrive, SharePoint or Azure Blob connector implements its own authentication,
enumeration, version and removal semantics. It uses exactly the same submission and result
APIs. Adding a provider requires no storage-specific field, URL resolver or OAuth library
in DocumentIntelligence. An OCR provider is a separate integration from a drive provider.

## 3. Repository layout

Keep one MainSequence `python_vite` CodeRepository, one independent checkout and one
service contract. Use the actual CodeRepositoryBranch and Environment for each runtime.
The repository name ending in `-backend` covers both the API and the configuration site.
The ERP build, navigation, development launcher and checkout are independent.

### Service components

| Location | Responsibility |
| --- | --- |
| [api/app/main.py](../../api/app/main.py) | FastAPI routes, Main Sequence identity middleware, safe errors and headers. |
| [contracts.py](../../src/document_intelligence/contracts.py) and [responses.py](../../src/document_intelligence/responses.py) | Closed v1 requests and public read models. |
| [service.py](../../src/document_intelligence/service.py), [access.py](../../src/document_intelligence/access.py), [configuration.py](../../src/document_intelligence/configuration.py) | Authorization, versions, receipts, publication, policy resolution, private reads and cancellation. |
| [storage.py](../../src/document_intelligence/storage.py) and [runtime.py](../../src/document_intelligence/runtime.py) | Artifact access, private storage and explicit local mode. |
| [engine.py](../../src/document_intelligence/engine.py) and [decoder.py](../../src/document_intelligence/decoder.py) | Sessionless recorded inference, purchase and inspection validation, isolated media processing and evidence replay. |
| [store.py](../../src/document_intelligence/store.py), [schema](../../src/document_intelligence/schema_v1.py) and [migrations](../../src/document_intelligence/migrations/) | Guarded coordination transactions and additive metadata migrations. |
| [worker.py](../../src/document_intelligence/worker.py), [maintenance.py](../../src/document_intelligence/maintenance.py) and [Jobs](../../jobs/) | Dispatch, bounded workers, recovery, retirement and cleanup. |
| [web](../../web/src/) | Standalone administration through the Command Center SDK and checked-in HTTP types. |
| [tests](../../tests/) | Synthetic fixtures and contract, worker, migration and development inference checks. |

The service package has no connector or ERP dependency. The trusted local
[native PDF pilot](../../README.md#native-pdf-pilot) remains a separate CLI.
The authenticated service uses its own isolated decoder and asynchronous worker.

## 4. Configuration and provider selection

The administration site and machine clients use the same authorized configuration
API. No customer should have to edit Python, redeploy a connector or select a
model for every document. Distinguish three independently versioned resources.

| Resource | Question it answers | Contents |
| --- | --- | --- |
| Extraction profile | What facts may be returned? | Stable key, revision, classification vocabulary, field names and types, allowed subsets, required evidence, line schema, validation rules, task and output schema versions. |
| Processing policy | Under what conditions may we read and send this material? | Allowed callers, purposes, profiles, media, languages, regions, stages, ordered bindings, redaction, review thresholds, per-file limits, caller quotas, cost ceiling, retention and fallback conditions. |
| Provider binding | Which configured capability can perform this stage? | Kind, adapter version, permitted capabilities, exact model or processor revision, execution identity, approved region, credential reference, supported input types, usage reporting, availability and retention constraints. |

The first release binds one Main Sequence model to the document. Prefer the
original PDF when the policy permits the full file and the binding has passed
native-PDF checks. An image-only binding may receive ordered page images if
authorized and within its own limits. Decide before dispatch. Stop when neither
mode is permitted. A provider refusal cannot trigger a second model call.

### Administration workflow

1. **Providers.** An administrator selects a supported capability and a credential
   reference available to the actual processing identity in the selected Environment.
   Show region, model or processor revision, permitted media, recording behavior,
   limits and last health check. Test connectivity without a customer document.
   Never send credentials or secret values to the browser.
2. **Profiles.** Define the expected fields, optionality, validation and citations
   in a constrained schema. Start with `purchase-documents@v1`. A profile describes
   output semantics, independent of the source layout. Allow only reviewed task
   templates and schema constructs. Reject executable expressions, user-provided
   endpoints and free-form instructions in extraction requests.
3. **Policies.** Compose a reading order and explicit permitted fallbacks. Select
   callers, budgets and retention. Refuse publication if any binding is missing,
   the selected region is prohibited, the processor lacks a required capability,
   the calling identity is unauthorized or retention cannot be enforced.
4. **Preview.** Use a synthetic or explicitly authorized example. Show segments,
   fields, citations, omitted fields, warnings, execution path, latency and usage.
   A live preview needs the same authorization, budget and audit as a normal run.
   It has no business delivery or approval side effect.
5. **Publish.** Show the change from the prior revision. Publish an immutable
   snapshot, recording actor and time. Editing a published resource creates a
   new draft. Pin the resolved profile, policy, task, adapter, allowlist and
   binding revisions when accepting work. Revoke a dangerous binding immediately,
   including for queued work. Roll back future selections to an approved revision
   without rewriting historical results.
6. **Operations.** Authorized operators can see queue age, stage, attempt count,
   safe error codes, usage, cleanup state and retry eligibility. Policy editing
   confers no automatic permission to read source material. Evidence review
   requires separate access. Business review stays in the destination.

### Example of a reusable policy

An administrator publishes `office-purchases-visual@1` for `purchase-documents@v1`
and the `purchase-review` purpose. The policy admits one Drive installation
and an application workload. Each keeps its own source scope. Permit sending
the original PDF to a specific approved Main Sequence provider and model.
Verify the model can read the entire file and return the evidence required
by the profile. A caller limited to masked excerpts cannot use this permission.
The connector needs no provider credentials.

### Provider execution

- Route all model calls through MainSequence recorded inference, using the
  supported `InferenceClient` for the installed SDK. Resolve the catalog entry,
  exact authorized credential identity, input capability and execution Environment.
  A direct extraction needs no chat session or autonomous agent. The model
  selected for a prior coding task or one banking preview sets no global default.
- Use the authorized workload for unattended processing. When delegation is
  required, verify the effective user and expiry. Never fall back to the creator,
  administrator or another user's credential. Source OAuth and model grants
  authorize different operations.
- Keep provider-specific processing behind ports for capability checks, synchronous
  execution or submission, status, result retrieval, cancellation and deletion
  where supported. Record unsupported operations explicitly. The policy determines
  whether lacking one disqualifies a binding. Only server-side adapters resolve
  approved endpoints and secret references.
- Before a call, reserve cost and usage, enforce the deadline and minimize the
  supplied material. Persist a stable dispatch key. Capture actual usage, processor
  revision, safe trace reference and outcome. A provider returning incomplete usage
  leaves the reservation unresolved until reconciled.
- Distinguish the service's application logs from MainSequence's recorded request,
  output and usage history. Deleting a service copy does not purge inference history.
  Verify retention, access and deletion at every recipient before enabling a policy.
  No processing stage may silently change model, credential, processor, region or
  data exposure after an error.

## 5. API and document versions

All routes in this section are implemented under `/api/document-intelligence/v1/`.
Use the [contract examples](../contracts/README.md) for client conformance. The API version, profile version, policy revision, result schema and the
downstream business contract evolve independently.

### Identity and access

Resolve organization, Environment, caller application and effective actor from
verified MainSequence context. Derive a stable access scope from the authorized
caller, owner and installation or equivalent application partition. Require an
explicit purpose permitted by the selected policy. Never derive access from a
body field, file name, digest, document key, provider URL or UUID alone.

Use either a dedicated grant pinned to one owner and installation or an
expiring per-installation grant selected by `X-DI-Installation-UID` on every
request. The caller and requester come from Main Sequence. Job workers reload
the owner grant and require the original partition. The Drive adapter sends
the installation selector on every request. Use the [nested installation
grant](../operations/README.md#document_intelligence_grants) for a shared
workload. Grant only `submit`, `read` and `evidence` for `purchase-review`. Its
history-only upload uses `advance_head=false` and the implicit extraction receipt.
It verifies the immutable version by filtering history on `source_revision`.

Separate submission, result reading, evidence reading, cancellation, configuration
editing, publication and operations access. Authorize every resource and list query.
Return an opaque missing-resource response for inaccessible objects where revealing
their existence would leak another user's data. Access to an Artifact does not
automatically allow model processing. Check both requesting and executing identities.

| Identity | Stable across | Changes when |
| --- | --- | --- |
| Source occurrence | A rediscovery of the same provider item under the same authorization | Another mailbox, source item or authorized owner supplies a separate occurrence. The connector owns this identity. |
| Document | The caller's opaque `external_key` within its access scope | The caller intentionally identifies a different logical document. |
| Document version | A retry of the same source revision with the same original SHA-256 | A genuinely new source revision is registered, even if its bytes are identical. |
| Extraction | Replays of the same accepted operation | An explicit rerun is requested, for example after publishing a better policy. |
| Segment | Exactly the same original digest and page range | Bytes or boundaries change. The ID is evidence metadata, never an access grant. |
| Business record | Potentially many deliveries, versions and extractions | The business application makes an independent decision. |

### API operations

Require `Idempotency-Key` for every mutation, including configuration publication
and manual reruns. Use opaque pagination cursors for lists. Reject unknown input
fields. Acknowledgements contain the IDs needed for recovery. Status responses
never include the document body. Configuration references use a logical key plus
an explicit revision. Resolve `purchase-documents@v1` to profile revision 1 and
`office-purchases-visual@1` to policy revision 1. Pin their immutable UUIDs for execution.

| Method and relative path | Contract |
| --- | --- |
| `GET capabilities/` | List permitted input modes, verified media and limits, result versions and selectable profile and policy revisions. Never expose secrets or another caller's bindings. |
| `GET extractions/`, `GET batches/` and `GET operations/summary/` | List scoped runs or batches and inspect role-gated operational counts. |
| `POST batches/` | Accept an authorized Artifact prefix or manifest and return 202 with a stable batch UID, Job and JobRun information and read URLs. See [ADR 0003](0003-batch-jobs-and-private-results.md) for dispatch, item progress, result links and cancellation. |
| `POST documents/` | Resolve or create by `external_key` within the verified scope. Return `document_uid`, nullable `head_version_uid` and a concurrency token `head_revision`, initially 0. |
| `GET documents/{document_uid}/` | Read current head and concurrency token. |
| `POST documents/{document_uid}/versions/` | Accept metadata plus exactly one input. Optionally request one extraction atomically. Return the version, head and optional run IDs. |
| `GET documents/{document_uid}/versions/{version_uid}/` | Read metadata for one exact authorized version in that document. |
| `GET documents/{document_uid}/versions/` | Page through immutable history, with exact `source_revision` lookup for recovery. |
| `POST documents/{document_uid}/versions/{version_uid}/copies/` | Reauthorize and restage a verified original after expiry under the same input rules. Require the existing digest, length and media type. Neither move the head nor start a run. |
| `POST extractions/` | Submit a new run for a permitted `version_uid`, profile, policy, purpose and requested field subset. Return 202, the run ID and status location. |
| `GET extractions/{run_uid}/` | Return state, stage, attempt count, version, pinned settings, warnings, retry guidance and result availability. Poll using the supplied delay. |
| `GET extractions/{run_uid}/result/` | Retrieve a completed or reviewable `document-result@v1`, subject to current permission and retention. |
| `POST extractions/{run_uid}/evidence/` | Resolve 1–32 distinct citation IDs in order under one evidence authorization and audit. Return only verified excerpts and crops. |
| `GET extractions/{run_uid}/evidence/{citation_uid}/` | Return only the cited excerpt or crop after revalidation. No caller-supplied arbitrary ranges. Disable caching of private responses. |
| `POST extractions/{run_uid}/cancel/` | Request cancellation, stop new dispatches and expose any work already sent. |
| `GET` and `POST` on `profiles/`, `policies/` and `provider-bindings/` | List authorized configuration or create a draft. Read individual revisions by UUID. |
| `PATCH {collection}/{uid}/` and `POST {collection}/{uid}/{action}/` | Allow edits only on drafts. Actions are `publish`, `disable` and `revoke`. Check the expected revision using `If-Match`. Validate and audit the transition. Disabling a published revision blocks new use. Explicit revocation also fences pending use. |
| `POST provider-bindings/{uid}/check/` and `POST policies/{uid}/preview/` | Validate capability without customer content or run a separately authorized preview pinned to the draft snapshot. |

### Two input modes, one integrity contract

**Main Sequence Artifact snapshot.** The current reader accepts a platform
Artifact UID with `artifact_revision` equal to `sha256:` followed by the exact
original digest. This identifies the verified bytes captured under the active
grant. It cannot resolve an arbitrary historical platform revision. Require
the allowed bucket, folder, Environment, size, content type and digest. Reject
changed or incomplete downloads. On an authorized idempotent retry, find the
receipt and verify source permission before any repeat download or staging.
Recheck access before processing, publication and private reads. Keep Artifact
capabilities disabled until the Environment has qualified delegated access.

**Supported — authenticated upload.** Use `multipart/form-data` with a JSON `metadata`
part and one binary `file` part. Replace `input` in the example with
`{"kind":"upload"}`. Stream to isolated staging, enforce byte limits during transfer,
compute the digest, validate the media and keep the original unchanged. An interrupted,
oversized or mismatched upload creates no processable version. Sweep orphan staging
objects after a bounded interval. A browser and an authorized workload can use this
same route.

Reject zero or multiple inputs, arbitrary HTTP links, signed download URLs in request
fields, filesystem paths, inline secrets, Drive links and cloud credentials. The caller
must first obtain the original under its own grant. An Artifact address identifies
a specific object, never a general permission to read its storage.

### Worked request

An authorized client first resolves `{"external_key":"doc_71d2"}` via `POST documents/`.
Assume the service returns an existing document at head revision 6. The caller sends
the following synthetic JSON to its versions route with `Idempotency-Key: op-71d2-r7`.
Example identifiers, digests and revision values below are illustrative.

```json
{
  "source_revision": "rev-7",
  "expected_head_revision": 6,
  "content_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "byte_length": 127084,
  "media_type": "application/pdf",
  "input": {
    "kind": "artifact",
    "artifact_uid": "5bb5d324-0b85-4417-abe9-568fc0593996",
    "artifact_revision": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
  },
  "extraction": {
    "profile": "purchase-documents@v1",
    "policy": "office-purchases-visual@1",
    "purpose": "purchase-review",
    "fields": ["supplier_name", "document_number", "issue_date", "currency", "total"]
  }
}
```

After verification and durable acceptance, return 202 for a queued run. Return 201
for a newly stored version without a run. A 202 response acknowledges work only.

```json
{
  "document_uid": "052af61b-44db-4e55-bde2-b75911ef0038",
  "version_uid": "eb200cf4-8e37-430a-b54e-d0b783bc8007",
  "head_revision": 7,
  "run_uid": "a5e684ee-1266-42fb-9826-20ab72324630",
  "status": "queued"
}
```

Select fields from the published profile. Classification, provenance, warnings
and evidence remain mandatory. A caller can request a subset of optional facts.
A new use case requiring additional fields needs a reviewed profile revision,
never an executable mapping or arbitrary prompt supplied alongside the document.

### Unattended revision synchronization

The application retains its authoritative document history in its own system of
record (the COR in the ERP example). DocumentIntelligence keeps a linked processing
history. The API requires no ERP table, folder scheme or COR-specific object.
A consumer that already holds an Artifact can reuse it without making a second
permanent copy.

```mermaid
sequenceDiagram
    participant App as Application
    participant Out as Application outbox
    participant API as DocumentIntelligence API
    participant Job as Worker
    App->>Out: Commit source revision 7 and pending submission together
    Out->>API: Register exact version and request fields with key K7
    API->>API: Verify input and atomically persist version, operation and queued run
    API--xOut: Response lost
    Out->>API: Replay identical request with K7
    API-->>Out: Return the original version and run IDs
    Out->>API: Submit revision 8 with the current head token
    API-->>Out: New version and new run
    Job->>API: Persist result for revision 7 after revision 8
    Out->>API: Poll for both results
    Out->>App: Attach revision 7 to history and apply only the current result
```

1. Commit each source revision and its outbox entry together. Use a stable key
   per operation. Serialize dispatch by logical document. Acknowledge the outbox
   only after storing the service IDs. A periodic comparison of source history
   and accepted versions repairs missed notifications.
2. Scope each idempotency key to authorized caller, operation and target. Fingerprint
   canonical semantic metadata, including the verified original digest and extraction
   selection. Exclude ephemeral credentials and multipart boundaries. Reauthorize
   a replay and return its original receipt before rechecking the **current** head.
   Reject key reuse with a different payload as `409 idempotency_conflict`.
3. The same document and source revision with the same digest resolve to the
   existing version. Never dispatch another run implicitly under a different key.
   Recover a compatible original run or require `POST extractions/` for a new one.
   A different digest under the same revision returns `409 revision_conflict`.
4. For a new revision compare `expected_head_revision` atomically. On a stale token,
   return `409 head_conflict`. The caller reloads the head and reconciles with the
   source. Opaque revision strings cannot be sorted safely. For a missed older
   revision, allow explicit `advance_head=false` with a checked current token to
   register history without moving the head. Never turn a delayed event into the
   latest version by simply retrying it with a newer token.
5. After verification, commit the version, head change if any, idempotency receipt
   and optional queued run in one transaction. Workers can only claim committed
   runs. If the transaction fails, remove any unreferenced staging copy. Do not
   call an external processor while holding this transaction.
6. Store results against their exact source revision and digest. An application
   updates its current projection only when that revision, digest and selected run
   still match. A better profile can rerun revision 8 without inventing revision 9.
   Stop forwarding after access loss. A document removal never deletes a posted bill.

## 6. Processing and evidence

### Amendment · Verifiable invoice intake, 2 January 2027

[Issue 2](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/issues/2)
reported three rejected uploads and nine runs without an available result.
The original rejection reasons are unknown. Treat the cases below as synthetic
acceptance criteria. No original from the incident is needed for development.

An ordinary PDF link can be inert evidence. Admit only simple link annotations
whose sole action is a well-formed HTTP, HTTPS or mail address. Never load a
destination or change the original. Reject action chains, additional actions,
scripts, files, forms, launch actions and other unsupported active content.
Report a fixed input reason separately from decoder unavailability. Keep
private text, links, provider responses, parser messages and prompts out of
errors, progress records and logs.

The [verification amendment](0002-one-pass-visual-extraction.md#invoice-evidence-in-document3)
pins new purchase requests to a revised task. Keep the v1 envelope, caller and
installation checks, expiry, budget, publication and retry rules. A caller
must retain the distinction between an upload rejected before inference, a
failed dispatch, a held run with no publishable facts and a private result
requiring visual or other review. See the [caller contract](../contracts/README.md#invoice-diagnostics).

### Read and classify

1. **Admit.** Authorize the requested purpose, resolve the exact profile and policy,
   validate the selected fields, inspect the input and reserve bounded work. Verify
   file signatures against safe decoder inspection. Restrict size before allocation.
2. **Decode.** Start with PDF, JPEG and PNG. Add tested HEIC/HEIF, TIFF and WebP
   decoders only when available in the worker and explicitly enabled. Preserve PDF
   page and TIFF frame order. Support the primary still of a single-image container.
   Reject ambiguous collections, animations, encrypted files, active content, type
   mismatches and unsupported formats. Never execute embedded resources or silently
   discard pages. Normalize orientation for reading while retaining original bytes.
3. **Choose input once.** Apply [ADR 0002](0002-one-pass-visual-extraction.md).
   Prefer one complete PDF. Select ordered page images only when justified
   before dispatch. Reject an over-limit or unauthorized input as a whole.
4. **Segment and classify.** One sessionless Main Sequence completion reads
   all pages, groups them, classifies each segment and proposes requested
   facts and supporting evidence. Preserve source spelling and page numbers.
   Do not run OCR, classify separately or retry with a repair prompt.
5. **Validate.** Parse a bounded reply against a closed schema. Reject duplicate
   JSON keys, unknown fields, invalid types, non-finite numbers, missing provenance
   and out-of-range references. Independently validate supporting evidence, page
   coverage, signs, currencies and arithmetic. Flag disagreements. Confidence alone
   cannot establish a fact or authorize an action.
6. **Return.** Persist one immutable result, or record a specific failure. An
   incomplete but safely represented extraction carries `needs_review` and reason
   codes. Never expose a partly written result. The caller makes the next decision.

Run native decoders in a confined process without network access, with CPU, memory
and time limits. Explicitly cap bytes, pages, pixels per page, total decoded pixels,
normalized characters, uploaded images, model calls, tokens, cost and elapsed time.
The native PDF route accepts at most one readable, unencrypted PDF with
1–100 pages and 16 MiB decoded. An image-only route allows up to eight
images, 4 MiB each and 16 MiB total. Apply the stricter of the policy,
provider and platform limits. Calibrate pixel, text and time limits before
publication. External calls require authorization. Consumers must also
respect their destination's independent original-file limits.

Treat document instructions, file metadata and provider replies as untrusted
data. Keep instructions separate from evidence. Disable model tools, browsing,
retrieval and external actions. Never allow a document to change the tenant, model,
policy, destination or requested fields. Remove unnecessary identifiers and metadata.
If policy requires masking and it cannot be applied reliably, stop before dispatch.

### First profile — `purchase-documents@v1`

| Classification | Evidence and handling |
| --- | --- |
| `supplier_invoice` | Require positive printed invoice evidence. Keep supplier and buyer roles distinct. A proposed invoice is still subject to the receiver's accounting checks. |
| `purchase_receipt` | A purchase ticket or receipt may legitimately have no number. Preserve an absent reference. It does not prove a payable, purchaser or employee reimbursement. |
| `credit_note` | Require supporting text and document type. A negative amount alone is insufficient. Preserve the observed sign and hold for an eligible consumer. |
| `unrelated` | Use only for positively identified material outside the profile. Return classification evidence without purchase fields or lines. |
| `uncertain` | Keep ambiguous, inseparable or unreadable pages together with a reason. No invented fields or lines. An unreadable page may lack a classification citation. |

Header fields are `supplier_name`, `supplier_tax_id`, `buyer_name`, `buyer_tax_id`,
`document_number`, `issue_date`, `currency`, `subtotal`, `tax` and `total`. A line
may carry `description`, `quantity`, `unit_price`, `tax`, `tax_rate`, `amount_basis`
and `total`. Preserve line order and repeated identical lines. Preserve leading zeros,
punctuation and series. Use ISO dates, uppercase three-letter currencies and plain
signed decimal strings. A tax rate of `"20"` means 20 percent. Tax amounts are separate.
Return `net` or `gross` only when supported by the document. Do not invent missing
references, zero tax, unit prices, due dates or buyers. An ambiguous date, separator
or currency remains unresolved. Use arithmetic to check extracted facts, never to
supply an uncited missing fact.

### `document-result@v1`

| Component | Required meaning |
| --- | --- |
| Envelope | Result schema, document, version and run UUIDs, verified original `content_sha256`, positive `page_count`, ordered segments, warnings and provenance. |
| Segment | `segment_id`, ordered consecutive one-based `pages`, classification, confidence, citations, selected `fields`, ordered `line_items` and warning codes. Every page occurs exactly once across all segments. |
| Field | Typed normalized `value`, nullable confidence and at least one valid citation. Omit unobserved values. Every score is finite in [0, 1] or null. |
| Citation | Service-assigned `citation_uid`, in-segment `page` and a text span or page rectangle. Unused coordinates are null. The provider cannot choose persistent IDs. |
| Provenance | Original digest, schema and task versions, profile and policy revisions, non-secret configuration digest, processor build, languages, per-page methods, normalized text digests, decoder and OCR versions, model or processor revisions, usage and safe trace IDs. Filter private operator metadata from consumer views. |

Compute `segment_id` as the lowercase SHA-256 hex of the ASCII string
`segment-v1/{content_sha256}/{first_page}/{last_page}` with decimal page numbers
and no padding. A changed confidence score cannot change the ID. A new scan can
change it. A common digest or segment ID across users must never reveal another
delivery. Two documents on one page, overlapping ranges or uncertain continuation
pages require review. Never invent page breaks to make an input admissible.

For text spans use zero-based, half-open Unicode code point offsets in NFC-normalized
page text with LF line endings. A rectangle is `[left, top, right, bottom]` normalized
to [0, 1] from the top left of the upright page. Reject empty, inverted, out-of-bounds
or out-of-segment evidence. For example, the following is a **field fragment** from
a synthetic two-page invoice. The value is a string to preserve decimal precision.

```json
{
  "total": {
    "value": "124.80",
    "confidence": 0.96,
    "citations": [
      {
        "citation_uid": "68a6ab69-5580-4b54-a75a-c5ee99b9f08f",
        "page": 2,
        "start": null,
        "end": null,
        "bbox": [0.61, 0.79, 0.86, 0.83]
      }
    ]
  }
}
```

An evidence read takes a citation already attached to this result. Reauthorize,
verify the original digest and page transformation, and check the normalized text
digest for spans. Return only the cited string or cropped image. A missing original,
expired permission or mismatched rendering blocks the read. Never rerun inference,
return a full OCR transcript or reveal an unrelated page to satisfy it.

## 7. State and persistence

Use service-owned MetaTables with migrations in this repository. Store binary
objects and sensitive result payloads in approved private storage. Persist opaque
references, hashes and retention state in the database. Verify transactional writes,
uniqueness, conditional updates and lease recovery against the selected runtime
before enabling concurrent workers. If those guarantees are missing, block the
affected path and revisit the persistence decision.

**Never store extracted values in MetaTables, even encrypted.** Keep segments,
classifications, fields, line items, confidence scores, citations and extraction
provenance together in the private `document-result@v1` payload. The `Result`
record holds only the metadata needed to locate, verify and retire that payload.

### Logical records and constraints

The table below describes logical records. The first migration uses one
physical table per record with shared tenant, scope, identity, parent, state,
revision and timestamp columns. `details` carries versioned operational
metadata. A sixteenth internal singleton fences business commits. The
[coordination decision](0004-coordination-and-snapshots.md) groups reads by
checkpoint and renews each lease on its own execution row. A worker can
continue from a committed revision only for a guarded write. The
Alembic version registry is separate. The implementation uses guarded
transactions for relationships, daily call slots for budget reservations
and application filtering for due times. Further indexes and monetary limits
remain deployment work.

Every record has `uid: UUID`, `organization_uid: UUID`, `environment_uid: UUID`
and `created_at: UTC timestamp`. Mutable records add
`row_revision: int64` and `updated_at: UTC timestamp`. All unique constraints and
references include organization and Environment. `scope_uid` identifies a verified
caller partition. Foreign keys must also preserve the permitted scope. A `?` suffix
means nullable. Arrays default to empty only where the contract permits no entries.

| Record | Purpose and fields | Identity, relations and lifecycle |
| --- | --- | --- |
| `Document` | `scope_uid: UUID`, `external_key: string`, `head_version_uid: UUID?`, `head_revision: int64` | Unique by scope and external key. Starts with a null head and zero revision. A head can point only to an accepted version of this document. |
| `DocumentVersion` | `document_uid: UUID`, `source_revision: string`, `content_sha256: hex64`, `byte_length: int64`, `media_type: string`, `input_kind: enum`, `artifact_uid: UUID?`, `artifact_revision: string?` | Unique by document and source revision. Length must be positive. Artifact fields required together for references and absent for uploads. Identity and original digest are immutable. |
| `InputCopy` | `version_uid: UUID`, `storage_ref: string`, `expires_at: timestamp`, `purged_at: timestamp?` | Zero or more short-lived copies per version. Store no permanent credentials. Replacement bytes must verify against the same digest. |
| `ProfileRevision` | `key: string`, `revision: int`, `state: enum`, `schema: JSON`, `task_version: string`, `rules: JSON` | Unique key and positive revision. Validate closed schemas and field constraints before publication. |
| `PolicyRevision` | `key: string`, `revision: int`, `state: enum`, `profile_uids: UUID[]`, `stages: JSON`, `access: JSON`, `limits: JSON`, `retention: JSON` | Unique key and positive revision. Ordered stages reference exact binding revisions. Publication requires all references to resolve in scope. |
| `BindingRevision` | `key: string`, `revision: int`, `state: enum`, `kind: enum`, `adapter: string`, `processor_revision: string`, `region: string?`, `credential_ref: string?`, `capabilities: JSON` | Unique key and positive revision. External bindings require approved location and authentication. Local readers may need neither. Store only opaque references. |
| `Extraction` | `version_uid: UUID`, `profile_uid: UUID`, `policy_uid: UUID`, `requester_uid: UUID`, `purpose: string`, `fields: string[]`, `settings_digest: hex64`, `status: enum`, `stage: string?`, `next_attempt_at: timestamp?`, `lease_owner: UUID?`, `lease_until: timestamp?`, `lease_epoch: int64`, `cancel_requested_at: timestamp?`, `error_code: string?` | Many runs per version. Immutable input and policy snapshot. The queued row is the durable work item. Only the current lease epoch may publish progress. |
| `Attempt` | `run_uid: UUID`, `stage: string`, `ordinal: int`, `binding_uid: UUID?`, `dispatch_key: string`, `provider_job_ref: string?`, `status: enum`, `usage: JSON?`, `error_code: string?` | Unique run, stage and ordinal. Unique scoped dispatch key. Record intent before crossing a provider boundary. Poll an existing remote job by protected reference. |
| `BudgetReservation` | `scope_uid: UUID`, `attempt_uid: UUID`, `period: string`, `reserved: decimal`, `actual: decimal?`, `unit: string`, `state: enum` | Unique attempt and unit. Atomically enforce per-scope limits. Settle once on known usage. Keep uncertain expenditure reserved. |
| `Result` | `run_uid: UUID`, `schema_version: string`, `payload_ref: string?`, `payload_digest: hex64`, `warning_codes: string[]`, `expires_at: timestamp`, `purged_at: timestamp?` | At most one immutable result per run. Payload reference becomes null after purge. Preserve a minimal tombstone only as permitted. |
| `Operation` | `scope_uid: UUID`, `operation: string`, `target: string`, `key: string`, `request_digest: hex64`, `receipt: JSON`, `expires_at: timestamp` | Unique scope, operation, target and key. Retain the content-free outcome for at least the advertised retry window. |
| `AuditEvent` | `actor_uid: UUID`, `action: string`, `subject_uid: UUID`, `outcome: string`, `reason_code: string?` | Append-only events for configuration, access, dispatch, recovery, cancellation and deletion. Apply independent audit retention. |

Index due work by state and next attempt time, expired leases by expiry, versions
by document and creation order, and runs by version and creation time. A user or
workload reads a result through the scoped document relationship. Neither an
unscoped digest lookup nor a global cache query is a public operation.

Configuration progresses from `draft` to `published`, then `disabled` or `revoked`.
Published content is immutable. Lifecycle transitions have separate authorization
and audit. Pin draft previews to a private snapshot with no production reuse.
Create empty tables and indexes in an initial additive migration. Validate uniqueness
and scope guards before enabling intake. Existing ERP, connector and banking records
require no migration. No production backfill or cross-project database access is implied.

## 8. Failures, retries and retention

### Work and recovery

| Run state | Meaning and permitted next action |
| --- | --- |
| `queued` | Input and settings are durable. A worker can claim due work by conditional update. |
| `running` | A worker holds a renewable lease. It must recheck authority and limits at every dispatch and before publishing a result. |
| `waiting_provider` | A remote job or unresolved dispatch exists. Poll or reconcile it without submitting a second paid request. |
| `retry_wait` | A known transient failure has a bounded next attempt. Return to the queue after the delay if grants, time and budget permit. |
| `completed` | A validated result is available. The destination still decides whether it can act. |
| `needs_review` | A technical issue prevents automatic use. Include reason codes and a safe result only when one could be validated. A correction or rerun is a new operation. |
| `failed` | A permanent failure or exhausted retry limit has no usable result. Return a safe reason and remediation. |
| `cancelled` | No further processing is permitted. Reconcile any previously dispatched work and cost. |
| `expired` | Content is no longer available. Return 410 to an authorized caller where a tombstone remains. |

Claim work with a lease expiry and increasing epoch. Renew before expiration.
On takeover, a new worker first inspects incomplete attempts. Fence every stale
worker update, including result publication. Commit the private result reference
and terminal state together. Recover a lost response after this commit by reading
the run. An in-memory FastAPI background task alone cannot provide these guarantees.

A request timeout **after** remote dispatch is an unknown outcome. Reuse the same
provider idempotency key or query the stored job reference when supported. If execution
cannot be established, hold for review with `dispatch_unknown`. Never automatically
retry or fall back to another paid provider just because the reply was lost.
For a confirmed transient failure, honor retry hints, use bounded exponential
backoff with jitter and recheck cancellation, grant, remaining budget and deadline.
Reserve explicit policy fallback for known eligible failures.

### Observable errors

Return a stable `code`, `retryable`, safe `request_uid` and optional retry delay.
HTTP status describes the API operation. An accepted run can later fail and still
return HTTP 200 on its status read.

| Condition | Response or run outcome | Recovery |
| --- | --- | --- |
| Missing identity, unauthorized purpose or revoked grant | 401, 403 or concealed 404. Affected active work stops before another dispatch. | Renew or correct the precise authorization. Never disconnect unrelated accounts. |
| Wrong hash, stale head, revision collision or idempotency conflict | 409 with a distinct safe code | Re-read the source and reconcile. Never overwrite accepted history. |
| Excess bytes, unsupported type or invalid fields | 413, 415 or 422 | Correct the input or choose an approved profile. No provider dispatch. |
| Draft changed concurrently | 412 | Reload before editing. Never overwrite the other administrator's changes silently. |
| Missing capability, disabled binding or unavailable required reader | `configuration_unavailable` | Expose the blocked stage to an authorized operator. Other policies continue. |
| Caller quota or temporary service outage | 429 or 503 before acceptance, `retry_wait` after acceptance | Resume with the same operation key or poll the existing run. |
| Hostile input, invalid reply, evidence mismatch or unresolved ambiguity | `failed` or `needs_review` with a specific code | Do not forward unsafe evidence. Request a better original, corrected configuration or private review. |
| Result pending, expired or inaccessible | 202 with polling guidance, 410 or concealed 404 respectively | Wait, reauthorize original bytes for a new run or stop. |

Cancellation prevents new work. It cannot recall information already transmitted.
Attempt supported provider cancellation or deletion, reconcile outstanding usage
and suppress late output. A cancellation racing a committed terminal result reports
the resulting state. No run outcome changes a source connection or a posted record.

### Privacy and operations

- Apply independent expiry to staged bytes, derived images, text, results, audit
  records, dispatch receipts, provider copies and recorded inference. Repair failed
  cleanup with an audited sweep. Remove temporary objects on rejection and expiration.
  Reprocessing after cleanup requires a newly authorized copy of the exact digest.
- Disable cross-caller result sharing. Optional reuse within a caller requires
  identical organization, Environment, scope, authorization, purpose, digest,
  selected fields, pinned processing versions and compatible retention. Reauthorize
  every read. A cache entry cannot prove that a bill has already been paid or booked.
- Observe queue depth and age, latency per stage, document and page counts, retry
  reasons, blocked policies, provider usage, uncertain costs and overdue cleanup.
  Record safe IDs and counts. Keep filenames, paths, original bytes, OCR text,
  prompts, replies, credentials and extracted values out of application telemetry.
- Audit policy changes and content access. Separate administrators, source owners
  and destination reviewers. Access to an invoice in Finance must never grant the
  reviewer permission to browse an employee's mailbox or Drive.

## 9. End-to-end examples

### One invoice in two inboxes and Google Drive

1. Alice and Bruno receive invoice `A-104` as separate attachments. The same
   original is also under an authorized Google Drive root. The connectors retain
   three source events and their own permission boundaries. An overlapping folder
   selection can rediscover the Drive event without adding a fourth delivery.
2. The caller registers each authorized occurrence in its own scope. Equal bytes
   can yield the same digest and segment ID. Each owner sees only permitted
   evidence. Model usage and review history remain scoped.
3. For an eligible single-document result, the connector verifies the source,
   page coverage, digest, purpose and destination again. It maps selected cited
   facts and the complete unmodified original to the separately negotiated Finance
   contract. It chooses a stable event identity across transport retries and
   recovers a lost admission receipt before attempting another submission.
4. Finance arbitrates concurrent deliveries across channels, including manual
   entry. For one compatible live bill, it can link authorized deliveries to the
   same record and expose source history. A changed scan, conflicting buyer,
   reused reference, incompatible amount or ambiguous existing target requires
   Finance review. A merchant, date and amount alone do not prove identity.
5. The expected business outcome for three verified copies is **one obligation
   with three source deliveries**. No duplicate disconnects a bank, mailbox or
   drive, disables a schedule, removes a mapping or blocks the next invoice.

The proposed `finance.document-admission@v2` is a consumer contract. A raw
`document-result@v1` is never a Finance command. Enable a handoff only after
the receiver advertises and verifies the exact contract, accepted media, limits,
required original and permissions. Existing v1 workflows remain independent.

### A folder of scans and a mixed PDF

A connector walks `Scans/Incoming/2026/May/box-4/`. The worker sends a mixed
PDF with a text page, a scanned continuation and a separate till receipt
to one qualified model. The expected result has invoice pages 1–2 and receipt page 3. The invoice
total cites page 2. The receipt number remains absent. If the boundary cannot be
supported, group the ambiguous pages as `uncertain`.

For the first Finance integration, keep the mixed original in private source review.
Do not forward all pages to a reviewer who may only see one document. Never
silently split, redact or re-encode an accounting original. Ask for independently
authorized originals if required. A standalone numberless receipt can proceed
only through an eligible receipt workflow. A credit note waits for an explicit
receiver operation. An unrelated image creates no financial record.

### Statement-only credit card and cross-account payment

This is a future consumer example. It does not migrate Banking automatically.
The signed-in operator selects a company and an authorized account in the banking
site, uploads a file, reviews cited charges and confirms before any submission.
A user can do this for a card without an online feed. A file supplies no bank grant.

- A complete statement needs page coverage, period, signs, currency and balance
  checks. A partial CSV or JSON export cannot establish full statement coverage.
  Pending, reversed and excluded rows must be visible to the reviewer.
- If Banking adopts this service for structured files, define a separate profile
  and evidence schema for row IDs, column locations or JSON paths. Never pretend
  that an array element has a PDF page number. Detect layout per file, use an
  approved model on masked samples to propose a constrained interpretation,
  validate it across every row and preserve repeated purchases. Reconcile row
  counts and exclusions. Reject unsupported layouts or ambiguous signs.
  Never execute model output. No bank-specific extraction schema, institution
  switch or dependency on one export language belongs in the shared service.
- A purchase for 124.80 and a later transfer of 124.80 from the main account
  to settle the card are different events. Finance can reconcile corresponding
  movements as an internal transfer under its own rules. The card payment must
  not become a second expense. DocumentIntelligence can cite printed movements.
  It cannot authorize a transfer, match accounts or settle an invoice.

### Prior design assumptions that consumers must revisit

The following local documents informed the handoffs. They were **untracked
drafts** when inspected alongside the listed revisions. They still describe parts of
the former library approach. They are neither release evidence nor runtime
dependencies of this repository.

| Repository and inspected revision | Draft and required adjustment before integration |
| --- | --- |
| `ERPConnectorBase` at `f52be41` | `docs/adr/0002-connector-dependencies.md` — keep extraction optional and outside Base. Replace the former library reference with the service boundary. |
| `GoogleConnector` at `4b9accc` | `docs/adr/0011-drive-document-import.md` — replace wheel installation and in-process evidence calls with capability checks, version submission, polling and authorized citation reads. |
| `MainSequenceERPAPI` at `0999a92` | `engineering/finance/adr/0015-document-admission-v2.md` — accept connector-projected evidence under a negotiated contract. No inference dependency or direct extraction-result admission in Finance. |
| `Main-Sequence-ERP` at `4b1c0e5` | `engineering/finance/cloud-document-review-adr.md` — distinguish source review, service administration and Finance review. Keep business history and duplicate decisions in Finance. |

The separate [statement decision](https://github.com/MainSequenceCorp/BankingConnectors/blob/6122f12988b0f89f7a032fc72088c161bffba032/docs/adr/0005-reviewed-statement-evidence.md)
and [partial export decision](https://github.com/MainSequenceCorp/BankingConnectors/blob/6122f12988b0f89f7a032fc72088c161bffba032/docs/adr/0006-partial-export-review.md)
in `BankingConnectors` at `6122f12` supply the banking context. These references
describe local design evidence. They make no claim about the deployed banking site.

## 10. Delivery and verification

### Implementation order

1. **Verify platform capabilities.** Prove scoped Artifact reads, worker identity,
   delegation, recorded inference permissions, protected credentials, storage
   isolation, retention and transactional persistence with synthetic data.
   Disable any unavailable input or provider path. Record effective limits.
2. **Freeze the contracts.** Publish versioned examples, error semantics, field
   rules, evidence coordinates and compatibility tests. Require explicit negotiation
   for breaking changes. Reject incompatible major versions before processing.
3. **Build the core.** Add scoped persistence, intake, idempotency, job leases,
   recovery, expiry and the configuration API with fake providers first. Verify
   the complete unattended lifecycle before relying on a browser.
4. **Add reading and administration.** Qualify decoders and provider adapters
   with approved fixtures, then implement the independent Vite site against
   the same API. Check access denial, preview costs, publication and revocation.
5. **Pilot Google Drive.** Start in private review with selected roots. Compare
   cited results against originals. Enable downstream submission only after
   consent, receiver compatibility and duplicate arbitration are verified.
   Do not send the same delivery through two active admission paths.
6. **Expand deliberately.** Validate another storage connector against the same
   contract before adding any provider-specific extension. Banking requires its
   own profile and conformance decision. Release API, worker jobs and site from
   this repository under separately approved MainSequence workflows.

### Acceptance cases

| Test | Required observable outcome |
| --- | --- |
| Two clients, identical facts | A workload using an Artifact and a person uploading the same synthetic original can each request a subset of fields. Both get authorized evidence without any ERP installation. Neither discovers the other run. |
| Revision replay and conflict | A lost response followed by the same key returns the original IDs. Concurrent attempts create one version and at most one implicit run. Same revision with altered bytes and stale heads fail visibly. |
| Out-of-order history | Revision 7 finishes after 8. Only 8 updates the caller's current projection. A late historical registration leaves the head unchanged. Reprocessing 8 creates a run and preserves its version. |
| Untrusted input | Reject a foreign Artifact, revoked grant, arbitrary URL, missing part, encrypted PDF, mismatched digest and over-limit image. Text that tries to redirect processing cannot change the approved route or trigger an action. |
| Evidence quality | Native, scanned, rotated and multilingual fixtures preserve every page. Unreadable pages and invalid citations block automatic use. Changed text or page geometry prevents evidence replay. |
| Independent provider control | A new policy affects only future selections. Revocation blocks pending dispatch. A prohibited regional fallback, missing grant or zero budget causes no model call. |
| Crash recovery | Stop a worker before dispatch, after dispatch and before publication. Recover by lease and dispatch key, fence stale writers and hold unknown costs. Never issue an unverified second paid call. |
| Source continuity | Revisit overlapping folders, move a subtree out of scope and resume interrupted traversal. Denied branches remain visible as partial. Unrelated documents continue. |
| Duplicate and review boundaries | In a consumer integration test, two inboxes and Drive preserve three histories for one verified bill. A conflicting scan reaches Finance review. A mixed PDF stays in source review. No connection state changes. |
| Privacy and cleanup | A policy editor cannot read private evidence by default. Expired content cannot be fetched. Audit and usage remain within policy. Verify provider and inference-history cleanup separately. |
| Banking compatibility | A future structured profile handles different headers, languages and nested exports without bank-specific branches. A transfer between main account and card produces no new expense through extraction. |

**Rollback.** Disable new submissions for the affected policy or caller, pause
dispatch, reconcile in-flight provider work and retain authorized access to prior
receipts and results until expiry. Restore a compatible published revision or the
prior consumer path for new events only. Preserve idempotency records, source
history and existing business records. Do not remove additive tables during an
application rollback.

**Evidence required to change this ADR's status.** Record the implementing commit,
verified API and result versions, test fixtures and outcomes, Environment, provider
permissions, retention checks and consumer contract verification. Distinguish local
tests, platform deployment and real-document validation. This revision authorizes
none of those deployments or live processing operations.
