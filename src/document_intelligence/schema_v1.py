"""Version 1 of the service-owned coordination schema. Keep frozen for Alembic."""

from metatables import PlatformManagedMetaTable
from sqlalchemy import BigInteger, Column, Index, String, Table, Text, UniqueConstraint
from sqlalchemy.orm import DeclarativeBase

NAMESPACE = "document-intelligence"
KINDS = (
    "document",
    "document_version",
    "input_copy",
    "profile_revision",
    "policy_revision",
    "binding_revision",
    "extraction",
    "attempt",
    "budget_reservation",
    "result",
    "operation",
    "audit_event",
    "batch",
    "batch_execution",
    "batch_item",
)


class Base(DeclarativeBase):
    pass


def column(name, kind, description, **options):
    return Column(
        name,
        kind,
        nullable=False,
        info={"description": description, "label": name.replace("_", " ").title()},
        **options,
    )


def model(kind):
    name = "di__" + kind
    fields = [
        column("uid", String(36), "Stable record identifier.", primary_key=True),
        column("revision", BigInteger, "Optimistic concurrency token."),
    ]
    if kind != "commit_guard":
        fields.extend(
            [
                column("organization_uid", String(36), "Authorized organization."),
                column("environment_uid", String(36), "Execution Environment."),
                column("scope", String(100), "Verified access partition."),
                column("parent", String(100), "Scoped parent identifier."),
                column("identity", String(64), "Unique semantic key inside the partition."),
                column("state", String(40), "Current workflow state."),
                column("created", BigInteger, "Creation time in UTC microseconds."),
                column("updated", BigInteger, "Last transition in UTC microseconds."),
                column(
                    "details", Text, "Versioned operational metadata only. No document content."
                ),
                UniqueConstraint("organization_uid", "environment_uid", "scope", "identity"),
                Index(name + "_parent", "environment_uid", "scope", "parent", "created"),
                Index(name + "_state", "environment_uid", "state", "updated"),
            ]
        )
    table = Table(name, Base.metadata, *fields)
    return type(
        "Di" + "".join(part.title() for part in kind.split("_")),
        (PlatformManagedMetaTable, Base),
        {
            "__table__": table,
            "__module__": __name__,
            "__metatable_namespace__": NAMESPACE,
            "__metatable_identifier__": "document_intelligence." + kind,
            "__metatable_description__": "Private DocumentIntelligence "
            + kind.replace("_", " ")
            + " metadata for scoped processing and recovery.",
        },
    )


MODELS = tuple(model(key) for key in (*KINDS, "commit_guard"))
TABLES = {m.__table__.name.removeprefix("di__"): m.__table__ for m in MODELS}
GUARD = TABLES["commit_guard"]
GUARD_ID = "00000000-0000-4000-8000-000000000001"
