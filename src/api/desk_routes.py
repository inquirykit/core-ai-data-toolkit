"""
/desks: saved boards of files, the steps taken with them and a chat beside them (see desks/), which the Desk section of
/admin draws. The admin's: the page works with every bucket and model the admin can reach. What a step runs goes
through the routes any client uses (/v1, /inference), and what a card is sent to through /db's; only a document's words,
which no other route gives for a file not in a bucket, are read here.
"""

import asyncio

from fastapi import APIRouter, Path, Query, Request, Response

from core.errors import Refused, TooLarge
from core.text import file_text
from desks import DeskSpec
from desks.spec import MAX_TEXT
from desks.store import MAX_PAGE
from . import audit, deps
from . import responses
from .uploads import said_length, streamed_body

router = APIRouter(prefix="/desks", tags=["desks"], dependencies=deps.ADMIN)

DeskId = Path(..., pattern=r"^[0-9a-f]{8,32}$")
# The largest file whose words are read: it is held in memory, as a workflow's File node holds its files.
TEXT_BYTES = 32 * 1024 * 1024
BINARY = {"application/octet-stream": {"schema": {"type": "string", "format": "binary"}}}


@router.get("", **responses.answering(responses.DeskList))
async def list_desks(desks: deps.Desks, limit: int = Query(50, ge=1, le=MAX_PAGE), cursor: deps.Cursor = None):
    """A page of the desks, the last changed first: each one's title and how many cards it has (GET one for them)."""
    return responses.page("desks", *await desks.list(limit, cursor))


@router.post("", **responses.answering(responses.DeskInfo), status_code=201)
async def create_desk(desks: deps.Desks, desk: DeskSpec):
    """Make a desk. Its cards name buckets, tables and files that are not checked: they may go at any time."""
    return await desks.create(desk.model_dump())


@router.post(
    "/text", **responses.answering(responses.FileText),
    openapi_extra={"requestBody": {"required": True, "description": "The file's bytes, as they are", "content": BINARY}},
)
@audit.reads
async def read_text(request: Request,
                    name: str = Query(..., min_length=1, max_length=255, description="Its name, whose extension says "
                                                                                     "what it is")):
    """The words of the file in the request's body, which is not kept: a PDF's or a Word document's text, an HTML or
    MHTML page's visible text, else the file as UTF-8. 400 for a file that is not text or cannot be read (a scan has no
    words: a vision-language model reads those), 413 past 32 MiB."""
    too_large = f"{name} is larger than the {TEXT_BYTES // 1024 ** 2} MiB this reads"
    if (said_length(request) or 0) > TEXT_BYTES:
        raise TooLarge(too_large)
    data = bytearray()
    async for chunk in streamed_body(request):
        data += chunk
        if len(data) > TEXT_BYTES:
            raise TooLarge(too_large)
    media_type = request.headers.get("content-type") or "application/octet-stream"
    try:
        text = await asyncio.to_thread(file_text, name, media_type, bytes(data))
    except UnicodeDecodeError:
        raise Refused(f"{name} is not text ({media_type})") from None
    return {"text": text[:MAX_TEXT], "cut": len(text) > MAX_TEXT}


@router.get("/{id}", **responses.answering(responses.DeskInfo))
async def get_desk(desks: deps.Desks, id: str = DeskId):
    """The desk: its cards and its chat, with when it was made and changed."""
    return await desks.get(id)


@router.put("/{id}", **responses.answering(responses.DeskSummary))
@audit.autosaves
async def update_desk(desks: deps.Desks, desk: DeskSpec, id: str = DeskId,
                      since: float | None = Query(None, description="The ``updated`` it was read or last saved with: "
                                                                    "409 when it changed since")):
    """Replace the desk's title, cards and chat, answering its summary. 404 if it was deleted; 409, with ``since``, if
    another page changed it meanwhile."""
    return await desks.update(id, desk.model_dump(), since)


@router.delete("/{id}", status_code=204, response_class=Response)
async def delete_desk(desks: deps.Desks, id: str = DeskId):
    """Delete the desk. The files, rows and conversation its cards and chat name stay as they are; deleting one that is
    not there is not an error."""
    await desks.delete(id)
