"""
An upload's bytes, written to a temporary file as they arrive: a bucket's file, an import's, a job's data file.
"""

import asyncio
import os
from pathlib import Path
from typing import Any, BinaryIO
from collections.abc import AsyncIterator

from .errors import TooLarge

# Bytes held before a write: one hop to a thread a megabyte, not one a chunk.
WRITE_BYTES = 1024 * 1024


def _write(out: BinaryIO, parts: list[bytes], hasher: Any) -> None:
    data = b"".join(parts)
    if hasher is not None:
        hasher.update(data)
    out.write(data)


def _finish(out: BinaryIO, parts: list[bytes], hasher: Any, temp: Path, final: Path | None) -> None:
    with out:
        _write(out, parts, hasher)
    if final is not None:
        os.replace(temp, final)


def _discard(out: BinaryIO, temp: Path) -> None:
    try:
        out.close()
    finally:
        temp.unlink(missing_ok=True)


async def receive(body: AsyncIterator[bytes], out: BinaryIO, temp: Path, max_bytes: int, too_large: str, *,
                  final: Path | None = None, hasher: Any = None) -> int:
    """Write what ``body`` yields to ``out``, the temporary file at ``temp``, off the event loop, close it and move it
    to ``final`` if given: its size. ``hasher`` (a hashlib object) is fed the bytes. TooLarge with ``too_large`` once
    more than ``max_bytes`` came; on that or any other failure, the temporary file goes."""
    size, held, waiting = 0, [], 0
    try:
        async for chunk in body:
            size += len(chunk)
            if size > max_bytes:
                raise TooLarge(too_large)
            held.append(chunk)
            waiting += len(chunk)
            if waiting >= WRITE_BYTES:
                await asyncio.to_thread(_write, out, held, hasher)
                held, waiting = [], 0
        await asyncio.to_thread(_finish, out, held, hasher, temp, final)
    except BaseException:
        # Run to its end on its thread even if the request is cancelled meanwhile.
        await asyncio.to_thread(_discard, out, temp)
        raise
    return size
