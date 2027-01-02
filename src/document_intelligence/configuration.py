"""Controlled revisions. Only service-authored templates are executable."""

from mainsequence.client.client import MainSequenceClient

from .access import CONFIG, audit
from .contracts import CONFIGS, KINDS
from .store import fingerprint, lookup, require


def public_config(row):
    d = row["details"]
    return dict(uid=row["uid"], state=row["state"], revision=row["revision"], **d)


def by_ref(tx, collection, ref, published=True):
    row = tx.find(KINDS[collection], CONFIG, ref)
    require(
        row and (not published or row["state"] == "published"), 409, "configuration_unavailable"
    )
    return row


def verify_policy(tx, policy):
    binding = by_ref(tx, "provider-bindings", policy["binding"])
    cfg = binding["details"]["config"]
    require(
        cfg["qualified"] and cfg["retention_approved"] and cfg["region"] == policy["region"],
        422,
        "binding_not_qualified",
    )
    if cfg["mode"] == "native_pdf":
        require(set(policy["media"]) == {"application/pdf"}, 422, "incompatible_media")
    for ref in policy["profiles"]:
        profile = by_ref(tx, "profiles", ref)
        if policy.get("number_format") == "auto":
            require(profile["details"]["config"]["template"] == "purchase", 422, "invalid_policy")
    return binding


def settings(tx, p, spec, preview=None):
    p.allow("submit", spec["purpose"])
    require(p.permits_policy(spec["policy"]), 403, "policy_denied")
    profile = by_ref(tx, "profiles", spec["profile"])
    policy = preview or by_ref(tx, "policies", spec["policy"])
    pc = policy["details"]["config"]
    require(
        policy["details"]["ref"] == spec["policy"]
        and spec["profile"] in pc["profiles"]
        and spec["purpose"] in pc["purposes"],
        403,
        "purpose_or_profile_denied",
    )
    require(
        set(spec["fields"]) <= set(profile["details"]["config"]["fields"]),
        422,
        "field_not_permitted",
    )
    binding = verify_policy(tx, pc)
    snapshot = dict(
        task_version="document@3"
        if profile["details"]["config"]["template"] == "purchase"
        else "document@2",
        profile=profile["details"]["config"],
        policy=pc,
        binding=binding["details"]["config"],
        purpose=spec["purpose"],
        fields=spec["fields"],
        profile_ref=spec["profile"],
        policy_ref=spec["policy"],
        revision_uids={
            name: row["uid"]
            for name, row in (
                ("binding_revision", binding),
                ("profile_revision", profile),
                ("policy_revision", policy),
            )
        },
        preview=bool(preview),
    )
    return dict(**snapshot, digest=fingerprint(snapshot))


def current(tx, p, cfg):
    p.allow("submit", cfg["purpose"])
    require(p.permits_policy(cfg["policy_ref"]), 403, "policy_denied")
    if cfg["preview"]:
        p.allow("preview")
    tx.prefetch(
        *(
            lookup(kind, CONFIG, uid=key)
            for kind, key in cfg["revision_uids"].items()
            if (kind, key) not in tx.loaded
        )
    )
    for kind, key in cfg["revision_uids"].items():
        require(tx.get(kind, CONFIG, key)["state"] != "revoked", 403, "revision_revoked")


def transition(tx, p, collection, key, action, body, match):
    kind = KINDS[collection]
    p.allow("publish" if action in ("publish", "disable", "revoke") else "configure")
    if body:
        require(isinstance(body.config, CONFIGS[collection]), 422, "wrong_config_type")
    if action == "create":
        number = len(tx.rows(kind, CONFIG, parent=body.key)) + 1
        ref = f"{body.key}@{'v' if collection == 'profiles' else ''}{number}"
        row = tx.add(
            kind,
            CONFIG,
            parent=body.key,
            state="draft",
            identity=ref,
            ref=ref,
            config=body.config.data(),
            number=number,
        )
    else:
        row = tx.get(kind, CONFIG, key)
        require(match == str(row["revision"]), 412, "stale_revision")
        before = row["state"]
        if action == "edit":
            require(before == "draft", 409, "immutable_revision")
            row = tx.change(kind, row, config=body.config.data())
        else:
            require(action in ("disable", "publish", "revoke"), 422, "unknown_transition")
            allowed = {
                "publish": {"draft"},
                "disable": {"published"},
                "revoke": {"published", "disabled", "draft"},
            }
            require(before in allowed[action], 409, "invalid_transition")
            if action == "publish":
                data = row["details"]["config"]
                if collection == "policies":
                    verify_policy(tx, data)
                if collection == "provider-bindings":
                    require(
                        data["qualified"] and data["retention_approved"],
                        422,
                        "binding_not_qualified",
                    )
            row = tx.change(
                kind,
                row,
                state={"publish": "published", "disable": "disabled", "revoke": "revoked"}[action],
            )
    audit(tx, p, collection + "." + action, row["uid"])
    return public_config(row)


def catalog_check(binding, environment):
    catalog = MainSequenceClient.default().request(
        "GET", "model-providers/", params={"organization_environment_uid": environment}, timeout=10
    )
    for provider in catalog["providers"]:
        if provider["provider"] != binding["provider"] or not provider["enabled"]:
            continue
        credentials = provider.get("configured_credentials", [])
        authorized = any(
            c["uid"] == binding["credential_uid"]
            and c["authenticated"]
            and c["organization_environment_uid"] == environment
            for c in credentials
        )
        model = next(
            (m for m in provider["models"] if m.get("id", m.get("model")) == binding["model"]), None
        )
        return {
            "available": bool(authorized and model and model.get("enabled", True)),
            "native_pdf_qualified_by_operator": binding["qualified"],
            "provider_call": False,
        }
    return {"available": False, "provider_call": False}
