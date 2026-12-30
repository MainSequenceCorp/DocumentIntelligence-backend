"""Exercise the platform wire format offline with the installed SDK compiler."""

from functools import partial
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from metatables.migrations import alembic_config_for_provider

from src.document_intelligence import store
from src.document_intelligence.access import authorize
from src.document_intelligence.migrations import migration
from src.document_intelligence.schema_v1 import GUARD, GUARD_ID, MODELS
from src.document_intelligence.storage import Artifacts


def test_migration_and_guarded_sdk_transactions(tmp_path, monkeypatch):
    database = "sqlite:///" + str(tmp_path / "migrated.db")
    config = alembic_config_for_provider(migration, sqlalchemy_url=database)
    assert ScriptDirectory.from_config(config).get_heads() == ["0001"]
    command.upgrade(config, "head")
    command.upgrade(config, "head")
    engine = sa.create_engine(database)
    source = str(uuid4())
    names = set(sa.inspect(engine).get_table_names())
    assert len(MODELS) == 16 and "di__alembic_version" in names
    for model in MODELS:
        registration = model.build_registration_request(data_source_uid=source)
        assert registration.table_contract.physical.table_name in names
    for function in ("compile_sqlalchemy_statement", "compile_sqlalchemy_statements"):
        monkeypatch.setattr(
            store,
            function,
            partial(getattr(store, function), dialect="sqlite", data_source_uid=source),
        )

    def execute(connection, statement):
        return connection.exec_driver_sql(statement.sql, tuple(statement.parameters))

    def select(request):
        with engine.connect() as conn:
            return {"rows": [dict(r) for r in execute(conn, request.statement).mappings()]}

    def transaction(request):
        with engine.begin() as conn:
            assert request.statements[0].expect_rows == 1
            for stmt in request.statements:
                result = execute(conn, stmt)
                if stmt.expect_rows is not None and result.rowcount != stmt.expect_rows:
                    raise store.Conflict()

    monkeypatch.setattr(store.MetaTable, "execute_operation", select)
    monkeypatch.setattr(store.MetaTable, "execute_transaction", transaction)
    repository = store.Store(str(uuid4()), str(uuid4()))
    record = repository.transact(
        lambda tx: tx.add("document", "scope", identity="doc", head_revision=0)
    )
    key = record["uid"]
    repository.transact(
        lambda tx: tx.change("document", tx.get("document", "scope", key), head_revision=1)
    )
    assert (
        repository.transact(lambda tx: tx.find("document", "scope", "doc"))["details"][
            "head_revision"
        ]
        == 1
    )
    with pytest.raises(store.Conflict):
        repository.commit(1, [GUARD.delete()])
    with pytest.raises(sa.exc.IntegrityError):
        repository.commit(3, [GUARD.insert().values(uid=GUARD_ID, revision=100)])
    assert repository.read(sa.select(GUARD.c.revision))[0]["revision"] == 3
    repository.transact(lambda tx: tx.remove("document", tx.get("document", "scope", key)))
    assert repository.transact(lambda tx: tx.rows("document", None)) == []
    execution = repository.transact(
        lambda tx: tx.add("batch_execution", "a", parent="batch", state="running")
    )
    token = execution["uid"]
    repository.renew("a", "batch", token, 120)

    def finish(tx):
        assert not tx.rows("batch", "a", state=("queued", "running"))
        row = tx.get("batch_execution", "a", token)
        assert row["revision"] == 2
        tx.change("batch_execution", row, state="finished")

    repository.transact(
        finish,
        preload=(
            store.lookup("batch", "a", state=("queued", "running")),
            store.lookup("batch_execution", "a", uid=token),
        ),
    )
    with pytest.raises(store.Conflict):
        repository.renew("a", "batch", token, 120)


def test_authorized_folders_and_host_allowlist():
    env, bucket, file1, file2, file3 = [str(uuid4()) for _ in range(5)]
    pages = []

    class Catalog:
        def request(self, method, path, params, timeout):
            assert params["organization_environment_uid"] == env
            if path.startswith("artifacts/"):
                return dict(
                    uid=file1,
                    organization_environment_uid=env,
                    bucket_uid=bucket,
                    name="in/a",
                    content="https://elsewhere.invalid/file",
                )
            page = params["page"]
            prefix = params["prefix"]
            pages.append((prefix, page))
            key = file3 if prefix == "in/sub/" else file1 if page == 1 else file2
            return dict(
                bucket_uid=bucket,
                current_prefix=prefix,
                folders=[dict(prefix="in/sub/")],
                files=[dict(uid=key, name=prefix + "test.pdf")],
                pagination={"has_next": prefix == "in/" and page == 1},
            )

    source = Artifacts(env, {"approved.invalid"}, Catalog())
    p = authorize(
        "person", lambda: {"person": {"expires_at": 4102444800, "folders": {bucket: ["in/"]}}}
    )
    assert list(source.browse(p, dict(prefix="in/", bucket_uid=bucket, recursive=True))) == [
        file1,
        file2,
        file3,
    ]
    assert pages == [("in/", 1), ("in/", 2), ("in/sub/", 1)]
    with pytest.raises(store.Fault, match="storage_host_denied"):
        source.read(p, file1)
    for folder in ("inbox/", "in/../", "in/%2e/", "/in/"):
        with pytest.raises(store.Fault):
            source.allowed(p, bucket, folder)


def test_workflow_and_contract_exports():
    import yaml

    from api.export_contract import CONTRACT, render

    assert CONTRACT.read_text() == render()
    root = CONTRACT.parents[2]
    workflow = yaml.safe_load(
        (root / ".mainsequence/workflows/document-intelligence.yaml").read_text()
    )
    resources = {r["key"]: r for r in workflow["resources"]}
    assert len(resources) == 6
    for name, r in resources.items():
        spec = r["spec"]
        assert workflow["scope"] == {"environments": ["production"]}
        assert spec["automatic_redeployment"] == dict(
            enabled=True, tag_regex="^di-v[0-9]+[.][0-9]+[.][0-9]+$"
        )
        if r["kind"] == "job":
            assert (root / spec["execution_path"]).exists()
        if name in ("api", "recover-batches"):
            assert {"key": "extract-batch", "policy": "runner"} in r["access"]["resources"]
    steps = workflow["execution"]["steps"]
    assert steps["worker-recovery"] == {"prepare_image": "recover-batches"}
    assert steps["worker-cleanup"] == {"prepare_image": "cleanup"}
    assert steps["schema"]["run_job"] == "migrate" and steps["service"]["needs"] == ["schema"]
    assert (
        resources["recover-batches"]["spec"]["task_schedule"]["schedule"]["expression"]
        == "* * * * *"
    )
    assert resources["api"]["spec"]["public_ingress"] == []


def test_private_storage_contract(monkeypatch):
    from io import BytesIO
    from types import SimpleNamespace

    import boto3

    from src.document_intelligence.storage import S3Vault

    objects = {}

    def write(Bucket, Key, Body, IfNoneMatch, ServerSideEncryption):
        assert Bucket == "private" and Key.startswith("scope/")
        assert IfNoneMatch == "*" and Key not in objects and ServerSideEncryption == "AES256"
        objects[Key] = Body

    client = SimpleNamespace(
        put_object=write,
        get_object=lambda Bucket, Key: {"Body": BytesIO(objects[Key])},
        delete_object=lambda Bucket, Key: objects.pop(Key),
    )
    monkeypatch.setattr(boto3, "client", lambda service: client)
    vault = S3Vault("private", "scope")
    ref = vault.put(b"payload")
    assert vault.get(ref) == b"payload"
    vault.delete(ref)
    assert not objects


def test_secret_must_match_environment(monkeypatch):
    from types import SimpleNamespace

    from pydantic import SecretStr

    from src.document_intelligence.runtime import read_setting

    env = str(uuid4())
    monkeypatch.setattr(
        "src.document_intelligence.runtime.Secret.get",
        lambda **kw: SimpleNamespace(
            organization_environment_uid=env, value=SecretStr('{"grant":1}')
        ),
    )
    assert read_setting("test", env) == {"grant": 1}
    with pytest.raises(store.Fault, match="settings_unavailable"):
        read_setting("test", str(uuid4()))


def test_heartbeat_fences_stale_recovery_without_invalidating_business_snapshot(tmp_path):
    repo = store.Store("org", "env", local_path=tmp_path / "lease.db")
    row = repo.transact(lambda tx: tx.add("batch_execution", "a", parent="batch", state="running"))
    token = row["uid"]
    expiry = store.Unit(repo)
    expiry.change("batch_execution", expiry.get("batch_execution", "a", token), state="expired")
    business = store.Unit(repo)
    assert not business.rows("document", "a")
    repo.renew("a", "batch", token, 120)
    with pytest.raises(store.Conflict):
        repo.commit(expiry.revision, expiry.statements())
    business.add("document", "a")
    repo.commit(business.revision, business.statements())
    assert repo.transact(lambda tx: tx.get("batch_execution", "a", token))["state"] == "running"
    for scope, batch in (("other", "batch"), ("a", "different")):
        with pytest.raises(store.Conflict):
            repo.renew(scope, batch, token, 120)
    repo.transact(
        lambda tx: tx.change(
            "batch_execution", tx.get("batch_execution", "a", token), state="finished"
        )
    )
    with pytest.raises(store.Conflict):
        repo.renew("a", "batch", token, 120)


def test_scoped_snapshot_pages_and_stale_refill(tmp_path):
    repo = store.Store("org", "env", local_path=tmp_path / "pages.db")
    for start in range(0, 510, 30):
        repo.transact(
            lambda tx: [tx.add("document", "a", identity=i) for i in range(start, start + 30)]
        )
    tx = store.Unit(repo)
    tx.prefetch(store.lookup("document", "a"), store.lookup("document", "b"))
    rows = tx.rows("document", "a")
    assert len(rows) == len({r["uid"] for r in rows}) == 510
    assert not tx.rows("document", "b")
    with pytest.raises(store.Fault, match="not_found"):
        tx.get("document", "b", rows[0]["uid"])
    repo.transact(lambda other: other.add("batch", "a"))
    with pytest.raises(store.Conflict):
        tx.rows("batch", "a")


def test_grant_uid_only_cache_reloads_value_and_fails_closed(monkeypatch):
    from types import SimpleNamespace

    from pydantic import SecretStr

    from src.document_intelligence.runtime import Secret, hosted_grants

    secret = SimpleNamespace(
        uid="grant",
        name="DOCUMENT_INTELLIGENCE_GRANTS",
        organization_environment_uid="env",
        value=SecretStr('{"subject":1}'),
    )
    calls = []

    def first(**kw):
        calls.append("lookup")
        return secret

    def again(key, **kw):
        calls.append(key)
        return secret

    monkeypatch.setattr(Secret, "get", first)
    monkeypatch.setattr(Secret, "get_by_uid", again)
    grants = hosted_grants("env")
    assert grants() == {"subject": 1}
    secret.value = SecretStr("{}")
    assert grants() == {}
    secret.name = "different"
    with pytest.raises(store.Fault, match="settings_unavailable"):
        grants()
    assert calls == ["lookup", "grant", "grant"]
