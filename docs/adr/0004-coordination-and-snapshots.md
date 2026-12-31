# ADR 0004 · Batch coordination and scoped MetaTables reads

**Accepted · 30 December 2026** · Refines the physical implementation of
[ADR 0001](0001-document-intelligence.md) and [ADR 0003](0003-batch-jobs-and-private-results.md).
The original decision retained the v1 contract, private result format and
Alembic revision 0001. [ADR 0005](0005-extraction-call-budget.md) revises the call budgets, enables
guarded continuation and adds a v1 evidence read. [ADR 0006](0006-scoped-guards-and-polling.md)
replaces the shared revision with scoped guards and a launch counter.

## Why change the store

On release `di-v0.1.2`, a fresh nine-page synthetic PDF took 63 seconds to
acknowledge. Its Job took 303.34 seconds, including one 12.05-second inference.
Submission made 27 MetaTables data requests and the worker made 131. Together
they caused 716 database statements. Five additional runtime-context requests
brought the core total to 163. Counting replay, polls, diagnostic reads and
six evidence checks produced 313 requests. Compare the same boundaries on each run.

Repeated guard reads, per-record lookups and heartbeats competing with publication
were service costs. [MetaTables #203](https://github.com/MainSequenceCorp/MetaTables/issues/203)
contains the sanitized trace and the separate platform investigation into the
cost of each request.

## Decision

Use one scoped SQL statement for the data needed at a checkpoint. Combine the
lookups with `UNION ALL`, tag each set by position and outer join the commit
guard so even an empty result has a revision. The SDK still compiles and
executes each statement. Every branch filters organization and Environment.
Caller reads also filter the verified partition. Only internal capacity,
configuration and recovery work uses shared operational records.

The [store](../../src/document_intelligence/store.py) retains hits and misses
inside one unit of work. It overlays pending changes for reads in that unit.
The later decision allows positive rows and scoped quota counts to continue
into a guarded mutation. Misses and scan results remain local to one unit.
Read-only requests need no trailing guard round trip. A dependent lookup or
another page must return the same relevant revisions. Order pages by set and UID,
up to 500 records per response. Retry a changed snapshot from the beginning.
For progress, group item counts by state in SQL. For listing, constrain the
cursor and page in the same scoped query as the batch. Neither projection
can be used as a complete record set for a mutation.

For business writes, check the guards in ADR 0006 and apply the
complete write set atomically. Use multi-row inserts and updates grouped by
table. Updates bind each UID to its own mutable values within one scope.
Check the affected row count on every grouped statement. A failed expectation
rolls back the entire transaction. The 32-statement limit includes all guards
and allows many rows per statement. Keep these checks for invariants involving missing
rows, including capacity, uniqueness, cancellation, quota and result publication.
Only known conflicts retry. Never repeat an upload, Job launch or model invocation
in the retry callback. Keep source bytes, selectors, results, values and evidence
in private storage. MetaTables hold operational metadata and opaque references.

### Submission and dispatch

1. Read the scoped operation key, exact policy, published configuration and active
   slots together. Validate the request digest on replay and return the existing
   batch with its current JobRun information. Validate new work before staging.
2. Stage the selector once. Continue from the validated snapshot. Commit the
   batch, operation, audit and available launch reservation together. On conflict
   recheck the receipt, settings and capacity using a fresh snapshot and the same
   staged reference. Unreferenced objects remain eligible for cleanup.
3. Only a successful reservation returns launch authority to the dispatcher.
   The durable receipt and API response omit that token. Start the Job outside
   the transaction. Confirm the returned UID against the current launch and
   owner. A concurrent worker claim wins. A refused launch can be retried when
   due. An ambiguous launch requires reconciliation before replacement.

### Worker and recovery

Freeze folder membership before reading files. Bulk register the captured
set with the sealed total and keep the exact item IDs for guarded close.
A gap in the worker's snapshot triggers a scoped refill of up to 100 upcoming
inputs. The [call budget](0005-extraction-call-budget.md#scaling-across-documents)
describes the fresh, unbuffered and recovery paths. Each processing
checkpoint groups the batch, execution, relevant item, version, attempt, budget
and exact configuration revisions as needed. Check delegation and source access
at the external boundaries. Only the grants Secret UID can be reused. Every
authorization reads its current value and verifies the name and Environment.

Reserve the first prepared inputs with the entire registration. Include an
opaque result key in each intent before inference. After private JSON readback,
publish the reference, digest and provider UID, settle usage, finish the
extraction and update the item together. This commit can authorize one next
prepared input. The successful path needs no separate provider receipt write. Count all
still-held reservations including earlier ones in the same transaction. Close
the batch and execution with the last publication once all active tasks return.
An unknown dispatch still requires review.

Each launch has its own execution row. A heartbeat every 30 seconds uses one
conditional update on the exact tenant, scope, batch and running launch. Its
last update must be less than 120 seconds old. It advances the execution revision
and timestamp independently of the business guard. Recovery checks the effective
expiry again and compares the execution revision inside its guarded write.
A renewal racing expiry rolls back the stale takeover. Closing a launch also
checks its revision. [ADR 0006](0006-scoped-guards-and-polling.md#lease-renewal-and-final-publication)
orders the last renewal and close. Owner and epoch checks fence prior workers. Legacy rows
still use the batch expiry. Drain workers before rolling back to a release
whose recovery Job only understands the legacy expiry.

## Verification and limits

The original [HTTP regression](../../tests/test_service.py) counted SDK-equivalent reads
and transactions for one new Artifact, one active configuration and no conflicts.
It budgeted four calls for admission, two for replay, at most fifteen for the
worker before timed renewals, one each for progress and results listing, and
at most three per audited result or evidence request. Count renewals and runtime
context separately in hosted traces. [Platform tests](../../tests/test_platform.py)
exercise the compiled statements, a stale expiry, scope checks, pagination
and grant changes. The [successful hosted rerun](../operations/README.md#successful-hosted-runs-on-30-december-2026)
met these budgets with 4 admission requests, 15 foreground worker requests,
2 renewals and 1 runtime-context request. No guard conflicted.

The original guard serialized unrelated writers. ADR 0006 separates them. Large catalogs,
daily reservations, long histories and cleanup scans can require multiple pages.
Measure concurrent hosted batches and conflict rates before raising concurrency.
