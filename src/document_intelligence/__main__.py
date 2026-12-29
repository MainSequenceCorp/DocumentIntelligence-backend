"""Run one explicitly authorized local extraction. Never log document content."""

import argparse
import json
from pathlib import Path
from uuid import UUID

from .native_pdf import Binding, extract
from .purchase import ReviewRequired


def main():
    parser = argparse.ArgumentParser(
        description="Send one trusted PDF to Main Sequence for extraction."
    )
    parser.add_argument("pdf", type=Path)
    parser.add_argument("--run-dir", type=Path, required=True, help="New directory for this run")
    parser.add_argument("--environment-uid", type=UUID, help="Required for a human SDK session")
    parser.add_argument("--provider", required=True)
    parser.add_argument("--model", required=True)
    parser.add_argument("--credential-uid", type=UUID, required=True)
    args = parser.parse_args()
    binding = Binding(args.provider, args.model, args.credential_uid, args.environment_uid)
    try:
        receipt = extract(args.pdf, args.run_dir, binding)
    except FileExistsError:
        parser.exit(
            2, "Run directory already exists. Inspect its receipt before starting new work.\n"
        )
    except ReviewRequired as exc:
        parser.exit(2, f"{exc}\n")
    except OSError:
        parser.exit(2, "Local file error. Check for an existing receipt before retrying.\n")
    print(
        json.dumps(
            {
                k: receipt[k]
                for k in ("run_uid", "status", "request_uid", "error_code")
                if k in receipt
            }
        )
    )
    return 0 if receipt["status"] == "completed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
