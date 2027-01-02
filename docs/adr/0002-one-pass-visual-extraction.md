# ADR 0002 · One-pass visual extraction through Main Sequence

**Implemented · 29 December 2026** · Companion to [ADR 0001](0001-document-intelligence.md).
The [service engine](../../src/document_intelligence/engine.py) selects the
native PDF or ordered image path before dispatch. The [API smoke test](../../tests/live_service.py)
verified a nine-page native PDF in one recorded SDK completion. The
[trusted CLI pilot](../../src/document_intelligence/native_pdf.py) remains separate.
See [operations](../operations/README.md#verification-boundary) for the hosted
test status. Model accuracy on representative scans remains unqualified.

## Decision

**Original PDF → one Main Sequence completion → structured facts and
citations → deterministic validation → private result.**

Prefer the authorized, unchanged PDF. One model sees the complete document,
identifies boundaries, classifies each segment and proposes facts and evidence.
This preserves relationships across pages and can handle documents longer than
eight pages. It also exposes the complete file to the provider, including
metadata and hidden content. Verify permission for the entire original.

Choose ordered page images before dispatch only if an approved model requires
them or the input is an image. Qualify page coordinates, masking, privacy,
latency and cost for each mode independently.

One pass means **at most one model execution per extraction run**. There is no
OCR stage, embedded-text prerequisite, per-page model loop, separate classifier,
repair prompt or second model for verification. Rendering, deterministic checks
and reading a citation make zero model calls. A deliberate rerun gets a new
run ID, its own authorization and its own budget.

An [Artifact batch](0003-batch-jobs-and-private-results.md) schedules many
such runs. The one-call rule applies independently to each document.
[ADR 0004](0004-coordination-and-snapshots.md) defines the durable dispatch
and publication checks that prevent a metadata retry from repeating inference.
[ADR 0005](0005-extraction-call-budget.md) combines metadata writes across
documents. Each provider request still carries exactly one verified original
or its ordered pages. A replacement worker checks the private result first,
then a recorded provider UID if available.

### Pin the response schema to the selected fields

Starting with `document@2`, include the task in the digest and result provenance. Generate
separate name enums for requested document fields and requested line fields.
Omit an entire array from the model schema when the caller selected no fields
in that group. Only the absent, unrequested group defaults to an empty array in
the private v1 payload. Keep checking all returned names, duplicates, values
and citations locally. An unsolicited fact still prevents publication.
Existing work without a task version retains the original `document@1` request
so recovery can verify its recorded digest.

This addresses a hosted verification on `di-v0.1.3`. The provider supplied
additional charge rows on a header-only request. The worker preserved its
single attempt, marked the item for review and withheld the result.

## Where a caller asks the LLM

| Need | Entry point | Who chooses the model |
| --- | --- | --- |
| Ask a single question | Main Sequence `POST /api/v1/inference/completions/` via `InferenceClient.complete()` | The authorized calling application selects a configured provider and model. |
| Extract facts from an exact document revision | DocumentIntelligence `POST /api/document-intelligence/v1/extractions/` or the optional extraction on version creation | The caller selects a published profile, policy, purpose and fields. The policy pins the provider binding used by the worker. |

For a single text question the [Python client](https://github.com/mainsequence-sdk/mainsequence-sdk/blob/a81c67dc6746c826f6cc921ff50f1300f05fdda9/mainsequence/client/inference.py#L177-L231)
already supports this pattern. This minimal example assumes an authenticated
workload with one authorized configuration for the selected provider. Use it
for a synthetic question. Document processing needs the exact binding below.

```python
from mainsequence.client import InferenceClient


def ask_once(provider, model, question, operation_key):
    return InferenceClient().complete(
        provider=provider,
        model=model,
        messages=[{"role": "user", "content": question}],
        idempotency_key=operation_key,
    )
```

Omit `conversation_uid`. No agent, chat session or prior messages are needed.
Check for a completed result with available `output["content"]` before using it.
The platform creates an isolated conversation record and returns request and
conversation IDs. [Recorded history](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/1dd575976a7e4ef30394fe3d43d7dd92a430b1d2/docs/inference/recorded_conversations.md)
retains text and output until explicit deletion. The platform replaces PDF and image bytes
with descriptors in recorded input. Sessionless calls still leave an audit history.

Keep general questions on the platform endpoint. The document API accepts
reviewed extraction tasks and never forwards arbitrary caller prompts.

## What existing projects establish

| Source inspected | What we can reuse | Constraint |
| --- | --- | --- |
| `ms-tau-sdk` [provider tests](https://github.com/mainsequence-sdk/ms-tau-sdk/blob/632f07874123c35dbedf2274e24661a866d329a7/tests/unit/test_provider_credentials.py#L1262-L1322) | The tests show how typed text and image parts reach provider-specific request bodies with tools disabled. Reuse those cases to test the platform adapters. | [Tau ADR 0007](https://github.com/mainsequence-sdk/ms-tau-sdk/blob/632f07874123c35dbedf2274e24661a866d329a7/docs/adrs/0007-retire-agent-targeted-sessionless-responses.md#L23-L37) retired agent-targeted one-shot routes. [Hosted Tau](https://github.com/mainsequence-sdk/ms-tau-sdk/blob/632f07874123c35dbedf2274e24661a866d329a7/docs/adrs/0030-hosted-model-calls-go-through-a-relay.md) uses a session-bound relay. Document extraction should require no Tau session. |

## Released inference contract

[Python SDK 9.0.57](https://github.com/mainsequence-sdk/mainsequence-sdk/releases/tag/v9.0.57)
provides [`inference_pdf_part`](https://github.com/mainsequence-sdk/mainsequence-sdk/blob/v9.0.57/mainsequence/client/inference.py#L73-L87).
[Backend #1505](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/1505)
implemented inline PDF input on the existing recorded completion route.
Require the target backend's OpenAPI schema to expose `InferenceDocumentPart`.
Use the [backend contract](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/77bb042ac043e19d7b731aa76356c5cb05b9576d/docs/inference/recorded_conversations.md#pdf-input)
and qualify the deployment separately from the SDK release.

### Provider selection

1. Confirm the exact model and provider accept a PDF with the selected
   response schema. Main Sequence forwards valid PDFs to every supported
   adapter without a model capability check. There is no `pdf_input` catalog
   flag. The `image` capability applies only to images. A provider can reject,
   ignore, truncate or preprocess a PDF. Exclude configurations that might
   perform unapproved OCR, additional routing or processing.
2. Pin the task, schema, binding and authorized model. For built-in providers
   use `model_provider_credential_uid` and verify the returned identity.
   The credential stays in Main Sequence. Select an authorized Environment
   explicitly for an interactive SDK run. A deployed worker uses its workload
   identity and derives the Environment on the server.
3. Check eligibility before dispatch. If the provider refuses the PDF,
   retain the recorded failure and stop. No automatic image retry, secondary
   provider, page splitting or model-based repair.

### One structured request

The worker resolves the authorized source, checks file size and page count,
and persists a unique dispatch key and request digest before sending.
The following example assumes a configured SDK client and authorized binding.

```python
from mainsequence.client import inference_pdf_part

from src.document_intelligence.purchase import TASK, Extraction


def complete_pdf(client, binding, pdf_bytes, page_count, operation_key):
    return client.complete(
        provider=binding.provider,
        model=binding.model,
        model_provider_credential_uid=binding.credential_uid,
        messages=[
            {"role": "system", "content": TASK},
            {"role": "user", "content": [
                {"type": "text", "text": f"Read all {page_count} pages of this PDF."},
                inference_pdf_part(pdf_bytes),
            ]},
        ],
        response_schema=Extraction.model_json_schema(),
        idempotency_key=operation_key,
    )
```

Only a `user` message accepts ordered parts. The helper sends a `document`
part with `media_type="application/pdf"` and standard base64 `data`. The SDK
encodes bytes without parsing the file. Never pass a URL, signed link,
Artifact UID or provider file identifier to inference.

### Admission limits and retention

| Platform boundary | Worker decision |
| --- | --- |
| One inline PDF per request, 1–100 pages, 16 MiB decoded | Check the original before calling. Refuse encrypted, password-protected, unreadable or oversized files. |
| Eight images per request, 4 MiB each | Applies to the alternate image route. A ninth page cannot be silently omitted. |
| PDF and image bytes combined ≤16 MiB | Send one representation. Measure bytes before base64, then check ingress limits separately. |
| 1 MiB JSON excluding binary data | Include schema, instructions, controls and media descriptors. |
| 60-second platform I/O budget | A timeout after dispatch can leave an unknown outcome. Reconcile before any new work. |

Apply stricter deployment, policy, budget and provider limits. The platform
records media type, byte count and SHA-256 in place of each file. Compare the
recorded descriptor to the submitted bytes before accepting any answer.
Text and model output remain in recorded inference until content deletion.
This history and provider retention are separate from service storage.
Keep an authorized original for evidence replay. The hourly cleanup Job
can request deletion of dedicated recorded conversations when the published
policy explicitly sets `inference_content_ttl`. Confirm deletion authority
and downstream retention independently before enabling this option.

### Native PDF pilot

Run the [local example](../../README.md#native-pdf-pilot) on trusted synthetic
data. The [purchase header profile](../../src/document_intelligence/purchase.py)
requests a classification, page ranges, document number, currency, subtotal,
tax and total. It accepts short exact quotes with one-based physical page
numbers. The model supplies no persistent identifiers. A sample fact follows.

```json
{
  "name": "total",
  "value": "907.20",
  "page": 9,
  "quote": "Total: 907.20"
}
```

Only after a completed model response, read the text layer locally to check
the quotes. Normalize NFC and line endings, match a unique span on the cited
page and verify the printed value. Record half-open offsets, page text
digests and parser version using [ADR 0001](0001-document-intelligence.md#document-resultv1).
Reject unknown fields, duplicates, gaps, overlapping segments, unsupported
values and evidence outside the segment. Check subtotal plus tax against
total using decimal arithmetic. Never fill gaps by calculation.

Store the validated `document-result@v1` as one private payload. Unverifiable
citations or structure produce `needs_review` without a payload. Missing
required fields or arithmetic discrepancies retain the cited facts with
warnings. Keep all extracted content out of MetaTables, logs and receipts.
Recheck both the original and the verified page text on an evidence read.

The service checks native text against a unique normalized span. Printed
decimal syntax is selected by the pinned policy. `en` uses comma grouping and
a decimal point. `de` uses period grouping, decimal commas and also accepts
day-month-year dates written with dots. Returned dates are ISO and decimal
strings preserve scale. Unsupported or unmatched values require review.
A matching span establishes where characters occur. Meaning still requires
independent qualification.

For visual citations the service validates the rectangle, records the upright
render dimensions and RGB digest, and marks the result `needs_review` with
`visual_review`. The private evidence endpoint rechecks the source, render
and, where applicable, the transmitted PNG digest before returning one crop.
Only an authorized reviewer can inspect that crop. An unreadable or unverifiable
anchor cannot produce a published fact. [Service tests](../../tests/test_service.py)
cover German scan review, repeated lines, a mixed invoice and receipt, and an
independent inspection profile.

### Invoice evidence in document@3

For [issue 2](https://github.com/MainSequenceCorp/DocumentIntelligence-backend/issues/2),
pin new purchase settings to `document@3`. Preserve the exact request for
work already pinned to v1 or v2. One unchanged native PDF goes to recorded
inference. Use the same field selection and ask for the shortest *unique*
contiguous anchor on the given physical page, adding adjacent printed context
for repeated headings. Request one amount or date per quote. Never add a
second extraction, a repair call or an automatic switch to images.

Use one local native text layer per response for every citation. Keep it
outside the prompt and the catalog. Sending a transcript would duplicate
sensitive data and let hidden text influence the request a second time.
Derive a per-page search view with a reversible offset map for layout spaces,
including wraps and spacing around colons and currency signs. Preserve case,
digits, punctuation, signs and word boundaries. Require one occurrence,
including overlapping candidates. Reject truncations and conflicting anchors.
Check the proposed value against the original matched span. Return its
half-open offsets in the NFC, LF-normalized original page. Evidence replay
still verifies original and page digests. Native text can differ from
visible glyphs. A match proves presence in the text layer only. A scan
requires a rectangle and private human review.

Accept calendar-valid ISO dates, English and German month names and
unambiguous numeric dates with a four-digit year. German dotted dates
use day first under the German or explicitly mixed policy. Hold ambiguous
slash dates and multiple dates. Keep the default English and explicit German
amount policies strict. Add an opt-in `auto` number format for multilingual
purchase documents. Require exactly one possible signed decimal and the
printed precision. Hold ambiguous grouping, conflicting currencies and
multiple amounts. A printed euro sign can support EUR. A bare dollar sign
cannot identify a currency. No calculation or silent locale retry is allowed.

Test a synthetic linked multi-page invoice and an image through HTTP v1.
Include malformed and active PDFs, ambiguous dates, changed amounts,
unverified spans, provider failures and replay under scoped authorization.
Hosted model accuracy and the real consumer test remain separate release gates.

## Recovery and proof

Reserve budget and persist the attempt, run-specific idempotency key and
fingerprint of the complete frozen request before dispatch. Include the original
digest, input mode, model settings, task, schema and binding revisions.
Recover by recorded request UID when available. Replay identical input with
the same key only in the original verified idempotency scope. Changed PDF
bytes or switching to images under the same key yields `409`. The local pilot
reserves a new private directory per run and refuses to reuse it. Inspect
the receipt after interruption. Never start a fresh run to recover an
uncertain request.

The platform [includes the JobRun UID](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/1dd575976a7e4ef30394fe3d43d7dd92a430b1d2/timeseries_orm/inference/services.py#L67-L84)
in its [replay scope](https://github.com/Main-Sequence-Server-Side/tdag-django/blob/1dd575976a7e4ef30394fe3d43d7dd92a430b1d2/timeseries_orm/inference/services.py#L173-L193).
A replacement job can therefore cause a second charge even with the same key.
If the prior outcome cannot be established, hold the reservation, report
`dispatch_unknown` and suppress resubmission. Never switch providers to recover.

Only prepared inputs with free slots receive intent. Registration starts
the first slots. Publishing one verified JSON result can start the next slot.
All provider and private storage requests occur outside retryable callbacks.
The private JSON includes the provider UID. The normal path records that UID
in MetaTables when publishing the verified result. An interrupted storage
write can save a known UID separately. A successor checks the exact private
object first and only polls the recorded request when no object exists.

This removes a separate receipt write per response. It widens the interval
in which an abrupt process death can require review. From intent until the
private write or a separate error receipt becomes durable, the worker may
have sent a request, received a response, or never sent the input. All three
cases must be treated as ambiguous. Automatic recovery of every such response
would need a platform lookup by the original attempt across JobRuns.

| Synthetic acceptance case | Required evidence |
| --- | --- |
| Simple question | One platform completion without a session or supplied conversation ID. A second question receives no prior context. Verify history access and deletion separately. |
| Native PDF | Send a single nine-page document part. Verify all five fields, the classification, source digest, page coverage and six citations in one evidence request without another model call. |
| Image-only input | Qualify the alternative with two images containing different pixel-only codes. Verify page order and crops in one recorded request. |
| Whole document | The mixed PDF produces both expected segments in one call. Repeat with rotated and multilingual scans, repeated rows and a non-financial profile. Compare field precision, recall, crop accuracy, review rate, latency and cost against labeled fixtures. |
| Denied or oversized document | Missing capability, revoked grant, ambiguous credential, policy mismatch or excess input produces zero provider calls. No OCR or vendor bypass runs. |
| Failure after dispatch | Simulate a lost reply and a replacement JobRun. Reconcile or hold. Reject truncated output, fabricated fields and invalid boxes. No second paid invocation. |

### Verification on 29 December 2026

DocumentIntelligence completed one live development run through Python
SDK 9.0.57 and `openai-codex` / `gpt-5.6-luna`. A single original nine-page
PDF produced one invoice, five verified fields and six verified text spans.
The [offline checker](../../tests/check_invoice.py) re-read all six citations.
The SDK's read-only request lookup confirmed the file descriptor and values.

[Platform acceptance](https://github.com/Main-Sequence-Server-Side/tdag-django/issues/1505#issuecomment-8185537188)
covered nine-page text and scanned PDFs through a configured Codex account
and a text PDF through Meta. These observations establish transport for
those bindings. They do not qualify every provider or the service's evidence
checks. See the [implementation plan](../implementation-plan.md#native-pdf-pilot)
for the scope of the local run and outstanding deployment checks.
