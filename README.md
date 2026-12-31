# documentintelligence-backend

DocumentIntelligence accepts authorized PDF, PNG and JPEG inputs through a
versioned FastAPI service. A worker sends a complete document to Main Sequence
recorded inference once, verifies cited facts and stores the result privately.
MetaTables hold operational metadata and opaque references only. The standalone
React site uses the same API as application callers.

The [batch implementation](docs/adr/0005-extraction-call-budget.md#scaling-across-documents)
registers a fresh Artifact list in one transaction. Each verified private
JSON result then triggers one publication transaction. A 1,000-PDF synthetic
batch used 1,007 foreground MetaTables calls, excluding renewals and observers.
See the [local acceptance record](docs/implementation-plan.md#local-acceptance-for-http-v1)
for the current build and the [per-file timings](docs/adr/0005-extraction-call-budget.md#local-timing-on-metatables-01100)
for the 80- and 1,000-document runs.

The [hosted verification record](docs/operations/README.md#verification-boundary)
covers a nine-page synthetic invoice processed through the project's Production
Environment on the development-stack backend, including the real JobRun,
MetaTables and encrypted Artifacts. In the [latest comparison](docs/operations/README.md#final-publication-on-31-december-2026),
`di-v0.1.8` returned private JSON in 90.33 seconds and all six citations in
99.47 seconds. The run used 18 MetaTables requests, down from 32 on
`di-v0.1.6`, with three polls and no rejected transactions.

Use [batch status](docs/contracts/README.md#read-published-documents) to read
results as they are published, even while the JobRun is running. The deployed
API exposes `single_item.result_url` for one document. For larger batches
and on `di-v0.1.5`, follow `results_url` for published links.

- [HTTP v1 examples](docs/contracts/README.md) and [OpenAPI](docs/contracts/openapi-v1.json)
- [Local setup, grants, deployment and recovery](docs/operations/README.md)
- [ADR 0001 · Independent service](docs/adr/0001-document-intelligence.md)
- [ADR 0002 · One-pass visual extraction through Main Sequence](docs/adr/0002-one-pass-visual-extraction.md)
- [ADR 0003 · Asynchronous extraction batches and private results](docs/adr/0003-batch-jobs-and-private-results.md)
- [ADR 0004 · Batch coordination and scoped MetaTables reads](docs/adr/0004-coordination-and-snapshots.md)
- [ADR 0005 · MetaTables calls per document and private evidence reads](docs/adr/0005-extraction-call-budget.md)
- [ADR 0006 · Scoped transaction guards and batch polling](docs/adr/0006-scoped-guards-and-polling.md)
- [Implementation and verification plan](docs/implementation-plan.md)

## Run the service locally

Use Linux with `libseccomp.so.2`, Python 3.13 and Node 22.12+ or 24.

```bash
uv sync --locked
uv run --locked python -m pytest -q
npm --prefix web ci
npm --prefix web run build
```

Follow [local development](docs/operations/README.md#local-development) to
create an isolated development store, publish test configuration, submit a
generated invoice through the API and inspect the private result in the site.
The opt-in smoke test uses a real Main Sequence provider and consumes quota.
The offline tests use deterministic replies.

## Native PDF pilot

Use Python 3.13 and the locked SDK. Run the tests without a model call and
generate a trusted synthetic invoice with nine pages.

```bash
uv sync --locked --python 3.13
uv run --locked python -m pytest -q
mkdir -p output/pdf
uv run --locked python tests/sample_invoice.py output/pdf/native-invoice.pdf
```

For the **live** run, use an authorized Main Sequence login on the intended
backend. Run `uv run --locked mainsequence login` if needed. Set `ENVIRONMENT_UID`,
`PROVIDER`, `MODEL` and `CREDENTIAL_UID` to the authorized Environment, provider,
PDF-capable model and configured credential UID from `GET /api/v1/model-providers/`.
A workload derives its Environment and omits `--environment-uid`. Use an
approved binding that reads PDF files directly. The command sends the
original file and can consume provider quota. Keep provider keys on the platform.

```bash
uv run --locked python -m src.document_intelligence output/pdf/native-invoice.pdf \
  --run-dir output/native-run \
  --environment-uid "$ENVIRONMENT_UID" --provider "$PROVIDER" \
  --model "$MODEL" --credential-uid "$CREDENTIAL_UID"
uv run --locked python tests/check_invoice.py output/pdf/native-invoice.pdf output/native-run
```

The first command prints IDs and status. Inspect `output/native-run/receipt.json`
for the run identity and any failure code. The private `result.json` contains
the validated extraction. The second command reads the result and rechecks
five invoice fields and six citations offline. For another trusted PDF, use
a new directory and skip the fixture-specific checker. Reusing an existing
directory fails before dispatch. If the result is uncertain, reconcile the
recorded request before considering a new run.

The pilot is for trusted local fixtures. It parses PDFs in process and
verifies quotes against the text layer after inference. Unverifiable
evidence goes to review. Local files have no automatic expiry. Main Sequence
records model output separately. No extraction values go into MetaTables.

## Deployment

The [workflow](.mainsequence/workflows/document-intelligence.yaml) declares the
authenticated [API](api/app/main.py), [migration and worker Jobs](jobs/) and the
[standalone site](web/). The initial release targets Production on `main`. Further promotions require a matching `di-vX.Y.Z` tag. The site build
receives only `web/`. Follow the [operator guide](docs/operations/README.md)
before releasing or enabling callers. Never deploy the single-user
`api.local_api` development entry point.
