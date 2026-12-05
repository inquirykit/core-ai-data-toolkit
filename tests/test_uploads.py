"""core/uploads.py: an upload's bytes to a temporary file, moved when whole, gone when not."""

import asyncio
import errno
import hashlib
import os

import pytest

from core import uploads
from core.errors import TooLarge


async def body(*chunks, fail=False):
    for chunk in chunks:
        yield chunk
    if fail:
        raise ConnectionError("the client left")


def receive(tmp_path, chunks, max_bytes=100, **more):
    temp = tmp_path / ".part"
    return temp, asyncio.run(uploads.receive(chunks, open(temp, "wb"), temp, max_bytes, "too large", **more))


def test_the_bytes_are_hashed_and_moved_when_whole(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "WRITE_BYTES", 4)
    hasher = hashlib.sha256()
    temp, size = receive(tmp_path, body(b"abc", b"defg", b"h"), final=tmp_path / "file", hasher=hasher)
    assert size == 8 and (tmp_path / "file").read_bytes() == b"abcdefgh" and not temp.exists()
    assert hasher.hexdigest() == hashlib.sha256(b"abcdefgh").hexdigest()


@pytest.mark.parametrize("chunks,error", [(body(b"x" * 60, b"x" * 60), TooLarge), (body(b"x", fail=True), ConnectionError)])
def test_an_upload_that_does_not_end_leaves_nothing(tmp_path, chunks, error):
    with pytest.raises(error):
        receive(tmp_path, chunks, final=tmp_path / "file")
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("refused", [errno.EINVAL, errno.ENOTSUP])
def test_a_folder_whose_filesystem_refuses_its_flush_is_left_as_it_is(tmp_path, monkeypatch, refused):
    def failing(number):
        def fsync(fd):
            raise OSError(number, os.strerror(number))
        return fsync

    # Some network mounts (SMB) refuse to flush a folder: the move into it stands, its files flushed already.
    monkeypatch.setattr(os, "fsync", failing(refused))
    uploads.sync_folder(tmp_path)
    monkeypatch.setattr(os, "fsync", failing(errno.EIO))
    with pytest.raises(OSError):
        uploads.sync_folder(tmp_path)
