"""Resolve authorization only from verified identities and operator-owned grants."""

import json
import os
import time
from dataclasses import dataclass
from pathlib import Path
from uuid import UUID

from mainsequence.client import User

from .guards import CONFIG as CONFIG
from .store import fingerprint, require

ROLES = {"submit", "read", "evidence", "cancel", "configure", "publish", "operate", "preview"}


@dataclass(frozen=True)
class Principal:
    subject: str
    scope: str
    roles: frozenset
    purposes: frozenset
    folders: dict
    installation: str | None = None
    policies: frozenset[str] | None = None

    def permits_policy(self, ref):
        return self.policies is None or ref in self.policies

    def allow(self, role, purpose=None):
        require(
            role in self.roles and (purpose is None or purpose in self.purposes),
            403,
            "access_denied",
        )


def verified_subject():
    caller = User.get_logged_user()
    requester = User.get_requester()
    return str(UUID(caller.uid)) + ("/" + str(UUID(requester.uid)) if requester else "")


def grants():
    file = os.getenv("DI_GRANTS_FILE")
    return json.loads(Path(file).read_text() if file else os.getenv("DI_GRANTS", "{}"))


def authorize(subject, permissions=grants, installation=None):
    entry = permissions().get(subject)

    def active(grant):
        require(
            grant
            and grant.get("enabled", True)
            and grant.get("expires_at", float("inf")) > time.time(),
            403,
            "access_denied",
        )

    active(entry)
    if "installations" in entry:
        access = entry["installations"].get(installation)
        active(access)
        require(access.get("owner_uid") and access.get("expires_at"), 403, "missing_delegation")
    else:
        # A dedicated workload can be pinned to exactly one installation.
        # An optional selector can only narrow the operator's grant.
        pinned = entry.get("installation_uid")
        if pinned:
            pinned = str(UUID(pinned))
            require(entry.get("owner_uid") and entry.get("expires_at"), 403, "missing_delegation")
        require(installation is None or installation == pinned, 403, "access_denied")
        installation = pinned
        access = entry
    if access.get("folders"):
        require(access.get("expires_at"), 403, "missing_delegation")
    owner = str(UUID(access["owner_uid"])) if access.get("owner_uid") else subject
    scope = fingerprint([subject, owner, installation, access.get("partition", "default")])
    return Principal(
        subject,
        scope,
        frozenset(access.get("roles", [])) & ROLES,
        frozenset(access.get("purposes", [])),
        access.get("folders", {}),
        installation,
        frozenset(access["policies"]) if "policies" in access else None,
    )


def audit(tx, p, action, target, code="ok"):
    tx.add("audit_event", p.scope, parent=target, actor=p.subject, action=action, code=code)
