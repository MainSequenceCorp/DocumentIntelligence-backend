"""Short optimistic transactions usable through MetaTables and in local contract tests.

Business commits compare a shared revision. Lease renewals only touch their
execution row. Callbacks may repeat and must never perform external effects.
"""

import json
import random
import time
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from metatables import MetaTable, MetaTableTransactionGuardError
from metatables.compiled_sql.v1 import (
    GuardedStatement,
    compile_sqlalchemy_statement,
    compile_sqlalchemy_statements,
)
from sqlalchemy import create_engine, literal_column, select, true, union_all

from .schema_v1 import GUARD, GUARD_ID, TABLES, Base


class Fault(Exception):
    def __init__(self, status, code):
        super().__init__(code)
        self.status = status
        self.code = code


def require(condition, status, code):
    if not condition:
        raise Fault(status, code)


def uid():
    return str(uuid4())


def canonical(data):
    return json.dumps(data, sort_keys=True, allow_nan=False, separators=(",", ":"))


def fingerprint(data):
    return sha256(canonical(data).encode()).hexdigest()


class Conflict(Exception):
    pass


def lookup(kind, scope, **filters):
    if scope is not None:
        filters["scope"] = scope
    return kind, tuple(sorted(filters.items()))


def matches(row, criteria):
    return all(row[k] in v if isinstance(v, tuple) else row[k] == v for k, v in criteria)


class Store:
    def __init__(self, organization, environment, *, local_path: Path | None = None):
        self.tenant = dict(organization_uid=organization, environment_uid=environment)
        self.engine = None
        if local_path is not None:
            self.engine = create_engine(
                "sqlite:///" + str(local_path), connect_args={"timeout": 15}
            )
            with self.engine.begin() as conn:
                Base.metadata.create_all(conn)
                conn.execute(
                    GUARD.insert().prefix_with("OR IGNORE").values(uid=GUARD_ID, revision=1)
                )

    def read(self, statement):
        if self.engine:
            with self.engine.connect() as conn:
                return list(conn.execute(statement).mappings())
        request = compile_sqlalchemy_statement(
            statement, operation="select", limits={"max_rows": 500, "statement_timeout_ms": 10000}
        )
        return MetaTable.execute_operation(request)["rows"]

    def commit(self, revision, statements):
        guard = (
            GUARD.update()
            .where(GUARD.c.uid == GUARD_ID, GUARD.c.revision == revision)
            .values(revision=revision + 1)
        )
        require(len(statements) < 32, 503, "transaction_too_large")
        self.write([GuardedStatement(guard, expect_rows=1, label="commit"), *statements])

    def write(self, statements):
        if self.engine:
            with self.engine.begin() as conn:
                for stmt in statements:
                    if isinstance(stmt, GuardedStatement):
                        if conn.execute(stmt.statement).rowcount != stmt.expect_rows:
                            raise Conflict()
                    else:
                        conn.execute(stmt)
        else:
            MetaTable.execute_transaction(
                compile_sqlalchemy_statements(statements, operation="update")
            )

    def renew(self, scope, batch, token, lifetime):
        execution = TABLES["batch_execution"]
        now = time.time_ns() // 1000
        stmt = (
            execution.update()
            .filter_by(**self.tenant, scope=scope, parent=batch, uid=token, state="running")
            .where(execution.c.updated > now - lifetime * 1_000_000, execution.c.updated < now)
            .values(updated=now, revision=execution.c.revision + 1)
        )
        self.write([GuardedStatement(stmt, expect_rows=1, label="renew")])

    def transact(self, fn, *, preload=(), first=None):
        """Optionally continue a validated read snapshot after staging private bytes."""
        for attempt in range(10):
            try:
                tx = first if attempt == 0 and first is not None else Unit(self)
                tx.prefetch(*preload)
                value = fn(tx)
                if tx.pending:
                    if tx.revision is None:  # Blind inserts, e.g. operational audit events.
                        tx.revision = self.read(
                            select(GUARD.c.revision).where(GUARD.c.uid == GUARD_ID)
                        )[0]["revision"]
                    self.commit(tx.revision, tx.statements())
                return value
            except (Conflict, MetaTableTransactionGuardError):
                time.sleep(random.uniform(0.002, 0.012) * (attempt + 1))
        raise Fault(503, "concurrent_update")


class Unit:
    def __init__(self, store):
        self.store = store
        self.pending = {}
        self.new = set()
        self.revision = None
        self.scans = {}
        self.loaded = {}

    def prefetch(self, *requests):
        """Read complete scoped sets, including misses, for this transaction only."""
        missing = list(dict.fromkeys(r for r in requests if r not in self.scans))
        if not missing:
            return
        parts = []
        for slot, (kind, criteria) in enumerate(missing):
            table = TABLES[kind]
            query = select(literal_column(str(slot)).label("slot"), table).filter_by(
                **self.store.tenant
            )
            for name, value in criteria:
                col = table.c[name]
                query = query.where(col.in_(value) if isinstance(value, tuple) else col == value)
            parts.append(query)
        data = (union_all(*parts) if len(parts) > 1 else parts[0]).subquery()
        # The outer join returns the revision even for an entirely empty set.
        query = (
            select(GUARD.c.revision.label("snapshot"), data)
            .select_from(GUARD.outerjoin(data, true()))
            .where(GUARD.c.uid == GUARD_ID)
            .order_by(data.c.slot, data.c.uid)
            .limit(500)
        )
        for request in missing:
            self.scans[request] = {}
        offset = 0
        while True:
            page = self.store.read(query.offset(offset) if offset else query)
            require(page or offset, 503, "commit_guard_missing")
            if not page:
                # An exact multiple of 500 can hide a concurrent deletion
                # behind the offset. Confirm that the last page is still empty.
                current = self.store.read(select(GUARD.c.revision).where(GUARD.c.uid == GUARD_ID))
                if not current or current[0]["revision"] != self.revision:
                    raise Conflict()
                break
            revision = page[0]["snapshot"]
            if self.revision is not None and revision != self.revision:
                raise Conflict()
            self.revision = revision
            for raw in page:
                if raw["slot"] is None:
                    continue
                row = dict(raw)
                request = missing[int(row.pop("slot"))]
                row.pop("snapshot")
                row["details"] = json.loads(row["details"])
                self.scans[request][row["uid"]] = row
                self.loaded.setdefault((request[0], row["uid"]), row)
            if len(page) < 500:
                break
            offset += len(page)

    def rows(self, kind, scope, **filters):
        request = lookup(kind, scope, **filters)
        self.prefetch(request)
        rows = self.scans[request].copy()
        for (name, key), row in self.pending.items():
            if name == kind:
                if row and matches(row, request[1]):
                    rows[key] = row
                else:
                    rows.pop(key, None)
        return sorted(rows.values(), key=lambda x: (x["created"], x["uid"]))

    def get(self, kind, scope, key):
        ident = kind, key
        if ident not in self.pending and ident not in self.loaded:
            self.prefetch(lookup(kind, scope, uid=key))
        row = self.pending.get(ident, self.loaded.get(ident))
        require(row and (scope is None or row["scope"] == scope), 404, "not_found")
        return row

    def find(self, kind, scope, identity):
        digest = fingerprint(identity)
        for (name, key), row in self.loaded.items():
            if name == kind and row["scope"] == scope and row["identity"] == digest:
                return self.pending.get((kind, key), row)
        found = self.rows(kind, scope, identity=digest)
        return found[0] if found else None

    def add(self, kind, scope, *, parent="", state="active", identity=None, key=None, **details):
        key = key or uid()
        now = time.time_ns() // 1000
        row = dict(
            **self.store.tenant,
            scope=scope,
            uid=key,
            parent=parent,
            state=state,
            identity=fingerprint(identity if identity is not None else key),
            created=now,
            updated=now,
            revision=1,
            details=details,
        )
        self.pending[kind, key] = row
        self.new.add((kind, key))
        return row

    def change(self, kind, row, *, state=None, **details):
        key = (kind, row["uid"])
        current = self.pending.get(key, row)
        new = dict(
            current,
            revision=current["revision"] + 1,
            state=state or current["state"],
            updated=time.time_ns() // 1000,
            details={**current["details"], **details},
        )
        self.pending[key] = new
        return new

    def remove(self, kind, row):
        self.pending[kind, row["uid"]] = None

    def statements(self):
        statements = []
        for (kind, key), row in self.pending.items():
            table = TABLES[kind]
            if row:
                data = {**row, "details": canonical(row["details"])}
                if (kind, key) in self.new:
                    statements.append(table.insert().values(**data))
                else:
                    update = table.update().filter_by(**self.store.tenant, uid=key).values(**data)
                    if kind == "batch_execution":
                        # A concurrent renewal must defeat a stale expiry decision.
                        old = self.loaded[kind, key]
                        update = GuardedStatement(
                            update.where(table.c.revision == old["revision"]),
                            expect_rows=1,
                            label="execution",
                        )
                    statements.append(update)
            elif (kind, key) not in self.new:
                statements.append(table.delete().filter_by(**self.store.tenant, uid=key))
        return statements
