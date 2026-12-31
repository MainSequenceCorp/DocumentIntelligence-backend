# DocumentIntelligence implementation and verification plan

**Goal** — An authorized Main Sequence application can submit an exact document
revision, request selected facts, recover from an interruption and retrieve
validated values with evidence. It can do all of this through HTTP, with no ERP
installation, connector, browser session, extraction library or provider credentials.

[ADR 0001](adr/0001-document-intelligence.md) accepts the service boundary. Its
API, persistence and worker implementations are deployed in the project's
Production Environment on the development-stack backend. [ADR 0002](adr/0002-one-pass-visual-extraction.md)
specifies a single native PDF completion per document when the exact binding
is qualified. Ordered page images are an alternative chosen before dispatch.
No OCR stage or second model pass is planned.

[ADR 0003](adr/0003-batch-jobs-and-private-results.md) specifies asynchronous
Artifact batches, JobRun tracking and private result storage. Clients can
retrieve completed results through the API while the batch is running.
[ADR 0004](adr/0004-coordination-and-snapshots.md) groups scoped reads, commits
launch reservations with intake and isolates execution heartbeats. For each
release compare the same fresh synthetic PDF, replay, Job, private result and
six verified citations. Separate data operations, runtime context and diagnostic
traffic. Confirm one inference, all five expected values and all nine page hashes.

[ADR 0006](adr/0006-scoped-guards-and-polling.md) isolates business writes by
caller partition. Verify that overlapping admissions respect capacity, that
revocation and cancellation still fence publication and that a real conflicting
write retries only the metadata commit. Drain old executions and activate the
new protocol after checking the API and all four Job images. For the hosted
comparison, time from submission through readback using the receipt delay,
count every progress request and verify all evidence before inspecting JobRun.

## Implementation status

[Service issue 1](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/issues/1)
was closed against the local fixture criteria. Use the [versioned HTTP contract](contracts/README.md)
and [operator guide](operations/README.md) for the current implementation.
The [scoped guard comparison](operations/README.md#final-publication-on-31-december-2026)
on `di-v0.1.8` returned private JSON in 90.33 seconds and all six citations
in 99.47 seconds. The measured 18 MetaTables requests included eight business
data calls, one runtime context lookup and nine observer and verification
calls. No transaction was rejected. The separate `di-v0.1.7` run exposed a
worker renewal race that is covered by the final lease tests.

The [direct read on di-v0.1.6](operations/README.md#direct-read-on-31-december-2026)
returned the first result in 105.66 seconds and all six citations in
114.43 seconds from submission. Two conflicts increased core MetaTables
requests to 17 from 13 on `di-v0.1.5`. The [earlier measurements](operations/README.md#successful-hosted-runs-on-30-december-2026)
recorded 22 on `di-v0.1.4` and 163 on `di-v0.1.2`.
[ADR 0005](adr/0005-extraction-call-budget.md)
is deployed. The offline fixture used **N + 7 foreground MetaTables calls** for N fresh
buffered PDFs. It measured 8 calls for one, 87 for 80 and 1,007 for 1,000.
Every size used three reads, four fixed writes and one publication per
verified private result. The hosted comparison includes runtime context
and renewals.

### Local acceptance for HTTP v1

The implementation of [ADR 0005](adr/0005-extraction-call-budget.md) on
`di-v0.1.5` passed 129 offline tests and processed one synthetic nine-page
PDF in the Production Environment. Release `di-v0.1.8` passed **143 offline
tests** on Python 3.13.14 with Main Sequence 9.0.58 and MetaTables 0.1.100.
The hosted run exercised the new batch status fields. Larger batch tests remain local.

| Acceptance case | Local evidence |
| --- | --- |
| Independent clients | Personal upload and installation-scoped Artifact submissions of one rotated German invoice produced the same total with private citations. Cross-client status, result and evidence requests failed. |
| Batch discovery | The 80-member recursive test covered paginated subfolders, a duplicate, a folder marker, a denied branch and a replacement during capture. It published 79 results, rejected the replacement and reported partial coverage. Only distinct Artifact IDs count toward 1,000. |
| Durable progress | Capture resumed from a saved offset after a time slice. Crash tests cover both sides of registration and publication, lost upload acknowledgments, held unknown attempts and reuse of verified private results. A full scheduler queue required one read. |
| Call counts | [Per-file timing](adr/0005-extraction-call-budget.md#local-timing-on-metatables-01100) measured 87 data calls for 80 inputs and 1,016 for 1,000 including four renewals and five refresh reads. The foreground budget is unchanged. |
| Isolation and leases | Two overlapping installations used 16 calls with scoped guards and 20 with the legacy revision. Stale takeover or renewal failed. Both heartbeat orderings closed singleton and three-document batches without an additional read or retry. |
| Observers | A single progress read returned the single-document link. The verifier read and checked both HTTP formats with JobRun lookups blocked. At 1,000 items one progress query and five listing queries returned all publications. A 25-run dashboard page and the scoped operations summary each used one read. |
| Contract and site | The OpenAPI export, TypeScript drift check, theme audit and Vite build passed. Local browser checks verified the page-nine citation, role-specific controls and a stale edit from a second tab. |

The sections below document the acceptance criteria for future changes.
Keep the [hosted qualification](operations/README.md#verification-boundary)
and consumer pilots separate from this local record.

| Area | Implemented and exercised | Still to qualify |
| --- | --- | --- |
| HTTP | Authenticated v1 intake, scope isolation, exact version history, historical manifests, receipt recovery before restaging, cancellation and scoped reads. | Hosted caller assertions and real owner delegations. |
| Extraction | One live native PDF call through the service, five values and six citations. Synthetic tests cover mixed documents, inspection, German scan crops and repeated lines. | Live provider support for each mode, representative accuracy, regional handling and deletion. |
| Batches | The hosted Artifact submission and replay returned one batch and one JobRun. The client followed the batch link directly with JobRun lookups blocked. The local test read a published result while a peer was running. | Identify which concurrent writes cause the [admission and registration conflicts](operations/README.md#direct-read-on-31-december-2026), measure larger workloads and validate snapshot revocation. |
| Persistence | The migration Job applied Alembic 0001. Real MetaTables rejected a stale guard. Offline tests enforce the [request budgets](adr/0005-extraction-call-budget.md#decision-and-local-budget). The hosted result row held a reference and metadata pointing to an encrypted Artifact. | Remote contention, private Bucket lifecycle, production scale, pricing and inference retention. |
| Administration | Command Center transport, configuration revisions and preview, progress, operations and private evidence. Local browser verified role boundaries, conflicting edits and the stored page-nine total. | Hosted delegation, navigation, browser role matrix and release validation. |
| Consumer | Local Drive adapter verified the same HTTP flow with synthetic data and a substitute release transport. | Per-installation workload grant, approved policy and deployed cross-release verification. No other repository was changed. |

## What independence means

| Owner | Responsibility |
| --- | --- |
| Calling application or connector | Holds originals, source permissions, logical identity and revision order. Submits an opaque key and verified input, saves receipts, rechecks access and chooses which result to use. |
| DocumentIntelligence | Owns the API, processing history, configuration, isolated workers, readers, provider routing, classification, segmentation, validation, citations, technical review reasons, cost, audit, retention and administration site. Releases from this repository. |
| Main Sequence | Supplies verified identities, organization and Environment, workload grants, Artifacts, private storage capabilities, MetaTables, recorded inference and release infrastructure. Verify each integration under the actual runtime identity. |
| Destination application | Owns business interpretation, review and actions. Finance resolves parties and duplicates, books obligations and reconciles payments. An extraction result carries no authority to do any of those things. |

Keep three changes independent. A new source uses the existing HTTP contract.
A new document type uses a reviewed profile with its own fields, validation and
evidence rules. A new model provider needs support in Main Sequence recorded
inference and an approved binding. Purchase semantics belong in `purchase-documents@v1`.
Keep source names, provider response types and accounting models out of the core.

**First HTTP demonstration** — A direct client uploads a synthetic three-page PDF,
loses the acceptance response, retries and gets the same version and run IDs.
It polls, receives an invoice on pages 1–2 and a numberless receipt on page 3,
and reads only the cited total on page 2. A second caller cannot discover that
run. Repeat with an authorized Artifact. Then use a test-only inspection report
profile to extract a cited equipment ID and inspection date from a different
fixture. Require the same routes, tables and worker flow for both profiles.

## Native PDF pilot

The [local worker](../src/document_intelligence/native_pdf.py) uses the
[published SDK 9.0.58](https://pypi.org/project/mainsequence/9.0.58/).
The local backend advertised `InferenceDocumentPart` on the recorded
completion route. [Run the example](../README.md#native-pdf-pilot) with the
nine-page synthetic invoice. The [acceptance check](../tests/check_invoice.py)
reopens private output and verifies all five header values and six citations
against the original without another model call.

| Scope | Evidence and limits |
| --- | --- |
| Local worker | Reads one trusted PDF, records a run key and request digest, submits the original through `inference_pdf_part` and validates the recorded descriptor, structure, amounts, page ranges and unique text spans. |
| Local storage | A new owner-only directory holds a content-free receipt and, when safe, a private result. No MetaTables are written. There is no automatic expiration or recovery daemon. |
| Offline verification | [SDK tests](../tests/test_native_pdf.py) intercept the HTTP transport. They exercise success, admission limits, malformed output, refused or unknown outcomes, integrity checks and no duplicate dispatch. |
| Live verification | Passed on 29 December 2026 in the development Environment with a signed-in SDK client, `openai-codex` and `gpt-5.6-luna`. One completion took 7.94 seconds and reported 1,179 input and 224 output tokens. |
| Service scope | The independent service implements HTTP, Jobs, storage adapters, full profiles and isolated decoders. This CLI remains a narrower trusted fixture tool. |

The live run sent one 9,510-byte PDF, with no page images, OCR or extracted
text in the prompt. It identified one invoice spanning pages 1–9. The offline
checker verified the title and number on page 1, currency, subtotal, tax and
total on page 9, and the arithmetic. A subsequent SDK `request(request_uid)`
read verified the recorded PDF descriptor and the five values. This used
no second inference call. Only synthetic data was used. This observation
does not establish general model accuracy or performance on scans.

The local run directory contains the receipt, request ID and result. Keep
these files out of version control. Recheck a completed pilot offline with
`uv run --locked python tests/check_invoice.py output/pdf/native-invoice.pdf output/native-run`.

The original scaffold has been replaced by [FastAPI routes](../api/app/main.py)
and a [standalone site](../web/src/App.tsx). The [service smoke test](../tests/live_service.py)
submits the synthetic document twice with one operation key and verifies its
private result and evidence using the versioned API.

## Implementation sequence

### 1. Prove the platform contracts

Qualify the [native PDF contract](adr/0002-one-pass-visual-extraction.md#released-inference-contract)
with the actual worker and deployment. Use the pinned SDK and verify the
exact model and credential in that Environment. Send a text PDF and an
image-only PDF separately. Verify all pages, recorded descriptors, citations,
usage and deletion. Check the image route independently. A local CLI success
cannot establish workload authorization or deployment readiness.

Use the [synthetic test suite](../tests/) and the [capability report](operations/README.md). Record the commit, SDK versions, CodeRepositoryBranch,
Environment, workload, observed limits and each pass, failure or untested case.
Keep local substitutes available for development. Expose a capability only after
the corresponding checks pass in the target Environment.

| Question | Experiment and decision |
| --- | --- |
| Can we identify and authorize both parties? | Keep `install_request_identity(app)`. Test a person, an application workload and a worker with expiring delegation. Resolve organization, Environment, caller, owner, installation and actor from verified context. Deny missing scope, wrong purpose, revoked or expired grants and cross-scope access. Never use an administrator as a fallback. |
| Can an Artifact represent the exact original? | Replace the file after acceptance and revoke access before execution. Verify immutable revision reads or a snapshot taken under the same scoped, read-only grant. Reject a mismatch and stop after revocation. Keep Artifact intake hidden until proven. Authenticated upload can qualify independently. |
| Can we commit and recover safely? | On the selected MetaTables runtime, race two writers, force a late transaction failure, expire a lease and attempt a stale write. Prove uniqueness, rollback, conditional updates and scope-preserving references. If atomicity fails, block affected writes and revisit storage in an ADR. |
| Can we isolate and erase content? | Verify private staging, worker access, network isolation for decoders, temporary object expiry and deletion after a crash. Check that release and job viewers cannot gain content access through storage. Block processing where isolation or retention fails. |
| Can we pin and account for provider calls? | Verify the actual worker can use the exact catalog model, credential reference, region and media through recorded `InferenceClient` calls. Check dispatch replay, usage, access and deletion independently for service copies, providers and inference history. Keep external calls disabled until approved and verified. |

MetaTables at `3ab0344` documents
`MetaTable.execute_transaction` with guarded row counts in `docs/client/query-and-mutate.md`.
Test that mechanism against the selected database. Verify immutable Artifact
access separately. The worker must resolve the authorized original before
inference because the endpoint accepts inline PDF or image bytes.

### 2. Agree on the public contract

The [request models](../src/document_intelligence/contracts.py) and
[response models](../src/document_intelligence/responses.py) export
[OpenAPI](contracts/openapi-v1.json). Regenerate [site types](../web/src/contract.d.ts)
on contract changes and run both drift checks. Version the API, result, profile, policy and downstream contracts
independently. Reject incompatible major versions before processing.

Cover [all ADR operations](adr/0001-document-intelligence.md#5-api-and-document-versions)
under `/api/document-intelligence/v1/`. Include capability discovery, document
resolution, history, restaging, optional atomic extraction, explicit rerun,
polling, cancellation, result, citation and configuration operations. Specify
opaque cursors, `Idempotency-Key` on mutations, `If-Match` on draft changes and
transitions, safe errors and retry guidance.

The [v1 examples](contracts/README.md) and [HTTP tests](../tests/test_service.py) cover these contract decisions.

- Use `capabilities/` to resolve the published profile and selected header or
  line fields. Omit unknown values and surface review warnings. Classification,
  provenance and verified evidence travel in the private result.
- Return the original implicit run for an identical version and selection.
  Reconcile an expired operation receipt through the exact source revision.
  An unsafe response may end in `needs_review` without a published result.
- Scope history to the caller's current purposes. Operators can read aggregate
  usage and cleanup counters independently of private result and evidence roles.

**Exit test** — An independent HTTP client can complete the demonstration against
a contract fixture. Unknown fields, arbitrary URLs, paths, prompts, credentials
and unsupported profile selections fail before dispatch.

### 3. Build the durable API and configuration

Use the [ADR package layout](adr/0001-document-intelligence.md#3-repository-layout).
Keep `api/app/main.py` and `jobs/` thin. Both call the same application operations.
Keep domain logic independent of FastAPI, storage and provider clients.

1. Add private service-owned MetaTables and additive migrations for the
   [twelve core records](adr/0001-document-intelligence.md#7-state-and-persistence)
   and [three batch records](adr/0003-batch-jobs-and-private-results.md#batch-metadata-and-private-result-storage).
   Enforce tenant and scope constraints, unique receipts and versions, one
   result reference per run and indexes for due work, expired leases and history.
   Keep extracted content out of MetaTables. Authorize every read and list.
2. Implement separate profile, policy and binding revisions. Validate reviewed
   schemas, permissions, ordered stages, limits, fallback, region and retention
   before publication. Audit immutable publication and pin resolved settings
   at acceptance. Disabling a revision blocks new use. Revocation also stops
   pending use.
3. Stream multipart uploads and resolve qualified Artifact references through
   one verification path. Require exactly one input. Check signature, media,
   length, limits and original SHA-256. Sweep interrupted or orphaned staging.
4. Scope receipts by caller partition, operation, target and key. Reauthorize
   a replay and compare its semantic fingerprint before checking the current
   head. For a new revision, atomically check `expected_head_revision` and
   commit the version, optional head advance, receipt and
   optional queued extraction together. Keep external calls outside that
   transaction. Return 201 for a new version alone and 202 for queued work.
5. Add batch admission, manifest and prefix discovery, progress, item listing,
   paginated result links and cancellation. Return the batch and results URLs
   immediately with JobRun identity once confirmed. Resolve each authorized
   result read from private storage and verify its digest. Resolve citations
   inside that payload after checking evidence permission.

**Exit test** — Concurrent submissions create one version and at most one
implicit run. A different key cannot silently start another run. Distinguish
`idempotency_conflict`, `revision_conflict` and `head_conflict`. Register history
with `advance_head=false`, restage exact expired bytes without moving the head,
and rerun with a new run ID. A genuinely new source revision stays distinct
even when the bytes match.

### 4. Prove unattended execution with fake providers

Use [the worker](../src/document_intelligence/worker.py) and [maintenance](../src/document_intelligence/maintenance.py) for claim, renewal, dispatch, polling, reconciliation and expiry.
Use the committed extraction row as the queue. Enforce the
[run transitions](adr/0001-document-intelligence.md#8-failures-retries-and-retention)
with conditional writes and increasing lease epochs. Recheck grants, revocation,
cancellation, deadlines and limits at dispatch and publication.

- Persist attempt intent, stable dispatch key and atomic budget reservation
  before a call. Settle known usage once. Retry confirmed pre-dispatch failures
  with bounded backoff and jitter. Do not retry a model execution or switch providers.
- Recover uncertain calls by recorded request UID or an identical replay within
  the original idempotency scope. A new JobRun changes that scope. If execution
  cannot be determined, hold the reservation and flag `dispatch_unknown` for
  review. Cancellation stops new work and suppresses late replies. Reconcile
  outstanding charges and request provider cancellation or deletion where supported.
- Write the validated `document-result@v1` to immutable private storage and
  verify its digest. Under the active lease, commit only the result metadata,
  terminal run state and batch item update together. Reconcile uncertain
  commits before reclaiming unreferenced objects. Test that extracted values
  never enter MetaTables, logs, receipts or Job outputs.
- Implement [Job dispatch and recovery](adr/0003-batch-jobs-and-private-results.md#job-dispatch-and-recovery).
  Start one JobRun per batch on admission when capacity permits. Use the
  scheduled recovery Job every minute to resume work and reconcile launch
  failures. Test with 80 documents, concurrent batches and forced takeover.

**Exit test** — Kill workers before dispatch, after dispatch and before
publication. Race cancellation, lease takeover, revocation and quota exhaustion.
Prove no stale publication, duplicate paid request or partial result. Finish
revision 7 after 8 and verify the client keeps 8 current. Run the entire flow
without a browser, external calls or an ERP dependency.

### 5. Qualify extraction and evidence

1. Confine PDF, JPEG and PNG decoders to processes without network access.
   Bound bytes, pages, pixels, memory, CPU, time, text, tokens, calls and cost.
   Calibrate the ADR's synthetic ceilings before publishing limits. Preserve
   original bytes and page transforms. Reject hostile and ambiguous containers.
2. Choose the [input mode](adr/0002-one-pass-visual-extraction.md#provider-selection)
   before dispatch. Prefer `inference_pdf_part` for a complete authorized PDF
   within 100 pages and 16 MiB. Ignore the image count for this mode.
   Use `inference_image_part` only for an independently qualified image route.
   Require all pages within eight images, 4 MiB each and 16 MiB total.
   Allow at most 1 MiB for non-binary JSON and enforce stricter ingress, model
   and policy limits. Send one closed-schema `InferenceClient.complete` call
   without tools, browsing or automatic fallback. Reject prohibited exposure
   or excess input before dispatch. A refusal never triggers a second call.
3. Implement the [purchase profile and result rules](adr/0001-document-intelligence.md#6-processing-and-evidence).
   Classify invoices, receipts, credit notes, unrelated and uncertain material.
   Validate closed replies, dates, currency, signed decimals, repeated lines,
   arithmetic, citations and complete page coverage independently. Omit unknown
   values. Flag uncertainty instead of inventing facts or splitting a page.
4. Produce `document-result@v1` with deterministic segment IDs, service-assigned
   citations, per-page methods, versioned provenance, warnings and usage.
   Verify the recorded PDF descriptor against the exact original, or image
   descriptors against ordered page digests. Reauthorize the source and verify
   the digest at evidence read time. For a text span check normalized page
   text and offsets. For a crop verify the transform and rendered page digest.
   Return only the cited material with caching disabled.

**Exit test** — Compare native, scanned, rotated, multilingual, unreadable,
mixed and misleading fixtures with expected segments and cited values. Reject
invalid boxes, duplicate keys and unsupported facts. Changed rendering
blocks evidence replay. Measure field precision and recall, segmentation errors,
review rate, latency and cost by fixture type. Agree on pilot thresholds before
enabling a policy. Any exposed uncited value or cross-scope disclosure blocks release.

### 6. Deliver administration and operations

Build the standalone React site against the same authorized API. Support binding
checks without customer content, constrained profile editing, policy composition,
private draft previews, revision diffs, publication, disable, revocation and
selection of a prior approved revision for future runs. Charge and audit previews
like normal runs. Keep secrets server-side. Show queue age, stage, attempts,
safe failures, usage, unresolved cost and cleanup status.

Implement separate expiry schedules and audited cleanup retries for input copies,
derived text and images, results, receipts, audit, provider copies and inference
history. Keep only permitted tombstones. Exclude content, filenames, prompts,
credentials and extracted values from logs and traces.

**Exit test** — Build from `web/` alone. Browser tests cover conflicting edits
(`412`), denied publication, preview limits, immediate revocation and a policy
editor denied evidence. Force deletion failures and verify repair and scoped
`410` responses. Inspect telemetry and each recipient's retention evidence.

### 7. Release independently, then pilot consumers

Prepare separately approved Main Sequence workflows for additive migrations,
FastAPI, `extract-batch`, `recover-batches`, cleanup and the static site. Verify entry points,
minimal grants, scheduling, recovery and dependency locks from a clean checkout.
Keep new callers and external routes disabled until qualified.

**Service acceptance** — Run the first demonstration with independent user and
workload identities against the released API in a test Environment. Submit the
same synthetic original through upload and an immutable Artifact. Require matching
selected facts, separately authorized evidence and isolated histories. An
upload-only release must report the Artifact case as outstanding. Change the
binding through a new policy without changing a caller or rewriting prior runs.

| Consumer milestone | Test owned with the consumer |
| --- | --- |
| Google Drive private pilot | Update the untracked drafts in the GoogleConnector (`4b9accc`, ADR 0011) and ERPConnectorBase (`f52be41`, ADR 0002) checkouts to remove wheel assumptions. Use capability discovery, a caller outbox, polling and cited reads. The connector handles overlapping roots, moves, resumable traversal and partial coverage. Revoked access blocks forwarding. Mixed originals stay in source review. |
| Separate Finance handoff | Require consent and verified `finance.document-admission@v2` support, original-file limits and receiver permissions. Two inboxes and Drive preserve three deliveries for one verified obligation. Conflicts go to Finance review. Never run two admission paths for the same event. |
| Another source and future Banking | Exercise the unchanged API from a second storage connector. Banking adoption requires a separate profile and row, column or JSON-path evidence for structured exports. Test localized layouts, repeated rows and partial coverage. A card repayment creates no expense through extraction. |

These are separate adoption decisions. The service can ship independently of
consumer changes. No consumer repository or business data migration is required
for service acceptance.

**Rollback** — Disable the affected policy or caller, pause dispatch, reconcile
in-flight work and retain authorized reads until expiry. Restore a compatible
revision or prior consumer path for new events only. Preserve receipts, history,
business records and additive tables.

## Verification checklist

The implementation uses the following suites for the [ADR acceptance cases](adr/0001-document-intelligence.md#acceptance-cases).
See the [hosted verification record](operations/README.md#verification-boundary)
for the production checks and remaining gaps. Use `tests/verify_hosted.py`
for the read-only synthetic acceptance test.

| ADR case | Current verification or owner | Step |
| --- | --- | --- |
| Independent clients and installation grants | `tests/test_service.py` and the opt-in `tests/live_service.py` | 7 |
| Revision replay, conflicts and out-of-order history | `tests/test_service.py` | 3–4 |
| Untrusted input, citations and inspection | `tests/test_native_pdf.py` and `tests/test_service.py` | 3, 5 |
| Provider control, replay and crash recovery | `tests/test_service.py` | 3–5 |
| Migration, scoped transactions and rollback | `tests/test_platform.py` | 1, 3 |
| Cleanup and administration | Service tests, local browser role checks and conflicting edits. Hosted delegation and live deletion remain unverified. | 6 |
| Source continuity | GoogleConnector traversal and permission tests | 7 |
| Duplicate and review boundaries | GoogleConnector and Finance admission tests | 7 |
| Banking compatibility | Banking and Finance statement and transfer tests | Future |

Record each outcome and evidence location with the implementing commit,
API and result versions, fixtures, Environment, permissions, limits, retention
checks and consumer compatibility. Report local tests, deployed synthetic tests
and authorized real-document evaluation separately. Leave unrun cases explicit.
