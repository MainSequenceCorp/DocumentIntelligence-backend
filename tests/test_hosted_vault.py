from contextlib import nullcontext
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest
from cryptography.exceptions import InvalidTag
from fastapi.testclient import TestClient

from api.app.main import build_app, configured, verified_subject
from src.document_intelligence import hosted_vault as hosted
from src.document_intelligence.store import Fault


@pytest.fixture
def vault(monkeypatch):
    cfg = {
        key: str(uuid4())
        for key in (
            "DI_ORGANIZATION_UID",
            "DI_ENVIRONMENT_UID",
            "DI_EXTRACT_USER_UID",
            "DI_CLEANUP_USER_UID",
            "DI_VAULT_BUCKET_UID",
        )
    }
    cfg.update(DI_PRIVATE_BUCKET="private", DI_ARTIFACT_HOSTS="objects.invalid")
    monkeypatch.setattr(hosted.MainSequenceClient, "default", lambda: None)
    return hosted.ArtifactVault(cfg, b"x" * 32)


def test_ciphertext_and_binding(vault, monkeypatch):
    item = dict(
        uid=str(uuid4()),
        organization_environment_uid=vault.env,
        bucket_uid=vault.bucket,
        content="https://objects.invalid/file",
    )
    saved = {}
    paths = []

    def request(method, path, **kwargs):
        paths.append(path)
        if path.startswith("buckets/"):
            return dict(name=vault.name, organization_environment_uid=vault.env)
        if path == "artifacts/upload-address/":
            return dict(method="PUT", url=item["content"], headers={}, upload_uid=str(uuid4()))
        if path == "artifacts/":
            item.update(name=kwargs["json"]["name"])
        return item

    def put(url, **kwargs):
        assert url == item["content"] and not kwargs["allow_redirects"]
        saved.update(data=kwargs["data"])
        return nullcontext(SimpleNamespace(status_code=201))

    vault.client = SimpleNamespace(request=request)
    monkeypatch.setattr(hosted.requests, "put", put)
    monkeypatch.setattr(hosted, "download", lambda *a: saved["data"])
    content = b"test source text"
    ref, digest = vault.put_verified(content)
    assert digest == sha256(content).hexdigest()
    assert paths == [f"buckets/{vault.bucket}/", "artifacts/upload-address/", "artifacts/"]
    monkeypatch.setattr(hosted, "download", lambda *a: saved["data"][:-1])
    with pytest.raises(InvalidTag):
        vault.put_verified(content)
    monkeypatch.setattr(hosted, "download", lambda *a: saved["data"])
    ref = vault.put(content)
    assert content not in saved["data"] and vault.get(ref) == content
    item.update(name=vault.prefix + str(uuid4()))
    with pytest.raises(InvalidTag):
        vault.get(ref)
    item.update(bucket_uid=str(uuid4()))
    with pytest.raises(Fault, match="vault_mismatch"):
        vault.delete(ref)


def test_internal_operations_require_exact_workload(vault):
    app = build_app()
    app.dependency_overrides[configured] = lambda: SimpleNamespace(vault=vault)
    subject = str(uuid4())
    app.dependency_overrides[verified_subject] = lambda: subject
    ref = str(uuid4())
    vault.put = lambda data: ref
    vault.put_verified = lambda data: (ref, sha256(data).hexdigest())
    vault.get = lambda key: b"private"
    vault.page = lambda number: dict(items=[], more=False)
    vault.delete = lambda key: None
    with TestClient(app) as http:
        path = hosted.INTERNAL
        assert path not in app.openapi()["paths"]
        obj = path + ref + "/"
        for subject in (
            subject,
            vault.worker + "/" + str(uuid4()),
            vault.cleaner + "/" + str(uuid4()),
        ):
            assert http.get(obj).status_code == 403
            assert http.post(path, content=b"test").status_code == 403
            assert http.delete(obj).status_code == 403
        subject = vault.worker
        assert http.post(path, content=b"test").json()["ref"] == ref
        assert http.post(path + "?verify=true", content=b"test").json() == {
            "ref": ref,
            "sha256": sha256(b"test").hexdigest(),
        }
        result = http.get(obj)
        assert result.content == b"private" and "no-store" in result.headers["cache-control"]
        assert http.get(path, params={"page": 1}).status_code == 403
        subject = vault.cleaner
        assert http.get(obj).status_code == 403
        assert http.get(path, params={"page": 1}).status_code == 200
        assert http.delete(obj).status_code == 200


def test_cleanup_inventory_preserves_opaque_key_and_legacy_pairs(vault, monkeypatch):
    key, ref = str(uuid4()), str(uuid4())
    record = dict(uid=ref, name=vault.prefix + key, creation_date="2026-01-01T00:00:00+00:00")
    monkeypatch.setattr(
        vault, "_browse", lambda n: dict(files=[record], pagination=dict(has_next=False))
    )
    page = vault.page(1)
    assert page["items"] == [(ref, 1767225600)]
    assert page["object_keys"] == {ref: key}
    worker = object.__new__(hosted.WorkerVault)
    worker.request = lambda *a, **kw: SimpleNamespace(json=lambda: page)
    assert list(worker.objects()) == [(ref, 1767225600, key)]
    del page["object_keys"]
    assert list(worker.objects()) == [(ref, 1767225600, None)]
    record["name"] = "elsewhere/" + key
    with pytest.raises(Fault, match="vault_mismatch"):
        vault.page(1)


def test_recover_result_by_exact_vault_name(vault, monkeypatch):
    key, ref, other = (str(uuid4()) for _ in range(3))
    name = vault.prefix + key
    content = b'{"value":"kept private"}'
    saved = {}
    item = dict(
        uid=ref,
        name=name,
        bucket_uid=vault.bucket,
        organization_environment_uid=vault.env,
        content="https://objects.invalid/secret",
    )

    def request(method, path, **kwargs):
        if path.endswith("browse/"):
            page = kwargs["params"]["page"]
            return dict(
                bucket_uid=vault.bucket,
                current_prefix=vault.prefix,
                files=[dict(name=name, uid=ref)]
                if page == 2
                else [dict(name=name + "-copy", uid=other)],
                pagination=dict(has_next=page == 1),
            )
        if path.startswith("buckets/"):
            return dict(name=vault.name, organization_environment_uid=vault.env)
        if path == "artifacts/upload-address/":
            assert kwargs["json"]["name"] == name
            return dict(method="PUT", url=item["content"], headers={}, upload_uid=str(uuid4()))
        assert path in ("artifacts/", f"artifacts/{ref}/")
        return item

    def put(url, **options):
        saved["sealed"] = options["data"]
        return nullcontext(SimpleNamespace(status_code=201))

    vault.client = SimpleNamespace(request=request)
    monkeypatch.setattr(hosted.requests, "put", put)
    monkeypatch.setattr(hosted, "download", lambda *args: saved["sealed"])
    app = build_app()
    app.dependency_overrides[configured] = lambda: SimpleNamespace(vault=vault)
    subject = vault.worker
    app.dependency_overrides[verified_subject] = lambda: subject
    with TestClient(app) as http:

        def send(method, path, **options):
            return http.request(
                method, path, params=options.get("params"), content=options.get("data")
            )

        monkeypatch.setattr(
            hosted.ResourceRelease, "by_uid", lambda uid: SimpleNamespace(request=send)
        )
        worker = hosted.WorkerVault(str(uuid4()))
        assert worker.put_verified(content, result_key=key) == (ref, sha256(content).hexdigest())
        assert content not in saved["sealed"]
        assert worker.find_result(key) == (ref, content)
        assert worker.find_result(other) is None
        saved["sealed"] = saved["sealed"][:-1]
        with pytest.raises(Fault, match="result_mismatch"):
            worker.find_result(key)
        subject = vault.cleaner
        assert http.get(hosted.INTERNAL + f"results/{key}/").status_code == 403
        item["name"] = vault.prefix + other
        with pytest.raises(Fault, match="vault_mismatch"):
            vault.find_result(key)


@pytest.mark.parametrize(
    "error,reason",
    [
        (hosted.requests.ConnectTimeout, "connect_timeout"),
        (hosted.requests.ReadTimeout, "read_timeout"),
        (hosted.requests.exceptions.SSLError, "tls_failed"),
        (hosted.requests.ConnectionError, "connection_failed"),
    ],
)
def test_storage_error_excludes_signed_url(error, reason):
    with pytest.raises(Fault) as exception:
        with hosted.storage_transport("upload"):
            raise error("https://objects.invalid/?sensitive")
    assert str(exception.value) == "storage_upload_" + reason
    assert exception.value.__suppress_context__


def test_runtime_probe_deletes_its_blank_pdf(tmp_path):
    from jobs.extract_batch import check_runtime
    from src.document_intelligence.storage import LocalVault

    vault = LocalVault(tmp_path / "vault")
    check_runtime(vault)
    assert list(vault.objects()) == []


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_worker_waits_for_cold_api_before_transfer(monkeypatch, method):
    calls = []

    def request(verb, url, **options):
        calls.append((verb, url, options))
        return SimpleNamespace(status_code=200)

    api = SimpleNamespace(request=request)
    monkeypatch.setattr(hosted.ResourceRelease, "by_uid", lambda uid: api)
    hosted.WorkerVault(str(uuid4())).request(method, "")
    ((verb, url, options),) = calls
    assert verb == method and url == hosted.INTERNAL
    assert options["ready_timeout"] == 300
    assert options["timeout"] == (10, 90)
    assert options["idempotent"] is (method == "GET")
    assert not options["allow_redirects"]


@pytest.mark.parametrize("legacy", [True, False])
def test_worker_verified_put(monkeypatch, legacy):
    ref = str(uuid4())
    data = b"fixture"
    digest = sha256(data).hexdigest()
    requests = []

    def send(method, path, **options):
        requests.append(method)
        if method == "POST":
            assert options["params"] == {"verify": "true"}
            payload = dict(ref=ref) if legacy else dict(ref=ref, sha256=digest)
            return SimpleNamespace(status_code=200, json=lambda: payload)
        assert method == "GET" and path.endswith(ref + "/")
        return SimpleNamespace(status_code=200, content=data)

    monkeypatch.setattr(hosted.ResourceRelease, "by_uid", lambda uid: SimpleNamespace(request=send))
    assert hosted.WorkerVault(str(uuid4())).put_verified(data) == (ref, digest)
    assert requests == (["POST", "GET"] if legacy else ["POST"])
