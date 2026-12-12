"""
A request's body taken as a file as it arrives, for the routes that keep one (a bucket's file, a file of rows to
import, a job's data file), never read whole into memory.
"""

from collections.abc import AsyncIterator

from fastapi import Request
from starlette.requests import ClientDisconnect

from core.errors import Refused


async def streamed_body(request: Request) -> AsyncIterator[bytes]:
    """The request's body as it arrives. A client gone before its end is refused (nobody reads the answer), not an
    internal error."""
    try:
        async for chunk in request.stream():
            if chunk:
                yield chunk
    except ClientDisconnect:
        raise Refused("The upload stopped: the client went away before the file was whole") from None


def said_length(request: Request) -> int | None:
    """The body's length as the request says it (Content-Length), if it says one."""
    said = request.headers.get("content-length", "")
    return int(said) if said.isdigit() else None
