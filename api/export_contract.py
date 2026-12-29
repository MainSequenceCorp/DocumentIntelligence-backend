"""Generate the v1 contract without starting the service or connecting to Main Sequence."""

import json
import os
from pathlib import Path

CONTRACT = Path(__file__).resolve().parents[1] / "docs/contracts/openapi-v1.json"


def render():
    from api.app.main import app

    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    os.environ["MAINSEQUENCE_AUTH_MODE"] = "workload_identity"
    CONTRACT.write_text(render())
