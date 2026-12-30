"""Transactional batch dispatch, fenced processing and scheduled recovery."""

import json
import random
import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event, Thread
from uuid import UUID

from mainsequence.client import InferenceClient, Job, JobRun
from mainsequence.client.exceptions import ApiError
from mainsequence.client.inference import InferenceExecutionError
from mainsequence.client.utils import AuthError

from . import engine
from .access import CONFIG
from .configuration import current
from .coordination import LEASE, SLOTS, lease_expiry, reserve_launch
from .native_pdf import MAX_BYTES
from .purchase import ReviewRequired, sha256
from .responses import Result
from .service import BATCH_END, TERMINAL, batch_view, get_document
from .store import Fault, canonical, fingerprint, lookup, require, uid


def launch(svc, key, scope=None):
    """Claim a capacity slot before the network boundary."""
    b, token = svc.store.transact(
        lambda tx: reserve_launch(tx, svc, tx.get("batch", scope, key)),
        preload=(lookup("batch", scope, uid=key), SLOTS),
    )
    return start_reserved(svc, b, token)


def start_reserved(svc, b, token):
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
            job_uid=info["job_uid"],
            job_run_uid=info["job_run_uid"],
            results_url=info["results_url"],
        )
    return info


class BatchWorker:
    def __init__(self, svc, key, launch_uid=None, job_run_uid=None):
        self.svc = svc
        self.key = key
        self.launch = launch_uid
        self.job_run = job_run_uid
        self.owner = uid()
        self.stop = Event()
        self.end = time.monotonic() + 1680

    def claim(self, tx):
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
            tx.change("batch_execution", execution, state="running", job_run_uid=self.job_run)
        else:
            require(
                not token and not d.get("launch") and d.get("due", 0) <= time.time(), 409, "not_due"
            )
            require(
                sum(bool(r["details"].get("owner")) for r in tx.rows("batch", None)) < 2,
                429,
                "capacity",
            )
            token = tx.add("batch_execution", b["scope"], parent=self.key, state="running")["uid"]
        return tx.change(
            "batch",
            b,
            state="discovering" if d["total"] is None else "running",
            job_run_uid=self.job_run,
            launch=token,
            owner=self.owner,
            execution_lease=True,
            epoch=d["epoch"] + 1,
            lease_until=time.time() + LEASE,
        )

    def checkpoint(self, fn, *rows, policy=False):
        reads = [
            lookup("batch", self.scope, uid=self.key),
            lookup("batch_execution", self.scope, uid=self.launch),
            *rows,
        ]
        if policy:
            reads.extend(lookup(kind, CONFIG, uid=key) for kind, key in self.revisions.items())
        return self.svc.store.transact(fn, preload=reads)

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

    def heartbeat(self):
        while not self.stop.wait(30):
            try:
                self.svc.store.renew(self.scope, self.key, self.launch, LEASE)
            except Exception:
                self.stop.set()

    def authorize(self, tx, b):
        d = b["details"]
        require(not d.get("cancelled"), 409, "cancelled")
        require(d["deadline"] > time.time(), 409, "deadline_exceeded")
        p = self.svc.owner(b)
        current(tx, p, d["settings"])
        return p

    def discover(self, b):
        svc = self.svc
        d = b["details"]
        if d["total"] is not None or d.get("cancelled"):
            return
        p = self.checkpoint(lambda tx: self.authorize(tx, self.fence(tx)), policy=True)
        selector = json.loads(svc.vault.get(d["source_ref"]))
        coverage = "complete"
        if selector["kind"] == "manifest":
            candidates = selector["items"]
        elif d.get("membership_ref"):
            candidates = json.loads(svc.vault.get(d["membership_ref"]))
            coverage = d["coverage"]
        else:
            seen = {}
            try:
                for key in svc.artifacts.browse(p, selector):
                    if len(seen) >= 1000:
                        coverage = "partial"
                        break
                    seen[key] = {"discovered": key}
            except Exception:
                coverage = "partial"
            candidates = list(seen.values())
            ref = svc.vault.put(canonical(candidates).encode())

            def freeze(tx):
                batch = self.fence(tx)
                principal = self.authorize(tx, batch)
                tx.change("batch", batch, membership_ref=ref, coverage=coverage)
                return principal

            p = self.checkpoint(freeze, policy=True)
        for index, candidate in enumerate(candidates[d["discovered"] :], d["discovered"] + 1):
            if time.monotonic() > self.end or self.stop.is_set():
                return
            if index > 1 or selector["kind"] == "manifest" or d.get("membership_ref"):
                p = self.checkpoint(lambda tx: self.authorize(tx, self.fence(tx)), policy=True)
            try:
                if "version_uid" in candidate:
                    meta = ref = count = None
                    prior = svc.store.transact(
                        lambda tx: tx.get("document_version", p.scope, candidate["version_uid"])
                    )
                    svc.authorize_source(p, prior["details"].get("origin_artifact_uid"))
                elif "discovered" in candidate:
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
                        input={
                            "kind": "artifact",
                            "artifact_uid": key,
                            "artifact_revision": "sha256:" + digest,
                        },
                    )
                    ref, count = svc.vault.put(raw), info["page_count"]
                else:
                    meta = candidate
                    ref, count = svc.stage(p, meta, None)
            except Exception as exc:
                code = exc.code if isinstance(exc, Fault) else "source_unavailable"
                self.failed_item(index, code)
                continue

            def attach(tx):
                batch = self.fence(tx)
                self.authorize(tx, batch)
                if meta:
                    document = get_document(
                        tx, p, meta["external_key"], discovered="discovered" in candidate
                    )
                    v, _ = svc.register(tx, p, document, meta, ref, count)
                    if v["details"]["expires"] <= time.time():
                        v = svc.save_copy(tx, p, v, meta, ref)
                else:
                    v = tx.get("document_version", p.scope, candidate["version_uid"])
                svc.attach_item(tx, p, v, batch, index)
                if index == len(candidates):
                    sealed = tx.change(
                        "batch",
                        batch,
                        discovered=index,
                        state="running",
                        total=index,
                        coverage=coverage,
                    )
                    return sealed, tx.rows("batch_item", self.scope, parent=self.key)
                tx.change("batch", batch, discovered=index)

            try:
                if meta:
                    identity = [
                        "discovered" if "discovered" in candidate else "external",
                        meta["external_key"],
                    ]
                    source = lookup("document", p.scope, identity=fingerprint(identity))
                else:
                    source = lookup("document_version", p.scope, uid=candidate["version_uid"])
                if index == len(candidates):
                    return self.checkpoint(
                        attach,
                        source,
                        lookup("batch_item", self.scope, parent=self.key),
                        policy=True,
                    )
                self.checkpoint(attach, source, policy=True)
            except Fault as exc:
                if exc.status >= 500 or exc.code in ("cancelled", "lease_lost"):
                    raise
                self.failed_item(index, exc.code)
        self.checkpoint(
            lambda tx: tx.change(
                "batch", self.fence(tx), state="running", total=len(candidates), coverage=coverage
            )
        )

    def failed_item(self, index, code):
        def fail(tx):
            b = self.fence(tx)
            tx.add(
                "batch_item",
                self.scope,
                parent=self.key,
                state="failed",
                identity=[self.key, index],
                ordinal=index,
                error_code=code,
            )
            tx.change("batch", b, discovered=index)

        self.checkpoint(fail)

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

    def reserve(self, tx, key, digest):
        b = self.fence(tx)
        self.authorize(tx, b)
        r = tx.get("extraction", self.scope, key)
        d = r["details"]
        require(r["state"] == "running" and d["epoch"] == self.epoch, 409, "cancelled")
        if d.get("dispatching"):
            require(d["request_digest"] == digest and d.get("request_uid"), 409, "dispatch_unknown")
            return d
        cfg = d["settings"]
        day = int(time.time() // 86400)
        reservations = tx.rows("budget_reservation", self.scope, parent=str(day))
        require(
            sum(x["state"] != "released" for x in reservations) < cfg["policy"]["calls_per_day"],
            429,
            "daily_quota",
        )
        attempt = tx.add("attempt", self.scope, parent=key, state="dispatching", digest=digest)
        reservation = tx.add(
            "budget_reservation",
            self.scope,
            parent=str(day),
            state="reserved",
            run_uid=key,
            attempt_uid=attempt["uid"],
        )
        tx.change(
            "extraction",
            r,
            stage="dispatching",
            attempts=d["attempts"] + 1,
            dispatching=True,
            attempt=attempt["uid"],
            reservation=reservation["uid"],
            request_digest=digest,
        )
        return dict(attempt=attempt["uid"], reservation=reservation["uid"])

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
            self.authorize(tx, b)
        except Fault as exc:
            status, code = "cancelled", exc.code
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

    def process(self, item, *, close=False):
        svc = self.svc
        key = item["uid"]
        response = None
        request_uid = ref = digest = code = None
        warnings = []
        sent = preflight = False
        retry_after = 0
        candidate = None
        saved = {}
        version_id = item["details"]["version_uid"]
        run_read = lookup("extraction", self.scope, uid=item["details"]["run_uid"])
        item_read = lookup("batch_item", self.scope, uid=key)

        def prepare(tx):
            work = self.begin(tx, key)
            if work:
                copy = tx.get("input_copy", self.scope, work[2]["details"]["copy_uid"])
                return *work, copy

        try:
            work = self.checkpoint(
                prepare,
                item_read,
                run_read,
                lookup("document_version", self.scope, uid=version_id),
                lookup("input_copy", self.scope, parent=version_id),
                policy=True,
            )
            if not work:
                return
            p, run, version, copy = work
            raw = svc.original(p, version, copy)
            request, images = engine.prepare(raw, version["details"], run["details"]["settings"])
            request_hash = fingerprint(request)
            # Rendering can take seconds. Check the original delegation again at dispatch.
            svc.authorize_source(svc.owner(run), run["details"].get("origin_artifact_uid"))
            saved = self.checkpoint(
                lambda tx: self.reserve(tx, run["uid"], request_hash),
                run_read,
                lookup("budget_reservation", self.scope, parent=str(int(time.time() // 86400))),
                policy=True,
            )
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

            def received(tx):
                self.fence(tx)
                latest = tx.get("extraction", self.scope, run["uid"])
                tx.change("extraction", latest, request_uid=request_uid)

            if not saved.get("request_uid"):
                self.checkpoint(received, run_read)
            if response.status in ("admitted", "dispatching"):
                status, code = "waiting_provider", "request_pending"
            elif response.status != "completed":
                status, code = (
                    "needs_review",
                    "dispatch_unknown" if response.status == "unknown" else "provider_failed",
                )
            else:
                payload = engine.parse_response(response, run, version, raw, images)
                data = canonical(Result.model_validate(payload).data()).encode()
                require(len(data) <= MAX_BYTES, 422, "result_too_large")
                candidate = svc.vault.put(data)
                digest = sha256(data)
                require(sha256(svc.vault.get(candidate)) == digest, 503, "result_digest_mismatch")
                principal = svc.owner(run)
                svc.authorize_source(principal, run["details"].get("origin_artifact_uid"))
                ref = candidate
                warnings = payload["warning_codes"]
                status = "needs_review" if warnings else "completed"
        except ReviewRequired as exc:
            status, code = "needs_review", str(exc)
        except InferenceExecutionError as exc:
            response = exc.result
            request_uid = response.request_uid
            status, code = (
                ("needs_review", "dispatch_unknown")
                if response.status == "unknown"
                else ("failed", "provider_failed")
            )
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
        usage = response.usage if response else {}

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
                getattr(response, "conversation_uid", None)
                if response and response.request_uid == request_uid
                else None,
            )
            return published, self.close(tx) if close else None

        reads = [
            run_read,
            lookup("batch_item", self.scope, parent=self.key) if close else item_read,
        ]
        if saved:
            reads.extend(
                [
                    lookup("attempt", self.scope, uid=saved["attempt"]),
                    lookup("budget_reservation", self.scope, uid=saved["reservation"]),
                ]
            )
        published, closed = self.checkpoint(finalize, *reads, policy=True)

        if candidate and not published:
            # After a confirmed nonpublication remove the private candidate now.
            # Ambiguous commits leave the object for reference-aware cleanup.
            try:
                svc.vault.delete(candidate)
            except Exception:
                svc.store.transact(
                    lambda tx: tx.add(
                        "audit_event", self.scope, parent=key, action="purge", code="delete_failed"
                    )
                )

        return closed

    def close(self, tx, problem=None):
        b = self.fence(tx)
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
        b = self.svc.store.transact(
            self.claim,
            preload=(
                lookup("batch", None, uid=self.key),
                lookup("batch_execution", None, uid=self.launch)
                if self.launch
                else lookup("batch", None),
            ),
        )
        self.scope = b["scope"]
        self.launch = b["details"]["launch"]
        self.revisions = b["details"]["settings"]["revision_uids"]
        self.epoch = b["details"]["epoch"]
        timer = Thread(target=self.heartbeat, daemon=True)
        timer.start()
        problem = None
        try:
            sealed = None
            try:
                sealed = self.discover(b)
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
                    with ThreadPoolExecutor(max_workers=2) as pool:
                        list(pool.map(process, items))
            return self.checkpoint(lambda tx: self.close(tx, problem), members)
        finally:
            self.stop.set()
            timer.join()
