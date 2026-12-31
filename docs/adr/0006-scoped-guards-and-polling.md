# ADR 0006 · Scoped transaction guards and batch polling

**Accepted · 31 December 2026.** This replaces the shared business revision
in [ADR 0004](0004-coordination-and-snapshots.md). The persistence and recovery
boundaries and foreground call budget in [ADR 0005](0005-extraction-call-budget.md)
remain in force.

## Why one document can conflict

The [di-v0.1.6 trace](../operations/README.md#direct-read-on-31-december-2026)
contains two rejected transactions. Admission failed after storing the selector,
before launching the Job. Registration failed after staging the input, before
the model call. Both operations resumed with their existing staged data.
The trace shows no identity for the other writer. The first rejection alone
rules out the worker for that submission as its cause.

One revision covered the entire data source. Any business write between the
snapshot and commit could invalidate it, including an unrelated installation's
audit or cleanup. Page count has no bearing on the revision. A progress GET
only reads. A result or evidence request also writes its own audit entry.

```mermaid
sequenceDiagram
    participant A as Installation A
    participant S as Shared revision in 0.1.6
    participant B as Installation B
    A->>S: Read settings, receipt and slots at revision 40
    Note over A: Store selector privately
    B->>S: Commit unrelated write, revision becomes 41
    A->>S: Admit only if revision is still 40
    S-->>A: 409 and rollback
    A->>S: Reload and retry with stored selector
```

This shows a possible interleaving. The earlier telemetry cannot attribute the
actual conflicts to installation B. A rejected transaction can also cause
the SDK to refresh runtime context before the retry read.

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
| Execution | Check execution identity, lease and row revision independently of business state. | Heartbeats, takeover and close. A heartbeat can still require refreshing the execution row before close. |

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

## Rollout

During a mixed rollout the new code keeps using the original guard. After
all writers support this protocol and old Jobs have drained, use the
[operator procedure](../operations/README.md#activating-scoped-guards). A
single guarded transaction renames the legacy root to the configuration
clock and creates the capacity counter. An old pending commit then matches
zero rows. A current writer can refresh and retry. Never recreate the old
root alongside the new clocks. After activation use protocol-aware builds
for rollback. New local SQLite stores start in scoped mode.
