import io
import json
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from mainsequence.client.inference import InferenceTransportError
from mainsequence.client.models_user import RequestUserIdentity
from mainsequence.server import fastapi as ms_http
from PIL import Image
from sample_invoice import invoice

from api.app.main import create_app
from src.document_intelligence.access import ROLES
from src.document_intelligence.contracts import BASE
from src.document_intelligence.maintenance import cleanup, recover
from src.document_intelligence.runtime import configured
from src.document_intelligence.service import Service
from src.document_intelligence.storage import LocalVault
from src.document_intelligence.store import Fault, Store
from src.document_intelligence.worker import BatchWorker

USER = str(uuid4())
OTHER = str(uuid4())
CRED = str(uuid4())
ENV = str(uuid4())
ORG = str(uuid4())
SPEC = dict(
    profile="purchase-documents@v1",
    policy="office-purchases-visual@1",
    purpose="purchase-review",
    fields=["document_number", "currency", "total"],
)
BIND = dict(
    provider="openai-codex",
    model="test-model",
    credential_uid=CRED,
    mode="native_pdf_and_images",
    region="test",
    retention_approved=True,
    qualified=True,
)
PROFILE = dict(
    template="purchase", fields=SPEC["fields"] + ["line_items.description", "line_items.total"]
)
POLICY = dict(
    profiles=[SPEC["profile"]],
    binding="test@1",
    purposes=[SPEC["purpose"]],
    region="test",
    full_document=True,
    media=["application/pdf", "image/png", "image/jpeg"],
)
PDF = invoice()


def headers(key=None, user=USER):
    return {"Authorization": "Bearer " + user, "Idempotency-Key": key or str(uuid4())}


def model_response(request, key, environment):
    from base64 import b64decode

    parts = []
    for part in request["messages"][1]["content"]:
        if part["type"] == "text":
            continue
        data = b64decode(part["data"])
        parts.append(
            {
                "type": part["type"],
                "media_type": part["media_type"],
                "bytes": len(data),
                "sha256": sha256(data).hexdigest(),
            }
        )
    img = parts[0]["type"] == "image"
    end = 1 if img else 9
    box = [0.1, 0.1, 0.4, 0.4] if img else []
    output = {
        "segments": [
            dict(
                first_page=1,
                last_page=end,
                classification="supplier_invoice",
                evidence=dict(page=1, quote="Supplier invoice", bbox=box),
                fields=[
                    dict(
                        name="document_number",
                        value="AFS-008461",
                        page=1,
                        quote="Invoice number: AFS-008461",
                        bbox=box,
                    ),
                    dict(name="currency", value="USD", page=end, quote="Currency: USD", bbox=box),
                    dict(name="total", value="907.20", page=end, quote="Total: 907.20", bbox=box),
                ],
                line_items=[],
            )
        ]
    }
    return SimpleNamespace(
        status="completed",
        request_uid=str(uuid4()),
        conversation_uid=str(uuid4()),
        provider=request["provider"],
        model=request["model"],
        model_provider_credential_uid=request["model_provider_credential_uid"],
        usage={"complete": True, "input_tokens": 10, "output_tokens": 20},
        content_available=True,
        input={"messages": [{"content": parts}]},
        output={"content": output},
    )


@pytest.fixture
def stack(tmp_path, monkeypatch):
    monkeypatch.setenv("MAINSEQUENCE_ENDPOINT", "https://example.invalid")
    monkeypatch.setattr(
        ms_http, "_users_me", lambda endpoint, token: RequestUserIdentity(uid=token)
    )
    access = {k: dict(roles=list(ROLES), purposes=[SPEC["purpose"]]) for k in (USER, OTHER)}
    store = Store(ORG, ENV, local_path=tmp_path / "local.db")
    calls = []

    def invoke(*args):
        calls.append(args[1])
        return model_response(*args)

    svc = Service(store, LocalVault(tmp_path / "vault"), permissions=lambda: access, model=invoke)
    app = create_app()
    app.dependency_overrides[configured] = lambda: svc
    with TestClient(app) as c:
        c.headers.update({"Authorization": "Bearer " + USER})

        def post(path, body, **h):
            return c.post(BASE + path, json=body, headers={**headers(), **h})

        ids = {}
        for coll, name, data in (
            ("provider-bindings", "test", BIND),
            ("profiles", "purchase-documents", PROFILE),
            ("policies", "office-purchases-visual", POLICY),
        ):
            made = post(coll + "/", dict(key=name, config=data))
            assert made.status_code == 201, made.text
            ids[coll] = made.json()["uid"]
            sent = post(coll + "/" + ids[coll] + "/publish/", {}, **{"If-Match": "1"})
            assert sent.status_code == 200, sent.text
        made = post("documents/", {"external_key": "synthetic"})
        assert made.status_code == 200, made.text
        yield SimpleNamespace(
            client=c,
            svc=svc,
            access=access,
            post=post,
            calls=calls,
            ids=ids,
            doc=made.json()["document_uid"],
            root=tmp_path,
        )


def upload(
    s, rev="rev-1", head=0, key=None, data=PDF, media="application/pdf", path=None, **options
):
    meta = dict(
        source_revision=rev,
        expected_head_revision=head,
        input={"kind": "upload"},
        content_sha256=sha256(data).hexdigest(),
        byte_length=len(data),
        media_type=media,
        extraction=options.pop("extraction", SPEC),
        **options,
    )
    if path:
        for k in ("source_revision", "expected_head_revision", "extraction"):
            del meta[k]
    return s.client.post(
        BASE + (path or f"documents/{s.doc}/versions/"),
        data={"metadata": json.dumps(meta)},
        files={"file": ("private-name.pdf", data, media)},
        headers=headers(key),
    )


def test_api_flow(stack):
    s = stack
    assert s.client.get(BASE + "capabilities/", headers={"Authorization": ""}).status_code == 401
    assert s.client.get(BASE + "capabilities/").json()["policies"][0]["ref"] == SPEC["policy"]
    sent = upload(s, key="idem")
    assert sent.status_code == 202, sent.text
    result = sent.json()
    assert result["status"] == "queued" and not s.calls
    assert upload(s, key="idem").json() == result
    assert upload(s, key="idem", rev="other").json()["code"] == "idempotency_conflict"
    assert upload(s).json()["run_uid"] == result["run_uid"]
    assert upload(s, head=1, data=PDF + b"\n").json()["code"] == "revision_conflict"
    assert upload(s, rev="rev-2").json()["code"] == "head_conflict"
    url = sent.headers["location"]
    assert s.client.get(url + "result/").status_code == 202
    assert s.client.get(url, headers=headers(user=OTHER)).status_code == 404
    assert (
        s.client.get(BASE + f"documents/{s.doc}/", headers=headers(user=OTHER)).status_code == 404
    )
    recover(s.svc)
    assert len(s.calls) == 1
    assert s.client.get(url).json()["status"] == "completed"
    payload = s.client.get(url + "result/")
    assert "no-store" in payload.headers["Cache-Control"]
    assert payload.json()["page_count"] == 9
    total = payload.json()["segments"][0]["fields"]["total"]
    assert total["value"] == "907.20"
    evidence = url + "evidence/" + total["citations"][0]["citation_uid"] + "/"
    assert s.client.get(evidence).text == "Total: 907.20"
    assert s.client.get(evidence, headers=headers(user=OTHER)).status_code == 404
    assert s.client.get(result["results_url"]).json()["items"][0]["result_url"] == url + "result/"
    s.access[USER]["roles"].remove("evidence")
    assert s.client.get(evidence).status_code == 403
    assert s.client.get(url + "result/").status_code == 200
    s.access[USER]["purposes"] = []
    assert s.client.get(url + "result/").status_code == 403
    assert len(s.calls) == 1
    db = (s.root / "local.db").read_bytes()
    for secret in (b"907.20", b"AFS-008461", b"private-name.pdf", b"%PDF-", b"Supplier invoice"):
        assert secret not in db


def test_history_restage_and_rerun(stack):
    s = stack
    older = upload(s, rev="2", extraction=None)
    assert older.status_code == 201
    v = older.json()["version_uid"]
    assert upload(s, rev="1", head=1, advance_head=False, extraction=None).status_code == 201
    path = f"documents/{s.doc}/"
    assert s.client.get(BASE + path).json()["head_version_uid"] == v
    assert len(s.client.get(BASE + path + "versions/").json()["items"]) == 2
    assert upload(s, path=path + "versions/" + v + "/copies/").status_code == 201
    one = s.post("extractions/", dict(**SPEC, version_uid=v))
    two = s.post("extractions/", dict(**SPEC, version_uid=v))
    assert one.status_code == 202 and two.json()["run_uid"] != one.json()["run_uid"]
    BatchWorker(s.svc, two.json()["batch_uid"]).execute()
    BatchWorker(s.svc, one.json()["batch_uid"]).execute()
    assert len(set(s.calls)) == 2


def test_version_race(stack):
    with ThreadPoolExecutor(4) as pool:
        submissions = list(pool.map(lambda i: upload(stack, key="race"), range(4)))
    assert all(r.status_code == 202 for r in submissions)
    assert len({r.json()["run_uid"] for r in submissions}) == 1


def test_revoke_and_cancel(stack):
    s = stack
    url = upload(s).headers["location"]
    assert s.client.post(url + "cancel/", headers=headers()).status_code == 200
    url2 = upload(s, rev="2", head=1).headers["location"]
    revoke = "policies/" + s.ids["policies"] + "/revoke/"
    assert s.post(revoke, {}, **{"If-Match": "1"}).status_code == 412
    assert s.post(revoke, {}, **{"If-Match": "2"}).status_code == 200
    recover(s.svc)
    assert not s.calls
    assert s.client.get(url).json()["status"] == "cancelled"
    assert s.client.get(url2).json()["status"] == "cancelled"


def test_image_crop(stack):
    buf = io.BytesIO()
    Image.new("RGB", (200, 100), "white").save(buf, "PNG")
    sent = upload(stack, data=buf.getvalue(), media="image/png")
    recover(stack.svc)
    url = sent.headers["location"]
    assert stack.client.get(url).json()["status"] == "needs_review"
    seg = stack.client.get(url + "result/").json()["segments"][0]
    citation = seg["fields"]["total"]["citations"][0]
    response = stack.client.get(url + "evidence/" + citation["citation_uid"] + "/")
    assert Image.open(io.BytesIO(response.content)).size == (60, 30)


def test_lost_reply(stack):
    def timeout(*args):
        stack.calls.append(1)
        raise InferenceTransportError("key")

    stack.svc.model = timeout
    url = upload(stack).headers["location"]
    recover(stack.svc)
    recover(stack.svc)
    assert stack.client.get(url).json()["error_code"] == "dispatch_unknown"
    assert stack.client.get(BASE + "operations/summary/").json()["unresolved"] == 1
    assert len(stack.calls) == 1


def test_eighty_artifacts_and_pagination(stack):
    s = stack
    ids = [str(uuid4()) for _ in range(80)]

    class Source:
        def allowed(self, *a):
            pass

        def browse(self, p, selector):
            yield from ids
            yield ids[0]

        def authorize(self, p, key):
            pass

        def read(self, p, key, selector):
            if key == ids[3]:
                raise Fault(403, "revoked")
            return PDF

    s.svc.artifacts = Source()
    body = dict(
        **SPEC,
        source=dict(
            kind="artifact_prefix", prefix="incoming/", recursive=True, bucket_uid=str(uuid4())
        ),
    )
    receipt = s.post("batches/", body)
    assert receipt.status_code == 202, receipt.text
    r = receipt.json()
    assert not s.calls and r["total"] is None
    recover(s.svc)
    progress = s.client.get(r["status_url"]).json()
    assert progress["total"] == 80 and progress["status"] == "partial", progress
    assert progress["counts"] == {"completed": 79, "failed": 1}
    rows = []
    cursor = None
    while True:
        params = {"limit": 13}
        if cursor:
            params["cursor"] = cursor
        data = s.client.get(r["results_url"], params=params).json()
        rows.extend(data["items"])
        cursor = data["next_cursor"]
        if not cursor:
            break
    assert len({i["run_uid"] for i in rows}) == len(set(s.calls)) == 79
    assert [i["publication_sequence"] for i in rows] == list(range(1, 80))
    assert "907.20" not in str(rows)
    assert s.client.get(r["status_url"], headers=headers(user=OTHER)).status_code == 404


def test_launch_once_and_wrong_job_fenced(stack):
    s = stack
    jobs = []
    remote = str(uuid4())

    def start(**kw):
        jobs.append(kw["command_args"])
        return dict(job_run_uid=remote)

    s.svc.job_uid = str(uuid4())
    s.svc.launcher = start
    one = upload(s, key="launch").json()
    repeat = upload(s, key="launch").json()
    assert one["job_run_uid"] == repeat["job_run_uid"] == remote
    assert len(jobs) == 1 and not s.calls
    with pytest.raises(Fault, match="invalid_launch"):
        BatchWorker(s.svc, one["batch_uid"], jobs[0][-1], str(uuid4())).execute()
    BatchWorker(s.svc, one["batch_uid"], jobs[0][-1], remote).execute()
    assert len(s.calls) == 1


def test_lost_launch_never_relaunched(stack):
    s = stack
    attempts = []

    def start(**kw):
        attempts.append(kw)
        raise TimeoutError()

    s.svc.job_uid = str(uuid4())
    s.svc.launcher = start
    data = upload(s).json()
    assert data["job_run_uid"] is None
    recover(s.svc)
    assert len(attempts) == 1
    assert s.svc.progress(s.svc.principal(USER), data["batch_uid"])["status"] == "launch_unknown"


def test_recovery_after_worker_crash(stack):
    s = stack
    receipt = upload(s).json()
    w = BatchWorker(s.svc, receipt["batch_uid"])
    b = s.svc.store.transact(w.claim)
    w.scope = b["scope"]
    w.epoch = b["details"]["epoch"]
    item = s.svc.store.transact(lambda tx: tx.rows("batch_item", w.scope, parent=w.key)[0])
    _, run, _ = s.svc.store.transact(lambda tx: w.begin(tx, item["uid"]))
    s.svc.store.transact(lambda tx: w.reserve(tx, run["uid"], "d"))
    s.svc.store.transact(lambda tx: tx.change("batch", w.fence(tx), lease_until=0))
    recover(s.svc)
    with pytest.raises(Fault, match="lease_lost"):
        s.svc.store.transact(w.fence)
    assert not s.calls
    assert s.client.get(receipt["status_url"]).json()["error_code"] == "dispatch_unknown"


def test_expiry_tombstones(stack):
    s = stack
    sent = upload(s).json()
    recover(s.svc)

    result = s.client.get(sent["status_url"] + "result/").json()
    citation = result["segments"][0]["fields"]["total"]["citations"][0]["citation_uid"]
    evidence = sent["status_url"] + "evidence/" + citation + "/"
    assert s.client.get(evidence).status_code == 200

    def expire(tx):
        for kind in ("input_copy", "result"):
            row = tx.rows(kind, None)[0]
            tx.change(kind, row, expires=0)

    s.svc.store.transact(expire)
    assert s.client.get(evidence).status_code == 410
    assert s.client.get(sent["status_url"] + "result/").status_code == 410
    assert cleanup(s.svc) == {"deleted": 2, "failed": 0}
    assert cleanup(s.svc)["deleted"] == 0
    assert s.client.get(evidence).status_code == 410
    assert s.client.get(sent["status_url"]).json()["status"] == "expired"
    assert not list((s.root / "vault").iterdir())


def test_manifest_cancel_before_dispatch(stack):
    s = stack
    version = upload(s, extraction=None).json()["version_uid"]
    source = dict(kind="manifest", items=[{"version_uid": version}])
    sent = s.post("batches/", dict(**SPEC, source=source))
    status = sent.json()["status_url"]
    assert s.client.post(status + "cancel/", headers=headers()).status_code == 200
    recover(s.svc)
    assert s.client.get(status).json()["status"] == "cancelled"
    assert not s.calls


class ArtifactSource:
    def __init__(self):
        self.raw = PDF
        self.reads = 0
        self.enabled = True

    def authorize(self, p, key):
        if not self.enabled:
            raise Fault(403, "revoked")

    def read(self, p, key, selector=None):
        self.authorize(p, key)
        self.reads += 1
        return self.raw


def artifact_meta():
    digest = sha256(PDF).hexdigest()
    return dict(
        content_sha256=digest,
        media_type="application/pdf",
        byte_length=len(PDF),
        source_revision="old",
        input=dict(
            kind="artifact", artifact_uid=str(uuid4()), artifact_revision="sha256:" + digest
        ),
    )


def test_snapshot_replay_without_restage_and_revocation(stack):
    s = stack
    artifact = s.svc.artifacts = ArtifactSource()
    body = dict(**artifact_meta(), expected_head_revision=0, extraction=SPEC)

    def submit(key="snapshot"):
        return s.post("documents/" + s.doc + "/versions/", body, **{"Idempotency-Key": key})

    sent = submit()
    assert sent.status_code == 202, sent.text
    artifact.raw = b"changed"
    assert submit().json() == sent.json()
    assert artifact.reads == 1
    assert submit("new").json()["code"] == "input_mismatch"
    recover(s.svc)
    url = sent.headers["location"]
    assert s.client.get(url + "result/").status_code == 200
    artifact.enabled = False
    assert s.client.get(url + "result/").status_code == 403
    assert submit().status_code == 403
    body["input"]["artifact_revision"] = "latest"
    assert submit().status_code == 422
    assert len(s.calls) == 1


def test_manifest_cannot_replace_newer_head(stack):
    s = stack
    s.svc.artifacts = ArtifactSource()
    item = dict(**artifact_meta(), external_key="synthetic")
    spec = dict(**SPEC, source=dict(kind="manifest", items=[item]))
    batch = s.post("batches/", spec)
    assert batch.status_code == 202
    latest = upload(s, rev="newer", extraction=None).json()["version_uid"]
    recover(s.svc)
    head = s.client.get(BASE + "documents/" + s.doc + "/").json()
    assert head["head_revision"] == 1 and head["head_version_uid"] == latest
    assert len(s.calls) == 1
    item["advance_head"] = True
    assert s.post("batches/", spec).status_code == 422


def test_installation_and_owner_fences(stack):
    import time

    s = stack
    one, two = str(uuid4()), str(uuid4())
    grant = dict(**s.access[USER], owner_uid=str(uuid4()), expires_at=time.time() + 1800)
    s.access[USER] = dict(installations={one: grant, two: dict(grant)})
    name = "X-DI-Installation-UID"
    assert s.client.get(BASE + "capabilities/").status_code == 403
    s.client.headers[name] = one
    s.doc = s.post("documents/", dict(external_key="synthetic")).json()["document_uid"]
    sent = upload(s)
    url = sent.headers["location"]
    assert s.client.get(url).status_code == 200
    assert s.client.get(url, headers={name: two}).status_code == 404
    assert s.client.get(url, headers={name: str(uuid4())}).status_code == 403
    grant["owner_uid"] = str(uuid4())
    assert s.client.get(url).status_code == 404
    recover(s.svc)
    assert not s.calls
    grant["expires_at"] = 1
    assert s.client.get(url).status_code == 403


def test_late_cancellation_suppresses_result_and_settles_usage(stack):
    s = stack
    sent = upload(s).json()
    url = sent["status_url"]

    def cancel(*args):
        s.svc.cancel(s.svc.principal(USER), sent["run_uid"], False, "cancel")
        return model_response(*args)

    s.svc.model = cancel
    recover(s.svc)
    assert s.client.get(url).json()["status"] == "cancelled"
    assert s.client.get(url + "result/").status_code == 404
    assert s.client.get(BASE + "operations/summary/").json()["tokens"] == 30
    assert not s.svc.store.transact(lambda tx: tx.rows("result", None))


def test_check_and_preview_revision_conflicts(stack, monkeypatch):
    s = stack
    monkeypatch.setattr(
        "src.document_intelligence.service.catalog_check",
        lambda *a: {"available": True, "provider_call": False},
    )
    check = "provider-bindings/" + s.ids["provider-bindings"] + "/check/"
    assert s.post(check, {}, **{"If-Match": "1"}).status_code == 412
    assert s.post(check, {}, **{"If-Match": "2"}).json()["available"]
    version = upload(s, extraction=None).json()["version_uid"]
    cfg = s.post("policies/", dict(key="preview", config=POLICY)).json()
    path = "policies/" + cfg["uid"] + "/preview/"
    spec = dict(SPEC, policy=cfg["ref"], version_uid=version)
    assert s.post(path, spec, **{"If-Match": "2"}).status_code == 412
    s.access[USER]["roles"].remove("publish")
    assert (
        s.post("policies/" + cfg["uid"] + "/publish/", {}, **{"If-Match": "1"}).status_code == 403
    )
    sent = s.post(path, spec, **{"If-Match": "1"})
    assert sent.status_code == 202 and sent.json()["preview"]
    recover(s.svc)
    assert len(s.calls) == 1
    assert s.client.get(sent.headers["location"] + "result/").status_code == 200


def test_confirmed_throttle_then_success(stack):
    import time

    from mainsequence.client.exceptions import RateLimitError

    s = stack

    def throttle(*args):
        s.calls.append(args[1])
        if len(s.calls) == 1:
            raise RateLimitError(
                "busy", response=SimpleNamespace(status_code=429, headers={"Retry-After": "120"})
            )
        return model_response(*args)

    s.svc.model = throttle
    sent = upload(s).json()
    recover(s.svc)
    assert s.client.get(sent["status_url"]).json()["status"] == "retry_wait"

    def due(tx):
        run = tx.rows("extraction", None)[0]
        assert run["details"]["due"] >= time.time() + 110
        tx.change("extraction", run, due=0)
        tx.change("batch", tx.rows("batch", None)[0], due=0)

    s.svc.store.transact(due)
    recover(s.svc)
    assert len(set(s.calls)) == 2
    assert s.client.get(sent["status_url"]).json()["status"] == "completed"
    assert s.client.get(BASE + "operations/summary/").json()["unresolved"] == 0


def test_scanned_german_review_evidence(stack):
    s = stack
    fields = ["issue_date", "total"]

    def publish(path, key, data):
        r = s.post(path + "/", dict(key=key, config=data)).json()
        assert s.post(path + "/" + r["uid"] + "/publish/", {}, **{"If-Match": "1"}).is_success
        return r["ref"]

    profile = publish("profiles", "rechnung", dict(template="purchase", fields=fields))
    policy = publish("policies", "austria", dict(POLICY, profiles=[profile], number_format="de"))
    spec = dict(SPEC, policy=policy, profile=profile, fields=fields)
    buf = io.BytesIO()
    from PIL import ImageDraw

    im = Image.new("RGB", (400, 200), "white")
    ImageDraw.Draw(im).text((40, 32), "Rechnung 03.02.2026\nSumme 1.234,56 EUR", fill="black")
    im.save(buf, "PNG")

    def model(*args):
        s.calls.append(args[1])
        reply = model_response(*args)
        segment = reply.output["content"]["segments"][0]
        segment["evidence"] = dict(page=1, quote="Rechnung", bbox=[0.05, 0.1, 0.7, 0.21])
        segment["fields"] = [
            dict(name=n, value=v, page=1, quote=q, bbox=box)
            for n, v, q, box in (
                ("total", "1234.56", "Summe 1.234,56 EUR", [0.05, 0.21, 0.7, 0.38]),
                ("issue_date", "2026-02-03", "Rechnung 03.02.2026", [0.05, 0.1, 0.7, 0.21]),
            )
        ]
        return reply

    s.svc.model = model
    sent = upload(s, extraction=spec, data=buf.getvalue(), media="image/png")
    recover(s.svc)
    url = sent.headers["location"]
    status = s.client.get(url).json()
    assert status["status"] == "needs_review" and status["warning_codes"] == ["visual_review"]
    payload = s.client.get(url + "result/").json()
    fact = payload["segments"][0]["fields"]["total"]
    assert fact["value"] == "1234.56"
    key = fact["citations"][0]["citation_uid"]
    assert s.client.get(url + "evidence/" + key + "/").headers["content-type"] == "image/png"
    payload["provenance"]["pages"][0]["render"]["digest"] = "changed"
    from src.document_intelligence.engine import replay_evidence

    with pytest.raises(Fault, match="render_changed"):
        replay_evidence(buf.getvalue(), payload, key)
    assert len(s.calls) == 1
    assert b"1234.56" not in (s.root / "local.db").read_bytes()


def test_no_localized_guessing():
    from src.document_intelligence.engine import validate_date, validate_number
    from src.document_intelligence.purchase import ReviewRequired

    validate_number("-1234.50", "Summe -1.234,50 EUR", "de")
    with pytest.raises(ReviewRequired):
        validate_number("1234.50", "Summe 1.234,50 EUR", "en")
    with pytest.raises(ReviewRequired):
        validate_number("1234.50", "Summe -1.234,50 EUR", "de")
    with pytest.raises(ReviewRequired):
        validate_date("2026-02-03", "03/02/26", "de")


def test_batch_reuses_exact_result_and_preserves_history(stack):
    s = stack
    sent = upload(s).json()
    recover(s.svc)
    selector = dict(kind="manifest", items=[dict(version_uid=sent["version_uid"])])
    receipt = s.post("batches/", dict(SPEC, source=selector)).json()
    recover(s.svc)
    (result,) = s.client.get(receipt["results_url"]).json()["items"]
    assert result["reused"] and result["run_uid"] == sent["run_uid"]
    assert len(s.calls) == 1
    s.post("batches/", dict(SPEC, source=selector, fields=["total"]))
    recover(s.svc)
    assert len(s.calls) == 2


def test_reconcile_lost_job_uid(stack, monkeypatch):
    s = stack
    s.svc.job_uid = str(uuid4())

    def start(**kwargs):
        raise TimeoutError()

    s.svc.launcher = start
    sent = upload(s).json()
    key = sent["batch_uid"]
    b = s.svc.store.transact(
        lambda tx: tx.change("batch", tx.get("batch", None, key), lease_until=0)
    )
    token = b["details"]["launch"]
    run = SimpleNamespace(
        job_uid=s.svc.job_uid,
        uid=str(uuid4()),
        organization_environment_uid=ENV,
        command_args=["--batch-uid", key, "--launch-uid", token],
        execution_end=None,
    )
    monkeypatch.setattr(
        "src.document_intelligence.maintenance.JobRun.iter_filter", lambda **kw: iter([run])
    )
    recover(s.svc)
    assert s.client.get(BASE + "batches/" + key + "/").json()["job_run_uid"] == run.uid
    BatchWorker(s.svc, key, token, run.uid).execute()
    assert len(s.calls) == 1


def text_pdf(pages):
    from reportlab.pdfgen.canvas import Canvas

    buf = io.BytesIO()
    canvas = Canvas(buf, invariant=True)
    for page in pages:
        for i, line in enumerate(page):
            canvas.drawString(40, 710 - 24 * i, line)
        canvas.showPage()
    canvas.save()
    return buf.getvalue()


def fact(name, value, quote, page):
    return dict(name=name, value=value, quote=quote, page=page, bbox=[])


def part(start, end, kind, quote, fields, lines=None):
    return dict(
        first_page=start,
        last_page=end,
        classification=kind,
        evidence=dict(page=start, quote=quote, bbox=[]),
        fields=fields,
        line_items=lines or [],
    )


def reply_with(stack, segments):
    def invoke(*args):
        stack.calls.append(args[1])
        reply = model_response(*args)
        reply.output["content"]["segments"] = segments
        return reply

    stack.svc.model = invoke


def test_mixed_purchase_segments_and_repeated_lines(stack):
    s = stack
    raw = text_pdf(
        [
            ["Supplier invoice", "Invoice number: A-87"],
            ["Row 1 Lights 9.00", "Row 2 Lights 9.00", "Total: 18.00"],
            ["Purchase receipt", "Total: 4.00"],
        ]
    )
    fields = ["document_number", "total", "line_items.description", "line_items.total"]
    lines = [
        [fact("description", "Lights", q, 2), fact("total", "9.00", q, 2)]
        for q in ["Row 1 Lights 9.00", "Row 2 Lights 9.00"]
    ]
    reply_with(
        s,
        [
            part(
                1,
                2,
                "supplier_invoice",
                "Supplier invoice",
                [
                    fact("document_number", "A-87", "Invoice number: A-87", 1),
                    fact("total", "18.00", "Total: 18.00", 2),
                ],
                lines,
            ),
            part(
                3,
                3,
                "purchase_receipt",
                "Purchase receipt",
                [fact("total", "4.00", "Total: 4.00", 3)],
            ),
        ],
    )
    url = upload(s, key="mixed", data=raw, extraction=dict(SPEC, fields=fields)).headers["location"]
    assert (
        upload(s, key="mixed", data=raw, extraction=dict(SPEC, fields=fields)).headers["location"]
        == url
    )
    recover(s.svc)
    one, two = s.client.get(url + "result/").json()["segments"]
    assert one["pages"] == [1, 2] and two["pages"] == [3] and len(one["line_items"]) == 2
    assert (
        "document_number" not in two["fields"]
        and "missing_document_number" not in two["warning_codes"]
    )
    assert one["line_items"][0]["total"]["citations"] != one["line_items"][1]["total"]["citations"]
    c = one["fields"]["total"]["citations"][0]
    assert s.client.get(url + "evidence/" + c["citation_uid"] + "/").text == "Total: 18.00"
    assert len(s.calls) == 1


def test_independent_inspection_profile(stack):
    s = stack
    fields = ["equipment_id", "inspection_date"]

    def publish(path, key, data):
        r = s.post(path + "/", dict(key=key, config=data)).json()
        assert s.post(path + "/" + r["uid"] + "/publish/", {}, **{"If-Match": "1"}).is_success
        return r["ref"]

    profile = publish("profiles", "inspection", dict(template="inspection", fields=fields))
    policy = publish("policies", "maintenance", dict(POLICY, profiles=[profile]))
    raw = text_pdf([["Inspection report", "ID: ST-026", "Inspected 2026-12-29"]])
    reply_with(
        s,
        [
            part(
                1,
                1,
                "inspection",
                "Inspection report",
                [
                    fact("equipment_id", "ST-026", "ID: ST-026", 1),
                    fact("inspection_date", "2026-12-29", "Inspected 2026-12-29", 1),
                ],
            )
        ],
    )
    sent = upload(s, data=raw, extraction=dict(SPEC, profile=profile, policy=policy, fields=fields))
    recover(s.svc)
    assert s.client.get(sent.headers["location"]).json()["status"] == "completed"
    payload = s.client.get(sent.headers["location"] + "result/").json()
    assert payload["segments"][0]["fields"]["equipment_id"]["value"] == "ST-026"


def test_invalid_inputs_and_sanitized_errors(stack):
    s = stack
    sent = upload(s, data=b"%PDF-1.6\ninvalid")
    assert sent.status_code == 422
    for extra in (
        dict(url="http://example.invalid"),
        dict(prompt="sensitive"),
        dict(input={"kind": "upload", "key": "sensitive"}),
    ):
        bad = s.post("documents/" + s.doc + "/versions/", extra)
        assert bad.status_code == 422 and "sensitive" not in bad.text
    assert (
        s.post(
            "batches/",
            dict(
                SPEC,
                source={"kind": "artifact_prefix", "prefix": "../", "bucket_uid": str(uuid4())},
            ),
        ).status_code
        == 422
    )
    assert not s.calls


def test_revoked_after_provider_call(stack):
    s = stack
    s.svc.artifacts = ArtifactSource()
    sent = s.post(
        "documents/" + s.doc + "/versions/",
        dict(**artifact_meta(), expected_head_revision=0, extraction=SPEC),
    )

    def revoke(*args):
        s.svc.artifacts.enabled = False
        return model_response(*args)

    s.svc.model = revoke
    recover(s.svc)
    status = s.client.get(sent.headers["location"]).json()
    assert not status["result_available"] and status["error_code"] == "revoked"
    assert not s.svc.store.transact(lambda tx: tx.rows("result", None))


def test_pinned_workload_history_only_readback(stack):
    import time

    s = stack
    s.access[USER].update(
        installation_uid=str(uuid4()),
        owner_uid=str(uuid4()),
        expires_at=time.time() + 1800,
        roles=["submit", "read", "evidence"],
    )
    doc = s.post("documents/", dict(external_key=str(uuid4()))).json()
    s.doc = doc["document_uid"]
    revision = str(uuid4())
    sent = upload(s, rev=revision, key="history", advance_head=False)
    assert sent.status_code == 202, sent.text
    request = sent.json()
    base = BASE + "documents/" + s.doc + "/"
    history = s.client.get(base + "versions/", params={"source_revision": revision}).json()
    (row,) = history["items"]
    assert row["implicit_run_uid"] == request["run_uid"]
    assert row["content_sha256"] == sha256(PDF).hexdigest()
    assert s.client.get(base + "versions/" + request["version_uid"] + "/").json() == row
    assert s.client.get(base).json() == doc and doc["head_revision"] == 0
    assert s.client.get(base, headers={"X-DI-Installation-UID": str(uuid4())}).status_code == 403
    recover(s.svc)
    assert s.client.get(request["status_url"] + "result/").status_code == 200
    assert len(s.calls) == 1


def test_poll_by_recorded_uid_never_reexecutes(stack, monkeypatch):
    s = stack
    saved = []

    def waiting(*args):
        reply = model_response(*args)
        saved.append(reply)
        return SimpleNamespace(status="admitted", request_uid=reply.request_uid, usage={})

    s.svc.model = waiting
    sent = upload(s).json()
    recover(s.svc)
    assert s.client.get(sent["status_url"]).json()["status"] == "waiting_provider"

    def due(tx):
        for kind in ("batch", "extraction"):
            tx.change(kind, tx.rows(kind, None)[0], due=0)

    def poll(client, uid):
        assert uid == saved[0].request_uid
        return saved[0]

    monkeypatch.setattr("src.document_intelligence.worker.InferenceClient.request", poll)
    s.svc.store.transact(due)
    recover(s.svc)
    assert len(saved) == 1
    assert s.client.get(sent["status_url"]).json()["status"] == "completed"
    assert s.client.get(BASE + "operations/summary/").json()["unresolved"] == 0


def test_cleanup_retries_private_deletion(stack, monkeypatch):
    s = stack
    sent = upload(s).json()
    recover(s.svc)
    s.svc.store.transact(lambda tx: tx.change("result", tx.rows("result", None)[0], expires=0))

    def unavailable(key):
        raise OSError("private object unavailable")

    with monkeypatch.context() as m:
        m.setattr(s.svc.vault, "delete", unavailable)
        assert cleanup(s.svc)["failed"] == 1
    assert s.client.get(sent["status_url"] + "result/").status_code == 410
    assert s.client.get(BASE + "operations/summary/").json()["failed_cleanup"] == 1
    assert cleanup(s.svc) == {"deleted": 1, "failed": 0}


def test_quota_is_reserved_across_batch_workers(stack):
    s = stack
    draft = s.post("policies/", dict(key="limited", config=dict(POLICY, calls_per_day=1))).json()
    assert s.post("policies/" + draft["uid"] + "/publish/", {}, **{"If-Match": "1"}).is_success
    versions = [
        upload(s, rev=str(i + 1), head=i, extraction=None).json()["version_uid"] for i in range(2)
    ]
    spec = dict(
        SPEC,
        policy=draft["ref"],
        source={"kind": "manifest", "items": [{"version_uid": v} for v in versions]},
    )
    sent = s.post("batches/", spec).json()
    recover(s.svc)
    assert len(s.calls) == 1
    assert s.client.get(sent["status_url"]).json()["counts"] == {"completed": 1, "failed": 1}
    items = s.client.get(sent["status_url"] + "items/?state=failed").json()["items"]
    assert items[0]["error_code"] == "daily_quota"


def test_reject_image_policy_over_eight_pages(stack):
    s = stack
    binding = s.post(
        "provider-bindings/", dict(key="images", config=dict(BIND, mode="page_images"))
    ).json()
    assert s.post(
        "provider-bindings/" + binding["uid"] + "/publish/", {}, **{"If-Match": "1"}
    ).is_success
    draft = s.post(
        "policies/", dict(key="raster", config=dict(POLICY, binding=binding["ref"]))
    ).json()
    assert s.post("policies/" + draft["uid"] + "/publish/", {}, **{"If-Match": "1"}).is_success
    sent = upload(s, extraction=dict(SPEC, policy=draft["ref"]))
    assert sent.status_code == 422 and sent.json()["code"] == "image_limit"
    assert not s.svc.store.transact(lambda tx: tx.rows("document_version", None))
    assert not s.calls


def test_image_only_native_pdf_never_sends_rendered_pages(stack):
    from PIL import ImageDraw

    s = stack
    page = Image.new("RGB", (400, 320), "white")
    ImageDraw.Draw(page).multiline_text(
        (48, 36),
        "Supplier invoice\nInvoice number: AFS-008461\nCurrency: USD\nTotal: 907.20",
        fill="black",
    )
    buf = io.BytesIO()
    page.save(buf, format="PDF")

    def model(*args):
        reply = model_response(*args)
        segment = reply.output["content"]["segments"][0]
        segment["last_page"] = 1
        for offset, f in enumerate([segment["evidence"], *segment["fields"]]):
            f.update(page=1, bbox=[0.08, 0.1 + 0.045 * offset, 0.65, 0.16 + 0.045 * offset])
        s.calls.append(reply.input["messages"][0]["content"])
        return reply

    s.svc.model = model
    sent = upload(s, data=buf.getvalue())
    url = sent.headers["location"]
    recover(s.svc)
    assert s.client.get(url).json()["status"] == "needs_review"
    record = s.client.get(url + "result/").json()
    assert record["warning_codes"] == ["visual_review"]
    crop = record["segments"][0]["fields"]["total"]["citations"][0]
    assert s.client.get(url + "evidence/" + crop["citation_uid"] + "/").content.startswith(
        b"\x89PNG"
    )
    assert len(s.calls) == 1 and len(s.calls[0]) == 1 and s.calls[0][0]["type"] == "document"


def test_ordered_image_pdf_is_one_completion(stack):
    s = stack
    binding = s.post(
        "provider-bindings/", dict(key="images", config=dict(BIND, mode="page_images"))
    ).json()
    assert s.post(
        "provider-bindings/" + binding["uid"] + "/publish/", {}, **{"If-Match": "1"}
    ).is_success
    policy = s.post(
        "policies/", dict(key="render", config=dict(POLICY, binding=binding["ref"]))
    ).json()
    assert s.post("policies/" + policy["uid"] + "/publish/", {}, **{"If-Match": "1"}).is_success
    raw = text_pdf(
        [["Supplier invoice", "Invoice number: AFS-008461"], ["Currency: USD", "Total: 907.20"]]
    )

    def model(*args):
        reply = model_response(*args)
        segment = reply.output["content"]["segments"][0]
        segment["last_page"] = 2
        for f in segment["fields"][1:]:
            f["page"] = 2
        s.calls.append(reply.input["messages"][0]["content"])
        return reply

    s.svc.model = model
    sent = upload(s, data=raw, extraction=dict(SPEC, policy=policy["ref"]))
    recover(s.svc)
    result = s.client.get(sent.headers["location"] + "result/").json()
    assert result["warning_codes"] == ["visual_review"]
    first, last = result["provenance"]["pages"]
    assert first["image_sha256"] != last["image_sha256"]
    assert len(s.calls) == 1 and [p["type"] for p in s.calls[0]] == ["image", "image"]
    assert [p["sha256"] for p in s.calls[0]] == [first["image_sha256"], last["image_sha256"]]


def test_recorded_history_cleanup_requires_explicit_published_ttl(stack, monkeypatch):
    s = stack
    sent = upload(s)
    assert sent.is_success
    policy = s.post(
        "policies/", dict(key="short", config=dict(POLICY, inference_content_ttl=90))
    ).json()
    assert s.post("policies/" + policy["uid"] + "/publish/", {}, **{"If-Match": "1"}).is_success
    second = upload(s, rev="rev-2", head=1, extraction=dict(SPEC, policy=policy["ref"]))
    recover(s.svc)
    conversation = s.client.get(second.headers["location"] + "result/").json()["provenance"][
        "conversation_uid"
    ]
    deleted = []

    def remove(client, uid):
        deleted.append(uid)
        return {"deleted": True}

    monkeypatch.setattr(
        "src.document_intelligence.maintenance.InferenceClient.delete_content", remove
    )
    cleanup(s.svc)
    assert not deleted

    def age(tx):
        (eligible,) = [a for a in tx.rows("attempt", None) if a["details"].get("history_expires")]
        tx.change("attempt", eligible, history_expires=1)

    s.svc.store.transact(age)
    cleanup(s.svc)
    cleanup(s.svc)
    assert deleted == [conversation]
    assert s.client.get(second.headers["location"] + "result/").is_success


def test_grant_can_restrict_dispatch_to_specific_policy(stack):
    s = stack
    s.access[USER]["policies"] = [SPEC["policy"]]
    sent = upload(s)
    s.access[USER]["policies"] = []
    assert not s.client.get(BASE + "capabilities/").json()["policies"]
    assert upload(s, rev="rev-2", head=1).status_code == 403
    recover(s.svc)
    assert s.client.get(sent.headers["location"]).json()["status"] == "cancelled"
    assert not s.calls


def test_unset_optional_history_retention_keeps_prior_receipt_digest():
    from src.document_intelligence.contracts import Draft

    config = Draft.model_validate(dict(key="sample", config=POLICY)).data()
    assert "inference_content_ttl" not in config["config"]
    explicit = Draft.model_validate(
        dict(key="sample", config=dict(POLICY, inference_content_ttl=None))
    )
    assert explicit.data() == config


def test_interrupted_folder_keeps_successes_and_reports_partial_coverage(stack):
    s = stack
    available, revoked = str(uuid4()), str(uuid4())

    class Interrupted(ArtifactSource):
        def allowed(self, *args):
            pass

        def browse(self, *args):
            yield available
            yield revoked
            raise TimeoutError()

        def authorize(self, p, key):
            if key == revoked:
                raise Fault(403, "revoked")

    s.svc.artifacts = Interrupted()
    data = dict(
        **SPEC, source=dict(kind="artifact_prefix", prefix="incoming/", bucket_uid=str(uuid4()))
    )
    receipt = s.post("batches/", data).json()
    recover(s.svc)
    path = receipt["status_url"]
    progress = s.client.get(path).json()
    assert progress["status"] == progress["coverage"] == "partial"
    assert progress["counts"] == {"completed": 1, "failed": 1}
    assert progress["total"] == progress["finished"] == 2
    (failed,) = s.client.get(path + "items/?state=failed").json()["items"]
    assert failed["error_code"] == "revoked" and not failed["result_url"]
    (published,) = s.client.get(receipt["results_url"]).json()["items"]
    assert s.client.get(published["result_url"]).status_code == 200
    assert s.client.get(receipt["results_url"], headers=headers(user=OTHER)).status_code == 404
    assert len(s.calls) == 1


def test_one_pdf_hosted_call_budget(stack, monkeypatch):
    s = stack
    artifact, remote = str(uuid4()), str(uuid4())
    launches = []
    s.svc.artifacts = SimpleNamespace(
        allowed=lambda *a: None,
        authorize=lambda *a: None,
        browse=lambda *a: [artifact],
        read=lambda *a: PDF,
    )

    def launch(**kw):
        launches.append(kw["command_args"])
        return dict(job_run_uid=remote)

    s.svc.job_uid = str(uuid4())
    s.svc.launcher = launch
    body = dict(
        SPEC,
        source=dict(
            kind="artifact_prefix", prefix="incoming/", recursive=False, bucket_uid=str(uuid4())
        ),
    )
    # Count the same outer operations as execute_operation and execute_transaction.
    calls = []

    def count(method):
        original = getattr(s.svc.store, method)

        def counted(*args, **kwargs):
            calls.append(method)
            return original(*args, **kwargs)

        monkeypatch.setattr(s.svc.store, method, counted)

    count("read")
    count("write")

    def submit():
        response = s.post("batches/", body, **{"Idempotency-Key": "performance"})
        assert response.status_code == 202, response.text
        return response.json()

    receipt = submit()
    assert receipt["job_run_uid"] == remote
    assert calls == ["read", "write", "read", "write"]
    calls.clear()
    assert submit() == receipt
    assert calls == ["read", "read"] and len(launches) == 1
    calls.clear()
    result = BatchWorker(s.svc, receipt["batch_uid"], launches[0][-1], remote).execute()
    assert result["status"] == "completed" and len(s.calls) == 1
    assert len(calls) <= 15, calls
    calls.clear()
    assert s.client.get(receipt["status_url"]).json()["finished"] == 1
    (record,) = s.client.get(receipt["results_url"]).json()["items"]
    assert calls == ["read", "read"]
    calls.clear()
    payload = s.client.get(record["result_url"]).json()
    assert len(calls) <= 3
    calls.clear()
    cid = payload["segments"][0]["fields"]["total"]["citations"][0]["citation_uid"]
    url = BASE + "extractions/" + record["run_uid"] + "/evidence/" + cid + "/"
    assert s.client.get(url).text == "Total: 907.20"
    assert len(calls) <= 3 and len(s.calls) == 1


def test_stale_admission_rechecks_policy_without_restaging(stack, monkeypatch):
    s = stack
    version = upload(s).json()["version_uid"]
    staged = []
    original = s.svc.vault.put

    def stage(data):
        staged.append(original(data))

        def revoke(tx):
            policy = tx.get("policy_revision", None, s.ids["policies"])
            tx.change("policy_revision", policy, state="revoked")

        s.svc.store.transact(revoke)
        return staged[0]

    monkeypatch.setattr(s.svc.vault, "put", stage)
    body = dict(SPEC, source=dict(kind="manifest", items=[dict(version_uid=version)]))
    response = s.post("batches/", body)
    assert response.status_code == 409 and len(staged) == 1
    assert len(s.svc.store.transact(lambda tx: tx.rows("batch", None))) == 1


def test_selected_model_schema_and_legacy_request():
    from src.document_intelligence.engine import Reply, prepare, selected_schema, selections

    version = dict(media_type="application/pdf", page_count=9, byte_length=len(PDF))
    cfg = dict(
        binding=BIND,
        policy=dict(POLICY, max_bytes=len(PDF), max_pages=9, number_format="en"),
        fields=SPEC["fields"],
        profile=PROFILE,
    )
    old, _ = prepare(PDF, version, cfg)
    assert old["response_schema"] == Reply.model_json_schema()
    assert "Keep line items in order" in old["messages"][0]["content"]
    new, _ = prepare(PDF, version, dict(cfg, task_version="document@2"))
    defs = new["response_schema"]["$defs"]
    part = defs["Part"]
    assert "line_items" not in part["properties"] and "line_items" not in part["required"]
    assert "Keep line items in order" not in new["messages"][0]["content"]
    assert defs["HeaderValue"]["properties"]["name"]["enum"] == SPEC["fields"]
    mixed = selected_schema(selections(["total", "line_items.total", "line_items.description"]))[
        "$defs"
    ]
    assert mixed["HeaderValue"]["properties"]["name"]["enum"] == ["total"]
    assert mixed["LineValue"]["properties"]["name"]["enum"] == ["total", "description"]
    assert (
        mixed["Part"]["properties"]["line_items"]["items"]["items"]["$ref"] == "#/$defs/LineValue"
    )
    lines = selected_schema(selections(["line_items.total"]))["$defs"]["Part"]
    assert "fields" not in lines["properties"] and "fields" not in lines["required"]


@pytest.mark.parametrize("extra_lines", [False, True])
def test_header_only_preserves_validation_of_unsolicited_lines(stack, extra_lines):
    s = stack

    def model(*args):
        s.calls.append(args[1])
        reply = model_response(*args)
        segment = reply.output["content"]["segments"][0]
        if extra_lines:
            segment["line_items"] = [
                [
                    dict(
                        name="Service charge",
                        value="120.00",
                        quote="Service charge: 120.00",
                        page=2,
                        bbox=[],
                    )
                ]
            ]
        else:
            del segment["line_items"]
        return reply

    s.svc.model = model
    receipt = upload(s).json()
    recover(s.svc)
    r = s.client.get(receipt["status_url"]).json()
    assert len(s.calls) == 1
    if extra_lines:
        assert r["status"] == "needs_review" and r["error_code"] == "field_invalid"
        assert not r["result_available"]
    else:
        assert r["status"] == "completed"
        payload = s.client.get(receipt["status_url"] + "result/").json()
        assert payload["provenance"]["task_version"] == "document@2"
        assert payload["segments"][0]["line_items"] == []
