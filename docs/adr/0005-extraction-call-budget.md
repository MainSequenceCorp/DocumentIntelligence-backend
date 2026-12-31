# ADR 0005 · MetaTables calls per document and private evidence reads

**Implemented and deployed · 30 December 2026.** This refines
[ADR 0004](0004-coordination-and-snapshots.md) and the storage and verification
steps in [ADR 0003](0003-batch-jobs-and-private-results.md). The [hosted comparison](../operations/README.md#successful-hosted-runs-on-30-december-2026)
covers one nine-page PDF on `di-v0.1.5`. Larger batches were measured locally.
Release `di-v0.1.6` [verified the direct read from batch status](../operations/README.md#direct-read-on-31-december-2026)
in Production on 31 December. [ADR 0006](0006-scoped-guards-and-polling.md)
defines the revisions used for prediction and the adaptive polling intervals.

## What we count

One data call means one scoped MetaTables operation or one atomic transaction.
A transaction may contain up to 32 statements including all guards. Count SDK
runtime discovery, timed heartbeats, retries, status polling and verification
separately. Count Job, Secret, Artifact and storage traffic separately too.

On `di-v0.1.4` the hosted nine-page invoice used **59 MetaTables requests**. Only 19 were
foreground admission and extraction. Two renewals and one runtime lookup
brought the core count to 22. Replay, five polls, supplementary checks and six
individual evidence reads added 37. The same Job spent 35.57 s in foreground
MetaTables requests, 22.61 s in settings and grants, 29.94 s in storage and
Artifacts, and 9.20 s in inference. The total Job time was 114.28 s.

## Decision and local budget

For one fresh PDF discovered under a prefix, the local HTTP and worker test
observes **eight foreground data calls**. The admission path also performs one
private selector write and one Job start outside MetaTables. It never waits
for document processing. An occupied slot or uncertain launch can return a
batch UID with a pending JobRun UID.

| Boundary | Reads | Writes | Reason |
| --- | ---: | ---: | --- |
| Admit | 1 | 1 | Resolve operation, configuration and capacity. Commit receipt, audit, batch and launch reservation together. |
| Confirm JobRun | 0 | 1 | Save the UID obtained after the external launch. A concurrent worker claim wins. |
| Claim and freeze membership | 1 | 1 | Check launch, read the private selector and enumerate under the current grant. Commit the observed membership with owner and epoch before downloading any original. |
| Capture, seal and reserve | 1 | 1 | Check scope, policy, document identity and daily usage. Save the verified input reference, run, item, total, attempt, request digest and quota reservation before inference. |
| Publish and close | 0 | 1 | Commit verified result reference, provider UID, attempt, usage, sequence, run, item, execution and batch together. |
| **Total** | **3** | **5** | **One model request** |

A new multipart version with implicit extraction or an explicit rerun also
uses three admission calls with a successful launch. Registering a new logical
document is a separate operation. Replaying a current, already launched receipt
takes one scoped read. New operations link to their batch through the existing
parent column. Legacy receipts may need another lookup. Authentication and the
request digest still apply on replay. A due unreserved batch can require a launch.

### Scaling across documents

**One registration transaction for N eligible Artifacts, then one publication
per verified private JSON result.** A fresh buffered batch uses **N + 7**
foreground MetaTables calls. This holds for prefixes and new Artifact entries
in explicit manifests. One model request still carries one document. The
v1 manifest limit is 1,000. Longer prefixes report partial coverage. Larger
workloads require multiple batches.

```mermaid
flowchart TD
    A["Admit and confirm JobRun · 1 read, 2 writes"] --> B["Claim and freeze N members · 1 read, 1 write"]
    B --> C["Capture authorized files in private storage"]
    C --> D["Check identities and quota · 1 read"]
    D --> E["Register all N and start first available slots · 1 write"]
    E --> F["Up to two concurrent calls · one PDF per call"]
    F --> G["Validate and persist private JSON with provider ID"]
    G --> H["Verify private readback"]
    H --> I["Publish one result + authorize next input or close · 1 write"]
    I --> P["Batch status · 1 read"]
    P -->|One document| Q["Read private result and audit · 2 calls"]
    P -->|Many documents| L["Page new publications by cursor"]
    L --> Q
    Q --> EVID["Verify up to 32 citations and audit · 2 calls"]
    I -->|More work| F
    I -->|All finished| J["Batch closed"]
    R["Replacement worker inspects active slots"] --> S{"Verified private result?"}
    S -->|Yes| I
    S -->|No| T{"Known request UID?"}
    T -->|Yes| U["Fetch response without inference"]
    U --> G
    T -->|No| V["Hold for review · keep quota reserved"]
```

**Why three reads remain.** Admission checks the idempotency key, policy
and capacity. The Job validates its launch and reads the authorized selector
before freezing membership. Once it knows the members it checks identities,
settings and daily usage together. The final transaction checks the revision
and uses the sealed item IDs. No separate per-document read or closing scan
is needed for the fresh buffered path.

**One registration write.** The 32-statement SDK limit applies to statements,
not rows. Fresh registration normally needs nine statements in a single
transaction. Five bulk inserts register N documents, versions, input copies,
extractions and items. Two more insert attempts and quota reservations for
the first one or two ready inputs. One update seals the batch and one advances
the guard. Each row count must match or the entire transaction rolls back.
The API returns after admission. The worker performs the private transfers
and prepares the first requests before committing registration.

Only an immediately available slot gets an intent, a frozen request digest,
an opaque result key and a quota reservation. Reserving all N at once would
make every unsent document ambiguous after a crash. Other items remain
queued and recoverable. A failed member rolls back its own buffered changes.
Reused results get distinct sequences. Historical manifests retain the head
rules in [ADR 0003](0003-batch-jobs-and-private-results.md). A worker reaching
its time limit during capture commits its progress without sealing. Its
successor resumes from the committed offset in the frozen listing.

**One write per completed document.** After validating the response, the
worker stores one private JSON envelope containing the result, its provenance
and a checksum binding the payload to the exact attempt and key. It checks
the digest of the bytes read back from private storage. A single transaction
then records the provider UID, private reference, digest, usage, item state
and publication sequence. It can start the next prepared input or close the
batch and execution. There is no timer, wait for a peer, separate receipt
transaction or additional private receipt object on the successful path.

### Expected and measured foreground calls

| Boundary | 80 expected | 80 observed | 1,000 expected | 1,000 observed |
| --- | ---: | ---: | ---: | ---: |
| Admit and confirm JobRun | 3 | 3 | 3 | 3 |
| Claim and freeze membership | 2 | 2 | 2 | 2 |
| Read identities and quota | 1 | 1 | 1 | 1 |
| Register all inputs and authorize initial work | 1 | 1 | 1 | 1 |
| Standalone dispatch, receipt or close | 0 | 0 | 0 | 0 |
| Publish verified results | 80 | 80 | 1,000 | 1,000 |
| **Total** | **87** | **87** | **1,007** | **1,007** |

| Local fixture | Reads | Writes | Total calls | Calls per PDF |
| --- | ---: | ---: | ---: | ---: |
| 1 fresh | 3 | 5 | 8 | 8.00 |
| 80 fresh | 3 | 84 | 87 | 1.09 |
| 161 fresh | 3 | 165 | 168 | 1.04 |
| 161 with all private copies reopened | 5 | 166 | 171 | 1.06 |
| 1,000 fresh | 3 | 1,004 | 1,007 | 1.01 |

Disabling the entire input buffer for 161 PDFs added two window reads, one
initial dispatch transaction and 161 private reads. The earlier 80-input
implementations used 279 calls with five-file registration groups, 159 with
paired publication, and 125 with bulk registration and separate ID writes.
The corresponding last 1,000-input comparison used 1,433 calls, including
925 receipt writes. One publication per result now accounts for nearly all
the traffic and removes dependence on the timing of paired replies.

The [HTTP fixtures](../../tests/test_service.py) use distinct synthetic
Artifact IDs with identical nine-page bytes, five selected fields, two worker
threads, a simulated Job and provider, local SQLite and private storage.
They check every run ID and publication sequence, then read one result and
verify six citations. The [offline adapter](../../tests/offline_metatables.py)
executes the installed MetaTables SDK's compiled requests against SQLite.
A separate 80-input pagination test decodes every accessible file and
includes one denial. [Compiler tests](../../tests/test_platform.py) compile
the 80- and 1,000-row mutations with the installed PostgreSQL and SQLite
dialects and execute the compiled SQLite statements. For large hosted batches, request size,
transaction timeouts, Job duration and platform latency remain unverified.

### Local timing on MetaTables 0.1.100

Each row is one local run with Main Sequence 9.0.58 and Python 3.13.14.
The SDK compiled every measured read and transaction. SQLite executed the
requests locally. Job launch, Artifact transfers and the model were simulated.
These times do not estimate hosted latency or a speedup over 0.1.99.

| PDFs | PDF decoding | HTTP 202 | Worker through registration | Worker after registration | Verify | Total | Data calls |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 80 | Reused | 11.7 ms | 0.225 s | 0.477 s | 0.034 s | **0.748 s** | 87 |
| 80 | Per file | 12.4 ms | 6.481 s | 3.978 s | 0.128 s | **10.598 s** | 87 |
| 1,000 | Reused | 11.8 ms | 0.855 s | 5.173 s | 0.079 s | **6.119 s** | 1,007 |
| 1,000 | Per file | 13.2 ms | 83.093 s | 49.070 s | 0.169 s | **132.345 s** | 1,016 |

With per-file decoding the worker spent 0.433 s and 4.533 s respectively
inside local store reads and writes, including 0.043 s and 0.593 s for the
single registration write. Most of the time before registration went to
capturing and inspecting each PDF. Reusing the decoder output is a test
shortcut. The service inspects each input separately.

The longer run used eight reads and 1,008 writes. In addition to the 1,007
foreground calls, four execution renewals added four writes. Two refresh
reads during capture and three pages at close account for the five extra
reads. The worker published 1,000 verified results after 1,000 simulated
model requests. Verification added six data calls for 80 PDFs and ten for
1,000, outside the data call column. The separate replay took one read.

### Reproducing the local timing

Run the following after `uv sync --locked`. The first run reuses decoded
output for identical bytes and disables the heartbeat to isolate foreground
calls. The second runs the isolated decoder for every document and enables
the normal 30-second heartbeat.

```bash
cases=('tests/test_service.py::test_artifact_call_budget[80-False]'
       'tests/test_service.py::test_artifact_call_budget[1000-False]')
.venv/bin/python -m pytest -q -s "${cases[@]}"
DI_BENCHMARK_UNCACHED=1 .venv/bin/python -m pytest -q -s "${cases[@]}"
```

`DI_TIMING` reports seconds. Admission ends with the HTTP 202 receipt.
The first worker phase includes source capture, inspection and registration.
The second runs through the final result commit. Verification covers status,
all listing pages, five fields and six citations from one result. Total time
excludes fixture setup, the separate idempotency replay and diagnostic probes.
`DI_WORKER_STORE` reports cumulative read and write durations within the worker.
The registration transaction is part of the writes. `DI_COUNT` includes the
renewals and refresh reads in the measured admission and worker total.

## How reads are avoided

The [store](../../src/document_intelligence/store.py) carries positive records
and scoped quota counts into the next guarded mutation. One writer serializes
checkpoints while two external model requests can run in parallel. Merge
records only at exactly the same revision. A fresh scoped SQL count covers
one tenant, caller partition and UTC day. Count pending reservations in the
same transaction, keep settlements charged and release confirmed refusals.
Index exact keys returned by scoped set queries, including misses within that
transaction. Discard unrelated history after registration. Keep this state
local to the worker. Never reuse it across Jobs, callers or installations.

A stale revision, missing row, rejected prediction or read-only outcome
forces fresh evaluation. Refill missing metadata in windows of up to 100
upcoming inputs. Reopen private copies using scoped metadata and fresh grant,
source, expiry and digest checks. A window of 100 normally fits a 500-row read
with four records per member plus shared control rows. Independent heartbeats
renew the execution every 30 seconds. Renewal, conflict, older copies, history,
quota rollover, time slicing, retries and extra pages can increase the budget.
Polling and result listings are separate. At 1,000 items one progress request
and five pages of 200 results used six data reads, down from 18. SQL groups
states and returns only the requested rows, the cursor if present and one
lookahead row. Cursor validation uses the same tenant, partition, batch,
listing and state filter. Long execution histories may require another page.
The database still orders v1 JSON metadata for each listing. Measure query
plans and add indexed ordinals and sequences before raising the batch limit.

### Dashboard and maintenance reads

The HTTP client polls a 25-row extraction or batch history. The database
filters the verified scope, allowed purposes and optional run state before
applying the cursor and limit. The result includes one lookahead and, when
provided, the cursor itself for validation. A cursor outside that selection
returns 422. Version history uses the same bound, in ascending order, with
an exact identity lookup for a specific source revision. Configuration
history is separately authorized. Capability discovery fetches published
bindings, profiles and policies together.

Operations counters use one scoped SQL aggregate for run states, queue age,
token usage, unresolved reservations and recorded cleanup failures. With
1,000 completed runs the fixture measured one read for a 25-row extraction
page and one read for the summary. A different caller received zero counts.
These are observer requests, outside the extraction budget. The database
still performs the underlying filtering, ordering and aggregation.

Recovery counts active launches before walking the queue. With two active
Jobs and seven queued batches, the scheduler used one read and attempted
no launches. After one slot was freed, the next scan and reservation used two
reads in total and selected the waiting caller without an active Job.
[The scheduling decision](0003-batch-jobs-and-private-results.md#job-dispatch-and-recovery)
describes the transactional checks.

## Recovery guarantees

| Interruption | Durable state and action |
| --- | --- |
| Before registration commits | Resume from the frozen membership. Recapture uncommitted inputs. No model call was authorized. |
| After registration or refill, before durable JSON or error receipt | Only the occupied slots may be ambiguous. Hold their reservations and mark `dispatch_unknown` for review. The unstarted queue continues. |
| Storage times out after inference | If the worker can still write, record the known request UID and stop. A successor checks the reserved private key before polling that UID. |
| Private write succeeded, publication did not | Reauthorize the source, verify the stored JSON against the exact attempt, key, run, version, settings, provider and input digest, then publish. No new model call or second upload. |
| Publication committed but the reply was lost | The existing result remains visible once. Reconcile only the next active intents. |
| Corrupt candidate, revoked grant or stale worker | Reject mismatched JSON, withhold unauthorized results and fence expired owners. No metadata retry calls the model. |

Removing separate receipt writes extends the uncertain window through
validation and private storage. A hard process death can require manual
review of at most two occupied slots per interrupted worker, including
an input whose call never started. A new JobRun changes provider replay
scope. Never repeat an uncertain request. See
[ADR 0002](0002-one-pass-visual-extraction.md#recovery-and-proof).
No schema migration is required.

The [private vault](../../src/document_intelligence/hosted_vault.py) accepts
a worker-only `result_key` on a verified upload. The API binds the encrypted
object name to the key and returns the Artifact UID and verified digest.
Recovery looks for that exact name in the private listing and rejects
duplicates, the wrong Bucket or Environment, and failed decryption. Listing
a large private Bucket can require multiple requests during recovery. The
normal path does no listing. Local files use an atomic link and S3 uses
a conditional create. The reader accepts legacy unwrapped results as well as
the new private envelope. Release the compatible API before new workers.
An older reader cannot open new envelopes. The hosted probe on `di-v0.1.5`
verified the keyed upload, direct read, lookup by key and removal.

## Grants, Artifacts and storage

| Single fresh input, worker only | di-v0.1.4 | Local path without retries | Why it remains |
| --- | ---: | ---: | --- |
| Current grant values | 8 | 4 | Browse the selector, capture bytes, authorize dispatch and authorize publication. |
| Folder browse | 1 | 1 | Discover the observed membership. |
| Source metadata | 5 | 4 | Authorize and compare the source before and after transfer, then check access at dispatch and publication. |
| Worker to private vault | 6 | 3 | Read selector, write private input, write and verify result. |

Each authorization rechecks the verified subject, owner, installation, scope,
expiry, purpose and allowed policy. Only the Secret UID can be reused across
checks. For N fresh buffered inputs the worker reads grants **1 + 3N** times.
The default cold path also needs settings lookup and value plus grant name
lookup. This gives seven Secret requests for one input, down from eleven.
Optional settings and grant UIDs remove both name lookups, giving five.
On `di-v0.1.5` a publication retry added one grant value and one source
metadata request. The worker made eight Secret requests and nine outer
Artifact, Bucket and vault requests in total.

For one input the worker makes eight outer Artifact and vault calls, plus the
source byte transfer. Multiple inputs add a private membership write. A
singleton retains only its opaque Artifact UID with the claim until cleanup.
A restart reuses the frozen membership even if the folder changes. Paths and
selectors remain private. Drain pending singleton discoveries before rolling
back to workers that only recognize private membership objects.

The worker retains up to 32 MiB of verified input bytes across discovery and
processing. It compares each digest to the pinned version before dispatch.
Recovery and larger inputs reopen the verified private copy. A matching live
prefix head can reuse its private copy after a fresh authorized source read.
An idempotent retry returns the prior receipt before restaging mutable bytes.

The API owns the encryption key. A verified put reads and decrypts the actual
stored object using the checked registration response and returns its digest.
The worker compares it with its own digest before publication. With a signed
read address in the registration response the three vault calls require seven
nested platform requests, one selector lookup and three calls per upload.
Storage byte transfers are additional. A missing address adds a metadata
lookup. Legacy unkeyed uploads without a digest require a separate readback. New keyed uploads require an API that confirms the key.
[Vault tests](../../tests/test_hosted_vault.py) cover both paths and corruption.

## Reading and auditing

One scoped query resolves run, result and version, plus the input copy when
needed. A second data call writes the audit event. Source access is checked
once per distinct Artifact for each read. Six GET requests formerly cost 18
data calls. The new [evidence POST](../contracts/README.md#read-and-verify)
costs **two total** for six citations, with one permission check, one result
read, one original read and one text decode. Each requested crop still needs
its own bounded render. An invalid citation fails the whole request.

For one fresh PDF the [local test](../../tests/test_service.py) counts **13**
foreground data calls through citation verification. The worker and admission
use eight, status uses one, the result and its audit use two, and six citations
and their audit use two. The status read includes the one item's authenticated
link. No JobRun lookup is needed. Each earlier progress poll adds one read.
The hosted verifier separately checks the attempt count after readback.
On `di-v0.1.5` one result listing brings the equivalent budget to **14**.

Replaying the old diagnostic request volume locally gives **26** measured
calls, comprising 8 core, 1
replay, 5 polls, 10 supplementary reads and audits, and 2 evidence calls.
The comparable hosted baseline is 56 data calls after excluding one runtime
lookup and two renewals from 59. Earlier releases refreshed a renewed execution
before closing. ADR 0006 uses the acknowledged renewal directly. In the [hosted trace](../operations/hosted-calls.csv),
`di-v0.1.5` used **31** requests. The five beyond the local 26 comprise
two runtime-context requests, one renewal, one unsuccessful publication
transaction and one refresh read. The successful retry published the same
verified result. The Job made one inference call and finished in 76.60 s.

On `di-v0.1.6` the client skipped both listings and made one private result
read. The [hosted trace](../operations/README.md#direct-read-on-31-december-2026)
contains **32** MetaTables requests. The local budget of 13 includes the
publication poll. Add eight earlier polls, one replay and one attempt check.
The remaining nine requests were three runtime context reads, two rejected
writes, two retry reads, one lease renewal and one execution refresh.

MetaTables continue to hold operational metadata and opaque references only.
Extracted values, excerpts, crops, document bytes and model responses stay
outside MetaTables. Neither result nor evidence reads invoke inference.
