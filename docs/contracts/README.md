# DocumentIntelligence HTTP v1

Use the [OpenAPI document](openapi-v1.json) or fetch `/api/document-intelligence/v1/openapi.json`. All relative paths below use `/api/document-intelligence/v1/`. Main Sequence authenticates the calling release or person. A delegated requester is a separate identity. Use the same verified caller for the entire operation, including retries, polling and evidence.

## Before submitting

1. Obtain a grant for the exact caller, owner, installation and purpose. A dedicated workload can have a single pinned installation. A shared workload sends `X-DI-Installation-UID` on **every request** to select an existing grant. A supplied UID alone confers no authority. See the [operator guide](../operations/README.md).
2. Call `GET capabilities/`. Require `api_version = 1`, `document-result@v1`, the selected media, input, profile, fields, policy, purpose and roles. Apply your own stricter file and response limits. Check permissions again in the originating system before sending, displaying or forwarding private material.
3. Persist an independent `Idempotency-Key` per mutation, up to 128 characters from `[a-zA-Z0-9._:-]`. Preserve field order, source revision, exact bytes and head token across retries. A changed request under the same key returns `409 idempotency_conflict`. Receipt retention is seven days. After that, recover by version and implicit run ID before considering any explicit rerun.

## Pin an upload without changing the head

`POST documents/` with `{"external_key":"snapshot_0007"}` returns `document_uid`, `head_revision` and nullable `head_version_uid`. Use an opaque external ID. Never put a filename or customer fact in a key, header or source revision.

`POST documents/{document_uid}/versions/` takes multipart form fields `metadata` (a JSON string) and `file` (the original binary). This example illustrates the metadata. Compute the length and digest from the actual bytes.

```json
{
  "source_revision": "rev-7",
  "expected_head_revision": 0,
  "advance_head": false,
  "content_sha256": "0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef",
  "byte_length": 127084,
  "media_type": "application/pdf",
  "input": {"kind": "upload"},
  "extraction": {
    "purpose": "purchase-review",
    "profile": "purchase-documents@v1",
    "policy": "office-purchases-visual@1",
    "fields": ["supplier_name", "document_number", "issue_date", "currency", "total"]
  }
}
```

* A new version with `extraction` returns HTTP 202. Persist `document_uid`, `version_uid`, `batch_uid`, `run_uid`, `status_url` and `results_url`. `job_uid` and `job_run_uid` are nullable. The receipt includes the pinned purpose, profile, policy, requested fields and preview flag. The job starts asynchronously.
* Omitting `extraction` registers the version alone and returns 201. For intentional head advancement send `advance_head=true` with the current token. The default is true. Stale tokens fail with `409 head_conflict`. An existing source revision cannot change content. Changing the implicit extraction requires an explicit new run.
* Verify `GET documents/{document_uid}/versions/?source_revision=rev-7` returns exactly one item with the matching digest, byte length, media type, page count, version ID and `implicit_run_uid`. Also available by `GET documents/{document_uid}/versions/{version_uid}/`. `GET documents/{document_uid}/` reads the current head. Never choose a consumer's current version by completion order.
* Replay the same mutation on a lost response. An upload replay checks the supplied bytes against the digest before returning the original receipt. An Artifact replay checks the current grant and object authorization without re-downloading or decoding the original. Use the status URL for current state.
* Restore expired input at `POST documents/{document_uid}/versions/{version_uid}/copies/` with just `content_sha256`, `byte_length`, `media_type` and `input` plus the corresponding upload or snapshot. The source digest cannot change. `POST extractions/` accepts `version_uid` and the properties of `extraction` at the top level and deliberately creates a new run.

## Artifact snapshots and batches

For one authorized Artifact use JSON instead of multipart and replace `input` with the following object. The revision is a content snapshot ID, exactly `sha256:` followed by `content_sha256`. Opaque platform versions such as `latest` and `7` are rejected.

```json
{
  "kind": "artifact",
  "artifact_uid": "5bb5d324-0b85-4417-abe9-568fc0593996",
  "artifact_revision": "sha256:0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef"
}
```

`POST batches/` accepts a selector and the extraction settings at the top level. See the [80-document prefix example](../adr/0003-batch-jobs-and-private-results.md#example-with-80-documents). A manifest contains one to 1,000 entries. Use either `{"version_uid":"eb200cf4-8e37-430a-b54e-d0b783bc8007"}` or an entry with `external_key`, `source_revision`, digest, length, media type and Artifact snapshot input. **Manifest entries are historical only.** `advance_head` may only be false. Do not send `expected_head_revision` or a nested extraction.

```json
{
  "source": {
    "kind": "manifest",
    "items": [{"version_uid":"eb200cf4-8e37-430a-b54e-d0b783bc8007"}]
  },
  "profile": "purchase-documents@v1",
  "policy": "office-purchases-visual@1",
  "purpose": "purchase-review",
  "fields": ["document_number", "currency", "total"]
}
```

### Read published documents

For `POST batches/`, follow the receipt's `status_url` to `GET batches/{batch_uid}/`.
An upload with implicit extraction returns an extraction status URL instead.
Read that run directly or use its `batch_uid` to retrieve batch status. Use the
publication recorded by Document Intelligence to decide when to read.
A JobRun can still be running when the result is available. Wait for the
202 receipt's `Retry-After` before the first status request. Honor each
subsequent `retry_after` in seconds while waiting for publication. The usual
delay is 20 seconds for startup and discovery, 10 for running or queued work
and 5 for other active transitions. Follow an available result link immediately.
JobRun IDs are for diagnostics.

| Batch status | Client action |
| --- | --- |
| `total == 1` and `single_item.result_url` is present | GET that relative URL with the same authorization and installation header. Skip the item and result lists. |
| More than one document, or discovery in progress | When `published` increases, drain `results_url` in publication order. Read each available `result_url` immediately, including while peers are running. |
| Server omits `single_item` and `published` (including `di-v0.1.5`) | Read `results_url` for the published links. This works before JobRun completion too. |
| Terminal batch | Drain any remaining publications. Inspect `items/` for failures and `coverage` for discovery gaps. Stop polling. |

`published` counts committed publications, including reused results and
those that later expire. `finished` also counts unsuccessful items.
`single_item` is null until membership is known to contain exactly one item.
Its link is null before publication and after expiry. Status contains metadata
only. Private reads recheck access and record an audit event. Neither the
status response nor the link grants permission to read the content.

A compatible published run may be reused within the exact scope. The item
includes a `reused` flag. Two independent submissions still in flight can
each incur cost. Reuse an idempotency key for duplicate delivery.
`POST batches/{batch_uid}/cancel/` stops future work and preserves committed results.

List responses contain `items`, `next_cursor` and `last_cursor`. Pass `limit` (1–200) and opaque `cursor`. Use `next_cursor` to drain pages. Save the last nonempty page's `last_cursor` after processing and resume there for later publications. Expired publications retain their position and lose their result link.

A recursive prefix scans subfolders on every page. Folder markers and repeated
Artifact UIDs do not consume the 1,000-member allowance. If a folder is denied
or the traversal stops early, check `coverage` for `partial`. Accessible siblings
can still finish. A file replaced during download has an item failure with no
run. Never assume that the number of observed items is the size of the folder.

`GET extractions/` and `GET batches/` return the newest authorized entries
first. Keep the same filters when resuming. A cursor outside the current
authorized selection returns `422 invalid_cursor`. Use `GET operations/summary/`
with the `operate` role for partition-level run counts, queue age in seconds,
unresolved reservations, token totals and cleanup failure events. It confers
no permission to open a result or citation.

## Read and verify

- When you already have a published link, skip extraction polling. Otherwise, for a single run, poll `GET extractions/{run_uid}/`. Honor `Retry-After` or `retry_after`. `POST extractions/{run_uid}/cancel/` requests cancellation. A sent request can still incur usage.
- When `result_available` is true, use `GET extractions/{run_uid}/result/`. Require matching document, version, run, original digest, page count, profile, policy, schema and coverage. The service never files accounting entries. `needs_review` may have no safe payload. Never automatically approve a result with warnings.
- Retrieve a citation at `GET extractions/{run_uid}/evidence/{citation_uid}/` with the independent `evidence` role. The API returns a UTF-8 excerpt or one PNG crop. `visual_review` means someone must compare the printed region to the model's claim. This check is private and makes no model calls. The original can expire before its result.
- Pending reads return 202. Expired content returns 410. Unknown, inaccessible or unavailable resources can return 404. Reject mismatched digests, unknown major versions and unsafe warnings. See [error handling](../adr/0001-document-intelligence.md#8-failures-retries-and-retention). Status, errors and batch listings contain no extracted values.

### Verify several citations together

The `POST extractions/{run_uid}/evidence/` is a private,
read-only request. It uses the same identity, installation header and
`evidence` role as the single GET. No idempotency key is required. Check the
target release's OpenAPI before using it. Release `di-v0.1.5` verified the
grouped POST with six citations. On `di-v0.1.4` use the individual GET.

```json
{"citation_uids":["97a81628-d15a-4983-9bc5-72ebd1cc74df","e7e22e35-254c-475e-ae98-5d1a26fdb209"]}
```

A successful response has an `items` array in request order. Each item
contains `citation_uid` and either `media_type: "text/plain"` with `text`,
or `media_type: "image/png"` with `png_base64`. Decode the latter as PNG
bytes. Never cache or log either form. The caller cannot supply page ranges
or crop geometry. Use 1–32 unique IDs from one run. A request can include
up to eight crops and 16 MiB of UTF-8 text plus encoded PNG content.
Invalid lists return 422, excess content returns 413 and any unknown ID
returns 404 without disclosing other items. The whole request is audited
once. A missing or expired original prevents verification.

## Invoice diagnostics

The [issue 2](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/issues/2)
candidate keeps HTTP v1 and `document-result@v1`. The current hosted release
must be checked separately. For a multilingual purchase test select a policy
whose `GET capabilities/` entry explicitly reports `"number_format": "auto"`.
This is an operator setting on a published purchase policy. It is never a
per-upload override. Older releases can omit this field. Do not infer mixed
support if it is absent. English (`en`, default) and German (`de`) remain
explicit fixed formats. New purchase results identify `document@3` in
`provenance.task_version`. An existing version or idempotent retry can still
refer to an older run.

A rejected mutation has an HTTP status and fixed fields. This is a complete
synthetic 422 response.

```json
{"code":"pdf_unsupported_content","retryable":false,"request_uid":"06034766-73a8-48ef-926a-c0dbf721d359"}
```

| HTTP | Codes | Caller action |
| --- | --- | --- |
| 409 | `input_mismatch`, `revision_conflict`, `head_conflict`, `idempotency_conflict` | Reconcile the original and the existing revision before resubmission. |
| 413 or 415 | `input_size`, `input_too_large`, `media_mismatch`, `unsupported_media`, `unsupported_type` | Check bytes, media and encoding. Preserve the original. |
| 422 | `invalid_metadata`, `invalid_parts`, `invalid_request` | Correct the request structure. |
| 422 | `invalid_pdf`, `invalid_image`, `pdf_encrypted`, `pdf_unsupported_content` | Show a safe reason. Obtain a valid authorized original. Never strip actions or rewrite the file. |
| 422 | `pdf_page_limit`, `image_limit`, `policy_limit` | Hold the file and review input limits. Do not split it or switch provider. |
| 503 | `decoder_timeout`, `decoder_unavailable`, `service_unavailable` | Respect retry advice and use the same key and bytes for a bounded retry. |

Once accepted, read the run's `status_url`. HTTP 200 on that GET only
confirms the status was read. For example, a held run can contain these fields.

```json
{"status":"needs_review","attempt_count":1,"error_code":"citation_ambiguous","result_available":false,"warning_codes":[]}
```

| Run fields | Interpretation |
| --- | --- |
| `failed` and `provider_input_refused`, `provider_access_denied`, `provider_throttled`, `provider_unavailable` or `provider_failed` | The provider failed. Record the safe code and run ID. No automatic new extraction. |
| `needs_review` and `dispatch_unknown` | Reconcile the existing attempt. An additional call could double bill. |
| `needs_review` and `citation_unverified`, `citation_ambiguous`, `value_not_cited`, `date_not_cited`, `invalid_date`, `date_ambiguous`, `date_label_conflict`, `amount_label_conflict`, `amount_ambiguous` or `currency_conflict` | Verification could not establish one supported value. No result or evidence link is available. |
| `failed` and `pdf_text_limit` or `document_decode_failed` | The decoder failed during processing. Inspect the existing run before any new work. |
| `result_available=true` with `visual_review`, missing fields or other warnings | Open the authorized result and evidence privately for human review. Keep it out of automatic downstream acceptance. |

Treat unrecognized terminal codes as held. Use a fixed message for each code.
Exclude source text, filenames, URLs, prompts, model output and error bodies
from telemetry. The HTTP request UID, run UID and batch UID are separate.
Never use an inference or JobRun status as the document publication signal.

### Release and integration gates

1. Use the existing approved release workflow only after explicit authorization
   for the exact commit, push and Production tag. Check the API, migration,
   extraction, recovery and cleanup images against that commit. Verify the
   effective policy with capabilities before use.
2. Separately authorize the model binding, region, history retention, input and
   result expiry, budget, operator and exact caller/owner/installation grant.
   Use a fresh partition, upload only, no folder or administrative permissions.
   Exercise the authorized site against isolated downstream storage. Verify a
   pinned version, original digest, one dispatch, citations, replay, duplicate
   handling and denial after cleanup. The downstream owner decides admission.
3. If all clients run on the same trusted workstation, the
   [local API](../operations/README.md#local-development) is a separate option
   with its own approval for real data and recorded inference. Use loopback
   only, the signed-in desktop identity, a private empty store and a dedicated
   expiring grant. Run local recovery for queued work. Do not expose this API
   through a tunnel or claim it verifies a deployed workload identity.

## Manage revisions

Use `profiles/`, `policies/` and `provider-bindings/` for listing and creation. A draft takes `{"key":"sample","config":{...}}`. Fetch `{collection}/{uid}/` and pass its ETag as `If-Match` on PATCH, check, preview, publish, disable and revoke. A stale revision returns 412. Edits replace the complete draft config. Check the saved binding at `provider-bindings/{uid}/check/` without model inference. Preview a policy at `policies/{uid}/preview/` with the explicit extraction request. A preview consumes quota and pins a private draft snapshot. Publishing requires independent permission. Disabling blocks new work. Revocation fences queued work and publication. Use `GET operations/summary/` for scoped counts.

Regenerate the contract with `uv run --locked python -m api.export_contract` then `npm --prefix web run contract`. The web build uses its checked-in types. Verify drift with pytest and `npm --prefix web run check:contract`.
