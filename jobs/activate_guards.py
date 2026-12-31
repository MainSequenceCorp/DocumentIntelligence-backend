"""One-time operator command after all writers have been upgraded. See ADR 0006."""

import argparse

from mainsequence.client import Job, ResourceRelease
from mainsequence.client.models_helpers import DeploymentRun
from mainsequence.code_repository_context import get_code_repository_context

from src.document_intelligence.runtime import read_setting
from src.document_intelligence.store import Store, require


def activate(environment, deployment, commit):
    ctx = get_code_repository_context()
    branch = ctx.code_repository_branch_uid
    require(ctx.organization_environment_uid == environment, 409, "environment_mismatch")
    cfg = read_setting("DOCUMENT_INTELLIGENCE_SETTINGS", environment)
    api = ResourceRelease.get_by_uid(cfg["DI_API_UID"])
    run = DeploymentRun.get_by_uid(deployment)
    require(
        api.code_repository_branch_uid == run.code_repository_branch_uid == branch
        and api.active_revision
        and api.active_revision == api.desired_revision
        and run.target.uid == api.uid
        and run.state == "succeeded"
        and run.commit_sha == commit,
        409,
        "deployment_mismatch",
    )
    jobs = list(Job.filter(code_repository_branch_uid=branch))
    for name in ("extract_batch", "recover_batches", "cleanup", "migrate"):
        matching = [j for j in jobs if (j.execution_path or "").endswith(f"jobs/{name}.py")]
        require(
            len(matching) == 1
            and matching[0].code_repository_commit_hash == commit
            and matching[0].image_status == "ready"
            and (name != "extract_batch" or matching[0].uid == cfg["DI_JOB_UID"]),
            409,
            "job_mismatch",
        )
    store = Store(cfg["DI_ORGANIZATION_UID"], environment)
    store.activate_scoped_guards()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--environment", required=True)
    parser.add_argument("--deployment", required=True, help="Successful API deployment run UID")
    parser.add_argument(
        "--commit", required=True, help="Exact deployed commit after draining old writers"
    )
    activate(**vars(parser.parse_args()))
    print("DocumentIntelligence scoped guards active")
