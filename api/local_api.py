"""Single-user development only. No local identity fallback in the hosted entry point."""

import os
from uuid import UUID

from mainsequence.client import User

from api.app.main import build_app, failure
from src.document_intelligence.access import verified_subject
from src.document_intelligence.store import Fault


def local_subject():
    try:
        return str(UUID(str(User.get_authenticated_user_details().uid)))
    except Exception:
        raise Fault(503, "identity_unavailable") from None


app = build_app()
app.dependency_overrides[verified_subject] = local_subject


@app.middleware("http")
async def local_only(request, call_next):
    if (
        not os.getenv("DI_LOCAL_DIR")
        or not request.client
        or request.client.host != "127.0.0.1"
        or request.headers.get("host") not in {"127.0.0.1:8001", "127.0.0.1:5174"}
        or request.headers.get("origin", "http://127.0.0.1:5174") != "http://127.0.0.1:5174"
        or request.headers.get("sec-fetch-site", "same-origin") != "same-origin"
    ):
        return failure(403, "local_only")
    return await call_next(request)


@app.get("/healthz")
def health():
    return {"ok": True}
