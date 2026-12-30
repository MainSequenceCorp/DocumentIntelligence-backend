"""Main Sequence manual Job. Only opaque IDs enter Job arguments."""

import argparse
import os
from hashlib import sha256
from io import BytesIO
from uuid import UUID, uuid4

from pypdf import PdfWriter

from src.document_intelligence.engine import decode
from src.document_intelligence.runtime import configured
from src.document_intelligence.store import require
from src.document_intelligence.worker import BatchWorker


def check_runtime(vault):
    """Probe the isolated decoder and private storage without any inference."""
    page = BytesIO()
    writer = PdfWriter()
    writer.add_blank_page(width=200, height=200)
    writer.write(page)
    content = page.getvalue()
    require(decode(content)["page_count"] == 1, 503, "decoder_probe_failed")
    print("Blank PDF decoder ready", flush=True)
    key = str(uuid4())
    if hasattr(vault, "put_verified"):
        ref, digest = vault.put_verified(content, result_key=key)
    else:
        ref = vault.put(content, result_key=key)
        digest = sha256(content).hexdigest()
    try:
        require(
            digest == sha256(content).hexdigest()
            and vault.get(ref) == content
            and vault.find_result(key) == (ref, content),
            503,
            "vault_probe_failed",
        )
    finally:
        vault.delete(ref)
    print("Private storage ready", flush=True)


def main():
    parser = argparse.ArgumentParser()
    choice = parser.add_mutually_exclusive_group(required=True)
    choice.add_argument("--check-runtime", action="store_true")
    choice.add_argument("--batch-uid", type=UUID)
    parser.add_argument("--launch-uid", type=UUID)
    args = parser.parse_args()
    svc = configured()
    if args.check_runtime:
        check_runtime(svc.vault)
        return
    launch = str(args.launch_uid) if args.launch_uid else None
    execution = os.environ.get("JOB_RUN_UID")
    BatchWorker(svc, str(args.batch_uid), launch, execution).execute()


if __name__ == "__main__":
    main()
