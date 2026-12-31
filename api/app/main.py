"""Main Sequence authenticated HTTP interface. The API never waits for a model."""

from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from mainsequence.server.fastapi import install_request_identity
from pydantic import ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from src.document_intelligence import responses as view
from src.document_intelligence.access import CONFIG, verified_subject
from src.document_intelligence.configuration import public_config
from src.document_intelligence.contracts import (
    BASE,
    KINDS,
    BatchRequest,
    Copy,
    Document,
    Draft,
    Edit,
    EvidenceRequest,
    RunRequest,
    Version,
)
from src.document_intelligence.hosted_vault import INTERNAL, ArtifactVault
from src.document_intelligence.native_pdf import MAX_BYTES
from src.document_intelligence.runtime import configured
from src.document_intelligence.service import (
    Service,
    batch_view,
    document_view,
    get_document,
    item_view,
    run_view,
    version_view,
)
from src.document_intelligence.store import (
    Fault,
    HistoryWindow,
    ItemWindow,
    fingerprint,
    lookup,
    require,
)
from src.document_intelligence.worker import dispatch


def context(
    request: Request,
    installation: Annotated[UUID | None, Header(alias="X-DI-Installation-UID")] = None,
    svc: Service = Depends(configured),
    subject: str = Depends(verified_subject),
):
    env = getattr(request.state, "organization_environment_uid", None)
    require(not env or str(env) == svc.store.tenant["environment_uid"], 403, "environment_mismatch")
    return svc, svc.principal(subject, str(installation) if installation else None)


Ctx = Annotated[tuple, Depends(context)]
Key = Annotated[str, Header(alias="Idempotency-Key", pattern=r"^[a-zA-Z0-9._:-]{1,128}$")]
Match = Annotated[str, Header(alias="If-Match", pattern=r'^"?[0-9]+"?$')]
Collection = Literal["profiles", "policies", "provider-bindings"]
router = APIRouter(
    prefix=BASE.rstrip("/"),
    responses={
        code: {"model": view.Failure} for code in (403, 404, 409, 410, 412, 413, 415, 422, 429, 503)
    },
)
NO_CACHE = {"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"}


class BodyLimit:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        length = dict(scope["headers"]).get(b"content-length", b"0")
        if not length.isdigit() or len(length) > 15 or int(length) > MAX_BYTES + 65536:
            return await failure(413, "input_too_large")(scope, receive, send)
        used = 0

        async def limited():
            nonlocal used
            event = await receive()
            used += len(event.get("body", b""))
            if used > MAX_BYTES + 65536:
                raise Fault(413, "input_too_large")
            return event

        await self.app(scope, limited, send)


class Page:
    def __init__(self, limit: Annotated[int, Query(ge=1, le=200)] = 50, cursor: UUID | None = None):
        self.limit = limit
        self.cursor = str(cursor) if cursor else None

    def history(self, svc, kind, scope, view, *, purposes=None, document=None, **filters):
        window = HistoryWindow(
            self.limit, self.cursor, tuple(sorted(purposes)) if purposes is not None else None
        )
        request = lookup(kind, scope, window=window, **filters)
        reads = [request]
        if document:
            reads.append(lookup("document", scope, uid=document))

        def read(tx):
            if document:
                tx.get("document", scope, document)
            # The outer snapshot query returns rows in slot/UID order.
            rows = sorted(
                tx.summary(request).values(),
                key=lambda r: (r["created"], r["uid"]),
                reverse=purposes is not None,
            )
            return self(rows, view)

        return svc.store.transact(read, preload=reads)

    def __call__(self, rows, view):
        if self.cursor:
            start = next((i + 1 for i, r in enumerate(rows) if r["uid"] == self.cursor), None)
            require(start is not None, 422, "invalid_cursor")
            rows = rows[start:]
        selected = rows[: self.limit]
        return dict(
            items=[view(r) for r in selected],
            next_cursor=selected[-1]["uid"] if len(rows) > self.limit else None,
            last_cursor=selected[-1]["uid"] if selected else self.cursor,
        )


def accepted(svc, p, receipt):
    info = dispatch(svc, p, receipt)
    url = f"{BASE}extractions/{info['run_uid']}/" if "run_uid" in info else info["status_url"]
    model = (
        view.Batch
        if "run_uid" not in info
        else view.AcceptedVersion
        if "document_uid" in info
        else view.Accepted
    )
    return JSONResponse(
        model.model_validate({**info, "status_url": url}).data(),
        202,
        headers={"Location": url, "Retry-After": str(info.get("retry_after") or 5), **NO_CACHE},
    )


async def intake(request, cls):
    typ = request.headers.get("content-type", "").split(";")[0]
    try:
        if typ == "application/json":
            model = cls.model_validate_json(await request.body())
            require(model.input.kind == "artifact", 422, "file_required")
            return model, None
        require(typ == "multipart/form-data", 415, "unsupported_type")
        async with request.form(max_files=1, max_fields=1, max_part_size=32768) as form:
            require(
                set(form) == {"metadata", "file"}
                and isinstance(form["metadata"], str)
                and isinstance(form["file"], UploadFile),
                422,
                "invalid_parts",
            )
            model = cls.model_validate_json(form["metadata"])
            require(model.input.kind == "upload", 422, "multiple_inputs")
            raw = await form["file"].read(MAX_BYTES + 1)
            require(0 < len(raw) <= MAX_BYTES, 413, "input_size")
            return model, raw
    except (ValidationError, ValueError):
        raise Fault(422, "invalid_metadata") from None


def input_schema(cls):
    # Inline nested definitions for the two mixed JSON/multipart operations.
    schema = cls.model_json_schema()
    defs = schema.pop("$defs", {})

    def expand(v):
        if isinstance(v, list):
            return [expand(x) for x in v]
        if isinstance(v, dict):
            if "$ref" in v:
                return expand(defs[v["$ref"].split("/")[-1]])
            return {k: expand(x) for k, x in v.items() if k != "discriminator"}
        return v

    json_schema = expand(schema)
    json_schema["properties"]["input"] = expand(defs["ArtifactInput"])
    return {
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {"schema": json_schema},
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "required": ["metadata", "file"],
                        "properties": {
                            "metadata": {
                                "type": "string",
                                "description": "JSON encoded version or copy metadata with input.kind=upload",
                            },
                            "file": {"type": "string", "format": "binary"},
                        },
                    }
                },
            },
        }
    }


@router.get("/capabilities/", response_model=view.Capabilities)
def capabilities(ctx: Ctx):
    svc, p = ctx
    return svc.capabilities(p)


@router.post("/documents/", response_model=view.Head)
def document(body: Document, ctx: Ctx, key: Key):
    svc, p = ctx
    p.allow("submit")
    return svc.mutate(
        p,
        key,
        "document",
        body.data(),
        lambda tx: document_view(get_document(tx, p, body.external_key)),
        preload=(
            lookup("operation", p.scope, identity=fingerprint(["document", key])),
            lookup("document", p.scope, identity=fingerprint(["external", body.external_key])),
        ),
    )


@router.get("/documents/{doc}/", response_model=view.Head)
def head(doc: UUID, ctx: Ctx):
    svc, p = ctx
    p.allow("read")
    return svc.store.transact(lambda tx: document_view(tx.get("document", p.scope, str(doc))))


@router.get("/documents/{doc}/versions/{version}/", response_model=view.History)
def version_detail(doc: UUID, version: UUID, ctx: Ctx):
    svc, p = ctx
    p.allow("read")

    def read(tx):
        row = tx.get("document_version", p.scope, str(version))
        require(row["parent"] == str(doc), 404, "not_found")
        return version_view(row)

    return svc.store.transact(read)


@router.get("/documents/{doc}/versions/", response_model=view.PageOf[view.History])
def history(doc: UUID, ctx: Ctx, page: Page = Depends(), source_revision: str | None = None):
    svc, p = ctx
    p.allow("read")

    filters = {}
    if source_revision is not None:
        filters["identity"] = fingerprint([str(doc), source_revision])
    return page.history(
        svc,
        "document_version",
        p.scope,
        version_view,
        document=str(doc),
        parent=str(doc),
        **filters,
    )


@router.post(
    "/documents/{doc}/versions/",
    openapi_extra=input_schema(Version),
    status_code=201,
    response_model=view.Registered,
    responses={202: {"model": view.AcceptedVersion}},
)
async def register(doc: UUID, request: Request, ctx: Ctx, key: Key):
    svc, p = ctx
    p.allow("submit")
    body, raw = await intake(request, Version)
    receipt = await run_in_threadpool(svc.ingest, p, key, str(doc), body, raw)
    if "run_uid" in receipt:
        return await run_in_threadpool(accepted, svc, p, receipt)
    return JSONResponse(receipt, 201)


@router.post(
    "/documents/{doc}/versions/{version}/copies/",
    status_code=201,
    openapi_extra=input_schema(Copy),
    response_model=view.Restaged,
)
async def restage(doc: UUID, version: UUID, request: Request, ctx: Ctx, key: Key):
    svc, p = ctx
    p.allow("submit")
    body, raw = await intake(request, Copy)
    return await run_in_threadpool(svc.ingest, p, key, str(doc), body, raw, str(version))


@router.post("/extractions/", status_code=202, response_model=view.Accepted)
def enqueue(body: RunRequest, ctx: Ctx, key: Key):
    svc, p = ctx
    return accepted(svc, p, svc.enqueue(p, key, body))


@router.get("/extractions/", response_model=view.PageOf[view.RunStatus])
def runs(ctx: Ctx, page: Page = Depends(), state: str | None = None):
    svc, p = ctx
    p.allow("read")
    return page.history(
        svc,
        "extraction",
        p.scope,
        run_view,
        purposes=p.purposes,
        **({"state": state} if state else {}),
    )


@router.get("/extractions/{run}/", response_model=view.RunStatus)
def status(run: UUID, ctx: Ctx):
    svc, p = ctx
    return svc.store.transact(lambda tx: run_view(svc.run(tx, p, str(run))))


@router.get(
    "/extractions/{run}/result/",
    response_model=view.Result,
    responses={202: {"model": view.Failure}},
)
def result(run: UUID, ctx: Ctx):
    svc, p = ctx
    return svc.result(p, str(run))


@router.post(
    "/extractions/{run}/evidence/",
    response_model=view.EvidenceBatch,
    responses={202: {"model": view.Failure}},
)
def evidence_batch(run: UUID, body: EvidenceRequest, ctx: Ctx):
    svc, p = ctx
    keys = [str(key) for key in body.citation_uids]
    values = svc.result(p, str(run), keys)
    items = [
        {
            "citation_uid": key,
            "media_type": media,
            "text" if media == "text/plain" else "png_base64": value,
        }
        for key, (media, value) in zip(keys, values, strict=True)
    ]
    return {"items": items}


@router.get(
    "/extractions/{run}/evidence/{citation}/",
    response_class=Response,
    responses={200: {"content": {"text/plain": {}, "image/png": {}}}, 202: {"model": view.Failure}},
)
def evidence(run: UUID, citation: UUID, ctx: Ctx):
    svc, p = ctx
    media, data = svc.result(p, str(run), str(citation))
    return Response(data, media_type=media, headers=NO_CACHE)


@router.post("/extractions/{run}/cancel/", response_model=view.RunStatus)
def cancel(run: UUID, ctx: Ctx, key: Key):
    svc, p = ctx
    return svc.cancel(p, str(run), False, key)


@router.post("/batches/", status_code=202, response_model=view.Batch)
def submit(body: BatchRequest, ctx: Ctx, key: Key):
    svc, p = ctx
    return accepted(svc, p, svc.admit_batch(p, key, body))


@router.get("/batches/", response_model=view.PageOf[view.Batch])
def batches(ctx: Ctx, page: Page = Depends()):
    svc, p = ctx
    p.allow("read")
    return page.history(svc, "batch", p.scope, batch_view, purposes=p.purposes)


@router.get("/batches/{batch}/", response_model=view.Progress)
def progress(batch: UUID, ctx: Ctx):
    svc, p = ctx
    return svc.progress(p, str(batch))


@router.get("/batches/{batch}/{listing}/", response_model=view.PageOf[view.Item])
def items(
    batch: UUID,
    listing: Literal["items", "results"],
    ctx: Ctx,
    page: Page = Depends(),
    state: str | None = None,
):
    svc, p = ctx

    window = ItemWindow(listing == "results", page.limit, page.cursor)
    request = lookup(
        "batch_item",
        p.scope,
        parent=str(batch),
        window=window,
        **({"state": state} if state else {}),
    )

    def read(tx):
        svc.batch(tx, p, str(batch))
        rows = list(tx.summary(request).values())
        field = "sequence" if window.published else "ordinal"
        rows.sort(key=lambda r: (r["details"][field], r["created"], r["uid"]))
        return page(rows, item_view)

    return svc.store.transact(read, preload=(lookup("batch", p.scope, uid=str(batch)), request))


@router.post("/batches/{batch}/cancel/", response_model=view.Batch)
def cancel_batch(batch: UUID, ctx: Ctx, key: Key):
    svc, p = ctx
    return svc.cancel(p, str(batch), True, key)


@router.get("/operations/summary/", response_model=view.Summary)
def summary(ctx: Ctx):
    svc, p = ctx
    p.allow("operate")

    return svc.store.operations(p.scope)


@router.post("/policies/{revision}/preview/", status_code=202, response_model=view.Accepted)
def preview(revision: UUID, body: RunRequest, ctx: Ctx, key: Key, match: Match):
    svc, p = ctx
    return accepted(svc, p, svc.enqueue(p, key, body, str(revision), match.strip('"')))


@router.get("/{collection}/", response_model=view.PageOf[view.Configuration])
def configurations(collection: Collection, ctx: Ctx, page: Page = Depends()):
    svc, p = ctx
    require(p.roles & {"configure", "publish", "preview"}, 403, "access_denied")
    return page.history(svc, KINDS[collection], CONFIG, public_config)


@router.post("/{collection}/", status_code=201, response_model=view.Configuration)
def create(collection: Collection, body: Draft, ctx: Ctx, key: Key):
    svc, p = ctx
    return svc.configure(p, collection, None, "create", body, None, key)


@router.get("/{collection}/{revision}/", response_model=view.Configuration)
def config(collection: Collection, revision: UUID, ctx: Ctx, response: Response):
    svc, p = ctx
    require(p.roles & {"configure", "publish", "preview"}, 403, "access_denied")
    row = svc.store.transact(lambda tx: tx.get(KINDS[collection], CONFIG, str(revision)))
    response.headers["ETag"] = f'"{row["revision"]}"'
    return public_config(row)


@router.patch("/{collection}/{revision}/", response_model=view.Configuration)
def edit(collection: Collection, revision: UUID, body: Edit, ctx: Ctx, key: Key, match: Match):
    svc, p = ctx
    return svc.configure(p, collection, str(revision), "edit", body, match.strip('"'), key)


@router.post(
    "/{collection}/{revision}/{action}/", response_model=view.Configuration | view.BindingCheck
)
def transition(
    collection: Collection,
    revision: UUID,
    action: Literal["check", "publish", "disable", "revoke"],
    ctx: Ctx,
    key: Key,
    match: Match,
):
    svc, p = ctx
    return svc.configure(p, collection, str(revision), action, None, match.strip('"'), key)


def failure(status, code):
    retry = status in (202, 429, 503)
    return JSONResponse(
        dict(code=code, retryable=retry, request_uid=str(uuid4())),
        status_code=status,
        headers={**NO_CACHE, **({"Retry-After": "5"} if retry else {})},
    )


# These service-internal operations are deliberately absent from the caller API.
# Workloads authenticate via their own release credentials, never a delegated user.
storage = APIRouter(prefix=INTERNAL.rstrip("/"), include_in_schema=False)


def storage_access(action):
    def checked(svc: Service = Depends(configured), subject: str = Depends(verified_subject)):
        require(isinstance(svc.vault, ArtifactVault), 403, "access_denied")
        svc.vault.permit(subject, action)
        return svc.vault

    return Depends(checked)


@storage.post("/")
async def put_object(
    request: Request,
    verify: bool = False,
    result_key: UUID | None = None,
    vault=storage_access("put"),
):
    content = await request.body()
    if result_key:
        require(verify, 422, "verification_required")
        ref, digest = await run_in_threadpool(
            vault.put_verified, content, result_key=str(result_key)
        )
        return {"ref": ref, "sha256": digest, "result_key": str(result_key)}
    if verify:
        ref, digest = await run_in_threadpool(vault.put_verified, content)
        return {"ref": ref, "sha256": digest}
    return {"ref": await run_in_threadpool(vault.put, content)}


@storage.get("/")
def list_objects(page: Annotated[int, Query(ge=1)], vault=storage_access("list")):
    return vault.page(page)


@storage.get("/results/{key}/")
def recover_object(key: UUID, vault=storage_access("get")):
    found = vault.find_result(str(key))
    if not found:
        return Response(content=b"", media_type="application/octet-stream")
    ref, content = found
    return Response(
        content, headers={"X-DI-Result-Ref": ref}, media_type="application/octet-stream"
    )


@storage.get("/{ref}/")
def get_object(ref: UUID, vault=storage_access("get")):
    return Response(vault.get(str(ref)), media_type="application/octet-stream")


@storage.delete("/{ref}/")
def delete_object(ref: UUID, vault=storage_access("delete")):
    vault.delete(str(ref))
    return {"deleted": True}


def build_app():
    app = FastAPI(title="DocumentIntelligence", version="1.0.0", openapi_url=BASE + "openapi.json")
    app.include_router(router)
    app.include_router(storage)
    app.add_middleware(BodyLimit)

    @app.exception_handler(Fault)
    async def service_error(request, exc):
        return failure(exc.status, exc.code)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return failure(422, "invalid_request")

    @app.middleware("http")
    async def private(request, call_next):
        try:
            response = await call_next(request)
        except Exception:
            return failure(503, "service_unavailable")
        response.headers.update(NO_CACHE)
        return response

    return app


def create_app():
    app = build_app()
    install_request_identity(app)
    return app


app = create_app()
