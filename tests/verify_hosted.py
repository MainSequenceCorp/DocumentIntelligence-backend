"""Read back one hosted synthetic batch. Never submits work or calls a model."""

import argparse
from hashlib import sha256
from uuid import UUID

from check_invoice import EXPECTED
from mainsequence.client import JobRun, ResourceRelease
from mainsequence.code_repository_context import get_code_repository_context
from sample_invoice import invoice

from src.document_intelligence.contracts import BASE
from src.document_intelligence.engine import decode
from src.document_intelligence.responses import Result


def verify(release_uid, batch_uid):
    if not __debug__:
        raise RuntimeError("Enable assertions")
    release = ResourceRelease.by_uid(str(release_uid))
    context = get_code_repository_context()
    info = ResourceRelease.get_by_uid(str(release_uid))
    assert info.code_repository_branch_uid == context.code_repository_branch_uid

    def read(path, body=None):
        result = release.request(
            "POST" if body else "GET",
            BASE + path,
            **({"json": body} if body else {}),
            timeout=(10, 90),
            ready_timeout=300,
            idempotent=True,
            allow_redirects=False,
        )
        assert result.status_code == 200, (path, result.status_code)
        assert "no-store" in result.headers["cache-control"]
        return result.json()

    url = f"batches/{batch_uid}/"
    progress = read(url)
    assert progress["status"] == "completed" and progress["coverage"] == "complete"
    assert progress["total"] == progress["finished"] == 1
    assert progress["job_runs"] == [progress["job_run_uid"]]
    job = JobRun.get_by_uid(progress["job_run_uid"])
    assert job.job_uid == progress["job_uid"] and job.status == "SUCCEEDED"
    assert job.code_repository_branch_uid == context.code_repository_branch_uid
    assert job.organization_environment_uid == context.organization_environment_uid
    assert job.command_args[:2] == ["--batch-uid", str(batch_uid)]
    (item,) = read(url + "results/")["items"]
    assert item["status"] == "completed" and not item["reused"]
    run = f"extractions/{UUID(item['run_uid'])}/"
    status = read(run)
    assert status["attempt_count"] == 1 and status["result_available"]
    payload = Result.model_validate(read(run + "result/")).data()
    assert payload["run_uid"] == item["run_uid"] and payload["version_uid"] == item["version_uid"]
    original = invoice()
    assert payload["content_sha256"] == sha256(original).hexdigest()
    assert payload["page_count"] == 9 and not payload["warning_codes"]
    provenance = payload["provenance"]
    pages = decode(original, "text")["texts"]
    for number, (page, source) in enumerate(zip(provenance["pages"], pages, strict=True), 1):
        assert page["page"] == number and page["method"] == "native_pdf"
        assert page["text_sha256"] == sha256(source.encode()).hexdigest()
    (segment,) = payload["segments"]
    assert segment["classification"] == "supplier_invoice" and segment["pages"] == list(
        range(1, 10)
    )
    assert set(segment["fields"]) == set(EXPECTED)

    keys = [
        c["citation_uid"]
        for item in [*segment["fields"].values(), segment]
        for c in item["citations"]
    ]
    items = read(run + "evidence/", {"citation_uids": keys})["items"]
    assert [item["citation_uid"] for item in items] == keys
    assert all(item["media_type"] == "text/plain" for item in items)
    quotes = {item["citation_uid"]: item["text"] for item in items}
    seen = set()

    def evidence(citation):
        key = str(UUID(citation["citation_uid"]))
        assert key not in seen and citation["bbox"] is None
        seen.add(key)
        assert 1 <= citation["page"] <= len(pages)
        source = pages[citation["page"] - 1]
        start, end = citation["start"], citation["end"]
        assert 0 <= start < end <= len(source)
        quote = quotes[key]
        assert quote == source[start:end]
        return quote

    for name, (expected, page) in EXPECTED.items():
        field = segment["fields"][name]
        (citation,) = field["citations"]
        assert field["value"] == expected and citation["page"] == page, name
        assert expected in evidence(citation), name
    (classification,) = segment["citations"]
    assert "invoice" in evidence(classification).lower()
    assert read(run)["attempt_count"] == 1
    print("Verified 9 native PDF pages, 5 fields, 6 citations and one attempt")
    print("JobRun", job.uid, "Extraction", item["run_uid"], "Inference", provenance["request_uid"])


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("release_uid", type=UUID)
    parser.add_argument("batch_uid", type=UUID)
    args = parser.parse_args()
    verify(args.release_uid, args.batch_uid)
