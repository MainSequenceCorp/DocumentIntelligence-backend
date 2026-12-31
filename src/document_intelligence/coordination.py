"""Launch capacity and execution leases shared by admission and recovery."""

import time

from .store import lookup

LEASE = 120
BATCH_SLOTS = 2
ACTIVE = ("starting", "launch_unknown", "discovering", "running", "cancelling")
SLOTS = lookup("batch", None, state=ACTIVE, capacity=True)


def lease_expiry(batch, execution):
    d = batch["details"]
    # Previous releases renewed the batch itself. Zero explicitly revokes a lease.
    if d["lease_until"] and d.get("execution_lease") and execution["state"] == "running":
        return execution["updated"] / 1_000_000 + LEASE
    return d["lease_until"]


def reserve_launch(tx, svc, b):
    key = b["uid"]
    if b["state"] not in ("queued", "cancelling") or b["details"].get("launch"):
        return b, None
    if b["details"].get("due", 0) > time.time():
        return b, None
    busy = [
        x for x in tx.rows("batch", None, state=ACTIVE, capacity=True) if x["details"].get("launch")
    ]
    if len(busy) >= BATCH_SLOTS:
        return b, None
    tx.free_slots = BATCH_SLOTS - len(busy)
    execution = tx.add(
        "batch_execution", b["scope"], parent=key, state="starting", job_uid=svc.job_uid
    )
    b = tx.change(
        "batch",
        b,
        state="starting",
        launch=execution["uid"],
        job_run_uid=None,
        error_code=None,
        lease_until=time.time() + LEASE,
        epoch=b["details"]["epoch"] + 1,
    )
    return b, execution["uid"]
