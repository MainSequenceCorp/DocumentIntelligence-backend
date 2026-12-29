"""Short optimistic transactions usable through MetaTables and in local contract tests.

Every write set first advances the same revision. A stale snapshot rolls back
before any write. Callbacks may repeat and must never perform external effects.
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
from sqlalchemy import create_engine, select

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
        if self.engine:
            with self.engine.begin() as conn:
                if conn.execute(guard).rowcount != 1:
                    raise Conflict()
                for stmt in statements:
                    conn.execute(stmt)
        else:
            body = compile_sqlalchemy_statements(
                [GuardedStatement(guard, expect_rows=1, label="commit"), *statements],
                operation="update",
            )
            MetaTable.execute_transaction(body)

    def transact(self, fn):
        for attempt in range(10):
            try:
                revision = self.read(select(GUARD.c.revision).where(GUARD.c.uid == GUARD_ID))[0][
                    "revision"
                ]
                tx = Unit(self)
                try:
                    value = fn(tx)
                except Fault:
                    if (
                        revision
                        != self.read(select(GUARD.c.revision).where(GUARD.c.uid == GUARD_ID))[0][
                            "revision"
                        ]
                    ):
                        raise Conflict() from None
                    raise
                if tx.pending:
                    self.commit(revision, tx.statements())
                elif (
                    revision
                    != self.read(select(GUARD.c.revision).where(GUARD.c.uid == GUARD_ID))[0][
                        "revision"
                    ]
                ):
                    raise Conflict()
                return value
            except (Conflict, MetaTableTransactionGuardError):
                time.sleep(random.uniform(0.002, 0.012) * (attempt + 1))
        raise Fault(503, "concurrent_update")


class Unit:
    def __init__(self, store):
        self.store = store
        self.pending = {}
        self.new = set()

    def rows(self, kind, scope, **filters):
        table = TABLES[kind]
        if scope is not None:
            filters["scope"] = scope
        query = (
            select(table).filter_by(**self.store.tenant, **filters).order_by(table.c.uid).limit(500)
        )
        rows = {}
        while True:
            page = self.store.read(query)
            for raw in page:
                row = dict(raw)
                row["details"] = json.loads(row["details"])
                rows[row["uid"]] = row
            if len(page) < 500:
                break
            query = query.where(table.c.uid > page[-1]["uid"])
        for (name, key), row in self.pending.items():
            if name == kind:
                if row and all(row[k] == v for k, v in filters.items()):
                    rows[key] = row
                else:
                    rows.pop(key, None)
        return sorted(rows.values(), key=lambda x: (x["created"], x["uid"]))

    def get(self, kind, scope, key):
        row = self.rows(kind, scope, uid=key)
        require(row, 404, "not_found")
        return row[0]

    def find(self, kind, scope, identity):
        found = self.rows(kind, scope, identity=fingerprint(identity))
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
                    statements.append(
                        table.update().filter_by(**self.store.tenant, uid=key).values(**data)
                    )
            elif (kind, key) not in self.new:
                statements.append(table.delete().filter_by(**self.store.tenant, uid=key))
        return statements
