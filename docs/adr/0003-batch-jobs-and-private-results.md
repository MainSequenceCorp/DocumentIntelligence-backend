# ADR 0003 · Asynchronous extraction batches and private results

**Implemented · 29 December 2026** · Applies to the independent service in
[ADR 0001](0001-document-intelligence.md) and [one-pass extraction](0002-one-pass-visual-extraction.md).
The [HTTP contract](../contracts/README.md), [worker](../../src/document_intelligence/worker.py)
and [release workflow](../../.mainsequence/workflows/document-intelligence.yaml)
are in this repository. Local tests processed 80 distinct synthetic Artifact IDs,
including a revoked item. The production recovery schedule started real
JobRuns. A manually started cleanup Job read the private listing through its
own workload identity. See [operations](../operations/README.md#verification-boundary)
for qualification of the extraction path. [ADR 0005](0005-extraction-call-budget.md) defines the
local changes for bulk registration, guarded writes and evidence reads.

## Hosted storage decision

For the production workflow, the API owns encrypted Artifacts in a separate
private Bucket. A Bucket grant alone does not confer access to its Artifacts.
The API verifies distinct Job identities at its internal storage routes. A
delegated human request cannot use those routes. The AES-GCM key stays with
the API. Neither the ciphertext nor plaintext goes into MetaTables. The
private reference is the Artifact UID. See the [runbook](../operations/README.md)
for provisioning, release gates and Job responsibilities.

## Decision

Accept an authorized Main Sequence Artifact folder or a fixed manifest of
documents as one batch. Return HTTP 202 after durable acceptance and a bounded
attempt to start a Main Sequence Job. Discovery, downloads, rendering, model
calls and validation run outside the HTTP request.

**Store the complete extraction in one immutable private payload per run.**
MetaTables track work and hold an opaque reference to the payload. They never
contain extracted values. The batch receipt gives the caller a stable URL
to discover each document's result as it becomes available. The same authorized
result API serves a single extraction and any document in a batch.

## Example with 80 documents

An application requests the document number, currency and total for each
document under one approved Bucket prefix. The following identifiers are
synthetic. Send `POST /api/document-intelligence/v1/batches/` with
`Idempotency-Key: incoming-2026-12-29-01`.

```json
{
  "source": {
    "kind": "artifact_prefix",
    "bucket_uid": "b8189ff4-81eb-4ca7-9f35-5b27102464a6",
    "prefix": "purchases/incoming/",
    "recursive": true
  },
  "profile": "purchase-documents@v1",
  "policy": "office-purchases-visual@1",
  "purpose": "purchase-review",
  "fields": ["document_number", "currency", "total"]
}
```

An accepted launch returns the following receipt. Set `Location` to
`status_url` and `Retry-After: 5`. The count is unknown until discovery finishes.

```json
{
  "batch_uid": "008ea878-511a-4867-9d8a-40e406289dc1",
  "job_uid": "e1f4ad05-a1f9-4ebe-9b0a-a73fcc9c8b3c",
  "job_run_uid": "9be8551d-35ef-48bd-85fc-6f7a89eecefb",
  "status": "starting",
  "total": null,
  "status_url": "/api/document-intelligence/v1/batches/008ea878-511a-4867-9d8a-40e406289dc1/",
  "results_url": "/api/document-intelligence/v1/batches/008ea878-511a-4867-9d8a-40e406289dc1/results/",
  "storage": {
    "kind": "private_storage",
    "schema": "document-result@v1",
    "access": "authenticated_api"
  }
}
```

| Identifier | Meaning |
| --- | --- |
| `batch_uid` | Stable submission and result collection. Save this ID even if the response reports queued work. |
| `job_uid` | The reusable Main Sequence Job definition for this Environment. |
| `job_run_uid` | A particular execution of that Job. The status route reports the current run and prior executions after recovery. |
| `run_uid` | One document's extraction. A replacement JobRun can resume it. A deliberate rerun creates a new extraction. |

When the Job is queued for capacity or launch is unconfirmed, return the same
receipt shape with `status: "queued"` or `"launch_unknown"` and a null
`job_run_uid`. Never invent a run ID. The status and results URLs work immediately.
The batch endpoint is authoritative for result availability. A successful
JobRun can contain documents that need review. A published result can be
read while the JobRun is still running. Keep infrastructure status out of the
read path, including after a replacement worker takes over.

The worker commits the item's sequence and private reference with the batch
publication counter. The status query returns that counter as `published`
and includes `single_item` for a batch of exactly one document. The item
lookup shares the scoped read with the counts and execution history. Follow
its unexpired `result_url` directly. Other batches use the publication cursor
on `results_url`. Keep the private JSON behind the existing authenticated,
audited result route. See [HTTP v1](../contracts/README.md#read-published-documents).

The normal batch progression is `queued → starting → discovering → running`
followed by `completed`, `partial`, `failed` or `cancelled`. A replacement
resumes at the saved stage. The batch UID and URLs stay fixed across launches.

## Read and freeze the inputs

1. **Accept.** Authenticate the caller and authorize the exact organization,
   Environment, installation or owner, purpose, source and field set. Pin the
   profile, policy, task and binding. Commit the batch, initial launch intent
   and scoped `Operation` receipt together. A lost response followed by the
   same request returns the original batch and links. A changed request using
   that key returns `409 idempotency_conflict`.
2. **List.** The worker uses [Bucket browse](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/12ecf0621bf6fe26fcf462e5d0a76e2064079d91/docs/tdag/pod_manager/buckets.md#browse)
   under verified caller authority, constrained by its own grants. Require an
   explicitly authorized Bucket and normalized folder boundary. Paginate every
   level, visit subfolders only when requested and ignore folder markers.
   Collect subfolders on every page, visit each authorized prefix once and
   skip folder markers. A denied or interrupted subtree marks coverage partial
   and leaves other discovered branches eligible. Deduplicate observed
   Artifact UIDs before applying the 1,000-member cap. Freeze membership
   with the worker claim before reading originals. Use the opaque UID for one candidate and
   a private membership object for a larger listing. Discard signed links. Never log paths or place them in Job
   arguments. External drives and mailboxes remain connector responsibilities.
3. **Freeze.** Verify each accessible file under a current grant. Pin a trusted
   immutable revision or take a short-lived, verified private snapshot under the
   same grant. Record its original digest, length and media type. A mutable
   Artifact UID or a filename alone cannot identify a version. If an observed
   file changes during capture, flag that item and never silently substitute the
   replacement. Browse results alone cannot prove immutability. When capturing
   a snapshot, define its identity at the verified read and reject a partial or
   unstable read. Refuse an unverifiable source. Check eligibility again before
   sending bytes and before serving evidence.
4. **Seal.** Persist the final membership and total before inference. A folder
   scan covers the authorized files observed during traversal. It provides no
   point-in-time guarantee. Report incomplete traversal as partial coverage,
   never reveal inaccessible names, and never append later arrivals to a sealed
   batch. For exactly 80 known revisions, submit `source.kind = "manifest"` with
   `items` containing opaque external keys and the exact version metadata and
   snapshot inputs from [ADR 0001](0001-document-intelligence.md#worked-request).
   Each snapshot pins `artifact_revision = "sha256:<content_sha256>"`. Omit
   `expected_head_revision` and `extraction` inside these items. All new
   manifest revisions are historical. The only permitted `advance_head`
   value is false. A delayed manifest cannot advance or replace a newer head.
   Also accept existing authorized `version_uid` entries. Advertise the prefix
   mode only where caller-scoped listing and snapshot verification are proven.
5. **Schedule each item.** Link it transactionally to the verified version and
   extraction. For authoritative head changes use the separate document
   version route with the last observed head token.
   A prefix import uses a separate scope-local document per Artifact UID and
   a snapshot identity derived from the verified bytes when no revision exists.
   Treat these as processing snapshots, never as the caller's authoritative
   revision order. Reuse an existing compatible authorized run for unchanged
   input only after verifying identical scope, authorization, purpose, digest,
   selected fields, pinned settings and compatible retention. Record reuse in
   the item. Changed settings or expired results need new work under a new
   batch or extraction request. Only published results are reusable in v1.
   Independent in-flight admissions can each incur cost. Never merge different Artifacts by hash.

Register all captured members of a prefix or manifest in one guarded
transaction. The current contract accepts up to 1,000 manifest entries.
A longer prefix reports partial coverage. Bulk insert one set of rows per
table and seal the batch when the last observed member has an outcome.
If the worker reaches its time limit partway through capture, commit the
captured prefix and resume at the durable offset in the next JobRun. Never
dispatch from an unsealed batch. A crash before commit can repeat file capture
against the frozen membership. A crash after commit reuses the private copies.

The same transaction can reserve dispatch for the first two prepared inputs.
All remaining eligible inputs stay queued. An interrupted worker puts at most
the occupied slots at risk of an unknown dispatch. Wait for commit before
contacting the model. The API verifies a private result write
by decrypting the object and returning its readback digest before publication.

Discovery failure on one file produces an item outcome without a model call.
A bounded retry resumes the recorded checkpoint. If a folder cannot be fully
enumerated, report `coverage = "partial"` separately from the observed item
counts. Input access that cannot be delegated safely disables prefix submission.
The calling application can still enumerate under its grant and submit a manifest.

## Job dispatch and recovery

Declare one standalone `extract-batch` Job at `jobs/extract_batch.py` and
one scheduled `recover-batches` Job at `jobs/recover_batches.py` in the
repository workflow. The API and recovery workload need permission to start
the extraction Job. Only the extraction workload needs model access. The API
and worker share the same service operations. Single-document submissions use
the same scheduler with a one-item batch and preserve the original API receipt.

| Event | Initial behavior |
| --- | --- |
| New batch | Reserve an available slot in the admission transaction. After commit call [`Job.run_job`](https://github.com/mainsequence-sdk/mainsequence-sdk/blob/a81c67dc6746c826f6cc921ff50f1300f05fdda9/mainsequence/client/models_helpers.py#L405-L451) with `command_args=["--batch-uid", batch_uid, "--launch-uid", launch_uid]`. Allow up to five seconds for the launch response. Persist the returned `job_run_uid`. Never wait for the extraction. |
| Active work | One active JobRun per batch, up to two documents concurrently per JobRun and two active batches per organization in each Environment. Publish each verified result without waiting for a peer. Assign its free slot in that commit. Claim the oldest eligible batch per caller in rotation. Limit further by policy, budget and available platform capacity. |
| Worker ownership | Use 120-second renewable leases with a heartbeat every 30 seconds. Renew the execution row independently under [ADR 0004](0004-coordination-and-snapshots.md). Guard dispatch and publication by owner and increasing epoch. Limit slots across replicas with conditional MetaTables writes. A stale worker cannot publish. |
| Recovery | Run `recover-batches` every minute in UTC. Reconcile launch intents, due retries, expired leases and known provider requests. Launch queued work when capacity permits. Use a 30-minute worker runtime and stop claiming new work two minutes before its deadline. Continue unfinished work in a successor JobRun. |
| Backpressure | The inspected [inference service](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/12ecf0621bf6fe26fcf462e5d0a76e2064079d91/docs/inference/recorded_conversations.md#persistence-and-limits) allows four active requests per organization across applications and Environments. A local slot does not reserve platform capacity. Honor retry hints on confirmed pre-admission throttling. Use bounded backoff with jitter and release the local slot while waiting. |

These timing and concurrency values are pilot defaults to measure. N files
mean one batch and up to N independent successful model executions. Each
eligible run has its own authorization, reservation and recovery record. For a PDF, submit one verified original via
`inference_pdf_part`. Apply the [native limits](0002-one-pass-visual-extraction.md#admission-limits-and-retention)
per document. The eight-image cap applies only to image input. Keep separate
documents in separate requests and reject a file that cannot fit in full.
A provider failure never triggers another call with rendered pages.

**Recovery scheduling.** Count occupied slots by caller partition, including
unresolved launches. Give callers with fewer occupied slots priority, then
order by admission time. Each additional waiting batch from the same caller
takes the following round. Stop making launch requests when the two slots
are occupied. Each actual reservation still rechecks global capacity in its
guarded transaction. A full queue needs only the scheduler scan, apart from
pagination, expired leases and reconciliation.

**Uncertain launch.** Record the launch UID before calling the platform.
Correlate the trusted JobRun identity at startup with the expected Job,
Environment, batch and launch UID. Accept only the first authorized owner.
If the launch response is lost, inspect run history and the worker registration.
Do not start a second worker on timeout alone. A confirmed terminal run or
failed launch may be replaced under a new epoch. Hold an unresolvable launch
for operator review. Preserve every JobRun association.

**Uncertain inference.** Before a provider call, persist an attempt and
reserve cost. A replacement JobRun can change the platform's idempotency
scope. Recover a verified private result first. Inspect the recorded request
when a UID is available and the private result is absent. Follow
[ADR 0002 recovery](0002-one-pass-visual-extraction.md#recovery-and-proof).
An unknown outcome becomes `dispatch_unknown` with its reservation held.
Never repeat an uncertain paid call. Recovering a committed result, polling
a job and reading a citation make zero model calls.

## Batch metadata and private result storage

Keep the [twelve core records](0001-document-intelligence.md#logical-records-and-constraints)
and add three service-owned MetaTables for coordination. Scope each lookup,
index and relationship by organization, Environment and authorized partition.
Enforce the dispatch slot limit across callers in the same organization and
Environment.

| Record | Stored data and constraints |
| --- | --- |
| `Batch` | Requester, source kind, protected selector and checkpoint references, pinned settings, purpose, requested field names, coverage, sealed count, state, deadline, cancellation and dispatch lease. Index due work by state and next eligible time. |
| `BatchExecution` | One row per launch UID. Batch, generation, Job UID, nullable unique JobRun UID, state, slot, heartbeat, start and end times. Guard one active execution per batch and one holder per organization slot. |
| `BatchItem` | Stable item UID, batch, ordinal, source identity, nullable version and run UIDs, reuse flag, state, safe error code and nullable publication sequence. Enforce unique source entries and publication sequences within each batch. Preserve failed outcomes even when no version was admitted. |

The existing `Result` record identifies a private payload by run UID, schema
version, opaque reference and digest. It also tracks safe warning codes,
expiry and purge time. A requested field name such as `total` is configuration.
The amount read from the document belongs exclusively in the private result.
Never copy extracted content into MetaTables, including encrypted columns,
JSON, indexes, receipts, usage or audit records. Keep it out of logs, errors
and Job outputs. The platform's recorded inference has its own retention policy.

### Publishing a document

1. Validate the complete `document-result@v1` with its ordered segments,
   classifications, fields, repeated line items, confidence scores, citations
   and provenance. Store the JSON in a private `private-result@1` envelope
   with a checksum over the attempt UID, opaque storage key and canonical
   result. Bind the key in the same transaction that authorizes the attempt.
   Verify readback against the original bytes before publication. Keep the original and
   derived images separate under their own retention policies.
2. Recheck permissions, cancellation and the active lease epoch. In one
   guarded MetaTables transaction insert the `Result` metadata, finish the
   extraction and update the originating item with its publication sequence.
   Record the provider UID, settle usage and reserve the next prepared
   input in this same transaction. The last publication
   can close the batch and execution. Readers can discover the payload only
   through a committed reference. Keep inference and object storage operations
   outside the transaction.
3. If the commit outcome is uncertain, read the run and its reference before
   retrying. An active attempt with an unpublished private object can be
   recovered after verifying the scope, grant, source, checksum, run, version,
   digest, settings, provider and lease. Both the current envelope and older
   unwrapped results return the same public `document-result@v1`. Reclaim a
   staged object only after confirming that its attempt can no longer publish
   and no committed reference points to it. Cleanup checks the opaque object
   key reserved by an active attempt as well as the returned storage reference.
   A hosted Artifact has a distinct UID. An older listing without object keys
   defers ambiguous deletions until there are no active keyed attempts. An authorized
   batch links to a previously published compatible run during registration
   and assigns its own sequence without copying the payload.

At expiry, block access immediately and queue private object deletion.
Retry failed cleanup and audit the outcome. After confirmed deletion, clear
`payload_ref`, set `purged_at` and retain only permitted tombstone metadata.

## Reading progress and results

Routes below are relative to `/api/document-intelligence/v1/batches/{batch_uid}/`.
Use scoped opaque cursors and disable caching of private responses.

| Method and suffix | Behavior |
| --- | --- |
| `GET` on the batch | Return current JobRun UID, prior execution IDs, coverage, progress, next poll delay and result links. Derive counts from the sealed items and linked runs. |
| `GET items/` | List per-file outcomes and permitted version, extraction, result and error IDs. Filter by state to find failures. |
| `GET results/` | Page through authorized published items with their status and individual result URLs. Include validated review results marked `needs_review`. |
| `POST cancel/` | Require an idempotency key. Stop new claims and dispatches, reconcile work already sent and preserve committed results. Do not cancel a shared run needed by another authorized batch. |

The receipt's `results_url` works while the Job is running. Order entries by
publication sequence so a late completion appears after the last cursor
even when it was the first file discovered. Keep item ordinals for display.
Each entry contains only metadata and an authenticated API link.

```json
{
  "item_uid": "eef93b39-e38f-4219-a398-d101657a406b",
  "version_uid": "eb200cf4-8e37-430a-b54e-d0b783bc8007",
  "run_uid": "a5e684ee-1266-42fb-9826-20ab72324630",
  "publication_sequence": 1,
  "status": "completed",
  "result_url": "/api/document-intelligence/v1/extractions/a5e684ee-1266-42fb-9826-20ab72324630/result/"
}
```

Following `result_url` invokes the [extraction API](0001-document-intelligence.md#api-operations).
It rechecks caller, scope, purpose, source revision and retention, resolves
the private reference and verifies the payload digest before returning
`document-result@v1`. Never expose storage paths, credentials or signed links.
Job visibility alone grants no document access.

For `GET /api/document-intelligence/v1/extractions/{run_uid}/evidence/{citation_uid}/`,
check evidence permission separately. Resolve the citation inside that run's
verified private result, verify the original digest and page transform, and
return only the authorized excerpt or crop. The sibling `POST evidence/`
resolves multiple citation UIDs inside the same verified run under one
authorization and one audit event. Any invalid ID rejects the entire set.
Neither read invokes the model.

A sealed batch with 73 completed, four needing review, two failed and one still
running reports 80 total and 79 finished. When the last file succeeds, report
`partial` with 74 completed, four review and two failed. All completed results
remain readable independently. Return `completed` only for complete coverage
with all items successful, `failed` for an unrecoverable batch or all failures,
and `cancelled` after requested cancellation settles. A complete empty scan
finishes with zero items and zero calls. A rerun creates new work explicitly
and preserves the earlier history.

## Acceptance checks

- Replay a lost submission response and a lost Job launch response. Recover
  the same batch and results URLs and prevent duplicate extraction.
- Enumerate a paginated, nested prefix with 80 synthetic files, overlapping
  observations, a replaced file and a denied subtree. Verify stable membership,
  isolated item failures, explicit coverage and no cross-owner visibility.
- Force worker expiry before dispatch, after dispatch and during publication.
  Verify takeover, concurrency bounds, guarded rollback, no duplicate charge,
  and complete pagination even when item 1 finishes last.
- Extract a synthetic invoice with distinctive values and repeated lines.
  Verify exact values and citations through the authorized result API.
  Inspect schemas and captured writes to prove MetaTables, logs, receipts
  and Job outputs contain no extracted content.
- Interrupt publication after upload and after commit. Reclaim only orphaned
  objects. Test denied reads, digest mismatch, expiry, deletion retries and
  purge for both result and evidence access.
- Verify a nine-page PDF goes to a qualified binding as one document part,
  with the original byte count and SHA-256 in recorded input. For an image-only
  binding, the same file exceeds the eight-image cap. Reject it before dispatch.
  Check oversized, encrypted and unreadable files independently. A rejected
  document must leave other items eligible for processing.
