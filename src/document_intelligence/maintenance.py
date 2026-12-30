"""Recover interrupted work, withhold uncertain launches, retire expired data."""

import time
from collections import Counter

from mainsequence.client import InferenceClient, JobRun

from .coordination import ACTIVE, BATCH_SLOTS, lease_expiry
from .service import BATCH_END
from .store import Fault, lookup
from .worker import BatchWorker, launch


def recover(svc):
    now = time.time()
    rows = svc.store.transact(lambda tx: tx.rows("batch", None, state=(*ACTIVE, "queued")))
    busy = Counter(b["scope"] for b in rows if b["details"].get("launch"))
    ready = []
    for b in rows:
        key = b["uid"]
        d = b["details"]
        if d.get("launch"):
            if d["lease_until"] > now:
                continue
            if svc.job_uid and not d.get("owner"):
                try:
                    if d.get("job_run_uid"):
                        remote = JobRun.get_by_uid(d["job_run_uid"], timeout=5)
                    else:
                        args = ["--batch-uid", key, "--launch-uid", d["launch"]]
                        remote = next(
                            (
                                x
                                for x in JobRun.iter_filter(
                                    job__uid=svc.job_uid, max_items=200, timeout=5
                                )
                                if x.command_args == args
                            ),
                            None,
                        )
                    if (
                        not remote
                        or remote.job_uid != svc.job_uid
                        or remote.organization_environment_uid
                        != svc.store.tenant["environment_uid"]
                    ):
                        continue
                    if not d.get("job_run_uid"):

                        def associate(tx):
                            latest = tx.get("batch", b["scope"], key)
                            if latest["revision"] != b["revision"]:
                                return
                            previous = tx.get("batch_execution", b["scope"], d["launch"])
                            tx.change(
                                "batch_execution",
                                previous,
                                state="starting",
                                job_run_uid=remote.uid,
                            )
                            tx.change("batch", latest, state="starting", job_run_uid=remote.uid)

                        svc.store.transact(associate)
                        continue
                    if not remote.execution_end:
                        continue
                except Exception:
                    continue

            def release(tx):
                latest = tx.get("batch", b["scope"], key)
                if latest["revision"] != b["revision"]:
                    return False
                previous = tx.get("batch_execution", b["scope"], d["launch"])
                if lease_expiry(latest, previous) > now:
                    return False
                tx.change("batch_execution", previous, state="expired", ended=now)
                tx.change(
                    "batch",
                    latest,
                    state="queued",
                    epoch=d["epoch"] + 1,
                    launch=None,
                    owner=None,
                    lease_until=0,
                )
                return True

            if not svc.store.transact(
                release,
                preload=(
                    lookup("batch", b["scope"], uid=key),
                    lookup("batch_execution", b["scope"], uid=d["launch"]),
                ),
            ):
                continue
            busy[b["scope"]] -= 1
        if d.get("due", 0) <= now:
            ready.append(b)
    # Count occupied slots in each caller's rotation. Reserve atomically in
    # launch() as before, but avoid one futile read per queued batch when full.
    free = BATCH_SLOTS - busy.total()
    rank = busy.copy()
    order = []
    for b in ready:
        scope = b["scope"]
        order.append((rank[scope], b["created"], b["uid"]))
        rank[scope] += 1
    for _, _, key in sorted(order):
        try:
            if svc.job_uid:
                if free <= 0:
                    break
                batch = launch(svc, key)
                if batch["details"].get("launch"):
                    free -= 1
            else:
                BatchWorker(svc, key).execute()
        except Fault as exc:
            if exc.status not in (409, 429):
                raise


def cleanup(svc):
    now = time.time()
    count = failures = 0
    for kind in ("input_copy", "result", "operation", "audit_event", "batch"):
        for row in svc.store.transact(lambda tx: tx.rows(kind, None)):
            details = row["details"]
            if kind == "batch":
                if row["state"] not in BATCH_END or now < row["updated"] / 1e6 + 86400:
                    continue
                keys = ["source_ref", "membership_ref"]
            elif kind == "audit_event":
                if now < row["created"] / 1e6 + 90 * 86400:
                    continue
                keys = []
            else:
                if details["expires"] > now or row["state"] == "purged":
                    continue
                keys = [] if kind == "operation" else ["ref"]
            if keys and not any(details.get(k) for k in keys):
                continue
            try:
                for k in keys:
                    if details.get(k):
                        svc.vault.delete(details[k])
            except Exception:
                failures += 1
                svc.store.transact(
                    lambda tx: tx.add(
                        "audit_event",
                        row["scope"],
                        parent=row["uid"],
                        action="purge",
                        code="delete_failed",
                    )
                )
                continue

            def retire(tx):
                fresh = tx.get(kind, row["scope"], row["uid"])
                if kind in ("operation", "audit_event"):
                    tx.remove(kind, fresh)
                    return
                clear = [*keys, "single_artifact_uid"] if kind == "batch" else keys
                if kind == "result":
                    run = tx.get("extraction", row["scope"], row["parent"])
                    tx.change("extraction", run, state="expired", stage="expired")
                tx.change(
                    kind,
                    fresh,
                    state=None if kind == "batch" else "purged",
                    purged_at=now,
                    **{k: None for k in clear},
                )
                tx.add("audit_event", row["scope"], parent=row["uid"], action="purge", code="ok")

            svc.store.transact(retire)
            count += 1
    # Each sessionless completion creates a dedicated conversation. Only a
    # published, opt-in retention rule can schedule its recorded content.
    for attempt in svc.store.transact(lambda tx: tx.rows("attempt", None)):
        info = attempt["details"]
        if (
            not info.get("history_expires")
            or info["history_expires"] > now
            or info.get("history_deleted")
        ):
            continue
        try:
            client = InferenceClient(organization_environment_uid=svc.environment)
            deleted = client.delete_content(info["conversation_uid"]).get("deleted") is True
        except Exception:
            deleted = False

        def record(tx):
            current = tx.get("attempt", attempt["scope"], attempt["uid"])
            if deleted:
                tx.change("attempt", current, history_deleted=now)
            tx.add(
                "audit_event",
                attempt["scope"],
                parent=attempt["uid"],
                action="delete_recorded_content",
                code="ok" if deleted else "delete_failed",
            )

        svc.store.transact(record)
        count += int(deleted)
        failures += int(not deleted)
    # A published run can be linked by many batches. Bound each retirement
    # transaction independently and preserve the original publication cursor.
    for item in svc.store.transact(lambda tx: tx.rows("batch_item", None)):
        if (
            item["state"] != "expired"
            and item["details"].get("sequence")
            and item["details"]["expires"] <= now
        ):
            svc.store.transact(
                lambda tx: tx.change(
                    "batch_item", tx.get("batch_item", item["scope"], item["uid"]), state="expired"
                )
            )
    # Inventory first, then resolve published references and outstanding
    # intents at one revision. A lost upload reply may leave only the key.
    candidates = {ref: key for ref, created, key in svc.vault.objects() if created < now - 86400}
    if candidates:

        def protected(tx):
            refs = {
                r["details"].get(k)
                for name in ("input_copy", "result", "batch")
                for r in tx.rows(name, None)
                for k in ("ref", "source_ref", "membership_ref")
            }
            active = {
                run["details"]["result_key"]
                for run in tx.rows("extraction", None, state="running")
                if run["details"].get("dispatching") and run["details"].get("result_key")
            }
            return refs, active

        refs, active = svc.store.transact(protected)
        for key, object_key in candidates.items():
            # Older API listings lack the key. Defer ambiguous deletions.
            if key in refs or object_key in active or (object_key is None and active):
                continue
            try:
                svc.vault.delete(key)
                count += 1
            except Exception:
                failures += 1
    return {"deleted": count, "failed": failures}
