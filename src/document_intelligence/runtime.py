"""Deployment settings. Missing storage or tenant configuration fails closed."""

import json
import os
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from mainsequence.client import Secret

from .access import grants
from .hosted_vault import ArtifactVault, WorkerVault
from .service import Service
from .storage import Artifacts, LocalVault, S3Vault
from .store import Fault, Store, require


def read_setting(name, environment=None, *, secret_uid=None):
    try:
        secret = (
            Secret.get_by_uid(secret_uid, timeout=10)
            if secret_uid
            else Secret.get(name=name, timeout=10)
        )
        require(
            secret.name == name and (not secret_uid or secret.uid == secret_uid),
            503,
            "settings_mismatch",
        )
        value = json.loads(secret.value.get_secret_value())
        env = environment or value["DI_ENVIRONMENT_UID"]
        require(env == secret.organization_environment_uid, 503, "environment_mismatch")
        return value
    except Exception:
        raise Fault(503, "settings_unavailable") from None


def hosted_grants(environment, pinned_uid=None):
    """Reuse only the identifier. Fetch and verify the current value on every check."""
    name = "DOCUMENT_INTELLIGENCE_GRANTS"
    secret_uid = None

    def read():
        nonlocal secret_uid
        try:
            key = pinned_uid or secret_uid
            secret = (
                Secret.get_by_uid(key, timeout=10) if key else Secret.get(name=name, timeout=10)
            )
            require(
                secret.name == name
                and secret.organization_environment_uid == environment
                and (not key or secret.uid == key),
                503,
                "grant_mismatch",
            )
            secret_uid = secret.uid
            return json.loads(secret.value.get_secret_value())
        except Exception:
            secret_uid = None
            raise Fault(503, "settings_unavailable") from None

    return read


@lru_cache
def configured():
    try:
        local = os.getenv("DI_LOCAL_DIR")
        hosted = os.getenv("DI_SETTINGS_NAME") or os.getenv("DI_SETTINGS_SECRET")
        require(not (local and hosted), 503, "incompatible_configuration")
        options = (
            read_setting(hosted, secret_uid=os.getenv("DI_SETTINGS_UID")) if hosted else os.environ
        )
        org = str(UUID(options["DI_ORGANIZATION_UID"]))
        env = str(UUID(options["DI_ENVIRONMENT_UID"]))
        job = options.get("DI_JOB_UID")
        permissions = hosted_grants(env, options.get("DI_GRANTS_UID")) if hosted else grants
        if local:
            require(
                not os.getenv("JOB_RUN_UID")
                and not job
                and os.getenv("MAINSEQUENCE_CALLER_AUTH_MODE") != "assertion",
                503,
                "local_only",
            )
            root = Path(local).absolute() / org / env
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            require(not root.is_symlink() and root.stat().st_mode & 0o077 == 0, 503, "unsafe_vault")
            store = Store(org, env, local_path=root / "service.sqlite")
            vault = LocalVault(root / "private")
        else:
            require(job, 503, "job_required")
            job = str(UUID(job))
            store = Store(org, env)
            if options.get("DI_VAULT_BUCKET_UID"):
                if os.getenv("JOB_RUN_UID"):
                    vault = WorkerVault(options["DI_API_UID"])
                else:
                    key = read_setting("DOCUMENT_INTELLIGENCE_VAULT_KEY", env)
                    vault = ArtifactVault(options, bytes.fromhex(key))
            else:
                vault = S3Vault(options["DI_PRIVATE_BUCKET"], f"di/{org}/{env}")
        hosts = set(filter(None, options.get("DI_ARTIFACT_HOSTS", "").split(",")))
        return Service(
            store,
            vault,
            job_uid=job,
            environment=env if local else None,
            permissions=permissions,
            artifacts=Artifacts(env, hosts) if hosts else None,
        )
    except (ValueError, KeyError, OSError):
        raise Fault(503, "service_not_configured") from None
