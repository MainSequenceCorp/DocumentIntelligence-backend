"""Transactional batch dispatch, fenced processing and scheduled recovery."""

import json
import random
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from itertools import chain, islice
from queue import SimpleQueue
from threading import Event, Lock, Thread
from uuid import UUID

from mainsequence.client import InferenceClient, Job, JobRun
from mainsequence.client.exceptions import ApiError
from mainsequence.client.inference import InferenceExecutionError
from mainsequence.client.utils import AuthError

from . import engine
from .access import CONFIG
from .configuration import current
from .coordination import BATCH_SLOTS, LEASE, SLOTS, lease_expiry, reserve_launch
from .native_pdf import MAX_BYTES
from .purchase import ReviewRequired, sha256
from .responses import Result
from .service import BATCH_END, TERMINAL, batch_view, get_document, verify_bytes
from .store import BudgetUsage, Fault, canonical, fingerprint, lookup, require, uid


def launch(svc, key, scope=None):
    """Claim a capacity slot before the network boundary."""

    def reserve(tx):
        b, token = reserve_launch(tx, svc, tx.get("batch", scope, key))
        return b, token, tx.successor() if token else None

    b, token, snapshot = svc.store.transact(
        reserve,
        preload=(lookup("batch", scope, uid=key), SLOTS),
    )
    return start_reserved(svc, b, token, snapshot)


def start_reserved(svc, b, token, snapshot):
    key = b["uid"]
    if not token:
        return b
    try:
        if svc.launcher:
            job = svc.launcher
        else:
            remote = Job.get_by_uid(svc.job_uid, timeout=5)
            require(
                remote.organization_environment_uid == svc.store.tenant["environment_uid"],
                403,
                "environment_mismatch",
            )
            job = remote.run_job
        result = job(timeout=5, command_args=["--batch-uid", key, "--launch-uid", token])
        run_id = str(UUID(result["job_run_uid"]))
        status = "starting"
    except (ApiError, AuthError, Fault) as exc:
        run_id = None
        status = (
            "queued"
            if isinstance(exc, (AuthError, Fault))
            or exc.status_code in (400, 401, 403, 404, 422, 429)
            else "launch_unknown"
        )
    except Exception:
        run_id = None
        status = "launch_unknown"

    def confirm(tx):
        batch = tx.get("batch", b["scope"], key)
        if batch["details"].get("launch") != token or batch["details"].get("owner"):
            return batch
        execution = tx.get("batch_execution", b["scope"], token)
        if status == "queued":
            tx.change("batch_execution", execution, state="refused", ended=time.time())
            return tx.change(
                "batch",
                batch,
                state=status,
                launch=None,
                lease_until=0,
                due=time.time() + 60,
                error_code="launch_refused",
            )
        tx.change("batch_execution", execution, state=status, job_run_uid=run_id)
        return tx.change("batch", batch, state=status, job_run_uid=run_id)

    return svc.store.transact(
        confirm,
        first=snapshot,
        preload=(
            lookup("batch", b["scope"], uid=key),
            lookup("batch_execution", b["scope"], uid=token),
        ),
    )


def dispatch(svc, p, receipt):
    key = receipt["batch_uid"]
    reserved = receipt.pop("_reserved", None)
    if reserved:
        b = start_reserved(svc, *reserved)
    elif svc.job_uid:
        b = launch(svc, key, p.scope)
    else:
        b = svc.store.transact(lambda tx: tx.get("batch", p.scope, key))
    info = batch_view(b)
    if "run_uid" in receipt:
        return dict(
            receipt,
            retry_after=info["retry_after"],
            job_uid=info["job_uid"],
            job_run_uid=info["job_run_uid"],
            results_url=info["results_url"],
        )
    return info


@dataclass
class Discovery:
    selector: dict
    candidates: list
    coverage: str
    checkpoint: dict


@dataclass
class Prepared:
    raw: bytes
    request: dict
    images: list

    @property
    def digest(self):
        return fingerprint(self.request)


class PublicationInterrupted(RuntimeError):
    """Stop the worker until recovery has inspected the private result."""


def provider_failure(response):
    """Keep operator diagnostics finite. Provider text may contain the original."""
    if response.status == "unknown":
        return "needs_review", "dispatch_unknown"
    code = getattr(response, "error_code", None)
    if code in ("provider_http_400", "provider_http_413", "provider_http_422"):
        return "failed", "provider_input_refused"
    if code in ("provider_http_401", "provider_http_403"):
        return "failed", "provider_access_denied"
    if code == "provider_http_429":
        return "failed", "provider_throttled"
    if code in ("provider_http_500", "provider_http_502", "provider_http_503", "provider_http_504"):
        return "failed", "provider_unavailable"
    return "failed", "provider_failed"


@dataclass(frozen=True)
class Publication:
    """Only metadata from a verified private result may enter a transaction."""

    item: dict
    attempt: str
    result_key: str | None
    reservation: str
    request_uid: str
    conversation_uid: str | None
    status: str
    usage: dict
    ref: str
    digest: str
    warnings: list


def private_result(payload, attempt, result_key):
    """Bind the canonical JSON to the attempt before any private I/O."""
    if result_key is None:  # Older in-flight work keeps its original format.
        return canonical(payload).encode()
    return canonical(
        {
            "schema_version": "private-result@1",
            "result": payload,
            "binding": fingerprint([attempt, result_key, payload]),
        }
    ).encode()


# Never commit intent for more calls than the worker can launch immediately.
DOCUMENT_SLOTS = 2
# Four records per reopened input plus the batch, lease and policy fit one
# 500-row read in the usual case. Older copies can require additional pages.
INPUT_WINDOW = 100
STAGING_BYTES = 2 * MAX_BYTES


class BatchWorker:
    def __init__(self, svc, key, launch_uid=None, job_run_uid=None):
        self.svc = svc
        self.key = key
        self.launch = launch_uid
        self.job_run = job_run_uid
        self.owner = uid()
        self.stop = Event()
        self.renewed = Event()
        self.lease_lock = Lock()
        self.execution = None
        self.writer = Lock()
        self.prediction = None
        self.staged = {}
        self.sealed_ids = ()
        self.input_page = None
        self.ready = []
        self.buffered = 0
        self.end = time.monotonic() + 1680

    def claimable(self, tx):
        b = tx.get("batch", None, self.key)
        d = b["details"]
        require(b["state"] not in BATCH_END and not d.get("owner"), 409, "already_claimed")
        token = self.launch
        if self.svc.job_uid:
            require(
                token
                and token == d.get("launch")
                and self.job_run
                and d.get("job_run_uid") in (None, self.job_run),
                409,
                "invalid_launch",
            )
            execution = tx.get("batch_execution", b["scope"], token)
            require(execution["parent"] == self.key, 409, "invalid_launch")
        else:
            require(
                not token and not d.get("launch") and d.get("due", 0) <= time.time(), 409, "not_due"
            )
            busy = sum(
                bool(r["details"].get("owner")) for r in tx.rows("batch", None, capacity=True)
            )
            require(busy < BATCH_SLOTS, 429, "capacity")
            tx.free_slots = BATCH_SLOTS - busy
        return b

    def claim(self, tx, **changes):
        return self.claim_checked(tx, self.claimable(tx), **changes)

    def claim_checked(self, tx, b, **changes):
        d = b["details"]
        token = self.launch
        if self.svc.job_uid:
            execution = tx.get("batch_execution", b["scope"], token)
            tx.change("batch_execution", execution, state="running", job_run_uid=self.job_run)
        else:
            token = tx.add("batch_execution", b["scope"], parent=self.key, state="running")["uid"]
        return tx.change(
            "batch",
            b,
            state="discovering" if d["total"] is None else "running",
            job_run_uid=self.job_run,
            launch=token,
            owner=self.owner,
            execution_lease=True,
            **changes,
            epoch=d["epoch"] + 1,
            lease_until=time.time() + LEASE,
        )

    def checkpoint(
        self, fn, *rows, policy=False, first=None, predict=False, prime=False, closing=False
    ):
        reads = [
            lookup("batch", self.scope, uid=self.key),
            lookup("batch_execution", self.scope, uid=self.launch),
            *rows,
        ]
        if policy:
            reads.extend(lookup(kind, CONFIG, uid=key) for kind, key in self.revisions.items())
        # Only the checkpoint is serialized. Downloads and model calls remain parallel.
        with self.writer:
            if predict:
                first, self.prediction = self.prediction, None
            if closing:
                # No more dispatches. Drain a renewal already in flight and
                # prevent the timer from writing after the terminal commit.
                # Only a confirmed CAS can replace a predicted lease. The
                # partition, owner, epoch and exact execution checks still apply.
                with self.lease_lock:
                    self.stop.set()
                    if first and first.predicted and self.execution:
                        first.loaded["batch_execution", self.launch] = self.execution
            value, committed = self.svc.store.transact(
                lambda tx: (fn(tx), tx), preload=reads, first=first
            )
            if committed.pending:
                if predict and committed is not first:
                    if first and first.revision == committed.revision:
                        # The peer may be absent from a refilled window. At the
                        # exact same revision retain known rows, never the
                        # abandoned mutation's pending changes or quota deltas.
                        self.prediction = first.projection()
                    else:
                        self.input_page = None
                self.prediction = committed.successor(self.prediction)
            elif prime:
                self.prediction = committed.projection(self.prediction)
                self.input_page = committed
            return value

    def fence(self, tx):
        b = tx.get("batch", self.scope, self.key)
        d = b["details"]
        require(
            d.get("owner") == self.owner
            and d["epoch"] == self.epoch
            and lease_expiry(b, tx.get("batch_execution", self.scope, d["launch"])) > time.time(),
            409,
            "lease_lost",
        )
        return b

    def renew_lease(self):
        with self.lease_lock:
            if self.stop.is_set():
                return
            revision = self.execution["revision"]
            updated = self.svc.store.renew(
                self.scope, self.key, self.launch, LEASE, revision=revision
            )
            self.execution = dict(self.execution, revision=revision + 1, updated=updated)
            self.renewed.set()

    def heartbeat(self):
        while not self.stop.wait(30):
            try:
                self.renew_lease()
            except Exception:
                self.stop.set()

    def authorize(self, tx, b):
        d = b["details"]
        require(not d.get("cancelled"), 409, "cancelled")
        require(d["deadline"] > time.time(), 409, "deadline_exceeded")
        p = self.svc.owner(b)
        current(tx, p, d["settings"])
        return p

    def open_batch(self):
        """Read the authorized selector before claiming. No source bytes until commit."""
        reads = (
            lookup("batch", None, uid=self.key),
            lookup("batch_execution", None, uid=self.launch)
            if self.launch
            else lookup("batch", None, capacity=True),
            *(
                lookup(kind, CONFIG, state="published")
                for kind in ("binding_revision", "profile_revision", "policy_revision")
            ),
        )

        def inspect(tx):
            b = self.claimable(tx)
            if b["details"]["total"] is not None or b["details"].get("cancelled"):
                return tx, b, None, None
            try:
                return tx, b, self.authorize(tx, b), None
            except Fault as exc:
                return tx, b, None, exc.code

        snapshot, original, p, problem = self.svc.store.transact(inspect, preload=reads)
        plan = None
        if p:
            try:
                plan = self.list_sources(p, original["details"])
            except Fault as exc:
                problem = exc.code
            except Exception:
                problem = "discovery_failed"

        def acquire(tx):
            b = self.claimable(tx)
            if b["details"].get("cancelled"):
                return self.claim_checked(tx, b), None, None
            if tx is not snapshot:
                # A concurrent launch confirmation may only change job metadata.
                # Never replace another execution's frozen membership.
                for field in (
                    "source_ref",
                    "membership_ref",
                    "single_artifact_uid",
                    "discovered",
                    "total",
                    "epoch",
                ):
                    require(
                        b["details"].get(field) == original["details"].get(field),
                        409,
                        "already_claimed",
                    )
                if plan:
                    try:
                        self.authorize(tx, b)
                    except Fault as exc:
                        return self.claim_checked(tx, b), None, exc.code
            return self.claim_checked(tx, b, **(plan.checkpoint if plan else {})), plan, problem

        result, committed = self.svc.store.transact(
            lambda tx: (acquire(tx), tx), preload=reads, first=snapshot
        )
        batch = result[0]
        self.execution = committed.get(
            "batch_execution", batch["scope"], batch["details"]["launch"]
        )
        return result

    def list_sources(self, p, d):
        svc = self.svc
        selector = json.loads(svc.vault.get(d["source_ref"]))
        if selector["kind"] == "manifest":
            return Discovery(selector, selector["items"], "complete", {})
        if d.get("single_artifact_uid"):
            return Discovery(
                selector, [{"discovered": d["single_artifact_uid"]}], d["coverage"], {}
            )
        if d.get("membership_ref"):
            return Discovery(
                selector, json.loads(svc.vault.get(d["membership_ref"])), d["coverage"], {}
            )
        seen = {}
        coverage = "complete"
        try:
            for key in svc.artifacts.browse(p, selector):
                key = str(UUID(key))
                if key in seen:
                    continue
                if len(seen) >= 1000:
                    coverage = "partial"
                    break
                seen[key] = {"discovered": key}
        except Exception:
            coverage = "partial"
        candidates = list(seen.values())
        changes = {"coverage": coverage}
        if len(candidates) == 1:
            # The same opaque platform UID already links the version to its source.
            changes["single_artifact_uid"] = candidates[0]["discovered"]
        else:
            changes["membership_ref"] = svc.vault.put(canonical(candidates).encode())
        return Discovery(selector, candidates, coverage, changes)

    def capture(self, p, candidate, selector, tx):
        svc = self.svc
        if "version_uid" in candidate:
            version = tx.get("document_version", p.scope, candidate["version_uid"])
            svc.authorize_source(p, version["details"].get("origin_artifact_uid"))
            return None, None, None, None
        if "discovered" in candidate:
            key = candidate["discovered"]
            raw = svc.artifacts.read(p, key, selector)
            info = engine.decode(raw)
            digest = sha256(raw)
            meta = dict(
                external_key="artifact:" + key,
                source_revision=digest,
                content_sha256=digest,
                media_type=info["media_type"],
                byte_length=len(raw),
                input=dict(kind="artifact", artifact_uid=key, artifact_revision="sha256:" + digest),
            )
            count = info["page_count"]
            doc = tx.find("document", p.scope, ["discovered", meta["external_key"]])
            head = doc and doc["details"]["head_version_uid"]
            if head:
                current_version = tx.get("document_version", p.scope, head)
                d = current_version["details"]
                if (
                    current_version["parent"] == doc["uid"]
                    and d["source_revision"] == digest
                    and d["content_sha256"] == digest
                    and d.get("origin_artifact_uid") == key
                    and d["expires"] > time.time() + LEASE
                ):
                    # Reuse the pinned private copy after verifying fresh bytes.
                    # register() still checks identity and metadata at commit.
                    return meta, None, count, raw
        else:
            meta = candidate
            raw = svc.artifacts.read(p, meta["input"]["artifact_uid"])
            count = verify_bytes(raw, meta)
        return meta, svc.vault.put(raw), count, raw

    def discover(self, b, plan):
        if not plan:
            return
        total = len(plan.candidates)
        offset = b["details"]["discovered"]
        group = plan.candidates[offset:]
        # Preload the whole frozen membership with scoped IN predicates. A
        # single guarded transaction registers every captured input in order.
        identities = []
        versions = []
        for candidate in group:
            if "version_uid" in candidate:
                versions.append(candidate["version_uid"])
            else:
                identity = (
                    ["discovered", "artifact:" + candidate["discovered"]]
                    if "discovered" in candidate
                    else ["external", candidate["external_key"]]
                )
                identities.append(fingerprint(identity))
        reads = [lookup("batch_item", self.scope, parent=self.key), self.budget_read()]
        if identities:
            reads.append(lookup("document", self.scope, identity=tuple(identities)))
        if versions:
            reads.append(lookup("document_version", self.scope, uid=tuple(versions)))

        def inspect(tx):
            b = self.fence(tx)
            heads = tuple(
                row["details"]["head_version_uid"]
                for (kind, _), row in tx.loaded.items()
                if kind == "document" and row["details"].get("head_version_uid")
            )
            if heads:
                tx.prefetch(lookup("document_version", self.scope, uid=heads))
            return tx, b

        snapshot, batch = self.checkpoint(inspect, *reads, policy=True)
        staged = []
        prepared = {}
        principal = None
        for index, candidate in enumerate(group, offset + 1):
            if self.stop.is_set():
                return
            if time.monotonic() >= self.end:
                break
            if self.renewed.is_set():
                # Long transfers may span a lease renewal. Refresh cancellation,
                # policy and the lease without repeating the prior transfers.
                self.renewed.clear()
                snapshot, batch = self.checkpoint(inspect, *reads, policy=True)
            principal = self.authorize(snapshot, batch)
            try:
                meta, ref, count, raw = self.capture(principal, candidate, plan.selector, snapshot)
                if (
                    raw
                    and ref
                    and not offset
                    and len(prepared) < DOCUMENT_SLOTS
                    and (total == 1 or self.buffered + len(raw) <= STAGING_BYTES)
                ):
                    # Prepare only the first available slots. No model or quota
                    # side effect occurs until the entire registration commits.
                    prepared[index] = Prepared(
                        raw, *engine.prepare(raw, dict(meta, page_count=count), self.settings)
                    )
                if raw and self.buffered + len(raw) <= STAGING_BYTES:
                    self.buffered += len(raw)
                else:
                    raw = None
                staged.append((index, candidate, meta, ref, count, raw, None))
            except Exception as exc:
                code = exc.code if isinstance(exc, Fault) else "source_unavailable"
                staged.append((index, candidate, None, None, None, None, code))

        last = offset + len(staged) == total
        if not staged and not last:
            return

        def attach(tx):
            b = self.fence(tx)
            # All captures belong to the same batch partition. Validate again
            # after an intervening business write before committing any of them.
            p = principal if tx is snapshot else self.authorize(tx, b)
            self.prefetch_history(tx, staged, versions)
            buffered = {}
            run = None
            for index, candidate, meta, ref, count, raw, error in staged:
                try:
                    with tx.savepoint():
                        if error:
                            raise Fault(422, error)
                        if meta:
                            doc = get_document(
                                tx, p, meta["external_key"], discovered="discovered" in candidate
                            )
                            version, _ = self.svc.register(tx, p, doc, meta, ref, count)
                            if version["details"]["expires"] <= time.time():
                                version = self.svc.save_copy(tx, p, version, meta, ref)
                        else:
                            version = tx.get(
                                "document_version", self.scope, candidate["version_uid"]
                            )
                        run = self.svc.attach_item(tx, p, version, b, index)
                        if run and raw:
                            buffered[version["uid"]] = (version, raw)
                except Fault as exc:
                    if exc.status >= 500:
                        raise
                    tx.add(
                        "batch_item",
                        self.scope,
                        parent=self.key,
                        state="failed",
                        identity=[self.key, index],
                        ordinal=index,
                        error_code=exc.code,
                    )
            changes = dict(discovered=offset + len(staged))
            if last:
                changes.update(state="running", total=total, coverage=plan.coverage)
            b = tx.change("batch", b, **changes)
            sealed, ready = None, []
            if last:
                items = tx.rows("batch_item", self.scope, parent=self.key)
                for item in items:
                    data = prepared.get(item["details"]["ordinal"])
                    if not data or item["state"] in TERMINAL:
                        continue
                    if self.stop.is_set() or time.monotonic() >= self.end:
                        break
                    try:
                        with tx.savepoint():
                            work = self.dispatch_ready(tx, item, data)
                            if work:
                                ready.append((item, work))
                                buffered.pop(item["details"]["version_uid"], None)
                    except Fault as exc:
                        if exc.status >= 500 or exc.code == "lease_lost":
                            raise
                        self.finish(
                            tx, item["uid"], "failed", exc.code, {}, None, None, [], None, False
                        )
                sealed = (b, tx.rows("batch_item", self.scope, parent=self.key))
            return sealed, ready, buffered

        try:
            sealed, self.ready, buffered = self.checkpoint(
                attach, *reads, policy=True, first=None if self.renewed.is_set() else snapshot
            )
        except Fault:
            raise
        except Exception:
            # A lost registration reply may already include active intents.
            # Do not mark the whole queue as a failed discovery.
            raise PublicationInterrupted("registration_uncertain") from None
        self.staged.update(buffered)
        if sealed:
            # Keep just this batch's active records, regardless of how many
            # historical versions were read. New attempts are added as we go.
            keep = {("batch", self.key), ("batch_execution", self.launch), *self.revisions.items()}
            self.sealed_ids = tuple(item["uid"] for item in sealed[1])
            keep.update(("batch_item", key) for key in self.sealed_ids)
            for item in sealed[1]:
                if item["state"] not in TERMINAL:
                    keep.update(
                        (
                            ("document_version", item["details"]["version_uid"]),
                            ("extraction", item["details"]["run_uid"]),
                        )
                    )
            for _, work in self.ready:
                saved = work[3]
                keep.add(("attempt", saved["attempt"]))
                keep.add(("budget_reservation", saved["reservation"]))
            self.prediction.loaded = {k: v for k, v in self.prediction.loaded.items() if k in keep}
        return sealed

    def prefetch_history(self, tx, staged, versions):
        """Resolve existing versions and their reuse candidates in sets."""
        documents = {
            row["identity"]: row["uid"]
            for (kind, _), row in tx.loaded.items()
            if kind == "document" and row["scope"] == self.scope
        }
        identities = set()
        for _, candidate, meta, *_ in staged:
            if meta:
                kind = "discovered" if "discovered" in candidate else "external"
                doc = documents.get(fingerprint([kind, meta["external_key"]]))
                if doc:
                    identities.add(fingerprint([doc, meta["source_revision"]]))
        if identities:
            tx.prefetch(lookup("document_version", self.scope, identity=tuple(sorted(identities))))
        existing = set(versions)
        existing.update(
            row["uid"]
            for (kind, _), row in tx.loaded.items()
            if kind == "document_version" and row["identity"] in identities
        )
        if existing:
            tx.prefetch(lookup("extraction", self.scope, parent=tuple(sorted(existing))))

    def budget_read(self):
        return BudgetUsage(self.scope, str(int(time.time() // 86400)))

    def begin(self, tx, item_id):
        b = self.fence(tx)
        item = tx.get("batch_item", self.scope, item_id)
        run = tx.get("extraction", self.scope, item["details"]["run_uid"])
        d = run["details"]
        if run["state"] in TERMINAL:
            tx.change("batch_item", item, state=run["state"])
            return
        if b["details"].get("cancelled"):
            tx.change("extraction", run, state="cancelled", stage="cancelled")
            tx.change("batch_item", item, state="cancelled")
            return
        if d["due"] > time.time():
            return
        p = self.authorize(tx, b)
        if d.get("dispatching") and not d.get("request_uid"):
            tx.change(
                "extraction",
                run,
                state="needs_review",
                stage="dispatch_unknown",
                error_code="dispatch_unknown",
            )
            tx.change("batch_item", item, state="needs_review", error_code="dispatch_unknown")
            return
        v = tx.get("document_version", self.scope, run["parent"])
        tx.change("batch_item", item, state="running")
        r = tx.change(
            "extraction",
            run,
            state="running",
            stage="preparing",
            epoch=self.epoch,
            lease_until=b["details"]["lease_until"],
        )
        return p, r, v

    def reserve(self, tx, key, digest, *, principal=None):
        b = self.fence(tx)
        principal = principal or self.authorize(tx, b)
        r = tx.get("extraction", self.scope, key)
        d = r["details"]
        require(r["state"] == "running" and d["epoch"] == self.epoch, 409, "cancelled")
        self.svc.authorize_source(principal, d.get("origin_artifact_uid"))
        self.fence(tx)
        if d.get("dispatching"):
            require(d["request_digest"] == digest and d.get("request_uid"), 409, "dispatch_unknown")
            return d
        cfg = d["settings"]
        budget = self.budget_read()
        require(
            tx.budget_used(budget) < cfg["policy"]["calls_per_day"],
            429,
            "daily_quota",
        )
        attempt = tx.add("attempt", self.scope, parent=key, state="dispatching", digest=digest)
        reservation = tx.add(
            "budget_reservation",
            self.scope,
            parent=budget.day,
            state="reserved",
            run_uid=key,
            attempt_uid=attempt["uid"],
        )
        result_key = uid()
        tx.change(
            "extraction",
            r,
            stage="dispatching",
            result_key=result_key,
            attempts=d["attempts"] + 1,
            dispatching=True,
            attempt=attempt["uid"],
            reservation=reservation["uid"],
            request_digest=digest,
        )
        return dict(attempt=attempt["uid"], reservation=reservation["uid"], result_key=result_key)

    def finish(
        self,
        tx,
        item_id,
        status,
        code,
        usage,
        ref,
        digest,
        warnings,
        request_uid,
        preflight,
        retry_after=0,
        conversation_uid=None,
    ):
        b = self.fence(tx)
        item = tx.get("batch_item", self.scope, item_id)
        run = tx.get("extraction", self.scope, item["details"]["run_uid"])
        d = run["details"]
        try:
            principal = self.authorize(tx, b)
        except Fault as exc:
            status, code = "cancelled", exc.code
        else:
            if ref:
                try:
                    self.svc.authorize_source(principal, d.get("origin_artifact_uid"))
                except Fault as exc:
                    status, code = "failed", exc.code
                except Exception:
                    status, code = "failed", "source_unavailable"
        self.fence(tx)
        if run["state"] == "cancelled":
            status, code = "cancelled", "cancelled"
        if run["state"] in TERMINAL and run["state"] != "cancelled":
            return
        request_uid = request_uid or d.get("request_uid")
        changes = {"error_code": code, "request_uid": request_uid}
        if d.get("dispatching"):
            attempt = tx.get("attempt", self.scope, d["attempt"])
            budget = tx.get("budget_reservation", self.scope, d["reservation"])
            retention = d["settings"]["policy"].get("inference_content_ttl")
            history = {}
            if (
                retention
                and not d["settings"]["preview"]
                and conversation_uid
                and request_uid
                and status in TERMINAL
            ):
                history = {
                    "conversation_uid": conversation_uid,
                    "history_expires": time.time() + retention,
                }
            tx.change(
                "attempt",
                attempt,
                state=status,
                request_uid=request_uid,
                error_code=code,
                **history,
            )
            tokens = {
                k: v
                for k, v in usage.items()
                if k in ("input_tokens", "output_tokens") and type(v) == int
            }
            tx.change(
                "budget_reservation",
                budget,
                state="released"
                if preflight
                else "settled"
                if usage.get("complete")
                else "reserved",
                **tokens,
            )
            if preflight:
                changes.update(dispatching=False)
        if status == "retry_wait":
            changes["due"] = time.time() + max(
                retry_after, min(300, 2 ** d["attempts"] + random.random())
            )
        if status == "waiting_provider":
            changes["due"] = time.time() + 60
        sequence = expires = None
        if ref and status in ("completed", "needs_review"):
            expires = time.time() + d["settings"]["policy"]["result_ttl"]
            result = tx.add(
                "result",
                self.scope,
                parent=run["uid"],
                identity=run["uid"],
                ref=ref,
                digest=digest,
                expires=expires,
                schema_version="document-result@v1",
                warning_codes=warnings,
            )
            changes.update(result_uid=result["uid"], warnings=warnings, expires=expires)
            sequence = b["details"]["sequence"] + 1
            tx.change("batch", b, sequence=sequence)
        tx.change(
            "batch_item", item, state=status, error_code=code, sequence=sequence, expires=expires
        )
        tx.change("extraction", run, state=status, stage=code or status, **changes)
        return bool(sequence)

    def dispatch_ready(self, tx, item, prepared):
        work = self.begin(tx, item["uid"])
        if not work:
            return
        principal, run, version = work
        require(
            run["parent"] == item["details"]["version_uid"]
            and run["details"]["batch_uid"] == self.key,
            409,
            "version_mismatch",
        )
        require(version["details"]["expires"] > time.time(), 410, "input_expired")
        require(
            sha256(prepared.raw) == version["details"]["content_sha256"],
            409,
            "input_digest_mismatch",
        )
        saved = self.reserve(tx, run["uid"], prepared.digest, principal=principal)
        return run, version, prepared, saved

    def item_reads(self, item):
        return (
            lookup("batch_item", self.scope, uid=item["uid"]),
            lookup("extraction", self.scope, uid=item["details"]["run_uid"]),
            lookup("document_version", self.scope, uid=item["details"]["version_uid"]),
        )

    def input_window(self, upcoming, remaining):
        """Refill a window after a revision gap or when reopening private copies."""
        if not upcoming:
            return

        def unbuffered(item):
            return item["details"]["version_uid"] not in self.staged

        # A conflict during publication can drop all the later rows.
        # Restore them in sets instead of falling back once per dispatch.
        with self.writer:
            projection = self.prediction
            page = self.input_page
            refill = not projection or any(
                ("batch_item", item["uid"]) not in projection.loaded
                or ("extraction", item["details"]["run_uid"]) not in projection.loaded
                or ("document_version", item["details"]["version_uid"]) not in projection.loaded
                for item in upcoming
            )
        if not refill:
            if not any(map(unbuffered, upcoming)):
                return
            if (
                page
                and not self.renewed.is_set()
                and all(
                    ("batch_item", item["uid"]) in page.loaded
                    for item in upcoming
                    if unbuffered(item)
                )
            ):
                return page
        self.renewed.clear()
        group = chain(upcoming, remaining)
        if not refill:
            group = filter(unbuffered, group)
        group = list(islice(group, INPUT_WINDOW))
        versions = tuple(item["details"]["version_uid"] for item in group)
        return self.checkpoint(
            lambda tx: tx,
            lookup("batch_item", self.scope, uid=tuple(item["uid"] for item in group)),
            lookup(
                "extraction", self.scope, uid=tuple(item["details"]["run_uid"] for item in group)
            ),
            lookup("document_version", self.scope, uid=versions),
            *(
                [lookup("input_copy", self.scope, parent=versions)]
                if any(map(unbuffered, group))
                else []
            ),
            self.budget_read(),
            policy=True,
            prime=True,
        )

    def prepare_input(self, item, page=None):
        key = item["details"]["version_uid"]
        staged = self.staged.pop(key, None)
        snapshot = None
        if staged:
            version, raw = staged
        else:

            def load(tx):
                b = self.fence(tx)
                row = tx.get("batch_item", self.scope, item["uid"])
                run = tx.get("extraction", self.scope, row["details"]["run_uid"])
                d = run["details"]
                if (
                    b["details"].get("cancelled")
                    or run["state"] in TERMINAL
                    or d["due"] > time.time()
                    or (d.get("dispatching") and not d.get("request_uid"))
                ):
                    if page is None:
                        self.begin(tx, item["uid"])
                    return
                p = self.authorize(tx, b)
                version = tx.get("document_version", self.scope, key)
                copy = tx.get("input_copy", self.scope, version["details"]["copy_uid"])
                return p, version, copy, tx if page is None else None

            loaded = (
                load(page)
                if page is not None
                else self.checkpoint(
                    load,
                    *self.item_reads(item),
                    lookup("input_copy", self.scope, parent=key),
                    self.budget_read(),
                    policy=True,
                )
            )
            if not loaded:
                return
            principal, version, copy, snapshot = loaded
            raw = self.svc.original(principal, version, copy)
        prepared = Prepared(raw, *engine.prepare(raw, version["details"], self.settings))
        return prepared, snapshot

    def prepare_item(self, item):
        if self.ready:
            queued, work = self.ready.pop()
            require(queued["uid"] == item["uid"], 409, "version_mismatch")
            return work
        loaded = self.prepare_input(item)
        if not loaded:
            return
        prepared, snapshot = loaded
        return self.checkpoint(
            lambda tx: self.dispatch_ready(tx, item, prepared),
            *self.item_reads(item),
            self.budget_read(),
            policy=True,
            first=snapshot,
            predict=snapshot is None,
        )

    def record_interruption(self, key, saved, request_uid):
        """Preserve a known provider ID when private processing is interrupted."""

        def received(tx):
            self.fence(tx)
            latest = tx.get("extraction", self.scope, key)
            d = latest["details"]
            require(
                d["batch_uid"] == self.key
                and d["epoch"] == self.epoch
                and d.get("attempt") == saved["attempt"]
                and d.get("reservation") == saved["reservation"]
                and d.get("request_uid") in (None, request_uid),
                409,
                "dispatch_unknown",
            )
            tx.change("extraction", latest, request_uid=request_uid)

        self.checkpoint(received, lookup("extraction", self.scope, uid=key), predict=True)

    def process(self, item, *, close=False, dispatched=None):
        svc = self.svc
        key = item["uid"]
        response = None
        request_uid = ref = digest = code = None
        warnings = []
        sent = preflight = False
        retry_after = 0
        candidate = None
        saved = {}
        run_read = lookup("extraction", self.scope, uid=item["details"]["run_uid"])
        item_read = lookup("batch_item", self.scope, uid=key)

        try:
            ready = dispatched if dispatched is not None else self.prepare_item(item)
            if not ready:
                return
            run, version, prepared, saved = ready
            raw, request, images = prepared.raw, prepared.request, prepared.images
            sent = True
            if saved.get("request_uid"):
                request_uid = saved["request_uid"]
                response = InferenceClient(organization_environment_uid=svc.environment).request(
                    request_uid
                )
            else:
                response = svc.model(request, "di-" + saved["attempt"], svc.environment)
            if request_uid:
                require(response.request_uid == request_uid, 409, "request_mismatch")
            request_uid = response.request_uid

            if response.status in ("admitted", "dispatching"):
                status, code = "waiting_provider", "request_pending"
            elif response.status != "completed":
                status, code = provider_failure(response)
            else:
                payload = engine.parse_response(response, run, version, raw, images)
                data = private_result(
                    Result.model_validate(payload).data(), saved["attempt"], saved.get("result_key")
                )
                require(len(data) <= MAX_BYTES, 422, "result_too_large")
                digest = sha256(data)
                options = {"result_key": saved["result_key"]} if saved.get("result_key") else {}
                try:
                    if hasattr(svc.vault, "put_verified"):
                        candidate, stored_digest = svc.vault.put_verified(data, **options)
                    else:
                        candidate = svc.vault.put(data, **options)
                        stored_digest = sha256(svc.vault.get(candidate))
                except Exception:
                    # An upload timeout may have committed the object. Preserve
                    # the provider handle and let recovery inspect the key first.
                    raise PublicationInterrupted("result_write_uncertain") from None
                require(stored_digest == digest, 503, "result_digest_mismatch")
                ref = candidate
                warnings = payload["warning_codes"]
                status = "needs_review" if warnings else "completed"
        except PublicationInterrupted:
            if request_uid and not saved.get("request_uid"):
                self.record_interruption(run["uid"], saved, request_uid)
            raise
        except ReviewRequired as exc:
            status, code = "needs_review", str(exc)
        except InferenceExecutionError as exc:
            response = exc.result
            request_uid = response.request_uid
            status, code = provider_failure(response)
        except AuthError:
            status, code, preflight = "failed", "authentication_failed", sent and not request_uid
        except ApiError as exc:
            preflight = (
                sent and exc.status_code in (400, 401, 403, 413, 422, 429) and not request_uid
            )
            if exc.status_code == 429 and preflight and run["details"]["attempts"] < 3:
                hint = str(
                    getattr(exc, "retry_after", None) or (exc.headers or {}).get("Retry-After", "")
                )
                retry_after = min(int(hint), 86400) if hint.isdigit() and len(hint) < 10 else 0
                status, code = "retry_wait", "platform_throttled"
            else:
                status, code = (
                    ("failed", "platform_refused")
                    if preflight or not sent
                    else ("needs_review", "dispatch_unknown")
                )
        except Fault as exc:
            if exc.code == "lease_lost":
                return
            status, code = "failed", exc.code
        except Exception:
            if response is not None:
                status, code = "needs_review", "response_processing_failed"
            else:
                status, code = (
                    ("needs_review", "dispatch_unknown")
                    if sent
                    else ("failed", "processing_failed")
                )
        except BaseException:
            if request_uid and not saved.get("request_uid"):
                self.record_interruption(run["uid"], saved, request_uid)
            raise
        usage = response.usage if response else {}
        conversation_uid = (
            getattr(response, "conversation_uid", None)
            if response and response.request_uid == request_uid
            else None
        )
        if dispatched is not None and ref and request_uid:
            # The verified JSON contains the provider receipt. Publish its
            # reference and the request ID together, with no intermediate write.
            return Publication(
                item,
                saved["attempt"],
                saved.get("result_key"),
                saved["reservation"],
                request_uid,
                conversation_uid,
                status,
                usage,
                ref,
                digest,
                warnings,
            )

        def finalize(tx):
            published = self.finish(
                tx,
                key,
                status,
                code,
                usage,
                ref,
                digest,
                warnings,
                request_uid,
                preflight,
                retry_after,
                conversation_uid,
            )
            return published, self.close(tx, only_item=key) if close else None

        reads = [run_read, item_read]
        if saved:
            reads.extend(
                [
                    lookup("attempt", self.scope, uid=saved["attempt"]),
                    lookup("budget_reservation", self.scope, uid=saved["reservation"]),
                ]
            )
        published, closed = self.checkpoint(
            finalize, *reads, policy=True, predict=True, closing=close
        )

        if candidate and not published:
            self.discard(candidate, key)
        return closed

    def discard(self, candidate, key):
        # Only after confirmed nonpublication. Ambiguous commits leave the
        # object for reference-aware cleanup.
        try:
            self.svc.vault.delete(candidate)
        except Exception:
            self.svc.store.transact(
                lambda tx: tx.add(
                    "audit_event", self.scope, parent=key, action="purge", code="delete_failed"
                )
            )

    def recover_results(self, items):
        """Check only the previous owner's active slots. Never send a completion here."""
        active = [item for item in items if item["state"] == "running"]
        for item in active:

            def inspect(tx):
                b = self.fence(tx)
                row = tx.get("batch_item", self.scope, item["uid"])
                run = tx.get("extraction", self.scope, row["details"]["run_uid"])
                d = run["details"]
                if not (
                    row["parent"] == self.key
                    and d["batch_uid"] == self.key
                    and run["state"] == "running"
                    and d.get("dispatching")
                    and d.get("result_key")
                    and d["epoch"] < self.epoch
                ):
                    return
                version = tx.get("document_version", self.scope, run["parent"])
                require(version["uid"] == row["details"]["version_uid"], 409, "version_mismatch")
                try:
                    principal = self.authorize(tx, b)
                    self.svc.authorize_source(principal, d.get("origin_artifact_uid"))
                except Fault as exc:
                    if exc.status >= 500:
                        raise
                    return
                if version["details"]["expires"] <= time.time():
                    return
                return run, version

            ready = self.checkpoint(inspect, *self.item_reads(item), policy=True)
            if not ready:
                continue
            run, version = ready
            d = run["details"]
            try:
                found = self.svc.vault.find_result(d["result_key"])
                if not found:
                    # begin() will poll a recorded UID or hold the ambiguous intent.
                    continue
                ref, raw = found
                require(0 < len(raw) <= MAX_BYTES, 409, "result_mismatch")
                blob = json.loads(raw)
                require(isinstance(blob, dict), 409, "result_mismatch")
                payload = Result.model_validate(blob.get("result")).data()
                info = payload["provenance"]
                cfg = d["settings"]
                require(
                    private_result(payload, d["attempt"], d["result_key"]) == raw
                    and payload["run_uid"] == run["uid"]
                    and payload["version_uid"] == version["uid"]
                    and payload["document_uid"] == version["parent"]
                    and payload["content_sha256"] == version["details"]["content_sha256"]
                    and payload["page_count"] == version["details"]["page_count"]
                    and info["settings_digest"] == cfg["digest"]
                    and info["provider"] == cfg["binding"]["provider"]
                    and info["model"] == cfg["binding"]["model"]
                    and d.get("request_uid") in (None, info["request_uid"]),
                    409,
                    "result_mismatch",
                )
            except (ValueError, Fault) as exc:
                if isinstance(exc, Fault) and exc.status >= 500:
                    raise
                # A malformed or mismatched private object cannot grant retry authority.
                self.checkpoint(
                    lambda tx: self.finish(
                        tx,
                        item["uid"],
                        "needs_review",
                        "result_mismatch",
                        {},
                        None,
                        None,
                        [],
                        None,
                        False,
                    ),
                    *self.item_reads(item),
                    policy=True,
                )
                continue
            warnings = payload["warning_codes"]
            result = Publication(
                item,
                d["attempt"],
                d["result_key"],
                d["reservation"],
                info["request_uid"],
                info["conversation_uid"],
                "needs_review" if warnings else "completed",
                info["usage"],
                ref,
                sha256(raw),
                warnings,
            )
            self.checkpoint(
                lambda tx: self.publish(tx, result, recovered=True),
                *self.item_reads(item),
                lookup("attempt", self.scope, uid=d["attempt"]),
                lookup("budget_reservation", self.scope, uid=d["reservation"]),
                policy=True,
            )
        if active:
            return self.checkpoint(
                lambda tx: tx.rows("batch_item", self.scope, parent=self.key),
                lookup("batch_item", self.scope, parent=self.key),
            )
        return items

    def publish(self, tx, result, *, recovered=False):
        """Bind the candidate to its exact scoped attempt before making it visible."""
        self.fence(tx)
        item = tx.get("batch_item", self.scope, result.item["uid"])
        run = tx.get("extraction", self.scope, item["details"]["run_uid"])
        d = run["details"]
        require(
            item["parent"] == self.key
            and d["batch_uid"] == self.key
            and (d["epoch"] < self.epoch if recovered else d["epoch"] == self.epoch)
            and d.get("dispatching")
            and d.get("attempt") == result.attempt
            and d.get("result_key") == result.result_key
            and d.get("reservation") == result.reservation
            and d.get("request_uid") in (None, result.request_uid),
            409,
            "dispatch_unknown",
        )
        return self.finish(
            tx,
            item["uid"],
            result.status,
            None,
            result.usage,
            result.ref,
            result.digest,
            result.warnings,
            result.request_uid,
            False,
            conversation_uid=result.conversation_uid,
        )

    def advance(self, completed, upcoming, *, close=False, page=None):
        """Publish the verified result and reuse its free slot in one commit."""
        require(
            len(completed) <= 1 and len(upcoming) <= DOCUMENT_SLOTS,
            500,
            "invalid_dispatch_group",
        )
        reads = []
        for result in completed:
            reads.extend(
                (
                    lookup("batch_item", self.scope, uid=result.item["uid"]),
                    lookup("extraction", self.scope, uid=result.item["details"]["run_uid"]),
                    lookup("attempt", self.scope, uid=result.attempt),
                    lookup("budget_reservation", self.scope, uid=result.reservation),
                )
            )
        if close:
            reads.append(lookup("batch_item", self.scope, parent=self.key))
        if upcoming:
            reads.append(self.budget_read())

        # Load and encode every input outside the retryable callback. Do not
        # reserve a place in the inference queue for an unprepared document.
        inputs = []
        snapshot = None
        for item in upcoming:
            reads.extend(self.item_reads(item))
            try:
                loaded = self.prepare_input(item, page)
            except Fault as exc:
                if exc.code == "lease_lost":
                    raise
                inputs.append((item, None, exc.code))
            except Exception:
                inputs.append((item, None, "processing_failed"))
            else:
                if loaded:
                    prepared, source_snapshot = loaded
                    snapshot = source_snapshot or snapshot
                    inputs.append((item, prepared, None))
                else:
                    # Reconcile a cancellation or unknown dispatch in the write
                    # transaction. The shared input page remains read-only.
                    inputs.append((item, None, None))

        if not (inputs or completed or close):
            return [], [], None

        def commit(tx):
            self.fence(tx)
            discarded = [r for r in completed if not self.publish(tx, r)]
            launches = []
            for item, prepared, error in inputs:
                if self.stop.is_set() or time.monotonic() >= self.end:
                    break
                try:
                    with tx.savepoint():
                        if error:
                            raise Fault(422, error)
                        if prepared is None:
                            self.begin(tx, item["uid"])
                            continue
                        work = self.dispatch_ready(tx, item, prepared)
                        if work:
                            launches.append((item, work))
                except Fault as exc:
                    if exc.code == "lease_lost" or exc.status >= 500:
                        raise
                    # A quota denial or an invalid input is local to this item.
                    self.finish(
                        tx, item["uid"], "failed", exc.code, {}, None, None, [], None, False
                    )
            self.fence(tx)
            return launches, discarded, self.close(tx) if close else None

        return self.checkpoint(
            commit,
            *reads,
            policy=True,
            first=snapshot,
            predict=snapshot is None,
            closing=close,
        )

    def process_many(self, items):
        """Publish each verified result immediately and refill its slot in the same commit."""
        started = {item["uid"] for item, _ in self.ready}
        remaining = deque(
            item for item in items if item["state"] not in TERMINAL and item["uid"] not in started
        )
        with ThreadPoolExecutor(max_workers=DOCUMENT_SLOTS) as pool:
            finished = SimpleQueue()

            def submit(item, work):
                future = pool.submit(self.process, item, dispatched=work)
                future.add_done_callback(finished.put)
                return future

            active = {submit(item, work) for item, work in self.ready}
            self.ready.clear()
            while True:
                completed = []
                if active and (
                    len(active) == DOCUMENT_SLOTS
                    or not remaining
                    or self.stop.is_set()
                    or time.monotonic() >= self.end
                ):
                    # Preserve completion order even if both finish while
                    # another result's publication is in progress.
                    future = finished.get()
                    active.remove(future)
                    result = future.result()
                    if result:
                        completed.append(result)
                available = DOCUMENT_SLOTS - len(active)
                upcoming = (
                    [remaining.popleft() for _ in range(min(available, len(remaining)))]
                    if not self.stop.is_set() and time.monotonic() < self.end
                    else []
                )
                closing = not upcoming and not active
                if upcoming or completed or closing:
                    page = self.input_window(upcoming, remaining)
                    launches, discarded, closed = self.advance(
                        completed, upcoming, close=closing, page=page
                    )
                    active.update(submit(item, work) for item, work in launches)
                    del launches
                    for result in discarded:
                        self.discard(result.ref, result.item["uid"])
                    if closing:
                        return closed

    def close(self, tx, problem=None, only_item=None):
        b = self.fence(tx)
        if only_item:
            items = [tx.get("batch_item", self.scope, only_item)]
        elif tx.predicted and self.sealed_ids and len(self.sealed_ids) == b["details"]["total"]:
            # The sealed membership is immutable. A gap in these exact rows
            # or a stale revision forces a fresh scoped scan before closing.
            items = [tx.get("batch_item", self.scope, key) for key in self.sealed_ids]
        else:
            items = tx.rows("batch_item", self.scope, parent=self.key)
        d = b["details"]
        states = [i["state"] for i in items]
        open_items = any(s not in TERMINAL for s in states)
        due = min(
            (
                tx.get("extraction", self.scope, i["details"]["run_uid"])["details"]["due"]
                for i in items
                if i["state"] in ("retry_wait", "waiting_provider")
            ),
            default=0,
        )
        if d.get("cancelled") and not open_items:
            state = "cancelled"
        elif problem:
            state = "failed"
        elif open_items or d["total"] is None:
            state = "queued"
        elif states and all(s == "failed" for s in states):
            state = "failed"
        elif d["coverage"] != "complete" or any(s != "completed" for s in states):
            state = "partial"
        else:
            state = "completed"
        e = tx.get("batch_execution", self.scope, d["launch"])
        tx.change("batch_execution", e, state="finished", ended=time.time())
        return batch_view(
            tx.change(
                "batch",
                b,
                state=state,
                owner=None,
                launch=None,
                lease_until=0,
                due=max(time.time() + 5, due) if state == "queued" else 0,
                error_code=problem,
            )
        )

    def execute(self):
        if self.svc.job_uid and not self.svc.launcher:
            require(self.job_run and self.launch, 409, "invalid_launch")
            remote = JobRun.get_by_uid(self.job_run, timeout=10)
            require(
                remote.job_uid == self.svc.job_uid
                and remote.organization_environment_uid == self.svc.store.tenant["environment_uid"]
                and remote.command_args == ["--batch-uid", self.key, "--launch-uid", self.launch],
                409,
                "invalid_launch",
            )
        b, plan, problem = self.open_batch()
        self.scope = b["scope"]
        self.launch = b["details"]["launch"]
        self.settings = b["details"]["settings"]
        self.revisions = self.settings["revision_uids"]
        self.epoch = b["details"]["epoch"]
        timer = Thread(target=self.heartbeat, daemon=True)
        timer.start()
        try:
            sealed = None
            try:
                sealed = self.discover(b, plan)
            except PublicationInterrupted:
                raise
            except Fault as exc:
                if exc.code == "lease_lost":
                    raise
                if exc.code != "cancelled":
                    problem = exc.code
            except Exception:
                problem = "discovery_failed"
            members = lookup("batch_item", self.scope, parent=self.key)
            b, items = sealed or self.checkpoint(
                lambda tx: (self.fence(tx), tx.rows("batch_item", self.scope, parent=self.key)),
                members,
            )
            if b["details"]["total"] is not None or b["details"].get("cancelled") or problem:
                if not sealed and not problem and not b["details"].get("cancelled"):
                    items = self.recover_results(items)
                if len(items) > 1 and not problem:
                    if b["details"]["total"] == len(items):
                        self.sealed_ids = tuple(item["uid"] for item in items)
                    return self.process_many(items)

                def process(item):
                    if (
                        item["state"] not in TERMINAL
                        and not self.stop.is_set()
                        and time.monotonic() < self.end
                    ):
                        if problem:
                            self.checkpoint(
                                lambda tx: self.finish(
                                    tx,
                                    item["uid"],
                                    "failed",
                                    problem,
                                    {},
                                    None,
                                    None,
                                    [],
                                    None,
                                    False,
                                )
                            )
                        else:
                            return self.process(item, close=len(items) == 1)

                if len(items) == 1:
                    closed = process(items[0])
                    if closed:
                        return closed
                else:
                    for item in items:
                        process(item)
            return self.checkpoint(lambda tx: self.close(tx, problem), members, closing=True)
        finally:
            self.stop.set()
            timer.join()
            self.prediction = None
            self.staged.clear()
            self.input_page = None
            self.ready = []
