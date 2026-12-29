"""Opt-in development smoke test. Sends one generated PDF through recorded inference."""

import json
import os
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from check_invoice import EXPECTED
from fastapi.testclient import TestClient
from mainsequence.client.models_user import OrganizationEnvironment
from sample_invoice import invoice

from api.local_api import app, local_subject
from src.document_intelligence.access import ROLES
from src.document_intelligence.contracts import BASE
from src.document_intelligence.maintenance import recover
from src.document_intelligence.runtime import configured


def main():
    directory = Path(os.environ["DI_LOCAL_DIR"])
    env = OrganizationEnvironment.get_by_uid(os.environ["DI_ENVIRONMENT_UID"])
    if env.is_production or env.organization_owner_uid != os.environ["DI_ORGANIZATION_UID"]:
        raise RuntimeError("Requires a matching development Environment")
    if os.getenv("DI_JOB_UID") or os.getenv("JOB_RUN_UID") or not __debug__:
        raise RuntimeError("Local development only. Enable assertions.")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise RuntimeError("Only owner-private directories are supported.")
    grants = directory / "grants.json"
    os.environ["DI_GRANTS_FILE"] = str(grants)
    spec = dict(
        profile="purchase-documents@v1",
        policy="sample@1",
        purpose="synthetic",
        fields=list(EXPECTED),
    )
    if not grants.exists():
        if list(directory.iterdir()):
            raise RuntimeError("Use a new private directory")
        with grants.open("x") as f:
            json.dump({local_subject(): dict(roles=sorted(ROLES), purposes=[spec["purpose"]])}, f)
    binding = dict(
        provider=os.environ["PROVIDER"],
        model=os.environ["MODEL"],
        credential_uid=str(UUID(os.environ["CREDENTIAL_UID"])),
        mode="native_pdf",
        region="development",
        retention_approved=True,
        qualified=True,
    )
    profile = dict(template="purchase", fields=spec["fields"])
    policy = dict(
        profiles=[spec["profile"]],
        binding="native@1",
        purposes=[spec["purpose"]],
        region="development",
        full_document=True,
        media=["application/pdf"],
        calls_per_day=1,
    )
    raw = invoice()
    with TestClient(app, base_url="http://127.0.0.1:8001", client=("127.0.0.1", 51000)) as http:

        def post(path, data=None, revision=None, **kwargs):
            headers = {"Idempotency-Key": "sample-v1"}
            if revision:
                headers["If-Match"] = str(revision)
            response = http.post(BASE + path, headers=headers, json=data, **kwargs)
            assert response.is_success, (path, response.status_code, response.json().get("code"))
            return response.json()

        for collection, key, config in (
            ("provider-bindings", "native", binding),
            ("profiles", "purchase-documents", profile),
            ("policies", "sample", policy),
        ):
            draft = post(collection + "/", dict(key=key, config=config))
            url = collection + "/" + draft["uid"] + "/"
            if (
                collection == "provider-bindings"
                and http.get(BASE + url).json()["state"] == "draft"
            ):
                assert post(url + "check/", {}, 1)["available"], "Binding check failed"
            post(url + "publish/", {}, 1)
        doc = post("documents/", dict(external_key="synthetic"))
        metadata = dict(
            source_revision="1",
            expected_head_revision=0,
            content_sha256=sha256(raw).hexdigest(),
            byte_length=len(raw),
            media_type="application/pdf",
            input={"kind": "upload"},
            extraction=spec,
        )

        def submit():
            return post(
                "documents/" + doc["document_uid"] + "/versions/",
                files={
                    "metadata": (None, json.dumps(metadata)),
                    "file": ("synthetic.pdf", raw, "application/pdf"),
                },
            )

        receipt = submit()
        assert submit()["run_uid"] == receipt["run_uid"]
        service = configured()
        rows = service.store.transact(lambda tx: tx.rows("batch", None))
        assert len(rows) == 1 and rows[0]["uid"] == receipt["batch_uid"]
        recover(service)
        url = receipt["status_url"]
        status = http.get(url).json()
        print(
            "Service run",
            status.get("run_uid"),
            status.get("status"),
            status.get("error_code"),
            flush=True,
        )
        assert status["status"] == "completed" and status["attempt_count"] == 1
        payload = http.get(url + "result/").json()
        assert payload["page_count"] == 9 and payload["schema_version"] == "document-result@v1"
        (segment,) = payload["segments"]
        assert segment["classification"] == "supplier_invoice" and segment["pages"] == list(
            range(1, 10)
        )
        for name, (expected, page) in EXPECTED.items():
            field = segment["fields"][name]
            (citation,) = field["citations"]
            assert field["value"] == expected and citation["page"] == page
            assert expected in http.get(url + "evidence/" + citation["citation_uid"] + "/").text
        assert (
            "invoice"
            in http.get(
                url + "evidence/" + segment["citations"][0]["citation_uid"] + "/"
            ).text.lower()
        )
        print("Verified 5 values and 6 citations", payload["provenance"]["request_uid"])


if __name__ == "__main__":
    main()
