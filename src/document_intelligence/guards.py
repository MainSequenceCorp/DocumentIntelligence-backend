"""Optimistic write guards for the existing DI revision table.

A legacy installation keeps using GUARD_ID until an operator atomically
rotates it after rollout. Configuration is read-locked for scoped commits.
Only actual reservations compete for the two launch slots.
"""

from hashlib import sha256

from metatables.compiled_sql.v1 import GuardedStatement
from sqlalchemy import func, literal, select
from sqlalchemy.dialects.postgresql import insert

from .schema_v1 import GUARD, GUARD_ID

CONFIG = "configuration"
CATALOG = "00000000-0000-4000-8000-000000000002"
CAPACITY = "00000000-0000-4000-8000-000000000003"
ROOTS = (GUARD_ID, CATALOG)


def prefix(tenant):
    # A collision can only cause extra serialization. Business queries still
    # filter on both complete tenant IDs and the entire verified scope.
    pair = tenant["organization_uid"] + "/" + tenant["environment_uid"]
    return sha256(pair.encode()).hexdigest()[:8] + ":"


def partition(tenant, scope):
    return prefix(tenant) + scope[:27]


def version(key):
    clock = GUARD.alias()
    return func.coalesce(select(clock.c.revision).where(clock.c.uid == key).scalar_subquery(), 0)


def inventory():
    # A monotonic check for multi-page unscoped maintenance scans only.
    clocks = GUARD.alias()
    return select(func.sum(clocks.c.revision)).scalar_subquery()


def advance(key, expected, label, *, increment=1):
    stmt = (
        GUARD.update()
        .where(GUARD.c.uid == key, GUARD.c.revision == expected)
        .values(revision=expected + increment)
    )
    return GuardedStatement(stmt, expect_rows=1, label=label)


def enter_scoped_mode(expected):
    # Changing the primary key fences every open legacy transaction. The
    # monotonic capacity counter starts at zero regardless of current usage.
    return [
        GuardedStatement(
            GUARD.update()
            .where(GUARD.c.uid == GUARD_ID, GUARD.c.revision == expected)
            .values(uid=CATALOG),
            expect_rows=1,
            label="activate",
        ),
        GuardedStatement(
            GUARD.insert().values(uid=CAPACITY, revision=0), expect_rows=1, label="capacity"
        ),
    ]


def reserve(observed, free):
    # Each newer admission can consume at most one observed free slot. Releases
    # never decrease the counter. They can only make this test conservative.
    return GuardedStatement(
        GUARD.update()
        .where(GUARD.c.uid == CAPACITY, GUARD.c.revision < observed + free)
        .values(revision=GUARD.c.revision + 1),
        expect_rows=1,
        label="capacity",
    )


def scoped(key, expected, catalog, *, increment):
    # FOR SHARE is compatible across readers. A configuration change must
    # finish before validation or wait for this transaction to commit.
    root = GUARD.alias()
    current = (
        select(root.c.revision)
        .where(root.c.uid == CATALOG)
        .with_for_update(read=True)
        .scalar_subquery()
    )
    if expected:
        stmt = (
            GUARD.update()
            .where(GUARD.c.uid == key, GUARD.c.revision == expected, current == catalog)
            .values(revision=expected + increment)
        )
    else:
        # The losing first writer receives a zero-row guard failure, including
        # on SQLite. No separate initialization operation and no unique error.
        stmt = (
            insert(GUARD)
            .from_select(
                ["uid", "revision"],
                select(literal(key), literal(1)).where(current == catalog),
            )
            .on_conflict_do_nothing(index_elements=["uid"])
        )
    return GuardedStatement(stmt, expect_rows=1, label="partition")
