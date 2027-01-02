"""Scoped document history, frozen work, receipts and authorized reads."""

import json
import time

from . import engine
from .access import CONFIG, audit, authorize, grants
from .configuration import catalog_check, settings, transition
from .contracts import BASE
from .coordination import SLOTS, reserve_launch
from .native_pdf import MAX_BYTES
from .purchase import sha256
from .store import Fault, ParentOf, canonical, fingerprint, lookup, require

TERMINAL = {"completed", "failed", "cancelled", "needs_review", "expired"}
BATCH_END = {"completed", "partial", "failed", "cancelled"}
MEDIA = {"application/pdf", "image/png", "image/jpeg"}


def document_view(row):
    d = row["details"]
    return dict(
        document_uid=row["uid"],
        head_revision=d["head_revision"],
        head_version_uid=d["head_version_uid"],
    )


def version_view(row):
    return dict(
        version_uid=row["uid"],
        document_uid=row["parent"],
        **{
            k: row["details"][k]
            for k in (
                "source_revision",
                "byte_length",
                "media_type",
                "content_sha256",
                "page_count",
                "implicit_run_uid",
            )
        },
    )


def poll_delay(state):
    """Only the observer backs off. Recovery and worker leases are independent."""
    if state in ("starting", "launch_unknown", "discovering"):
        return 20
    if state in ("running", "queued"):
        return 10
    return 5


def run_view(row):
    d = row["details"]
    cfg = d["settings"]
    return dict(
        run_uid=row["uid"],
        version_uid=row["parent"],
        status=row["state"],
        stage=d["stage"],
        attempt_count=d["attempts"],
        purpose=cfg["purpose"],
        profile=cfg["profile_ref"],
        policy=cfg["policy_ref"],
        fields=cfg["fields"],
        warning_codes=d.get("warnings", []),
        error_code=d.get("error_code"),
        result_available=bool(d.get("result_uid") and d.get("expires", 0) > time.time()),
        batch_uid=d["batch_uid"],
        retry_after=poll_delay(row["state"]) if row["state"] not in TERMINAL else None,
        created=row["created"],
        preview=cfg["preview"],
    )


def batch_view(row):
    d = row["details"]
    url = f"{BASE}batches/{row['uid']}/"
    return dict(
        batch_uid=row["uid"],
        status=row["state"],
        status_url=url,
        results_url=url + "results/",
        job_uid=d.get("job_uid"),
        job_run_uid=d.get("job_run_uid"),
        total=d.get("total"),
        coverage=d["coverage"],
        created=row["created"],
        error_code=d.get("error_code"),
        retry_after=None if row["state"] in BATCH_END else poll_delay(row["state"]),
        storage=dict(
            kind="private_storage", schema="document-result@v1", access="authenticated_api"
        ),
    )


def item_view(item):
    d = item["details"]
    run = d.get("run_uid")
    return dict(
        item_uid=item["uid"],
        ordinal=d["ordinal"],
        version_uid=d.get("version_uid"),
        run_uid=run,
        reused=d.get("reused", False),
        status=item["state"],
        error_code=d.get("error_code"),
        publication_sequence=d.get("sequence"),
        result_url=f"{BASE}extractions/{run}/result/"
        if d.get("sequence") and d.get("expires", 0) > time.time()
        else None,
    )


def get_document(tx, p, external, *, discovered=False):
    key = ["discovered" if discovered else "external", external]
    return tx.find("document", p.scope, key) or tx.add(
        "document", p.scope, identity=key, head_version_uid=None, head_revision=0
    )


def verify_bytes(raw, meta):
    require(0 < len(raw) <= MAX_BYTES, 413, "input_size")
    require(
        sha256(raw) == meta["content_sha256"] and len(raw) == meta["byte_length"],
        409,
        "input_mismatch",
    )
    info = engine.decode(raw)
    require(info["media_type"] == meta["media_type"], 415, "media_mismatch")
    return info["page_count"]


def settings_reads(spec):
    return (
        lookup("policy_revision", CONFIG, identity=fingerprint(spec["policy"])),
        lookup("profile_revision", CONFIG, state="published"),
        lookup("binding_revision", CONFIG, state="published"),
        SLOTS,
    )


def receipt_reads(scope, operation, key):
    identity = fingerprint([operation, key])
    return (
        lookup("operation", scope, identity=identity),
        lookup("batch", scope, uid=ParentOf("operation", identity=identity)),
    )


def current_receipt(tx, scope, previous, digest):
    require(previous["details"]["digest"] == digest, 409, "idempotency_conflict")
    receipt = previous["details"]["receipt"]
    if previous["parent"] and receipt.get("batch_uid"):
        batch = tx.get("batch", scope, receipt["batch_uid"])
        if batch["details"].get("launch") or batch["state"] in BATCH_END:
            return dict(receipt, _reserved=(batch, None, None))
    return receipt


class Service:
    def __init__(
        self,
        store,
        vault,
        *,
        permissions=grants,
        artifacts=None,
        job_uid=None,
        environment=None,
        input_ttl=86400,
        model=engine.complete,
        launcher=None,
    ):
        self.store = store
        self.vault = vault
        self.permissions = permissions
        self.artifacts = artifacts
        self.job_uid = job_uid
        self.environment = environment
        self.input_ttl = input_ttl
        self.model = model
        self.launcher = launcher

    def principal(self, subject, installation=None):
        return authorize(subject, self.permissions, installation)

    def owner(self, row):
        p = self.principal(row["details"]["subject"], row["details"].get("installation"))
        require(p.scope == row["scope"], 403, "scope_changed")
        current_role = "preview" if row["details"]["settings"]["preview"] else "submit"
        p.allow(current_role, row["details"]["settings"]["purpose"])
        return p

    def replay(self, p, key, operation, body):
        def read(tx):
            previous = tx.find("operation", p.scope, [operation, key])
            if previous:
                require(
                    previous["details"]["digest"] == fingerprint(body), 409, "idempotency_conflict"
                )
                return previous["details"]["receipt"]

        return self.store.transact(read)

    def mutate(self, p, key, operation, body, fn, *, preload=(), first=None):
        require(key and len(key) <= 128, 422, "idempotency_key_required")
        request_hash = fingerprint(body)

        def commit(tx):
            previous = tx.find("operation", p.scope, [operation, key])
            if previous:
                return current_receipt(tx, p.scope, previous, request_hash)
            result = fn(tx)
            tx.add(
                "operation",
                p.scope,
                identity=[operation, key],
                parent=result["batch_uid"] if ("batch", result.get("batch_uid")) in tx.new else "",
                digest=request_hash,
                receipt=result,
                expires=time.time() + 7 * 86400,
            )
            audit(
                tx,
                p,
                operation,
                result.get("run_uid")
                or result.get("batch_uid")
                or result.get("uid")
                or result.get("document_uid", ""),
            )
            # Only the committing caller receives launch authority. The saved
            # receipt excludes the token, even when the network response is lost.
            batch_uid = result.get("batch_uid")
            if self.job_uid and ("batch", batch_uid) in tx.new:
                b = tx.get("batch", p.scope, batch_uid)
                return dict(result, _reserved=(*reserve_launch(tx, self, b), tx.successor()))
            return result

        return self.store.transact(commit, preload=preload, first=first)

    def configure(self, p, collection, key, action, body, match, idem):
        p.allow("publish" if action in ("disable", "publish", "revoke") else "configure")
        if action == "check":
            require(collection == "provider-bindings", 404, "not_found")
            row = self.store.transact(lambda tx: tx.get("binding_revision", CONFIG, key))
            require(match == str(row["revision"]), 412, "stale_revision")
            previous = self.replay(p, idem, "check:" + key, {"revision": row["revision"]})
            if previous:
                return previous
            check = catalog_check(row["details"]["config"], self.store.tenant["environment_uid"])
            return self.mutate(
                p, idem, "check:" + key, {"revision": row["revision"]}, lambda tx: check
            )
        return self.mutate(
            p,
            idem,
            f"{collection}/{key}/{action}",
            [body.data() if body else None, match],
            lambda tx: transition(tx, p, collection, key, action, body, match),
        )

    def capabilities(self, p):
        def read(tx):
            profiles = {
                r["details"]["ref"]: r["details"]["config"]
                for r in tx.rows("profile_revision", CONFIG, state="published")
            }
            bindings = {
                r["details"]["ref"]: r["details"]["config"]
                for r in tx.rows("binding_revision", CONFIG, state="published")
            }
            policies = []
            for row in tx.rows("policy_revision", CONFIG, state="published"):
                d = row["details"]
                cfg = d["config"]
                purposes = sorted(p.purposes.intersection(cfg["purposes"]))
                if (
                    "submit" in p.roles
                    and p.permits_policy(d["ref"])
                    and purposes
                    and cfg["binding"] in bindings
                    and set(cfg["profiles"]) <= profiles.keys()
                ):
                    policies.append(
                        dict(
                            ref=d["ref"],
                            profiles=[r for r in cfg["profiles"] if r in profiles],
                            purposes=purposes,
                            media=cfg["media"],
                            max_pages=cfg["max_pages"],
                            max_bytes=cfg["max_bytes"],
                            number_format=cfg["number_format"],
                            mode=bindings[cfg["binding"]]["mode"],
                        )
                    )
            return dict(
                api_version=1,
                roles=sorted(p.roles),
                profiles={r: profiles[r] for policy in policies for r in policy["profiles"]},
                policies=policies,
                result_versions=["document-result@v1"],
                inputs=["upload", "manifest"]
                + (["artifact", "artifact_prefix"] if self.artifacts and p.folders else []),
                max_pdf_pages=100,
                max_images=8,
                max_bytes=MAX_BYTES,
            )

        return self.store.transact(
            read,
            preload=tuple(
                lookup(kind, CONFIG, state="published")
                for kind in ("profile_revision", "policy_revision", "binding_revision")
            ),
        )

    def new_batch(self, tx, p, cfg, source_ref=None, total=None):
        return tx.add(
            "batch",
            p.scope,
            state="queued",
            subject=p.subject,
            installation=p.installation,
            settings=cfg,
            job_uid=self.job_uid,
            source_ref=source_ref,
            total=total,
            coverage="complete" if total is not None else "pending",
            epoch=0,
            lease_until=0,
            sequence=0,
            discovered=0,
            deadline=time.time() + 86400,
        )

    def start_run(self, tx, p, version, cfg, batch=None, ordinal=1):
        d = version["details"]
        require(d["expires"] > time.time(), 410, "input_expired")
        engine.mode_for(cfg, d["media_type"], d["page_count"], d["byte_length"])
        batch = batch or self.new_batch(tx, p, cfg, total=1)
        run = tx.add(
            "extraction",
            p.scope,
            parent=version["uid"],
            state="queued",
            settings=cfg,
            subject=p.subject,
            installation=p.installation,
            origin_artifact_uid=d.get("origin_artifact_uid"),
            batch_uid=batch["uid"],
            stage="queued",
            attempts=0,
            epoch=0,
            lease_until=0,
            due=0,
        )
        tx.add(
            "batch_item",
            p.scope,
            parent=batch["uid"],
            state="queued",
            identity=[batch["uid"], ordinal],
            run_uid=run["uid"],
            version_uid=version["uid"],
            ordinal=ordinal,
        )
        return run

    def attach_item(self, tx, p, version, batch, ordinal):
        """Reuse only a published result for this exact scoped version and policy snapshot."""
        cfg = batch["details"]["settings"]
        d = version["details"]
        require(d["expires"] > time.time(), 410, "input_expired")
        prior = (
            []
            if ("document_version", version["uid"]) in tx.new
            else tx.rows("extraction", p.scope, parent=version["uid"])
        )
        for run in reversed(prior):
            info = run["details"]
            if (
                info["settings"]["digest"] != cfg["digest"]
                or run["state"] not in ("completed", "needs_review")
                or not info.get("result_uid")
                or info["expires"] <= time.time()
            ):
                continue
            batch = tx.get("batch", p.scope, batch["uid"])
            sequence = batch["details"]["sequence"] + 1
            tx.add(
                "batch_item",
                p.scope,
                parent=batch["uid"],
                state=run["state"],
                identity=[batch["uid"], ordinal],
                run_uid=run["uid"],
                version_uid=version["uid"],
                ordinal=ordinal,
                reused=True,
                sequence=sequence,
                expires=info["expires"],
            )
            tx.change("batch", batch, sequence=sequence)
            return
        return self.start_run(tx, p, version, cfg, batch, ordinal)

    def enqueue(self, p, idem, body, preview=None, match=None):
        spec = body.data()
        p.allow("submit", spec["purpose"])
        if preview:
            p.allow("preview")

        def new(tx):
            draft = tx.get("policy_revision", CONFIG, preview) if preview else None
            if draft:
                require(
                    draft["state"] == "draft" and str(draft["revision"]) == match,
                    412,
                    "stale_revision",
                )
            cfg = settings(tx, p, spec, draft)
            return run_view(
                self.start_run(tx, p, tx.get("document_version", p.scope, spec["version_uid"]), cfg)
            )

        operation = "extraction:" + (preview or "")
        reads = [
            *receipt_reads(p.scope, operation, idem),
            *settings_reads(spec),
            lookup("document_version", p.scope, uid=spec["version_uid"]),
        ]
        if preview:
            reads.append(lookup("policy_revision", CONFIG, uid=preview))
        return self.mutate(p, idem, operation, [spec, match], new, preload=reads)

    def admit_batch(self, p, idem, body):
        spec = body.data()
        p.allow("submit", spec["purpose"])
        selector = spec["source"]
        if selector["kind"] == "artifact_prefix":
            require(self.artifacts, 422, "artifacts_disabled")
            self.artifacts.allowed(p, selector["bucket_uid"], selector["prefix"])
        else:
            ids = [
                i.get("version_uid") or (i["external_key"], i["source_revision"])
                for i in selector["items"]
            ]
            require(len(ids) == len(set(ids)), 422, "duplicate_item")
            require(
                self.artifacts or all("version_uid" in i for i in selector["items"]),
                422,
                "artifacts_disabled",
            )
        require(idem and len(idem) <= 128, 422, "idempotency_key_required")
        reads = (*receipt_reads(p.scope, "batch", idem), *settings_reads(spec))

        def preflight(tx):
            previous = tx.find("operation", p.scope, ["batch", idem])
            if previous:
                return current_receipt(tx, p.scope, previous, fingerprint(spec)), None
            settings(tx, p, spec)
            return None, tx

        previous, snapshot = self.store.transact(preflight, preload=reads)
        if previous:
            return previous
        ref = self.vault.put(canonical(selector).encode())

        def create(tx):
            return batch_view(self.new_batch(tx, p, settings(tx, p, spec), ref))

        return self.mutate(p, idem, "batch", spec, create, preload=reads, first=snapshot)

    def stage(self, p, meta, upload, *, persist=True):
        src = meta["input"]
        if src["kind"] == "artifact":
            require(upload is None and self.artifacts, 422, "artifact_unavailable")
            raw = self.artifacts.read(p, src["artifact_uid"])
        else:
            require(upload is not None, 422, "file_required")
            raw = upload
        count = verify_bytes(raw, meta)
        return (self.vault.put(raw) if persist else None), count

    def save_copy(self, tx, p, version, meta, ref):
        require(ref, 410, "input_expired")
        d = version["details"]
        require(
            all(meta[k] == d[k] for k in ("content_sha256", "media_type", "byte_length")),
            409,
            "input_mismatch",
        )
        require(
            meta["input"].get("artifact_uid") == d.get("origin_artifact_uid")
            or meta["input"]["kind"] == "upload",
            409,
            "source_conflict",
        )
        expiry = time.time() + self.input_ttl
        copy = tx.add(
            "input_copy",
            p.scope,
            parent=version["uid"],
            ref=ref,
            expires=expiry,
            artifact_uid=meta["input"].get("artifact_uid"),
        )
        return tx.change("document_version", version, copy_uid=copy["uid"], expires=expiry)

    def register(self, tx, p, doc, meta, ref, count, cfg=None):
        ident = [doc["uid"], meta["source_revision"]]
        previous = (
            None
            if ("document", doc["uid"]) in tx.new
            else tx.find("document_version", p.scope, ident)
        )
        if previous:
            prev = previous["details"]
            require(
                all(prev[k] == meta[k] for k in ("content_sha256", "media_type", "byte_length")),
                409,
                "revision_conflict",
            )
            require(
                prev.get("origin_artifact_uid") == meta["input"].get("artifact_uid"),
                409,
                "source_conflict",
            )
            if cfg:
                require(
                    prev.get("implicit_digest") == cfg["digest"],
                    409,
                    "explicit_extraction_required",
                )
            return previous, doc
        head = doc["details"]["head_revision"]
        require(meta.get("expected_head_revision", head) == head, 409, "head_conflict")
        v = tx.add(
            "document_version",
            p.scope,
            parent=doc["uid"],
            identity=ident,
            **{
                k: meta[k]
                for k in ("source_revision", "content_sha256", "byte_length", "media_type")
            },
            page_count=count,
            implicit_run_uid=None,
            origin_artifact_uid=meta["input"].get("artifact_uid"),
        )
        v = self.save_copy(tx, p, v, meta, ref)
        if meta.get("advance_head", True):
            doc = tx.change("document", doc, head_revision=head + 1, head_version_uid=v["uid"])
        if cfg:
            run = self.start_run(tx, p, v, cfg)
            v = tx.change(
                "document_version", v, implicit_run_uid=run["uid"], implicit_digest=cfg["digest"]
            )
        return v, doc

    def ingest(self, p, idem, doc_id, body, raw, copy_id=None):
        p.allow("submit")
        meta = body.data()
        spec = meta.get("extraction")
        if spec:
            p.allow("submit", spec["purpose"])
        operation = f"version/{doc_id}/{copy_id or ''}"
        require(idem and len(idem) <= 128, 422, "idempotency_key_required")
        reads = [
            *receipt_reads(p.scope, operation, idem),
            lookup("document", p.scope, uid=doc_id),
            lookup("document_version", p.scope, uid=copy_id)
            if copy_id
            else lookup(
                "document_version", p.scope, identity=fingerprint([doc_id, meta["source_revision"]])
            ),
        ]
        if spec:
            reads.extend(settings_reads(spec))

        def preflight(tx):
            tx.get("document", p.scope, doc_id)
            origin = None
            if copy_id:
                existing = tx.get("document_version", p.scope, copy_id)
                require(existing["parent"] == doc_id, 404, "not_found")
                origin = existing["details"].get("origin_artifact_uid")
            previous = tx.find("operation", p.scope, [operation, idem])
            if previous:
                return current_receipt(tx, p.scope, previous, fingerprint(meta)), origin, None
            if spec:
                settings(tx, p, spec)
            return None, origin, tx

        if raw is not None:
            require(
                sha256(raw) == meta["content_sha256"] and len(raw) == meta["byte_length"],
                409,
                "input_mismatch",
            )
        previous, origin, snapshot = self.store.transact(preflight, preload=reads)
        source = meta["input"].get("artifact_uid")
        if origin != source:
            self.authorize_source(p, origin)
        if previous:
            self.authorize_source(p, source)
            return previous
        # A distinct delivery of an existing revision still verifies the exact
        # bytes. register() cannot attach another copy to that immutable version.
        known = not copy_id and snapshot.find(
            "document_version", p.scope, [doc_id, meta["source_revision"]]
        )
        ref, count = self.stage(p, meta, raw, persist=not known)

        def write(tx):
            doc = tx.get("document", p.scope, doc_id)
            if copy_id:
                v = tx.get("document_version", p.scope, copy_id)
                require(v["parent"] == doc_id, 404, "not_found")
                v = self.save_copy(tx, p, v, meta, ref)
                return dict(
                    document_uid=doc_id, version_uid=copy_id, copy_uid=v["details"]["copy_uid"]
                )
            cfg = settings(tx, p, spec) if spec else None
            v, doc = self.register(tx, p, doc, meta, ref, count, cfg)
            result = dict(**document_view(doc), version_uid=v["uid"])
            if spec:
                result.update(
                    run_view(tx.get("extraction", p.scope, v["details"]["implicit_run_uid"]))
                )
            return result

        return self.mutate(p, idem, operation, meta, write, preload=reads, first=snapshot)

    def authorize_source(self, p, key):
        if key:
            require(self.artifacts, 403, "artifacts_disabled")
            self.artifacts.authorize(p, key)

    def original(self, p, version, copy=None):
        copy = copy or self.store.transact(
            lambda tx: tx.get("input_copy", p.scope, version["details"]["copy_uid"])
        )
        require(
            copy["scope"] == p.scope
            and copy["parent"] == version["uid"]
            and copy["uid"] == version["details"]["copy_uid"],
            409,
            "input_mismatch",
        )
        d = copy["details"]
        require(d["expires"] > time.time() and d["ref"], 410, "input_expired")
        for key in {d["artifact_uid"], version["details"].get("origin_artifact_uid")}:
            self.authorize_source(p, key)
        raw = self.vault.get(d["ref"])
        require(sha256(raw) == version["details"]["content_sha256"], 409, "input_digest_mismatch")
        return raw

    def run(self, tx, p, key, role="read"):
        row = tx.get("extraction", p.scope, key)
        p.allow(role, row["details"]["settings"]["purpose"])
        return row

    def result(self, p, key, citation=None):
        role = "evidence" if citation else "read"

        def load(tx):
            run = self.run(tx, p, key, role)
            if run["state"] not in TERMINAL:
                raise Fault(202, "result_pending")
            require(run["state"] != "expired", 410, "result_expired")
            require(run["details"].get("result_uid"), 404, "result_unavailable")
            result = tx.get("result", p.scope, run["details"]["result_uid"])
            require(result["parent"] == key, 409, "result_mismatch")
            d = result["details"]
            require(d["expires"] > time.time() and d["ref"], 410, "result_expired")
            v = tx.get("document_version", p.scope, run["parent"])
            audit(tx, p, role, key)
            copy = tx.get("input_copy", p.scope, v["details"]["copy_uid"]) if citation else None
            return d, v, copy

        version_key = ParentOf("extraction", uid=key)
        reads = [
            lookup("extraction", p.scope, uid=key),
            lookup("result", p.scope, parent=key),
            lookup("document_version", p.scope, uid=version_key),
        ]
        if citation:
            reads.append(lookup("input_copy", p.scope, parent=version_key))
        d, v, copy = self.store.transact(load, preload=reads)
        if citation:
            raw = self.original(p, v, copy)
        else:
            self.authorize_source(p, v["details"].get("origin_artifact_uid"))
        data = self.vault.get(d["ref"])
        require(sha256(data) == d["digest"], 409, "result_digest_mismatch")
        payload = json.loads(data)
        if payload.get("schema_version") == "private-result@1":
            payload = payload["result"]
        require(
            payload["run_uid"] == key
            and payload["version_uid"] == v["uid"]
            and payload["document_uid"] == v["parent"]
            and payload["content_sha256"] == v["details"]["content_sha256"]
            and payload["page_count"] == v["details"]["page_count"],
            409,
            "result_mismatch",
        )
        if citation:
            if isinstance(citation, list):
                return engine.replay_many(raw, payload, citation)
            return engine.replay_evidence(raw, payload, citation)
        return payload

    def batch(self, tx, p, key, role="read"):
        batch = tx.get("batch", p.scope, key)
        p.allow(role, batch["details"]["settings"]["purpose"])
        return batch

    def progress(self, p, key):
        states = lookup("batch_item", p.scope, parent=key, count_states=True)
        # Fetch at most one indexed item in the same snapshot as the counts.
        # The batch may still be discovering its remaining members.
        first = lookup("batch_item", p.scope, parent=key, identity=fingerprint([key, 1]))

        def read(tx):
            batch = self.batch(tx, p, key)
            counts = tx.summary(states)
            single = None
            if batch["details"]["total"] == 1:
                single = next(iter(tx.summary(first).values()), None)
            executions = tx.rows("batch_execution", p.scope, parent=key)
            return dict(
                **batch_view(batch),
                counts=counts,
                finished=sum(counts.get(k, 0) for k in TERMINAL),
                published=batch["details"]["sequence"],
                single_item=item_view(single) if single else None,
                job_runs=[
                    e["details"].get("job_run_uid")
                    for e in executions
                    if e["details"].get("job_run_uid")
                ],
            )

        return self.store.transact(
            read,
            preload=(
                lookup("batch", p.scope, uid=key),
                states,
                first,
                lookup("batch_execution", p.scope, parent=key),
            ),
        )

    def cancel(self, p, key, batch, idem):
        self.store.transact(lambda tx: (self.batch if batch else self.run)(tx, p, key, "cancel"))

        def apply(tx):
            if batch:
                b = self.batch(tx, p, key, "cancel")
                if b["state"] not in BATCH_END:
                    state = (
                        "cancelled"
                        if not b["details"].get("launch")
                        and not tx.rows("batch_item", p.scope, parent=key)
                        else "cancelling"
                    )
                    b = tx.change("batch", b, state=state, cancelled=True, due=0)
                return batch_view(b)
            r = self.run(tx, p, key, "cancel")
            if r["state"] not in TERMINAL:
                r = tx.change("extraction", r, state="cancelled", stage="cancelled")
            return run_view(r)

        return self.mutate(p, idem, ("cancel_batch:" if batch else "cancel_run:") + key, {}, apply)
