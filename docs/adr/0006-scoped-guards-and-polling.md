# ADR 0006 · Scoped transaction guards and batch polling

**Implemented and deployed · 31 December 2026.** This replaces the shared business revision
in [ADR 0004](0004-coordination-and-snapshots.md). The persistence and recovery
boundaries and foreground call budget in [ADR 0005](0005-extraction-call-budget.md)
remain in force.

## Why one document can conflict

The [di-v0.1.6 trace](../operations/README.md#direct-read-on-31-december-2026)
contains two rejected transactions. Admission failed after storing the selector,
before launching the Job. Registration failed after staging the input, before
the model call. Both operations resumed with their existing staged data.
The benchmark trace by itself omitted the contending writes. Matching
the extraction Job's dependency events against MetaTables transaction events
found a separate worker committing in **both** windows.

| Operation | Snapshot UTC | Other worker commit UTC | Rejection UTC | Successful retry UTC |
| --- | --- | --- | --- | --- |
| Admit batch | 11:54:25 | 11:54:31 · 7 SQL statements | 11:54:33 | 11:54:38 |
| Register document | 11:55:07 | 11:55:16 · 11 SQL statements | 11:55:21 | 11:55:30 |

These service timestamps are rounded to the second. Both peer writes were
business transactions. The separate five-statement heartbeat at 11:55:03
updated only an execution row. The peer also received 409s at 11:54:42,
11:54:48 and 11:55:10. Peer traffic is excluded from all benchmark counts.
The previous 409 responses did not log guard labels. In that version each
successful business transaction advanced the shared revision unconditionally.

One revision covered the entire data source. Any business write between the
snapshot and commit could invalidate it, including an unrelated installation's
audit or cleanup. Page count has no bearing on the revision. A progress GET
only reads. A result or evidence request also writes its own audit entry.

```mermaid
sequenceDiagram
    participant A as Benchmark API and worker
    participant S as Shared revision in 0.1.6
    participant B as Other worker
    A->>S: 11:54:25 Read settings, receipt and slots
    Note over A: Store selector privately
    B->>S: 11:54:31 Commit and advance revision
    A->>S: 11:54:33 Admit using earlier revision
    S-->>A: 409 and rollback
    A->>S: Reload and admit with stored selector
    Note over A: Launch and claim the Job
    A->>S: 11:55:07 Read identities and budget
    Note over A: Capture the private input
    B->>S: 11:55:16 Commit and advance revision
    A->>S: 11:55:21 Register using earlier revision
    S-->>A: 409 and rollback
    A->>S: Reload and register the staged input
    Note over A: Invoke the model once
```

[The offline replay](../../tests/test_service.py) uses two installations, the
same caller, Artifact and idempotency key. A second worker claims during
selector storage and publishes during registration. Both documents complete
with one simulated inference each. This controls the overlap independently
of hosted scheduling and workload variation.

| Two overlapping singleton batches | Reads | Transactions attempted | Rejected | Total data calls |
| --- | ---: | ---: | ---: | ---: |
| Shared guard | 8 | 12 | 2 | 20 |
| Scoped guards | 6 | 10 | 0 | 16 |

## Commit rules

Keep the existing revision table and Alembic head 0001. Read the protocol,
configuration revision and relevant partition revisions in the same SQL
statement as the business records, including negative lookups. A worker
starting with only a batch UID resolves its partition in that query. Check
the same revisions on dependent reads and across pages. Broad maintenance
scans also compare the sum of monotonic revisions across pages. Maintenance
rechecks individual records in scoped transactions before changing them.

| Dependency | Condition for commit | What changes it |
| --- | --- | --- |
| Configuration | Compare the catalogue revision under a shared PostgreSQL row lock. Configuration edits advance it by compare-and-swap. | Profile, policy and binding changes can fence any in-flight use. |
| Launch capacity | When reserving a slot, increment a counter only if its current value is less than the observed value plus the observed free slots. | Each new reservation increments once. Confirmation, release and publication leave the counter alone. |
| Caller partition | Insert revision one on first use with conflict detection. Otherwise match the observed revision and advance it once per business transaction. | Mutations to the same caller, owner, installation and grant partition, including quota, receipts, cancellation, membership, attempts and publication. |
| Read audit | Check the partition and configuration before recording access. Keep an existing partition revision unchanged for a pure audit append. | An audit cannot invalidate another business snapshot once the partition exists. |
| Execution | Check execution identity, lease and row revision independently of business state. | Heartbeats, takeover and close. Finish with the last acknowledged execution revision. |

The counter measures reservations since activation, never occupancy. Occupancy
comes from active launches in the same snapshot. With two free slots at counter
7, two independent transactions can increment it to 8 and 9. A third using
that snapshot fails. Any intervening release can only make the test conservative.
A failed partition check rolls back the increment in the same transaction.
Queued work can be picked up by recovery.

When needed, advance the configuration revision first, reserve capacity, then
process partition keys in sorted order before writing business rows. The
partition guard includes the configuration check. Shared configuration locks
are compatible across ordinary writers. SQLite serializes writers in local
tests. The 36-character key uses eight hex digits of the tenant digest, a
separator and 27 digits of the verified scope digest. A collision adds
contention. Authorization and record filters always use the full identities.
Clocks never expire or reset. Keep the existing 32-statement transaction cap.

A rejected prediction reloads current state. Only the database callback can
repeat. Keep uploads, Job dispatch, model requests and verified private JSON
outside that callback. A new worker inspects a reserved private result key
before considering further action. An uncertain inference stays subject to
the reconciliation rules in ADR 0005. Never place values or quotes in clocks,
logs or operational records. Log only the guard category, statement index
and attempt for a remote rejection.

## Lease renewal and final publication

The [first scoped run](../operations/README.md#scoped-guards-on-31-december-2026)
exposed a second race. At 12:30:28 UTC a worker renewed its own running
execution. At 12:30:29 the final publication using the earlier revision
failed at `guard=execution statement=1`. Checking a flag before sending a
transaction left time for the heartbeat to land during the request.

Use a per-worker lock only for renewal and the transition to close. Keep the
exact execution row from the committed claim. Each heartbeat conditionally
updates that exact live launch, including its last confirmed revision.
Only a successful one-row acknowledgement advances the worker's local
revision and timestamp. An uncertain reply cannot advance either.

When all active tasks return, wait for an in-flight renewal, stop future
renewals and include the acknowledged lease in the predicted final write.
This removes the normal refresh read and prevents a late timer from sending a
second update. The database still compares owner-protected batch state,
configuration, partition and exact execution revision. Expiry, recovery,
cancellation and revocation keep their existing checks. A lost response
still goes through guarded recovery. The lock never covers model or storage I/O.

The singleton and three-document tests cover a renewal in progress at close
and a timer waking during the final write. Both orderings use two worker
reads and N + 2 business transactions, plus the single renewal if it ran.
A stale renewal or takeover fails without changing the execution.

## Observer cost

A 202 response provides `Retry-After` and `retry_after`. Use the receipt before
the first poll, then the current status hint after each response. Allow 20
seconds for launch, unknown launch or discovery, 10 for queued or running work
and 5 for other active transitions. A terminal status has a null hint.
Use a published `single_item.result_url` immediately even if the Job still
runs. For multiple items, drain newly published results by cursor. These
intervals affect visibility latency only. They do not change leases, execution
or retries. Every avoided poll saves a grant lookup and a MetaTables read.

| Fresh, buffered singleton | Reads | Transactions |
| --- | ---: | ---: |
| Admission including launch confirmation | 1 | 2 |
| Claim, register and publish | 2 | 3 |
| One publication poll | 1 | 0 |
| Private result and all six citations including audits | 2 | 2 |
| **Minimum through citation verification** | **6** | **7** |

The foreground cost is still N + 7. A capacity check adds one guarded SQL
statement inside admission. Count early polls, replay, the final attempt
check, lease refreshes, retries and SDK context separately. In the 80-document
fixture, an independent partition write caused zero extra publication attempts.
A competing write in the same partition caused exactly one. Both cases issued
80 model requests.

## Hosted result

The [final nine-page comparison](../operations/README.md#final-publication-on-31-december-2026)
used 18 MetaTables requests on `di-v0.1.8`, including three status reads and
one runtime lookup. The eight foreground business calls matched the budget.
No transaction was rejected. The first close occurred before a heartbeat was
sent. Concurrent installations and both timer orders were exercised locally.

## Rollout

During a mixed rollout the new code keeps using the original guard. After
all writers support this protocol and old Jobs have drained, use the
[operator procedure](../operations/README.md#activating-scoped-guards). A
single guarded transaction renames the legacy root to the configuration
clock and creates the capacity counter. An old pending commit then matches
zero rows. A current writer can refresh and retry. Never recreate the old
root alongside the new clocks. After activation use protocol-aware builds
for rollback. New local SQLite stores start in scoped mode.
