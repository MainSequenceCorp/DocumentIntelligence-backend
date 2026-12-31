"""Short optimistic transactions usable through MetaTables and in local contract tests.

Business commits check scoped revisions. Lease renewals only touch their
execution row. Callbacks may repeat and must never perform external effects.
"""

import json
import logging
import random
import time
from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from metatables import MetaTable, MetaTableTransactionGuardError
from metatables.compiled_sql.v1 import (
    GuardedStatement,
    compile_sqlalchemy_statement,
    compile_sqlalchemy_statements,
)
from sqlalchemy import (
    JSON,
    BigInteger,
    Text,
    case,
    cast,
    create_engine,
    func,
    literal_column,
    null,
    select,
    true,
    type_coerce,
    union_all,
)

from . import guards
from .schema_v1 import GUARD, GUARD_ID, TABLES, Base

log = logging.getLogger(__name__)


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


@dataclass(frozen=True)
class BudgetUsage:
    scope: str
    day: str

    def query(self, tenant):
        table = TABLES["budget_reservation"]
        return (
            select(func.count(table.c.uid))
            .filter_by(**tenant, scope=self.scope, parent=self.day)
            .where(table.c.state != "released")
            .scalar_subquery()
        )


@dataclass(frozen=True)
class ParentOf:
    """A parent key resolved within the enclosing tenant and caller scope."""

    kind: str
    uid: str | None = None
    identity: str | None = None

    def query(self, tenant, scope):
        if not scope or bool(self.uid) == bool(self.identity):
            raise ValueError("Expected a scoped record key")
        table = TABLES[self.kind]
        key = table.c.uid == self.uid if self.uid else table.c.identity == self.identity
        return select(table.c.parent).filter_by(**tenant, scope=scope).where(key)


def bounded_page(query, order, limit, cursor):
    """Include the cursor and one lookahead only within this exact filtered listing."""
    if cursor:
        ranked = query.add_columns(func.row_number().over(order_by=order).label("rank")).cte()
        start = select(ranked.c.rank).where(ranked.c.uid == cursor).scalar_subquery()
        query = (
            select(*(c for c in ranked.c if c.name != "rank"))
            .where(ranked.c.rank >= start)
            .order_by(ranked.c.rank)
        )
    else:
        query = query.order_by(*order)
    return select(query.limit(limit + 1 + int(bool(cursor))).subquery())


def json_details(table):
    # v1 stores operational metadata as text. PostgreSQL requires a JSON
    # cast for ->>, while SQLite JSON_EXTRACT reads the text.
    return type_coerce(cast(table.c.details, Text().with_variant(JSON(), "postgresql")), JSON)


@dataclass(frozen=True)
class ItemWindow:
    published: bool
    limit: int
    cursor: str | None

    def apply(self, query, table):
        position = json_details(table)["sequence" if self.published else "ordinal"].as_integer()
        if self.published:
            query = query.where(position > 0)
        order = (position, table.c.created, table.c.uid)
        return bounded_page(query, order, self.limit, self.cursor)


@dataclass(frozen=True)
class HistoryWindow:
    limit: int
    cursor: str | None
    purposes: tuple[str, ...] | None = None

    def apply(self, query, table):
        order = (table.c.created, table.c.uid)
        if self.purposes is not None:
            purpose = json_details(table)["settings"]["purpose"].as_string()
            query = query.where(purpose.in_(self.purposes))
            order = tuple(col.desc() for col in order)
        return bounded_page(query, order, self.limit, self.cursor)


def lookup(kind, scope, **filters):
    if scope is not None:
        filters["scope"] = scope
    return kind, tuple(sorted(filters.items()))


def matches(row, criteria):
    return all(
        row[k] in v if isinstance(v, tuple) else row[k] == v for k, v in criteria if k != "capacity"
    )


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
                if not conn.execute(
                    select(GUARD.c.uid).where(GUARD.c.uid.in_(guards.ROOTS))
                ).first():
                    conn.execute(
                        GUARD.insert().prefix_with("OR IGNORE"),
                        [
                            dict(uid=guards.CATALOG, revision=1),
                            dict(uid=guards.CAPACITY, revision=0),
                        ],
                    )

    def read(self, statement):
        if self.engine:
            with self.engine.connect() as conn:
                return list(conn.execute(statement).mappings())
        request = compile_sqlalchemy_statement(
            statement, operation="select", limits={"max_rows": 500, "statement_timeout_ms": 10000}
        )
        return MetaTable.execute_operation(request)["rows"]

    def operations(self, scope):
        """One read, returning counters only, even when the scope has no runs."""
        runs = TABLES["extraction"]
        budget = TABLES["budget_reservation"]
        audit = TABLES["audit_event"]
        batches = TABLES["batch"]
        filters = dict(self.tenant, scope=scope)
        states = (
            select(runs.c.state, func.count().label("n"), func.min(runs.c.created).label("oldest"))
            .filter_by(**filters)
            .group_by(runs.c.state)
            .subquery()
        )
        usage = json_details(budget)
        totals = (
            select(
                func.count(case((budget.c.state == "reserved", 1))).label("unresolved"),
                func.sum(
                    func.coalesce(usage["input_tokens"].as_integer(), 0)
                    + func.coalesce(usage["output_tokens"].as_integer(), 0)
                ).label("tokens"),
            )
            .filter_by(**filters)
            .subquery()
        )
        failures = (
            select(func.count(audit.c.uid))
            .filter_by(**filters)
            .where(json_details(audit)["code"].as_string() == "delete_failed")
            .scalar_subquery()
        )
        queued = (
            select(func.min(batches.c.created))
            .filter_by(**filters, state="queued")
            .scalar_subquery()
        )
        rows = self.read(
            select(states, totals, failures.label("failures"), queued.label("queued")).select_from(
                totals.outerjoin(states, true())
            )
        )
        counts = rows[0]
        waiting = [r["oldest"] for r in rows if r["state"] in ("queued", "retry_wait")]
        if counts["queued"] is not None:
            waiting.append(counts["queued"])
        return dict(
            states={r["state"]: int(r["n"]) for r in rows if r["state"] is not None},
            oldest_wait_seconds=max(0, int(time.time() - min(waiting) / 1e6)) if waiting else 0,
            unresolved=int(counts["unresolved"]),
            tokens=int(counts["tokens"] or 0),
            failed_cleanup=int(counts["failures"]),
        )

    def commit(self, tx):
        steps = tx.guards() + tx.statements()
        require(len(steps) <= 32, 503, "transaction_too_large")
        self.write(steps)

    def activate_scoped_guards(self):
        """Operator-only cutover after deploying protocol-aware readers and writers."""
        executions = TABLES["batch_execution"]
        active = (
            select(func.count())
            .select_from(executions)
            .where(executions.c.state.in_(("starting", "running", "launch_unknown")))
            .scalar_subquery()
        )
        # This clock table is shared. Check the entire data source, including
        # executions belonging to any other tenant, without retrieving records.
        query = select(GUARD.c.uid, GUARD.c.revision, active.label("active")).where(
            GUARD.c.uid.in_((*guards.ROOTS, guards.CAPACITY))
        )
        rows = self.read(query)
        if len(rows) == 1 and rows[0]["uid"] == GUARD_ID:
            require(not rows[0]["active"], 409, "active_executions")
            self.write(guards.enter_scoped_mode(rows[0]["revision"]))
            rows = self.read(query)
        require(
            {row["uid"] for row in rows} == {guards.CATALOG, guards.CAPACITY},
            503,
            "unexpected_guard_state",
        )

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

    def renew(self, scope, batch, token, lifetime, *, revision):
        execution = TABLES["batch_execution"]
        now = time.time_ns() // 1000
        stmt = (
            execution.update()
            .filter_by(
                **self.tenant,
                scope=scope,
                parent=batch,
                uid=token,
                state="running",
                revision=revision,
            )
            .where(execution.c.updated > now - lifetime * 1_000_000, execution.c.updated < now)
            .values(updated=now, revision=execution.c.revision + 1)
        )
        self.write([GuardedStatement(stmt, expect_rows=1, label="renew")])
        return now

    def transact(self, fn, *, preload=(), first=None):
        """Continue staged reads or try one guarded write from a committed predecessor.

        A prediction can only succeed through a guarded write. Discard read-only
        outcomes and errors from predictions and evaluate them on fresh records.
        """
        for attempt in range(10):
            try:
                tx = first if attempt == 0 and first is not None else Unit(self)
                if tx.store is not self or tx.pending:
                    raise ValueError("Invalid transaction snapshot")
                if not tx.predicted:
                    tx.prefetch(*preload)
                try:
                    value = fn(tx)
                except Fault:
                    if tx.predicted:
                        continue
                    raise
                if tx.predicted and not tx.pending:
                    continue
                if tx.pending:
                    self.commit(tx)
                return value
            except (Conflict, MetaTableTransactionGuardError) as exc:
                if isinstance(exc, MetaTableTransactionGuardError):
                    allowed = {"commit", "partition", "configuration", "capacity", "execution"}
                    log.warning(
                        "DI transaction rejected guard=%s statement=%s attempt=%s",
                        exc.label if exc.label in allowed else "record",
                        exc.statement_index if isinstance(exc.statement_index, int) else None,
                        attempt + 1,
                    )
                time.sleep(random.uniform(0.002, 0.012) * (attempt + 1))
        raise Fault(503, "concurrent_update")


class Unit:
    def __init__(self, store):
        self.store = store
        self.pending = {}
        self.new = set()
        self.revision = {}
        self.free_slots = None
        self.scans = {}
        self.loaded = {}
        self.predicted = False
        self.quota = {}
        self.identities = {}
        self.undo = None

    def _stage(self, ident, row):
        if self.undo is not None and ident not in self.undo:
            self.undo[ident] = (ident in self.pending, self.pending.get(ident))
        self.pending[ident] = row

    @contextmanager
    def savepoint(self):
        """Undo only the touched keys. Copying all prior documents here is quadratic."""
        if self.undo is not None:
            raise RuntimeError("Nested savepoints are not supported")
        self.undo = {}
        try:
            yield
        except Fault:
            for ident, (existed, prior) in self.undo.items():
                if existed:
                    self.pending[ident] = prior
                else:
                    added = self.pending.pop(ident)
                    if ident in self.new:
                        self.new.remove(ident)
                        if added:
                            self.identities.pop((ident[0], added["scope"], added["identity"]), None)
            raise
        finally:
            self.undo = None

    def _quota_deltas(self):
        for (kind, key), row in self.pending.items():
            if kind == "budget_reservation":
                # A settlement still counts. A released reservation does not.
                for version, sign in ((self.loaded.get((kind, key)), -1), (row, 1)):
                    if version and version["state"] != "released":
                        yield BudgetUsage(version["scope"], version["parent"]), sign

    def budget_used(self, budget):
        """Include reservations by earlier documents in this same transaction."""
        if budget in self.quota:
            return self.quota[budget] + sum(
                sign for usage, sign in self._quota_deltas() if usage == budget
            )
        # UTC midnight during staging or a caller without the aggregate.
        rows = self.rows("budget_reservation", budget.scope, parent=budget.day)
        return sum(row["state"] != "released" for row in rows)

    def _observe(self, key, revision):
        if self.revision.setdefault(key, revision) != revision:
            raise Conflict()

    def _observe_root(self, row):
        root = row["protocol"]
        if any(other in self.revision for other in guards.ROOTS if other != root):
            raise Conflict()
        self._observe(root, row["snapshot"])

    def _changes(self):
        changes = {}
        for ident, row in self.pending.items():
            scope = (row or self.loaded[ident])["scope"]
            key = (
                guards.CATALOG
                if scope == guards.CONFIG
                else guards.partition(self.store.tenant, scope)
            )
            # Append-only audit records cannot invalidate an extraction. Still
            # validate the read against expiry and replacement at commit time.
            append = ident[0] == "audit_event" and ident in self.new
            changes[key] = max(changes.get(key, 0), int(not append))
        return changes

    def _complete(self, keys):
        missing = sorted(keys - self.revision.keys() - {guards.CATALOG})
        if self.revision and (GUARD_ID in self.revision or not missing):
            return
        if self.predicted:
            raise Conflict()
        columns = {f"clock_{i}": key for i, key in enumerate(missing)}
        query = select(
            GUARD.c.uid.label("protocol"),
            GUARD.c.revision.label("snapshot"),
            *(guards.version(k).label(label) for label, k in columns.items()),
        ).where(GUARD.c.uid.in_(guards.ROOTS))
        rows = self.store.read(query)
        require(len(rows) == 1, 503, "commit_guard_missing")
        self._observe_root(rows[0])
        for label, key in columns.items():
            self._observe(key, rows[0][label])

    def guards(self):
        changes = self._changes()
        self._complete(changes.keys())
        if GUARD_ID in self.revision:
            return [guards.advance(GUARD_ID, self.revision[GUARD_ID], "commit")]
        catalog = self.revision[guards.CATALOG]
        steps = []
        if guards.CATALOG in changes:
            steps.append(guards.advance(guards.CATALOG, catalog, "configuration"))
            catalog += 1
        if self.free_slots is not None:
            steps.append(guards.reserve(self.revision[guards.CAPACITY], self.free_slots))
        for key in sorted(changes.keys() - {guards.CATALOG}):
            steps.append(guards.scoped(key, self.revision[key], catalog, increment=changes[key]))
        return steps

    def projection(self, previous=None):
        """Keep positive rows and scoped counts at one revision for guarded writes."""
        if not self.revision:
            raise ValueError("Expected a revisioned snapshot")
        following = Unit(self.store)
        following.predicted = True
        following.revision = self.revision.copy()
        if previous is not None and previous.revision == self.revision:
            if previous.store is not self.store or not previous.predicted or previous.pending:
                raise ValueError("Invalid prediction")
            following.loaded.update(previous.loaded)
            following.quota.update(previous.quota)
        # A guarded prediction is consumed by its single writer. Transfer
        # the index so each publication touches only its changed keys.
        if self.predicted and previous is None:
            following.loaded, self.loaded = self.loaded, {}
        else:
            following.loaded.update(self.loaded)
        following.quota.update(self.quota)
        return following

    def successor(self, previous=None):
        """Apply just the committed changes to the next guarded mutation."""
        if not self.pending:
            raise ValueError("Expected a revisioned write")
        deltas = list(self._quota_deltas())
        following = self.projection(previous)
        following.revision.pop(guards.CAPACITY, None)
        following.revision.pop("inventory", None)
        if GUARD_ID in self.revision:
            following.revision[GUARD_ID] += 1
        else:
            for domain, increment in self._changes().items():
                following.revision[domain] = max(1, self.revision[domain] + increment)
        for usage, sign in deltas:
            if usage in following.quota:
                following.quota[usage] += sign
        for key, row in self.pending.items():
            if row is None:
                following.loaded.pop(key, None)
            else:
                following.loaded[key] = row
        return following

    def prefetch(self, *requests):
        """Read complete scoped sets, including misses, for this transaction only."""
        counts = {r for r in requests if isinstance(r, BudgetUsage) and r not in self.quota}
        missing = list(
            dict.fromkeys(
                r for r in requests if not isinstance(r, BudgetUsage) and r not in self.scans
            )
        )
        if not missing:
            return
        if self.predicted:
            # A partial prediction cannot answer an additional query. Retry
            # with the complete scoped read set before any external effects.
            raise Conflict()
        parts = []
        scopes = {r.scope for r in counts}
        inspect_scopes = inventory = capacity = False
        for slot, (kind, criteria) in enumerate(missing):
            table = TABLES[kind]
            filters = dict(criteria)
            if filters.pop("capacity", False):
                capacity = True
            elif "scope" in filters:
                scopes.add(filters["scope"])
            else:
                inspect_scopes = True
                inventory |= "uid" not in filters
            window = filters.pop("window", None)
            count_states = filters.pop("count_states", False)
            tag = literal_column(str(slot)).label("slot")
            query = select(tag, table, cast(null(), BigInteger).label("tally")).filter_by(
                **self.store.tenant
            )
            for name, value in filters.items():
                col = table.c[name]
                if isinstance(value, ParentOf):
                    query = query.where(
                        col.in_(value.query(self.store.tenant, dict(criteria).get("scope")))
                    )
                else:
                    query = query.where(
                        col.in_(value) if isinstance(value, tuple) else col == value
                    )
            if count_states:
                # Keep the same UNION shape. Aggregate rows never enter the
                # record index or the next transaction's guarded projection.
                query = query.with_only_columns(
                    tag,
                    *(col if col.name == "state" else null().label(col.name) for col in table.c),
                    func.count(table.c.uid).label("tally"),
                ).group_by(table.c.state)
            if window:
                query = window.apply(query, table)
            parts.append(query)
        data = (union_all(*parts) if len(parts) > 1 else parts[0]).subquery()
        # Always include clocks for negative lookups. The worker's first
        # exact UID lookup discovers its partition in this same statement.
        keys = {
            guards.partition(self.store.tenant, scope) for scope in scopes if scope != guards.CONFIG
        }
        # Validate dependencies from earlier scoped reads on a refill too.
        # A broad maintenance inventory already covers every partition.
        inventory |= "inventory" in self.revision
        if not inventory:
            keys.update(self.revision.keys() - {*guards.ROOTS, guards.CAPACITY})
        if capacity:
            keys.add(guards.CAPACITY)
        columns = {f"clock_{i}": key for i, key in enumerate(sorted(keys))}
        clocks = [
            GUARD.c.uid.label("protocol"),
            GUARD.c.revision.label("snapshot"),
            *(guards.version(k).label(label) for label, k in columns.items()),
        ]
        if inventory:
            clocks.append(guards.inventory().label("inventory"))
        if inspect_scopes:
            row_key = guards.prefix(self.store.tenant) + cast(
                func.substr(data.c.scope, 1, 27), Text
            )
            clocks.append(guards.version(row_key).label("row_clock"))
        query = (
            select(*clocks, data)
            .select_from(GUARD.outerjoin(data, true()))
            .where(GUARD.c.uid.in_(guards.ROOTS))
            .order_by(data.c.slot, data.c.uid, data.c.state)
            .limit(500)
        )
        aggregates = {f"quota_{i}": usage for i, usage in enumerate(counts)}
        for label, usage in aggregates.items():
            query = query.add_columns(usage.query(self.store.tenant).label(label))
        for request in missing:
            self.scans[request] = {}
        offset = 0
        while True:
            page = self.store.read(query.offset(offset) if offset else query)
            require(page or offset, 503, "commit_guard_missing")
            if not page:
                # An exact multiple of 500 can hide a concurrent deletion
                # behind the offset. Confirm that the last page is still empty.
                current = self.store.read(query.limit(1))
                if not current:
                    raise Conflict()
                self._observe_root(current[0])
                for label, key in columns.items():
                    self._observe(key, current[0][label])
                if inventory:
                    self._observe("inventory", current[0]["inventory"])
                break
            self._observe_root(page[0])
            for label, key in columns.items():
                self._observe(key, page[0][label])
            if inventory:
                self._observe("inventory", page[0]["inventory"])
            for label, usage in aggregates.items():
                self.quota[usage] = int(page[0][label])
            for raw in page:
                if raw["slot"] is None:
                    continue
                row = dict(raw)
                request = missing[int(row.pop("slot"))]
                tally = row.pop("tally")
                if tally is not None:
                    self.scans[request][row["state"]] = int(tally)
                    continue
                if inspect_scopes and row["scope"] != guards.CONFIG:
                    self._observe(
                        guards.partition(self.store.tenant, row["scope"]), row["row_clock"]
                    )
                for clock in clocks:
                    row.pop(clock.name)
                for label in aggregates:
                    row.pop(label)
                row["details"] = json.loads(row["details"])
                self.scans[request][row["uid"]] = row
                self.loaded.setdefault((request[0], row["uid"]), row)
                self.identities[(request[0], row["scope"], row["identity"])] = row["uid"]
            if len(page) < 500:
                break
            offset += len(page)

        # A scoped IN query covers both hits and misses for each exact key.
        # Let find(), get() and rows() reuse it during registration.
        for request in missing:
            kind, criteria = request
            filters = dict(criteria)
            scope = filters.pop("scope", None)
            if scope is None or len(filters) != 1:
                continue
            name, keys = next(iter(filters.items()))
            if name not in ("identity", "parent", "uid") or not isinstance(keys, tuple):
                continue
            for key in keys:
                self.scans.setdefault(lookup(kind, scope, **{name: key}), {})
            for row in self.scans[request].values():
                exact = lookup(kind, scope, **{name: row[name]})
                self.scans[exact][row["uid"]] = row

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

    def summary(self, request):
        """Return a read-only aggregate or bounded page from the same snapshot."""
        if self.pending:
            raise ValueError("A projected read cannot overlay pending changes")
        self.prefetch(request)
        return self.scans[request].copy()

    def get(self, kind, scope, key):
        ident = kind, key
        if ident not in self.pending and ident not in self.loaded:
            self.prefetch(lookup(kind, scope, uid=key))
        row = self.pending.get(ident, self.loaded.get(ident))
        require(row and (scope is None or row["scope"] == scope), 404, "not_found")
        return row

    def find(self, kind, scope, identity):
        digest = fingerprint(identity)
        key = self.identities.get((kind, scope, digest))
        if key is not None:
            return self.pending.get((kind, key), self.loaded.get((kind, key)))
        request = lookup(kind, scope, identity=digest)
        # A prefetched miss remains exact because adds also update the index.
        if request in self.scans:
            return None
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
        self._stage((kind, key), row)
        self.identities[(kind, scope, row["identity"])] = key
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
        self._stage(key, new)
        return new

    def remove(self, kind, row):
        self._stage((kind, row["uid"]), None)

    def statements(self):
        """One multi-row statement per table, scope and mutation type.

        Scoped guards protect business mutations. Execution leases
        additionally compare each row's own independently renewable revision.
        """
        inserts, updates = {}, {}
        statements = []
        for (kind, key), row in self.pending.items():
            table = TABLES[kind]
            if row is None:
                if (kind, key) not in self.new:
                    statements.append(table.delete().filter_by(**self.store.tenant, uid=key))
                continue
            data = {**row, "details": canonical(row["details"])}
            if (kind, key) in self.new:
                inserts.setdefault(kind, []).append(data)
            elif kind == "batch_execution":
                old = self.loaded[kind, key]
                update = (
                    table.update()
                    .filter_by(**self.store.tenant, uid=key, revision=old["revision"])
                    .values(**data)
                )
                statements.append(GuardedStatement(update, expect_rows=1, label="execution"))
            else:
                updates.setdefault((kind, row["scope"]), []).append(data)

        for kind, rows in inserts.items():
            statement = TABLES[kind].insert().values(rows)
            statements.append(GuardedStatement(statement, expect_rows=len(rows), label=kind))
        for (kind, scope), rows in updates.items():
            table = TABLES[kind]
            keys = [row["uid"] for row in rows]
            # Only change the four mutable columns. All keys and values are
            # bound by SQLAlchemy on both PostgreSQL and SQLite.
            changes = {
                name: rows[0][name]
                if len(rows) == 1
                else case({row["uid"]: row[name] for row in rows}, value=table.c.uid)
                for name in ("revision", "state", "updated", "details")
            }
            update = (
                table.update()
                .filter_by(**self.store.tenant, scope=scope)
                .where(table.c.uid.in_(keys))
                .values(**changes)
            )
            statements.append(GuardedStatement(update, expect_rows=len(rows), label=kind))
        return statements
