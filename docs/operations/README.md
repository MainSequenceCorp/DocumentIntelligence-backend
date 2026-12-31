# Operating DocumentIntelligence

**Production release** · The [workflow](../../.mainsequence/workflows/document-intelligence.yaml) targets Production only. The first push to `main` creates the targets. Promote subsequent commits with an exact `di-vX.Y.Z` release tag. The workflow prepares the image, runs the application migration, deploys the authenticated API and builds the site. Check that the independent Jobs run the same commit before admitting work. A successful build alone does not establish extraction readiness.

**Coordination in `di-v0.1.5`** · [ADR 0005](../adr/0005-extraction-call-budget.md)
documents the offline call counts, private verified upload and evidence API.
The worker assigns an opaque key before inference. The compatible API
must support verified keyed uploads, worker-only recovery and both legacy
and wrapped private results before enabling new workers. An earlier API
cannot read new envelopes. Retain a compatible reader while any are live.
Drain pending prefix
discoveries before rollback to workers without singleton membership support.

## Activating scoped guards

After installing a release with [ADR 0006](../adr/0006-scoped-guards-and-polling.md)
support, verify that every writer using this data source has been upgraded.
Confirm the active API deployment and the four ready Job images match the
intended commit. Drain old workers and maintenance Jobs. Use the authenticated
operator SDK context for the target branch and Environment.

```bash
uv run --locked python -m jobs.activate_guards --environment "$ENVIRONMENT_UID" \
  --deployment "$API_DEPLOYMENT_RUN_UID" --commit "$RELEASE_COMMIT"
```

The command checks the deployment and Job images and refuses the initial
switch with live execution records. It verifies both roots after the atomic
change. Repeating the command is safe. If a concurrent write rejects activation,
check active workloads again before retrying. Do not deploy a legacy writer
or restore the original guard after activation. Keep the migration at 0001.

## Local development

Use Python 3.13 on Linux with `libseccomp.so.2`. Use Node 22.12+ or 24, npm 10+ and the checked-in locks. Keep the synthetic test store private. The decoder requires a separate process with CPU, memory, wall-time, pixel and output limits. Failure to load the syscall filter rejects the input.

```bash
uv sync --locked
uv run --locked python -m pytest -q
npm --prefix web ci
npm --prefix web run check:theme
npm --prefix web run check:contract
npm --prefix web run build
```

The offline suite uses synthetic inputs with a substitute provider. For the opt-in recorded inference check, sign in with the Main Sequence SDK. Export `DI_ORGANIZATION_UID`, `DI_ENVIRONMENT_UID`, `PROVIDER`, `MODEL` and `CREDENTIAL_UID` for a development Environment and an approved native PDF binding. Use an empty owner-only directory for the first run. The test refuses production and always generates its own synthetic input. It configures one local grant for the signed-in person, three published test revisions and a one-call daily budget.

```bash
export DI_LOCAL_DIR="$PWD/output/service-test"
export DI_GRANTS_FILE="$DI_LOCAL_DIR/grants.json"
uv run --locked python tests/live_service.py
```

This consumes provider quota. The [smoke test](../../tests/live_service.py) uses the FastAPI test transport, the real SDK identity, local SQLite, private files and the real sessionless inference endpoint. It submits twice under one key, runs the local worker and verifies the returned values and citations. Keep this dedicated store separate from other tests. Use the same directory for receipt recovery.

To inspect the stored result, start these commands in separate terminals with the same environment variables. Open [the local site](http://127.0.0.1:5174/). Use this single-user development API only on a trusted workstation. It accepts loopback connections and uses the signed-in local SDK identity on every request. Never expose it via a tunnel, proxy or shared host.

```bash
uv run --locked python -m uvicorn api.local_api:app --no-proxy-headers --no-access-log --host 127.0.0.1 --port 8001
npm --prefix web run dev
```

For other local work, choose a separate private `DI_LOCAL_DIR`, grant file and matching Environment. Run `uv run --locked python -m jobs.recover_batches` to drain due work once. **This can send authorized documents to the selected provider.** Run `uv run --locked python -m jobs.cleanup` for expiry and orphan cleanup. Local mode has no automatic scheduler. Without `DI_LOCAL_DIR` use the hosted configuration below.

## Configure an Environment

1. Bind the independent API and Jobs to the correct repository branch. Verify the supported MetaTables runtime, namespace and physical data source are private. Only this service's branch may write the namespace. The migration provider declares `data_writer` on `document-intelligence` for the branch. Keep migration authority separate and review the branch access declaration before applying it.
2. Create the private Main Sequence Bucket `di-private-content` and a Secret named `DOCUMENT_INTELLIGENCE_VAULT_KEY` containing a JSON string of 64 random hex digits. Only the API workload needs access to both. The [Artifact vault](../../src/document_intelligence/hosted_vault.py) seals each object with AES-256-GCM, a fresh nonce and authenticated Bucket and object names. A replacement key would make existing objects unreadable. Plan key backup and re-encryption before rotation. Keep the Bucket separate from input folders. An alternative S3 deployment can omit `DI_VAULT_BUCKET_UID` and use workload IAM and a private, server-side encrypted bucket with read, put and cleanup rights on the service prefix. Verify retention, backups and permanent erasure before accepting customer data.
3. Before first push, create `DOCUMENT_INTELLIGENCE_SETTINGS` and `DOCUMENT_INTELLIGENCE_GRANTS` with empty objects. After target creation populate settings with the extraction Job UID, API release UID and the two Job workload User UIDs. Keep grants empty until prerequisites pass. The API only accepts internal storage requests from those exact workloads. Cleanup lists references and deletes expired objects. Extraction reads, writes and discards private candidates. Recovery can launch the extraction Job. Give the API and extraction workload their required input Bucket and individual Artifact policies. Give them `user` on the selected model-provider credential for catalog checks and extraction. Restrict it to the approved operating period.
4. Settings load once per process. Grant changes are checked on API operations, dispatch and publication. Restart workloads when changing infrastructure settings. An operator-managed environment may alternatively inject `DI_*` variables and `DI_GRANTS_FILE` or `DI_GRANTS` without setting `DI_SETTINGS_NAME`. Keep local mode disabled.
5. Run the separate migration Job against the candidate image and verify revision `0001`. Exercise guarded rollback, scoped reads and concurrent admission on the actual database. Release the API and static site after the migration succeeds. Verify the workflow repository name and key resolve the same Environment's API release. The platform supplies `VITE_COMMAND_CENTER_ORIGIN` and the workflow resolves `VITE_DOCUMENT_INTELLIGENCE_API_UID`. Hosted calls use the Command Center iframe SDK. No public ingress or provider keys are needed in the site.
6. Verify the two schedules and worker images explicitly. The two scheduled Jobs have separate image preparation steps. Their schedules start independently of the schema step. Keep admission closed during bootstrap. The extraction Job follows the API dependency on first creation. Enable new callers and provider policies only after the Environment checks below pass.

### DOCUMENT_INTELLIGENCE_SETTINGS

```json
{
  "DI_ORGANIZATION_UID": "00000000-0000-4000-8000-000000000101",
  "DI_ENVIRONMENT_UID": "00000000-0000-4000-8000-000000000102",
  "DI_JOB_UID": "00000000-0000-4000-8000-000000000103",
  "DI_PRIVATE_BUCKET": "di-private-content",
  "DI_VAULT_BUCKET_UID": "00000000-0000-4000-8000-000000000104",
  "DI_API_UID": "00000000-0000-4000-8000-000000000105",
  "DI_EXTRACT_USER_UID": "00000000-0000-4000-8000-000000000106",
  "DI_CLEANUP_USER_UID": "00000000-0000-4000-8000-000000000107",
  "DI_ARTIFACT_HOSTS": "upload.example.invalid,buckets.example.invalid"
}
```

The Artifact vault requires both the staging upload and final download hosts. With S3 storage an empty `DI_ARTIFACT_HOSTS` disables Artifact input. After qualification, supply a comma-separated list of exact HTTPS storage hostnames. The SDK reads the authorized object description. Signed links stay in memory, redirects are refused, byte length and snapshot digests are checked. Artifact grants require an `expires_at` deadline. The grant's `folders` map is keyed by Bucket UID with a list of permitted prefixes ending in `/`. An example is `{"00000000-0000-4000-8000-000000000111":["incoming/"]}`. Ensure the API and worker have scoped read access to the relevant platform objects and that loss of source authorization removes the delegation. Prefix coverage is an observed traversal with a 1,000-object bound. Use an exact manifest when membership matters.

To skip cold Secret name lookups, an operator can provide `DI_SETTINGS_UID`
alongside the workload's existing `DI_SETTINGS_NAME` and set `DI_GRANTS_UID`
in the settings JSON. Both are optional Secret identifiers. The adapter checks
the returned UID, expected name and Environment and fails closed on mismatch.
Update the pins when replacing Secret objects. Grant values are always fetched
at the authorization boundary. The checked-in workflow uses name discovery.

### DOCUMENT_INTELLIGENCE_GRANTS

Keys are the verified caller UID or `caller_uid/requester_uid` when Main Sequence supplies a delegated requester. Example values below are placeholders. Expiries are Unix seconds. A missing, disabled or expired grant denies use.

```json
{
  "00000000-0000-4000-8000-000000000201": {
    "owner_uid": "00000000-0000-4000-8000-000000000202",
    "installation_uid": "00000000-0000-4000-8000-000000000203",
    "expires_at": 1800000000,
    "partition": "source-a",
    "roles": ["submit", "read", "evidence"],
    "purposes": ["purchase-review"]
  },
  "00000000-0000-4000-8000-000000000204": {
    "roles": ["configure", "publish", "operate"],
    "purposes": []
  }
}
```

Grant only needed roles. `submit` starts work, `read` reads metadata and values, `evidence` reads cited material, `cancel` requests cancellation, `operate` sees scoped counters, `configure` manages drafts, `publish` controls lifecycle, and `preview` plus `submit` runs a private draft. Configuration roles govern the Environment's configuration, separate from document partitions. Assign editors and publishers independently when required.

For a shared workload, use the nested form below under the verified workload
identity. A Main Sequence delegated requester also forms part of the outer key
when present. The Drive adapter supplies `X-DI-Installation-UID` on all
requests, including GETs. Set that UID as the inner key. Do not select the
owner from an HTTP header. Replace all example UUIDs and the expiry.

```json
{
  "00000000-0000-4000-8000-000000000201": {
    "installations": {
      "00000000-0000-4000-8000-000000000203": {
        "owner_uid": "00000000-0000-4000-8000-000000000202",
        "expires_at": 1800000000,
        "roles": ["submit", "read", "evidence"],
        "purposes": ["purchase-review"],
        "policies": ["office-purchases-visual@1"]
      }
    }
  }
}
```

The optional `policies` list restricts permitted policy revisions at admission
and again before dispatch and publication. An empty list blocks new processing.
Omitting the list allows all published policies matching the authorized purposes.

An absent or mismatched selector is denied for this form. A dedicated workload
can omit the header when the operator pins its only installation in the flat
grant. A worker reloads the grant using the saved caller and installation.
Owner reassignment changes the partition and blocks old runs.

### Publish a profile and policy

Use Configuration or the [v1 API](../contracts/README.md). Save a binding with the exact catalog provider, credential UID, model, input mode and approved region. Run the catalog check. It confirms discovery and authentication. `qualified` and `retention_approved` are operator attestations after separate live checks. They do not prove model quality, residency or deletion. Publish a matching profile and then a policy referencing the returned revision strings.

```json
{
  "key": "purchase-documents",
  "config": {
    "template": "purchase",
    "fields": [
      "supplier_name", "document_number", "issue_date", "currency", "total",
      "buyer_name", "line_items.description", "line_items.quantity",
      "line_items.unit_price", "line_items.tax_rate", "subtotal", "tax"
    ]
  }
}
```

```json
{
  "key": "office-purchases-visual",
  "config": {
    "profiles": ["purchase-documents@v1"],
    "binding": "native@1",
    "purposes": ["purchase-review"],
    "region": "eu",
    "full_document": true,
    "media": ["application/pdf"],
    "number_format": "de",
    "calls_per_day": 100,
    "result_ttl": 86400
  }
}
```

Use `en` for English numeric punctuation and ISO dates. `de` accepts German grouping and decimal punctuation and printed day-month-year dates with dots. Both preserve printed precision. Mixed or unsupported representations require review. Scanned evidence always requires private human verification. No OCR or post-failure model fallback runs.

## Dispatch and recovery

- HTTP 202 acknowledges durable work. Each admitted batch can launch one JobRun. A bounded launch request returns a JobRun UID when confirmed. The recovery Job runs every minute UTC. Two active batches per organization and Environment each use at most two document threads. Lease duration is 120 seconds with a 30-second heartbeat. Workers stop taking new work at 28 minutes. Batches have a 24-hour deadline.
- `launch_unknown` holds a slot. Recovery checks registration and up to 200 JobRun records for the exact argument vector. If unresolved, inspect the platform history and workload permissions. Never start a competing launch on a timeout. Only confirmed rejection, terminal execution or expired worker ownership permits replacement.
- On takeover, check active slots for a verified private JSON result. Recovery can publish it without another model or storage write. If only a provider UID survives, recover its recorded response. A lost registration reply or a hard stop before persisting JSON can leave up to two active intents ambiguous. Continue the queued items.
- `dispatch_unknown` holds its reservation. Check recorded inference and platform usage by request UID. A known pending request is polled without another completion. Do not manually clear an uncertain reservation or rerun to repair a missing response. Only confirmed pre-admission throttles retry. Budgets count calls per scope per UTC day. Tokens are reported when available. Monetary price ceilings and automated billing reconciliation are outside this build.
- Hourly cleanup at minute 17 UTC retires originals after 24 hours, results after the policy TTL, receipts after seven days, audit events after 90 days and terminal batch selectors after 24 hours. Unreferenced objects have a 24-hour grace period. The cleaner protects published references and the opaque keys of active dispatches. Older vault listings without object keys defer ambiguous deletion while a keyed attempt is active. Expiry blocks reads before deletion. Failed deletions are retried by subsequent sweeps. Inspect `operations/summary/` and workload exit status. Platform inference history and provider storage have separate retention controls.
- By default recorded inference content is retained by the platform. A published policy can explicitly set `inference_content_ttl` in seconds to schedule SDK `delete_content` for each identified, dedicated sessionless conversation after a terminal attempt. This excludes previews and unknown requests without a conversation UID. Confirm deletion permission for the cleanup identity and the independent provider retention agreement before opting in. Failed deletions are audited and retried. The test uses a stub and does not erase live content.
- To stop new admissions, disable the policy. To stop pending use, revoke it and remove affected grants. Preserve metadata, reconcile in-flight work, roll back to a compatible service image and select an approved policy for future runs. The additive migration intentionally has no destructive downgrade.

## Check a worker image

Run the extraction Job with the single argument `--check-runtime`. It generates
a blank PDF in memory, checks the isolated decoder and asks the configured API
to verify a keyed upload, read the private probe by reference, find the same
probe by key and remove it. It does not submit a batch, read
a customer's data or invoke inference. Confirm a successful JobRun and both
readiness messages before admitting a test batch. The API requires the exact
workload identity for these internal routes. A failed transfer can leave a
staging object subject to platform expiry. A lost acknowledgment requires
checking the original JobRun and receipt before proceeding.

### Diagnose a hosted storage timeout

The API obtains a signed upload address from Main Sequence, sends the sealed
object directly to platform staging, then registers the Artifact. Reads use
a signed address on the Bucket account. The extraction Job also downloads its
source Artifact directly. A successful operator upload or a cleanup Job that
only lists metadata cannot verify these workload connections.

| Workload | Required HTTPS connections for this flow |
| --- | --- |
| API in `fapi` | Platform staging for PUT and Bucket storage for GET |
| Extraction Job in `job-runner` | Bucket storage for GET |

If the decoder succeeds and the API reports `storage_upload_connect_timeout`,
check how each storage hostname resolves from the workload network. Never
log signed URLs. Older Azure releases resolved Blob addresses to private
endpoints outside the permitted outbound ranges. The [managed Azure
fix](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/1511)
removed the private DNS link and then the endpoints. Both storage accounts
now use their public HTTPS addresses with authenticated or signed requests.
Check the installed blueprint and both workloads before changing permissions.
Resolve network regressions through the infrastructure release process.
After rollout, repeat `--check-runtime`, confirm that the probe object was
removed and run the Artifact batch below to verify the Job's own download.
Keep caller and provider access closed until the storage probe passes.

## Verify a hosted synthetic batch

For a release on this checkout's Main Sequence branch, use the generated
`tests/sample_invoice.py` fixture as the only Artifact in an authorized test
folder. Select the five fields in `tests/check_invoice.py` and use a dedicated
native PDF policy with a one-call daily limit. Repeat the same admission key
and confirm one batch. The signed-in test caller can start the verifier as
soon as the admission receipt returns. Keep the grant active through readback.

```bash
uv run --locked python tests/verify_hosted.py "$API_RELEASE_UID" "$BATCH_UID"
```

The [verifier](../../tests/verify_hosted.py) polls batch status at the
service's `retry_after` interval. Its polling budget defaults to 300 seconds
and can be set with `--timeout`. It expects one fresh successful document
with complete coverage. It follows `single_item.result_url` or reads the
publication listing on older releases. It compares the digest, all nine
page methods and text hashes, the five expected values and six distinct
private evidence responses against the original page offsets. It checks
the extraction attempt count after retrieving the result and evidence.
These reads are audited and never issue inference.

Record publication, first successful result read and JobRun completion as
separate timestamps. For infrastructure diagnostics, check the JobRun and
its arguments separately. Never wait for its terminal status before reading
the result. Check the underlying namespace independently for opaque references
and a single attempt. Remove temporary provider access and disable the
synthetic policy after verification.

## Verification boundary

The current local build passed 143 offline tests. The locked SDK compiler
produced SQL for local execution. The benchmark uses simulated Jobs, Artifacts
and inference. See [the timings](../adr/0005-extraction-call-budget.md#local-timing-on-metatables-01100)
and [acceptance cases](../implementation-plan.md#local-acceptance-for-http-v1).
The [latest hosted comparison](#direct-read-on-31-december-2026) covers the
single-document link on batch status and the updated verifier. Local tests
block JobRun lookups for both response formats while verifying the invoice.

The local browser used the actual React application and FastAPI routes with
an isolated synthetic store and a substitute identity. A reader with evidence
access opened the page-nine excerpt. A read-only identity saw page labels
without evidence controls. Configure-only and publish-only users had separate
actions. An operator saw counters, a submitter saw intake and an identity with
no roles saw no actions. After one tab saved a draft, an older edit in a second
tab displayed the revision conflict. The theme audit, contract check and web
build passed. These checks do not exercise hosted iframe authentication.

Production here means the project's Production Environment on the
development-stack backend. The separate production backend was outside this
test. The [infrastructure incident](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/1511)
records the tenancy and the managed Azure rollout.

| Evidence | Observed outcome |
| --- | --- |
| [Service tests](../../tests/test_service.py) | Synthetic HTTP, history, receipts, delegated partitions, image review, mixed segments, inspection, cancellation, retry, lease recovery, quota accounting, retention, 80 distinct Artifact IDs with a replaced file and denied branch, and the 1,000-PDF call budget with one registration transaction. Provider and platform objects are simulated. |
| [Platform tests](../../tests/test_platform.py) | Actual MetaTables migration, registration contracts and compiled statements exercised against SQLite. Guard failure and late transaction rollback checked. |
| [Development smoke test](../../tests/live_service.py) | One native nine-page PDF, one recorded SDK call, five correct fields, six citations. Checked the page-nine total through the development site. |
| Local connector compatibility | The current Drive client used its installation header, buyer and line fields to run capabilities, pinned historical upload, replay, version readback, projection and evidence flow against the local API with synthetic data, substituted release transport and provider. No connector code is required by this service. |
| Production platform | The first workflow deployed the API with no public ingress and published the site. The application migration finalized revision `0001` and reconciled it on the next release. A stale write failed and the remote commit guard stayed unchanged. A missing caller grant returned 403. |
| Production Jobs | Migration, scheduled recovery and cleanup succeeded. Some hourly cleanup runs exceeded the API readiness timeout. The successful listing used the cleanup workload identity and did not transfer file bytes. |
| Storage incident, 2026-12-30 | On the development-stack backend's Production Environment the operator verified the generated PDF byte for byte, but the API reported `storage_upload_connect_timeout`. The private endpoints were in an excluded range. The managed Azure blueprint upgrades through `v0.1.0-dev.14` restored connectivity. The released Job verified a blank PDF through private write, read and removal. |
| Hosted extraction, 2026-12-30 | Release `di-v0.1.2` (`1f9ab5d`) used SDK 9.0.58, MetaTables 0.1.99 and Command Center SDK 0.5.23. Both submissions returned HTTP 202 for the same batch and JobRun. The Job completed one nine-page PDF with one recorded inference, five correct values and no warnings. The private Bucket held the sealed result. The operational records contained no invoice values. |
| Private evidence | The [hosted verifier](../../tests/verify_hosted.py) matched all nine native page hashes and all six distinct citation spans against the synthetic original. The classification and five fields each had a successful evidence read in the audit trail. The attempt count remained one. |
| Hosted validation stop, 2026-12-30 | On `di-v0.1.3` the same synthetic source returned a JobRun ID in 22.5 seconds and replayed in 7.4 seconds. The Job made one inference. Unrequested line fields triggered `field_invalid` and no result was published. There were 4 admission and 17 worker data requests, 1 runtime-context request and no conflicts. Exclude this incomplete run from the successful extraction comparison. |
| Still unverified | Connector delegation, concurrent remote MetaTables performance, input revocation, provider retention and deletion, hosted iframe transport and real scan accuracy. |

### Final publication on 31 December 2026

Production [`di-v0.1.8`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/commit/aeef27a74e283542c99c1600dcfd755ff391e257)
passed all six workflow steps. The active API, site, extraction, recovery,
cleanup and migration images matched the tag. The migration confirmed 0001,
the scoped protocol remained active and the decoder and private storage probe passed.

The three runs used the same synthetic 9,510-byte PDF, native model and credential,
field order and single-call policy limits. Each used a fresh isolated installation.
The [call log](hosted-calls.csv) contains only sanitized timing and route metadata.
Count from submission through the last attempt check, excluding setup, readiness,
post-run Job diagnostics, trace collection, the storage inspection and cleanup.
Direct calls count API and worker dependencies. The seven nested dependencies
of worker vault calls are excluded to keep the same counting boundary.

| Metric | 0.1.6 shared guard | 0.1.7 scoped guards | 0.1.8 serialized close |
| --- | ---: | ---: | ---: |
| Submission to HTTP 202 in seconds | 24.14 | 16.83 | 17.52 |
| Same-key replay in seconds | 2.93 | 2.92 | 3.55 |
| Job execution in seconds | 70.58 | 67.11 | 63.53 |
| Model request in seconds | 10.01 | 7.96 | 8.67 |
| Submission to first private JSON in seconds | 105.66 | 90.41 | 90.33 |
| Submission to six citations in seconds | 114.43 | 99.25 | 99.47 |
| Submission through final attempt check in seconds | 118.04 | 103.25 | 103.33 |
| Client HTTP requests | 14 | 8 | 8 |
| Batch progress polls | 9 | 3 | 3 |
| Rejected transactions | 2 | 1 | 0 |
| Direct calls through first JSON | 73 | 56 | 50 |
| Total direct calls | 81 | 64 | 58 |
| MetaTables requests through first JSON | 29 | 19 | 15 |
| Total MetaTables requests | 32 | 22 | 18 |
| Total SQL statements reported by MetaTables | 149 | 117 | 101 |

| Final run | Direct calls | MetaTables requests | SQL statements |
| --- | ---: | ---: | ---: |
| Admission and Job confirmation | 9 | 3 | 21 |
| Worker including runtime context | 28 | 6 | 40 |
| Same-key replay | 2 | 1 | 4 |
| Three batch polls | 6 | 3 | 12 |
| Private JSON and audit | 5 | 2 | 10 |
| Six citations and audit | 6 | 2 | 10 |
| Final attempt count | 2 | 1 | 4 |
| **Total** | **58** | **18** | **101** |

Admission and worker together used exactly **three business reads and five
transactions**, plus one SDK context lookup. The other nine MetaTables requests
were client observation and validation. Each avoided poll saved both a grant
lookup and a status read. The final direct-call total includes 15 Secret, 11
Artifact, two Bucket and three vault requests. Admission spent 5.86 seconds on
MetaTables, 3.86 on Bucket and Artifact access, 4.29 on Job calls and 1.65 on
the grant. Worker calls included 12.74 seconds on MetaTables, 11.76 on the
vault, 9.66 on settings and grants, 4.96 on Bucket and Artifact access and
8.67 on inference. The worker checked its Job identity once at startup.

Submission began at 12:41:55.155 UTC. The replay returned batch
`dc1ad0de-839b-496d-99de-bb4e93830d7b` and JobRun
`c46dfa42-b5eb-4880-b229-d2139049c8a3` again. The worker published and
closed at approximately 12:43:11 on the first attempt. The third progress
response returned the link at 12:43:16.731, about six seconds later.
The verifier immediately followed it for extraction
`01b3baea-3541-4fb5-b523-bb5e4e508542`. There were no result list, item
list or client JobRun requests during measurement.

Page 1 supported the supplier invoice classification and `AFS-008461`.
Page 9 supported `USD`, subtotal `840.00`, tax `67.20` and total `907.20`.
All nine page hashes and all six citation offsets matched. One inference,
one attempt, one result, one read audit and one evidence audit were present,
without warnings. The encrypted private Artifact contained 3,402 bytes. No
invoice values appeared in the inspected operational records. The test policy
was disabled and the isolated grant and three temporary storage bindings
were removed. The API returned 403 afterward.

These are individual observations. Network and inference times varied.
The final close began before the first timer write, so this trace contains
no renewal. [ADR 0006](../adr/0006-scoped-guards-and-polling.md) records
the controlled tests of both timer orderings and concurrent installations.
A longer execution still needs renewals and a real competing mutation can
still require a retry.

### Scoped guards on 31 December 2026

Production [`di-v0.1.7`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/commit/0a801ea5044b24d94772b37613a77c39f84b658f)
passed all six workflow steps, migration 0001, image checks, blank PDF decoding
and private storage verification. Activation rotated the original revision
and created the launch counter with no active execution records. The test
reused the same 9,510-byte synthetic Artifact, provider, model, field order
and access limits as 0.1.6. A fresh installation allowed one inference.

Batch `2ce98efc-d0fe-4156-a9d6-04a672a885f0` and JobRun
`f9738771-69c8-4efb-85e8-e1e8df3f65da` survived same-key replay. Polls
after delays of 20, 20 and 10 seconds saw discovery, running and completion.
The third returned the authenticated result link. The client never requested
a listing or JobRun before the final attempt check.

| Metric | di-v0.1.6 | di-v0.1.7 |
| --- | ---: | ---: |
| Submission to 202 in seconds | 24.14 | 16.83 |
| Replay in seconds | 2.93 | 2.92 |
| Job execution in seconds | 70.58 | 67.11 |
| Model request in seconds | 10.01 | 7.96 |
| Submission to private JSON in seconds | 105.66 | 90.41 |
| Submission to all citations in seconds | 114.43 | 99.25 |
| Submission through attempt check in seconds | 118.04 | 103.25 |
| Client HTTP requests | 14 | 8 |
| Progress polls | 9 | 3 |
| Direct dependencies | 81 | 64 |
| MetaTables requests through first JSON | 29 | 19 |
| MetaTables requests through attempt check | 32 | 22 |
| SQL statements through attempt check | 149 | 117 |
| Rejected transactions | 2 | 1 |

[The sanitized trace](hosted-calls.csv) contains 3 admission, 10 worker,
1 replay, 3 progress, 2 result, 2 evidence and 1 attempt-check MetaTables
requests. The 64 direct calls include 16 Secret requests, down from 23.
The 12 Artifact, 2 Bucket and 3 vault calls were unchanged. Neither admission
nor registration conflicted. The worker's final transaction did conflict
with its own heartbeat. The logged guard was `execution` at statement 1.
The rejected write, runtime context refresh and reread added three requests.
The retry published the verified private result at 12:30:35 UTC.

The verifier matched all nine page hashes, all five expected values and
the six page 1 and page 9 citation offsets without warnings. The encrypted
Artifact held 3,402 bytes. The one attempt and one result matched the
provider receipt. Operational rows contained no invoice values. One read
audit and one evidence audit were present. Disabling the temporary policy,
removing its isolated grant and three storage bindings restored HTTP 403.
Pre-existing permissions were preserved.

### Direct read on 31 December 2026

The Production workflow for [`di-v0.1.6`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/commit/418c94842e0fc45392bbeedf826f20a5d84aeabd)
completed all six steps. The API, site and four Job images matched the tag.
Migration confirmed revision `0001`. The blank PDF decoder and private storage
probe passed. The synthetic input was byte-identical to the previous run.
Both used `verification@v1`, the same native PDF credential and `gpt-5.6-luna`,
the same five fields in order and one allowed call per fresh partition.

The client submitted at 11:54:21.056 UTC. Replaying the same key returned
batch `1d47554b-dc39-4d29-9084-c85b7f7ead70` and JobRun
`632b2bfa-76a2-48ce-8418-aedfa3abe4d8` again. The worker committed
publication at 11:55:51. The ninth batch poll returned `published=1` and
`single_item.result_url` at 11:55:58.287. The verifier followed it immediately,
read the private JSON at 11:56:06.718 and received the six citations at
11:56:15.490. The client blocked JobRun lookups and listing requests during
measurement. It checked the attempt count after the evidence. A separate
diagnostic then retrieved the JobRun timing.

| Duration in seconds | di-v0.1.5 | di-v0.1.6 |
| --- | ---: | ---: |
| Submission to HTTP 202 | 17.02 | 24.14 |
| Same-key replay | 3.52 | 2.93 |
| Job execution | 76.60 | 70.58 |
| Model request | 9.63 | 10.01 |
| Submission to recorded Job end | 89.99 | 89.94 |
| Submission to first private JSON | 202.17 | 105.66 |
| Submission to six citations | 228.38 | 114.43 |
| Submission through final attempt check | 231.81 | 118.04 |

The client received the result **96.51 seconds earlier**. The previous
benchmark stopped polling after five progress reads, waited for JobRun
completion and performed a listing and an extraction status read before
fetching the JSON. This run polled every five seconds after each response.
The worker still verifies its Job identity at startup. No client-side
JobRun polling was needed. These are individual observations under different
observer schedules. They do not establish an improvement in inference speed
or a change in platform status propagation.

| Stage | Direct calls 0.1.5 | Direct calls 0.1.6 | MetaTables 0.1.5 | MetaTables 0.1.6 |
| --- | ---: | ---: | ---: | ---: |
| Admission | 9 | 12 | 3 | 6 |
| Worker including runtime context | 34 | 36 | 10 | 11 |
| Replay | 2 | 2 | 1 | 1 |
| Progress polling | 10 | 18 | 5 | 9 |
| Result readback, audits and supplementary checks | 23 | 7 | 10 | 3 |
| Six citations in one request | 6 | 6 | 2 | 2 |
| **Total** | **84** | **81** | **31** | **32** |

The [sanitized trace](hosted-calls.csv) matches all 14 client requests by
request ID and correlates worker and API dependencies by trace ID. The
[same counting rules](#where-the-time-and-requests-went) apply to both runs.
Through the first result, direct calls rose from 65 to 73 and MetaTables
requests from 23 to 29. Through the final check, SQL statements fell from
155 to 149. Admission and the worker together used 17 MetaTables requests
and 84 statements, compared with 13 and 75 previously.

Admission spent 11.43 seconds on MetaTables including context, 5.41 on
private selector storage, 4.05 on Job lookup and launch, 1.50 on the grant
and 1.74 on other work and transport. A rejected transaction, context
refresh and reread took 3.95 seconds combined. The worker also retried
registration after HTTP 409, before inference. The benchmark trace alone omitted the peer.
[ADR 0006](../adr/0006-scoped-guards-and-polling.md#why-one-document-can-conflict)
matches a separate extraction worker's successful transaction to each stale
snapshot window. Both retries preserved the staged data. Only one
provider call and one result were recorded.

All nine native page hashes and all six citation offsets matched the source.
Page 1 supported the supplier invoice classification and `AFS-008461`.
Page 9 supported `USD`, subtotal `840.00`, tax `67.20` and total `907.20`.
There were no warnings. The private Artifact held 3,402 encrypted bytes.
The inspected operational records contained no invoice values. The audit
recorded one result read and one evidence request. After verification the
synthetic policy was disabled, its grant and three temporary storage bindings
were removed and its installation returned HTTP 403. The worker's pre-existing
provider access was preserved.

### Successful hosted runs on 30 December 2026

The previous release `di-v0.1.4` (`65eacff`) ran on the same nine-page synthetic
Artifact in a fresh verification partition with the same model, five selected
fields and one-call limit. The only provider request in that Job used the new
[selection-specific response schema](../adr/0002-one-pass-visual-extraction.md#pin-the-response-schema-to-the-selected-fields).
The result was fresh. The verifier matched all nine page hashes, five values
and six private evidence spans against the source. Both result reads and all
six evidence reads were audited. The single result row contained operational
metadata and a private reference. The encrypted Artifact was 3,271 bytes.
After verification the synthetic policy was disabled, the caller grant was
cleared, all five temporary bindings were removed and the API returned 403.

Release `di-v0.1.5` ([`e340262`](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/commit/e3402626db5a51b02d55335a1d9cadac176db334))
completed migration, API and site activation and the private storage probe.
The API and all four Jobs reported the tagged commit. The input matched the
[synthetic original](../../tests/sample_invoice.py) byte for byte. The new
partition used the same profile, `gpt-5.6-luna` binding, policy settings,
field order and one-call limit. The replay returned the same batch and JobRun.

| Same successful workflow | di-v0.1.2 | di-v0.1.4 | di-v0.1.5 |
| --- | ---: | ---: | ---: |
| Client to 202 with JobRun ID | 63.0 s | 24.7 s | 17.02 s |
| Replay with same key | 19.5 s | 6.1 s | 3.52 s |
| Job wall time | 303.34 s | 114.28 s | 76.60 s |
| Model request | 12.05 s | 9.20 s | 9.63 s |
| Admission data calls | 27 | 4 | 3 |
| Worker data calls including renewals and retries | 131 | 17 | 8 |
| Runtime-context calls | 5 | 1 | 2 |
| Total core MetaTables requests | 163 | 22 | 13 |
| Core database statements | 716 | 127 | 75 |
| Guard conflicts | 4 | 0 | 1 |
| Data calls per evidence request | 8 | 3 | 2 |
| Citations per evidence request | 1 | 1 | 6 |
| Median time per evidence request at the API | 21.13 s | 12.26 s | 7.68 s |
| All MetaTables requests including replay, monitoring and verification | 313 | 59 | 31 |
| All database statements on that path | 1,336 | 297 | 155 |

#### Verification on di-v0.1.5

JobRun `cb4f7262-68a4-49b0-8f51-a1dfca8b4103` finished one fresh extraction
without warnings. The [verifier](../../tests/verify_hosted.py) matched all
nine native text hashes, all six distinct private excerpts and their exact
offsets. Page 1 supported the supplier invoice classification and `AFS-008461`.
Page 9 supported `USD`, subtotal `840.00`, tax `67.20` and total `907.20`.
The attempt matched the provider receipt. Two result reads and one grouped
evidence request were audited. The single result row held a reference,
digest, expiry, schema version and warning codes. The inspected operational
records contained no invoice values. The sealed Artifact was 3,402 bytes.

After verification the test policy was disabled, all four temporary bindings
and the caller grant were removed, and the API returned 403. Reusing a qualified
binding required provider access only for the worker.

#### Where the time and requests went

The [sanitized dependency trace](hosted-calls.csv) contains one row per direct
API or worker call for each measured release since `di-v0.1.4`. The MetaTables duration
and SQL count on each matched row describe the same request. Direct call counts
exclude operator SDK queries, setup, cleanup, unrelated traffic, raw blob
transfers and nested vault calls already timed by the worker. The new worker's three
vault requests triggered seven nested platform calls.

| Stage | Direct calls 0.1.4 | Direct calls 0.1.5 | MetaTables 0.1.4 | MetaTables 0.1.5 |
| --- | ---: | ---: | ---: | ---: |
| Admission | 10 | 9 | 4 | 3 |
| Worker including runtime context | 48 | 34 | 18 | 10 |
| Replay | 3 | 2 | 2 | 1 |
| Five progress polls | 10 | 10 | 5 | 5 |
| Readback and audits | 24 | 23 | 12 | 10 |
| All six citations | 48 | 6 | 18 | 2 |
| **Total** | **143** | **84** | **59** | **31** |

The six individual evidence requests previously took 74.21 s of API time
in aggregate. The single POST took 7.68 s at the API and 8.67 s at the client.
The number of progress polls was held constant. Poll spacing differed.

On `di-v0.1.5` admission spent 5.73 s in MetaTables, 4.03 s storing the
selector, 3.86 s looking up and starting the Job and 1.55 s checking the
grant. Transport and other work accounted for 1.85 s. The Job started
before HTTP 202. Submission to recorded Job end took 89.99 s. The last
worker transaction finished at 21:56:35 UTC and the recorded end was 21:56:38.
The benchmark waited for the SDK polling loop to observe JobRun success
around 21:58:07, about 89 s after recorded Job end and 92 s after publication.
This was a benchmark dependency. These timestamps do not measure the earliest
possible read or isolate how much time the platform spent updating status.
See [the platform investigation](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/1519)
and [the related timing evidence](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/1513#issuecomment-8236825278).
On this deployed release, use the batch's `results_url` and follow each
published `result_url` immediately.

| Worker time | di-v0.1.4 | di-v0.1.5 |
| --- | ---: | ---: |
| Foreground MetaTables data requests | 35.57 s | 17.39 s |
| Artifacts, Bucket and private vault | 29.94 s | 19.24 s |
| Settings and grants | 22.61 s | 11.93 s |
| Model request | 9.20 s | 9.63 s |
| Startup, context, other platform calls, local work and finalization | 16.97 s | 18.41 s |

The new core path used four reads, seven transaction attempts and two
runtime-context requests. A lease renewal completed in the same second as
the verified result upload. Publication returned HTTP 409, then the worker
refreshed context and state, rechecked the grant and source, and committed.
The trace does not identify which guard failed. The retry added no model
request or duplicate result. Including the retry, the worker made eight Secret calls and nine
Artifact, Bucket and vault calls. The renewal overlapped foreground work.

#### Earlier measurements

The `di-v0.1.4` trace has 10 core reads and 11 transactions, including two independent
lease renewals. Outside the core flow, replay used two reads, five monitor
polls used five reads, the readback checks used twelve calls and six citation
checks used eighteen calls. The earlier run needed eight monitor polls.
Both totals exclude operator queries, setup, cleanup and unrelated scheduled Jobs.

On `di-v0.1.4` the four admission data calls took 11.04 s. Private selector storage took
5.25 s, Job lookup and launch 4.14 s, and grant verification 2.16 s. The
remaining 2.11 s includes transport and local work. During the Job, foreground
MetaTables data requests took 35.57 s, storage and Artifacts 29.94 s,
settings and grants 22.61 s, and inference 9.20 s. The remaining 16.97 s
includes startup, runtime context, local work and finalization. Two renewals
overlapped the foreground work. Job execution also overlapped admission.
Each release has one successful observation. See the [sanitized follow-up
trace](https://github.com/MainSequenceCorp/MetaTables/issues/203#issuecomment-8227966557).

[ADR 0004](../adr/0004-coordination-and-snapshots.md) groups scoped reads and
keeps execution renewals separate from the shared business revision. Drain
active workers before reverting to legacy lease recovery. The [MetaTables
investigation](https://github.com/MainSequenceCorp/MetaTables/issues/203)
includes the original per-request trace. Several listings and cleanup sweeps
still scan metadata. Assess contention, provider latency, expiry and recovery with a representative hosted load before increasing batch capacity. The decoder's process and syscall limits are one layer of isolation. Qualify the deployment container's filesystem, outbound network and workload boundaries independently.
