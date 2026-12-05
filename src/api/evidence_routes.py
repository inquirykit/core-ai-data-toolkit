"""
/evidence: signed, hash-chained records of web pages a browser extension
captures (evidence/), kept by workspace: each /db workspace may hold a ledger,
in kept tables.

The routes about cases and captures act in one workspace: ``?workspace=`` names
it by its /db name (POST /db makes one), and the default one is used when it is
left out, as the browser extension does. A capture is found only in its own
workspace.

A workspace's ledger is made on its first evidence write; until then it reads
as an empty one, with only the inbox. A workspace that holds a ledger can never
be dropped, so in a workspace other than the default one that first write takes
the admin key (403 with a client key). So a client key writes evidence in the
default workspace and in those that hold their ledger already, and never makes
an admin's workspace one that cannot be dropped.

A request that carries an Origin header must come from a browser extension
(chrome-extension:// or moz-extension://), or from one of
EVIDENCE_ALLOWED_ORIGINS exactly: web pages are refused even with a key.
Requests without an Origin (curl, tests) pass.

Upload sizes: full-page screenshots and MHTML snapshots run to tens of
megabytes. A capture's body is capped whole (EVIDENCE_MAX_BYTES), so each of its
files is too, as its files are held in memory while they are checked and
signed; the metadata is capped at ``MAX_METADATA_BYTES``, as a field or a file.
"""

import json
import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request, Response
from fastapi.responses import FileResponse, PlainTextResponse
from pydantic import AfterValidator, BaseModel, Field, StrictBool
from core.bodies import NoExtra
from starlette.background import BackgroundTask
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.formparsers import MultiPartException

from core.config import Config
from core.errors import Forbidden, NotFound, Refused, TooLarge
from evidence import Ledger, timestamp_one, timestamp_pending, verify_uploads
from evidence import verify as verify_ledger
from evidence.enrich import enrichment
from db.tables import DEFAULT, MAX_NAME, MAX_SEARCH
from . import deps
from . import responses

logger = logging.getLogger(__name__)

EXTENSION_SCHEMES = ("chrome-extension://", "moz-extension://")
MAX_METADATA_BYTES = 16 * 1024 * 1024
MAX_CASE_NAME = 200
MAX_TAGS, MAX_TAG = 64, 64
MAX_NOTES, MAX_NOTE = 200, 20000
MAX_TODOS, MAX_TODO = 500, 2000


async def check_origin(origin: str | None = Header(None)) -> None:
    """A request from a browser must come from an extension (or an allowed origin); one without an Origin passes."""
    if origin is None:
        return
    origin = origin.strip().rstrip("/")
    allowed = Config.EVIDENCE_ALLOWED_ORIGINS
    if allowed:
        ok = any(origin == o.strip().rstrip("/") for o in allowed)
    else:
        ok = origin.startswith(EXTENSION_SCHEMES)
    if not ok:
        raise Forbidden("origin not allowed")


# The origin is checked before the key, as it always was: a web page gets 403 whether or not it has the key (a
# body that is not JSON at all is FastAPI's 422 first, as on every route). JSON bodies are read whatever their
# Content-Type says, as they were before they were pydantic models: clients other than the extension send none.
router = APIRouter(prefix="/evidence", tags=["evidence"], dependencies=[Depends(check_origin), *deps.CLIENT],
                   strict_content_type=False)
# This module's routes that only the admin's key opens.
admin_router = APIRouter(prefix="/evidence", tags=["evidence"], dependencies=[Depends(check_origin), *deps.ADMIN],
                         strict_content_type=False)


async def _ledger(
    store: deps.Evidence,
    workspace: str = Query(DEFAULT, min_length=1, max_length=MAX_NAME,
                           description="The workspace, by its name (GET /db); the default one when left out"),
) -> Ledger:
    """The ledger of the request's workspace; 404 for none."""
    return await store.ledger(workspace)


WorkspaceLedger = Annotated[Ledger, Depends(_ledger)]


async def _ledger_to_write(ledger: WorkspaceLedger, request: Request) -> Ledger:
    """The request's ledger, for a write that makes it when the workspace holds none yet (a case, a capture, todos).
    That makes the workspace one that can never be dropped, so in a workspace other than the default one it takes
    the admin key; a client key writes in those that hold their ledger already. 403 otherwise."""
    if ledger.workspace == DEFAULT or await ledger.opened():
        return ledger
    if deps.caller(request).level in ("admin", "open"):
        return ledger
    raise Forbidden(f"The workspace {ledger.workspace} holds no evidence yet, and its first evidence write would make "
                    "it one that cannot be dropped: only the admin key makes that write (a case made with it opens "
                    "the workspace to evidence)")


LedgerToWrite = Annotated[Ledger, Depends(_ledger_to_write)]


# ----------------------------------------------------------------- bodies
def _trimmed(what: str, longest: int) -> AfterValidator:
    """A text trimmed, non-empty and at most ``longest`` characters."""
    def check(value: str) -> str:
        value = value.strip()
        if not value or len(value) > longest:
            raise ValueError(f"{what} must be 1-{longest} characters")
        return value
    return AfterValidator(check)


def _tags(value: list[str]) -> list[str]:
    """Tags, each trimmed with its inner whitespace collapsed, without repeats (case-insensitively; the first
    spelling stays)."""
    tags: list[str] = []
    seen = set()
    for tag in value:
        tag = " ".join(tag.split())
        if not tag or len(tag) > MAX_TAG:
            raise ValueError(f"each tag is 1-{MAX_TAG} characters")
        if tag.casefold() not in seen:
            seen.add(tag.casefold())
            tags.append(tag)
    if len(tags) > MAX_TAGS:
        raise ValueError(f"at most {MAX_TAGS} tags")
    return tags


class NewCase(BaseModel):
    name: Annotated[str, _trimmed("case name", MAX_CASE_NAME)]


class Note(BaseModel):
    id: str | None = Field(None, description="Unset for a new note")
    text: Annotated[str, _trimmed("each note's text", MAX_NOTE)]


class AnnotationBody(NoExtra):
    """A key left out keeps that list."""
    tags: Annotated[list[str], AfterValidator(_tags)] | None = None
    notes: list[Note] | None = Field(None, max_length=MAX_NOTES)


class Todo(BaseModel):
    id: str | None = Field(None, description="Unset for a new todo")
    text: Annotated[str, _trimmed("each todo's text", MAX_TODO)]
    done: StrictBool = False


class TodosBody(NoExtra):
    todos: list[Todo] = Field(..., max_length=MAX_TODOS)


# ------------------------------------------------------------------ cases
@router.get("/cases", **responses.answering(responses.EvidenceCases))
async def list_cases(ledger: WorkspaceLedger) -> dict[str, Any]:
    """The workspace's cases; ``inbox`` always exists (before the workspace's first evidence write, alone)."""
    return {"cases": await ledger.list_cases()}


@router.post("/cases", **responses.answering(responses.CaseCreated))
async def create_case(body: NewCase, ledger: LedgerToWrite) -> dict[str, Any]:
    """Make a case in the workspace. In a workspace other than the default one that holds no evidence yet, the
    admin key alone writes (403), as the write makes its ledger."""
    return {"case": await ledger.create_case(body.name)}


@router.get("/cases/{case_id}/captures", **responses.answering(responses.CaptureSummaries))
async def list_captures(case_id: str, ledger: WorkspaceLedger) -> dict[str, Any]:
    """The case's captures, newest first."""
    return {"captures": await ledger.list_by_case(case_id)}


# A time as an ISO 8601 prefix, UTC: 2026, 2026-10, 2026-10-31, 2026-10-31T12, ... 2026-10-31T12:00:00.123Z.
TIME_PREFIX = r"^\d{4}(-\d{2}(-\d{2}(T\d{2}(:\d{2}(:\d{2}(\.\d{1,3})?)?)?)?)?)?Z?$"


@router.get("/search", **responses.answering(responses.EvidenceSearch))
async def search_captures(
    ledger: WorkspaceLedger,
    q: str | None = Query(None, max_length=MAX_SEARCH,
                             description='Words the captures must hold, in their pages\' text, address, title, tags or '
                                         'notes: every word, a "quoted phrase" as written, -word must not, word* for '
                                         'words starting so'),
    case: str | None = Query(None, max_length=200, description="Only this case's captures; every case's when left out"),
    tag: str | None = Query(None, max_length=MAX_TAG, description="Only captures with this tag, as written"),
    since: str | None = Query(None, pattern=TIME_PREFIX, description="Received at or after this UTC time: 2026-10-31, "
                                                                         "2026-10-31T12:00"),
    until: str | None = Query(None, pattern=TIME_PREFIX, description="Received up to the end of this UTC time: "
                                                                         "2026-10 is all of October"),
    sort: Literal["relevance", "newest", "oldest"] | None = Query(
        None, description="The best match first with q (relevance), else the newest first"),
    limit: int = Query(50, ge=1, le=200),
    cursor: str | None = Query(None, description="The previous page's next"),
) -> dict[str, Any]:
    """Search the workspace's captures across its cases, or list them all, newest first, by case, tag and time.
    Each comes with its case, its tags and, for a search, the bit of text that matched. 400 for ``q`` with no
    word to find. The words of a page are those of its HTML and MHTML snapshots and plain text files, read when
    it was captured; a domain such as site.example.com is one word."""
    return await ledger.find(q, case, tag, since, until, sort, limit, cursor)


async def _read_multipart(request: Request) -> tuple[Any, dict[str, bytes]]:
    """The capture's metadata and files. The body is counted as it arrives: past EVIDENCE_MAX_BYTES it is refused
    (413) before the rest is read."""
    limit, received = Config.EVIDENCE_MAX_BYTES, 0

    async def receive() -> Any:
        nonlocal received
        message = await request.receive()
        received += len(message.get("body", b""))
        if received > limit:
            raise TooLarge(f"a capture is at most {limit} bytes in all (EVIDENCE_MAX_BYTES)")
        return message

    try:
        # Each part is held to the body's cap here, the metadata to its own below, as a field or a file alike.
        form = await Request(request.scope, receive).form(max_part_size=limit)
    except (MultiPartException, StarletteHTTPException) as e:  # Starlette's own 400 for a body it cannot read
        reason = getattr(e, "message", None) or getattr(e, "detail", None) or str(e)
        raise Refused(f"invalid multipart body: {reason}") from None
    metadata: Any = None
    have_metadata = False
    files: dict[str, bytes] = {}
    try:
        for name, value in form.multi_items():
            if name == "metadata":
                if have_metadata:
                    raise Refused("duplicate metadata field")
                have_metadata = True
                size = (value.size or 0) if isinstance(value, UploadFile) else len(value.encode())
                if size > MAX_METADATA_BYTES:
                    raise TooLarge(f"metadata is at most {MAX_METADATA_BYTES} bytes")
                text = (await value.read()).decode("utf-8", "replace") if isinstance(value, UploadFile) else value
                try:
                    metadata = json.loads(text)
                except ValueError as e:
                    raise Refused(f"metadata is not JSON: {e}") from None
            elif name == "file":
                if not isinstance(value, UploadFile) or not value.filename:
                    raise Refused("file field without filename")
                if value.filename in files:
                    raise Refused(f"duplicate file {value.filename}")
                files[value.filename] = await value.read()
            else:
                raise Refused(f"unexpected field {name!r}")
    finally:
        # The uploads were spooled to temporary files; drop them.
        await form.close()
    if not have_metadata:
        raise Refused("missing metadata field")
    return metadata, files


# --------------------------------------------------------------- captures
@router.post("/captures")
async def create_capture(
    request: Request, ledger: LedgerToWrite, tsa: deps.EvidenceTsa, enrichers: deps.Enrichers
) -> dict[str, Any]:
    """Store a capture: verify the uploads, enrich, sign and chain the record, then time stamp it. The body is
    multipart: ``metadata`` (JSON with ``caseId`` and ``artifacts``, each with the SHA-256 the browser computed) and one
    ``file`` per artifact, named after it. In a workspace other than the default one that holds no evidence yet, the
    admin key alone writes (403), as the write makes its ledger."""
    metadata, files = await _read_multipart(request)
    if not isinstance(metadata, dict):
        raise Refused("metadata must be a JSON object")
    case_id = metadata.get("caseId")
    if not isinstance(case_id, str) or not case_id:
        raise Refused("metadata.caseId is required")
    artifacts = verify_uploads(metadata, files)
    if not await ledger.case_exists(case_id):
        raise NotFound("unknown case")
    started = time.monotonic()
    found = await enrichment(enrichers, metadata, enabled=Config.EVIDENCE_ENRICH, timeout=Config.EVIDENCE_ENRICH_TIMEOUT)
    appended = await ledger.append(case_id, metadata, artifacts, found)
    canonical = appended.pop("recordJson")
    appended["timestamp"] = await timestamp_one(ledger, tsa, appended["captureId"], canonical, appended["recordHash"])
    logger.info("Evidence capture %s (workspace %s, seq %d) stored in %.1fs", appended["captureId"], ledger.workspace,
                appended["seq"], time.monotonic() - started)
    return appended


@router.get("/captures/{capture_id}", **responses.answering(responses.Capture))
async def get_capture(capture_id: str, ledger: WorkspaceLedger) -> dict[str, Any]:
    """The parsed record, with its hash, its signature and its time stamp (when it was granted, or why it failed)."""
    row = await ledger.get(capture_id)
    if row is None:
        raise NotFound("unknown capture")
    return {
        "record": ledger.record_of(row),
        "recordHash": row["record_hash"],
        "signature": row["signature"],
        "timestamp": {"genTime": row.get("tsa_gen_time"), "error": row.get("tsa_error")},
    }


@router.get("/captures/{capture_id}/artifacts/{name}", response_class=Response)
async def get_artifact(capture_id: str, name: str, ledger: WorkspaceLedger):
    """One captured file, with the media type the record gives it."""
    row = await ledger.get(capture_id)
    if row is None:
        raise NotFound("unknown capture")
    record = ledger.record_of(row)
    entry = next((a for a in record.get("artifacts", []) if isinstance(a, dict) and a.get("name") == name), None)
    path = ledger.files.artifact_path(capture_id, name)
    if entry is None or path is None or not path.is_file():
        raise NotFound("unknown artifact")
    return FileResponse(path, media_type=entry.get("mediaType") or "application/octet-stream", filename=name)


# ------------------------------------------------------------ annotations
@router.get("/cases/{case_id}/annotations", **responses.answering(responses.Annotations))
async def list_annotations(case_id: str, ledger: WorkspaceLedger) -> dict[str, Any]:
    """The tags and notes of the case's captures that have any."""
    return {"annotations": await ledger.annotations_by_case(case_id)}


@router.put("/captures/{capture_id}/annotations", **responses.answering(responses.Annotation))
async def annotate_capture(capture_id: str, body: AnnotationBody, ledger: WorkspaceLedger) -> dict[str, Any]:
    """Replace the capture's tags and/or notes (a key left out keeps that list). Never touches the record."""
    notes = None if body.notes is None else [n.model_dump() for n in body.notes]
    return await ledger.annotate(capture_id, body.tags, notes)


# ------------------------------------------------------------------ todos
@router.get("/cases/{case_id}/todos", **responses.answering(responses.CaseTodos))
async def list_todos(case_id: str, ledger: WorkspaceLedger) -> dict[str, Any]:
    """The case's to-do list, in its order; empty for a case that never had one."""
    return await ledger.todos_of(case_id)


@router.put("/cases/{case_id}/todos", **responses.answering(responses.CaseTodos))
async def set_todos(case_id: str, body: TodosBody, ledger: LedgerToWrite) -> dict[str, Any]:
    """Replace the case's to-do list (a todo left out is deleted). Never touches a record. In a workspace other than
    the default one that holds no evidence yet, the admin key alone writes (403), as the write makes its ledger."""
    return await ledger.set_todos(case_id, [t.model_dump() for t in body.todos])


# ------------------------------------------------------------------ export
@router.get("/cases/{case_id}/export", response_class=FileResponse, responses={200: {
    "description": "The case as a ZIP", "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}}}})
async def export_case(case_id: str, ledger: WorkspaceLedger):
    """The case as one ZIP to check without this service: each capture's signed record, signature, time stamp and
    files as kept, the signing key's public half, case.json (the captures' hashes in order, their tags and notes, the
    to-dos) and a README saying how to check them."""
    fd, name = tempfile.mkstemp(prefix="evidence-", suffix=".zip")
    os.close(fd)
    try:
        await ledger.export_case(case_id, Path(name))
    except BaseException:
        os.unlink(name)
        raise
    return FileResponse(name, media_type="application/zip", filename=f"evidence-{ledger.workspace}-{case_id}.zip",
                        background=BackgroundTask(os.unlink, name))


# ------------------------------------------------------------------ ledger
@router.get("/verify", **responses.answering(responses.VerifyReport))
async def verify(ledger: WorkspaceLedger) -> dict[str, Any]:
    """Re-check every record of the workspace."""
    return await verify_ledger(ledger)


@router.get("/public-key", response_class=PlainTextResponse)
async def public_key(store: deps.Evidence):
    """The signing key's public half (PEM), to check the records' signatures with."""
    pem = await store.database.run(lambda: store.signer.public_pem)
    return PlainTextResponse(pem, media_type="application/x-pem-file")


@admin_router.post("/timestamp-pending", **responses.answering(responses.TimestampRetry))
async def retry_timestamps(store: deps.Evidence, tsa: deps.EvidenceTsa) -> dict[str, Any]:
    """Ask the TSA again for every record without a token, in every workspace."""
    if not tsa.enabled:
        raise Refused("timestamping is disabled: EVIDENCE_TSA_URL is empty")
    ok, failed = await timestamp_pending(store, tsa)
    return {"ok": ok, "failed": failed}
