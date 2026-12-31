"""Exercise the platform wire format offline with the installed SDK compiler."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.script import ScriptDirectory
from metatables.migrations import alembic_config_for_provider
from offline_metatables import bind_sqlite

from src.document_intelligence import guards, store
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
    bind_sqlite(monkeypatch, engine, source)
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
        repository.write([guards.advance(GUARD_ID, 1, "commit"), GUARD.delete()])
    with pytest.raises(sa.exc.IntegrityError):
        repository.write(
            [
                guards.advance(GUARD_ID, 3, "commit"),
                GUARD.insert().values(uid=GUARD_ID, revision=100),
            ]
        )
    assert repository.read(sa.select(GUARD.c.revision))[0]["revision"] == 3
    repository.transact(lambda tx: tx.remove("document", tx.get("document", "scope", key)))
    assert repository.transact(lambda tx: tx.rows("document", None)) == []
    execution = repository.transact(
        lambda tx: tx.add("batch_execution", "a", parent="batch", state="running")
    )
    token = execution["uid"]
    repository.renew("a", "batch", token, 120, revision=1)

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
        repository.renew("a", "batch", token, 120, revision=3)

    def seed(tx):
        version = tx.add("document_version", "a")
        run = tx.add("extraction", "a", parent=version["uid"])
        for caller, day, state in [
            ("a", "1", "reserved"),
            ("a", "1", "released"),
            ("b", "1", "reserved"),
            ("a", "2", "settled"),
        ]:
            tx.add("budget_reservation", caller, parent=day, state=state)
        return run

    run = repository.transact(seed)
    usage = store.BudgetUsage("a", "1")
    parent = store.ParentOf("extraction", uid=run["uid"])
    unit = store.Unit(repository)
    unit.prefetch(
        store.lookup("document_version", "a", uid=parent),
        store.lookup("document_version", "b", uid=parent),
        usage,
    )
    assert unit.quota[usage] == 1
    assert list(unit.loaded) == [("document_version", run["parent"])]
    with pytest.raises(ValueError):
        unit.prefetch(store.lookup("document_version", None, uid=parent))


@pytest.mark.parametrize("size", [80, 1000])
def test_bulk_registration_and_updates_compile_offline(tmp_path, monkeypatch, size):
    repo = store.Store(str(uuid4()), str(uuid4()), local_path=tmp_path / "bulk.db")
    batch = repo.transact(lambda tx: tx.add("batch", "a"))
    other = repo.transact(lambda tx: tx.add("document", "b", identity=1))
    source = str(uuid4())
    counts = []

    def compiled_write(steps):
        counts.append([step.expect_rows for step in steps])
        for dialect in ("postgresql", "sqlite"):
            request = store.compile_sqlalchemy_statements(
                steps, dialect=dialect, data_source_uid=source, operation="update"
            )
            assert [step.expect_rows for step in request.statements] == counts[-1]
        with repo.engine.begin() as conn:
            for step in request.statements:
                result = conn.exec_driver_sql(step.sql, tuple(step.parameters))
                if result.rowcount != step.expect_rows:
                    raise store.Conflict

    monkeypatch.setattr(repo, "write", compiled_write)

    def register(tx):
        tx.change("batch", tx.get("batch", "a", batch["uid"]), total=size)
        for kind in ("document", "document_version", "input_copy", "extraction", "batch_item"):
            for n in range(size):
                tx.add(kind, "a", identity=n, ordinal=n)
        for n in range(2):
            attempt = tx.add("attempt", "a", identity=n, state="dispatching")
            tx.add("budget_reservation", "a", state="reserved", attempt_uid=attempt["uid"])

    repo.transact(register)
    assert counts == [[1, size, size, size, size, size, 2, 2, 1]]
    snapshot = store.Unit(repo)
    snapshot.prefetch(
        store.lookup("document", "a", identity=tuple(store.fingerprint(i) for i in range(size)))
    )
    for n in range(size):
        row = snapshot.find("document", "a", n)
        snapshot.change("document", row, state="ready", ordinal=size - n)
    repo.commit(snapshot)
    assert counts[-1] == [1, size]
    with pytest.raises(store.Conflict):
        repo.commit(snapshot)
    rows = repo.transact(lambda tx: tx.rows("document", "a"))
    assert {r["identity"]: r["details"]["ordinal"] for r in rows} == {
        store.fingerprint(n): size - n for n in range(size)
    }
    assert repo.transact(lambda tx: tx.rows("document", "b")) == [other]


def test_rejected_member_removes_only_its_changes_and_identity(tmp_path):
    repo = store.Store("org", "env", local_path=tmp_path / "undo.db")

    def stage(tx):
        tx.prefetch(store.lookup("document", "a", identity=tuple(map(store.fingerprint, [1, 2]))))
        first = tx.add("document", "a", identity=1)
        with pytest.raises(store.Fault, match="bad_input"), tx.savepoint():
            tx.change("document", first, state="changed")
            tx.add("document", "a", identity=2)
            raise store.Fault(422, "bad_input")
        assert tx.find("document", "a", 1) == first
        assert tx.find("document", "a", 2) is None
        return [first, tx.add("document", "a", identity=2)]

    expected = repo.transact(stage)
    assert repo.transact(lambda tx: tx.rows("document", "a")) == expected


def test_scoped_item_window_and_progress_use_bounded_sdk_reads(tmp_path, monkeypatch):
    repo = store.Store(str(uuid4()), str(uuid4()), local_path=tmp_path / "list.db")
    source = str(uuid4())

    def populate(tx):
        tx.add("batch", "a", key="batch")
        for scope, parent in [("a", "batch"), ("b", "batch"), ("a", "other")]:
            for n in range(10):
                tx.add(
                    "batch_item",
                    scope,
                    parent=parent,
                    key=f"{scope}-{parent}-{n}",
                    state="completed" if n else "failed",
                    ordinal=10 - n,
                    sequence=n or None,
                )

    repo.transact(populate)
    sizes = []

    def read(statement):
        for dialect in ("postgresql", "sqlite"):
            query = store.compile_sqlalchemy_statement(
                statement, dialect=dialect, data_source_uid=source, operation="select"
            ).statement
            if dialect == "postgresql" and "row_number" in query.sql:
                assert " AS JSON)" in query.sql and "->>" in query.sql
        with repo.engine.connect() as conn:
            page = list(conn.exec_driver_sql(query.sql, tuple(query.parameters)).mappings())
        sizes.append(len(page))
        return page

    monkeypatch.setattr(repo, "read", read)
    batch = store.lookup("batch", "a", uid="batch")
    counts = store.lookup("batch_item", "a", parent="batch", count_states=True)
    assert repo.transact(lambda tx: tx.summary(counts), preload=(batch, counts)) == {
        "failed": 1,
        "completed": 9,
    }

    def window(cursor, state="completed"):
        page = store.lookup(
            "batch_item", "a", parent="batch", state=state, window=store.ItemWindow(True, 2, cursor)
        )
        return set(repo.transact(lambda tx: tx.summary(page), preload=(batch, page)))

    assert window("a-batch-3") == {f"a-batch-{i}" for i in (3, 4, 5, 6)}
    for cursor in ("a-other-3", "b-batch-3", "a-batch-0", "unknown"):
        assert not window(cursor)
    assert sizes == [3, 5, 1, 1, 1, 1]
    history = store.lookup(
        "batch", "a", window=store.HistoryWindow(25, "batch", ("purchase-review",))
    )
    assert not repo.transact(lambda tx: tx.summary(history))
    assert repo.operations("a") == dict(
        states={}, tokens=0, unresolved=0, failed_cleanup=0, oldest_wait_seconds=0
    )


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
    key = str(uuid4())
    assert vault.put(b"result", result_key=key) == key
    assert vault.find_result(key) == (key, b"result")
    vault.delete(key)
    assert not objects


def test_secret_must_match_environment(monkeypatch):
    from types import SimpleNamespace

    from pydantic import SecretStr

    from src.document_intelligence.runtime import read_setting

    env = str(uuid4())
    monkeypatch.setattr(
        "src.document_intelligence.runtime.Secret.get",
        lambda **kw: SimpleNamespace(
            name="test", organization_environment_uid=env, value=SecretStr('{"grant":1}')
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
    repo.renew("a", "batch", token, 120, revision=1)
    with pytest.raises(store.Conflict):
        repo.renew("a", "batch", token, 120, revision=1)
    with pytest.raises(store.Conflict):
        repo.commit(expiry)
    business.add("document", "a")
    repo.commit(business)
    assert repo.transact(lambda tx: tx.get("batch_execution", "a", token))["state"] == "running"
    for scope, batch in (("other", "batch"), ("a", "different")):
        with pytest.raises(store.Conflict):
            repo.renew(scope, batch, token, 120, revision=2)
    repo.transact(
        lambda tx: tx.change(
            "batch_execution", tx.get("batch_execution", "a", token), state="finished"
        )
    )
    with pytest.raises(store.Conflict):
        repo.renew("a", "batch", token, 120, revision=3)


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


def test_predicted_write_loses_to_external_change(tmp_path):
    repo = store.Store(str(uuid4()), str(uuid4()), local_path=tmp_path / "local.db")
    row = repo.transact(lambda tx: tx.add("batch", "a", state="queued"))
    key = row["uid"]

    def stage(tx):
        tx.change("batch", tx.get("batch", "a", key), state="running")
        return tx.successor()

    prediction = repo.transact(stage)
    repo.transact(lambda tx: tx.change("batch", tx.get("batch", "a", key), state="cancelled"))
    seen = []

    def advance(tx):
        current = tx.get("batch", "a", key)
        seen.append(current["state"])
        store.require(current["state"] == "running", 409, "cancelled")
        tx.change("batch", current, state="completed")

    with pytest.raises(store.Fault, match="cancelled"):
        repo.transact(advance, first=prediction)
    assert seen == ["running", "cancelled"]
    prediction = repo.transact(stage)
    repo.transact(lambda tx: tx.change("batch", tx.get("batch", "a", key), state="cancelled"))
    assert (
        repo.transact(lambda tx: tx.get("batch", "a", key), first=prediction)["state"]
        == "cancelled"
    )


def test_pinned_settings_and_grants_never_fall_back_to_name(monkeypatch):
    from types import SimpleNamespace

    from pydantic import SecretStr

    from src.document_intelligence.runtime import Secret, hosted_grants, read_setting

    calls = []
    grants = SimpleNamespace(
        uid="grant",
        name="DOCUMENT_INTELLIGENCE_GRANTS",
        organization_environment_uid="env",
        value=SecretStr('{"subject":1}'),
    )
    settings = SimpleNamespace(
        uid="settings",
        name="settings",
        organization_environment_uid="env",
        value=SecretStr('{"DI_ENVIRONMENT_UID":"env"}'),
    )

    def get(uid, **kwargs):
        calls.append(uid)
        return grants if uid == "grant" else settings

    monkeypatch.setattr(Secret, "get_by_uid", get)
    monkeypatch.setattr(Secret, "get", lambda **kwargs: pytest.fail("unexpected discovery"))
    assert read_setting("settings", secret_uid="settings")["DI_ENVIRONMENT_UID"] == "env"
    read = hosted_grants("env", "grant")
    assert read() == {"subject": 1}
    grants.value = SecretStr("{}")
    assert read() == {}
    grants.uid = "replacement"
    for _ in range(2):
        with pytest.raises(store.Fault, match="settings_unavailable"):
            read()
    assert calls == ["settings", "grant", "grant", "grant", "grant"]


def test_scoped_cutover_fences_legacy_and_competing_first_writer(tmp_path, monkeypatch):
    database = "sqlite:///" + str(tmp_path / "rollout.db")
    command.upgrade(alembic_config_for_provider(migration, sqlalchemy_url=database), "head")
    bind_sqlite(monkeypatch, sa.create_engine(database), str(uuid4()))
    repo = store.Store(str(uuid4()), str(uuid4()))
    token = repo.transact(lambda tx: tx.add("batch_execution", "a", state="running"))["uid"]
    with pytest.raises(store.Fault, match="active_executions"):
        repo.activate_scoped_guards()
    repo.transact(
        lambda tx: tx.change(
            "batch_execution", tx.get("batch_execution", "a", token), state="finished"
        )
    )
    legacy = store.Unit(repo)
    legacy.rows("document", "a")
    legacy.add("document", "a")
    repo.activate_scoped_guards()
    with pytest.raises(store.Conflict):
        repo.commit(legacy)
    contenders = [store.Unit(repo), store.Unit(repo)]
    for tx in contenders:
        assert tx.rows("document", "a") == []
        tx.add("document", "a", identity=1)
    repo.commit(contenders[0])
    with pytest.raises(store.Conflict):
        repo.commit(contenders[1])
    repo.activate_scoped_guards()
    assert len(repo.transact(lambda tx: tx.rows("document", "a"))) == 1


def test_partition_guards_across_staging_and_discovery(tmp_path):
    repo = store.Store("org", "env", local_path=tmp_path / "scopes.db")
    scope = store.fingerprint("installation")
    key = repo.transact(lambda tx: tx.add("batch", scope))["uid"]

    def stage():
        tx = store.Unit(repo)
        row = tx.get("batch", None, key)
        tx.change("batch", row, state="running")
        return tx

    staged = stage()
    repo.transact(lambda tx: tx.add("document", "other"))
    repo.transact(lambda tx: tx.add("audit_event", scope))
    repo.commit(staged)
    first, second = stage(), stage()
    repo.commit(first)
    with pytest.raises(store.Conflict):
        repo.commit(second)
    with pytest.raises(store.Conflict):
        second.rows("document", "other")
    stale = stage()
    repo.transact(lambda tx: tx.add("policy_revision", guards.CONFIG, state="revoked"))
    with pytest.raises(store.Conflict):
        repo.commit(stale)


def test_capacity_uses_remaining_slots_and_rolls_back_rejections(tmp_path):
    from types import SimpleNamespace

    from src.document_intelligence.coordination import reserve_launch

    repo = store.Store("org", "env", local_path=tmp_path / "capacity.db")
    pending = []
    for scope in ("a", "b", "c"):
        tx = store.Unit(repo)
        assert not tx.rows("batch", scope)
        batch = tx.add("batch", scope, state="queued", epoch=0)
        _, token = reserve_launch(tx, SimpleNamespace(job_uid="job"), batch)
        assert token
        pending.append(tx)
    repo.commit(pending[0])
    repo.commit(pending[1])
    with pytest.raises(store.Conflict):
        repo.commit(pending[2])
    assert not repo.transact(lambda tx: tx.rows("batch", "c"))
    assert len(repo.transact(lambda tx: tx.rows("batch_execution", None))) == 2

    # A rejected partition check also rolls back the capacity increment.
    tx = store.Unit(repo)
    first = tx.rows("batch", "a")[0]
    tx.change("batch", first, state="completed", launch=None)
    repo.commit(tx)
    for scope in ("c", "d"):
        tx = store.Unit(repo)
        tx.rows("batch", scope)
        batch = tx.add("batch", scope, state="queued", epoch=0)
        assert reserve_launch(tx, SimpleNamespace(job_uid="job"), batch)[1]
        if scope == "c":
            loser = tx
    repo.transact(lambda tx: tx.add("document", "c"))
    with pytest.raises(store.Conflict):
        repo.commit(loser)
    repo.commit(tx)


def test_postgres_scoped_guard_compilation():
    source = str(uuid4())
    for revision in (0, 2):
        request = store.compile_sqlalchemy_statements(
            [guards.scoped("abc", revision, 3, increment=1)],
            operation="update",
            dialect="postgresql",
            data_source_uid=source,
        )
        (statement,) = request.statements
        assert statement.expect_rows == 1 and "FOR SHARE" in statement.sql
        assert ("ON CONFLICT" in statement.sql) == (revision == 0)
