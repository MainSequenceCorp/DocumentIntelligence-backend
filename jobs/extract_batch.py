"""Main Sequence manual Job. Only opaque IDs enter Job arguments."""

import argparse
import os
from uuid import UUID

from src.document_intelligence.runtime import configured
from src.document_intelligence.worker import BatchWorker


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--batch-uid", type=UUID, required=True)
    parser.add_argument("--launch-uid", type=UUID)
    args = parser.parse_args()
    svc = configured()
    launch = str(args.launch_uid) if args.launch_uid else None
    execution = os.environ.get("JOB_RUN_UID")
    BatchWorker(svc, str(args.batch_uid), launch, execution).execute()


if __name__ == "__main__":
    main()
