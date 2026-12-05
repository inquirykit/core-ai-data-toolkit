"""
A backup's archive: one tar, compressed with zstd, holding a copy of the
database and every other file of the data folder, with a manifest of their
sizes and SHA-256 hashes, which a restore checks before it changes anything
(restore.py). The tar is written as a stream, front to back, so it can pass
through a compressor and a cipher (seal.py) on its way to the file.

A sealed archive also holds the keys typed into /admin, opened, in their own
member (KEYS), which a restore never unpacks: it saves each again under the
master key of the machine it restores on.

The archive's paths are relative to the data folder, so restoring is
unpacking it there. The database is a snapshot (Database.snapshot), stored
under the database file's own name; the live file and its write-ahead log
are never read. Files whose names start with a dot are the service's files
in the making (an upload, a file being replaced) and are left out.
"""

import hashlib
import io
import json
import os
import tarfile
import threading
import time
from compression import zstd
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

# The manifest's path in the archive, its last member: what restore.py checks the rest against.
MANIFEST = "backup-manifest.json"
# The opened keys' member of a sealed archive: never unpacked, never in what write answers.
KEYS = "backup-keys.json"
# 2: the tar is compressed with zstd, and a file that shrank while it was packed is padded and named in ``skipped``.
FORMAT = 2
# zstd's level and threads: level 3 shrinks a database copy to about a sixth at about 330 MB/s, and lets media
# (already compressed) through at about 1 GB/s.
ZSTD = {zstd.CompressionParameter.compression_level: 3, zstd.CompressionParameter.nb_workers: 4}
# How much the tar is written and read in at a time.
CHUNK = 1 << 20


class Stopped(Exception):
    """The backup was asked to stop (a cancel, its timeout, the service stopping)."""


@dataclass
class Progress:
    """How far an archive has got, read by the task from another thread to report it."""
    total: int = 0
    done: int = 0
    # What it is doing: packing, then reading the archive back.
    step: str = "Packing the files"
    stop: threading.Event = field(default_factory=threading.Event)

    def fraction(self) -> float | None:
        return self.done / self.total if self.total else None


# Files up to this size are read whole before they are packed; larger ones (a bucket's, written once) are streamed.
WHOLE = 64 * 1024 * 1024


class Reading:
    """A file read into the archive, or an archive read back: hashed and counted as it is read, and stopped between
    reads when asked. With ``pad``, a read that finds the file shorter than its header said answers zeros for the rest,
    and ``short`` says so: a stream cannot seek back to take the member out, so it goes in at its size."""

    def __init__(self, f: Any, progress: Progress, pad: bool = False):
        self.f, self.progress, self.pad, self.sha = f, progress, pad, hashlib.sha256()
        self.short = False

    def read(self, n: int = -1) -> bytes:
        if self.progress.stop.is_set():
            raise Stopped()
        data = self.f.read(n)
        if self.pad and 0 <= len(data) < n:
            self.short = True
            data += bytes(n - len(data))
        self.sha.update(data)
        self.progress.done += len(data)
        return data


def compressing(out: BinaryIO) -> zstd.ZstdFile:
    """``out`` with what is written to it compressed with zstd; closing it ends the frame and leaves ``out`` open."""
    return zstd.ZstdFile(out, "w", options=ZSTD)


def decompressing(source: BinaryIO) -> zstd.ZstdFile:
    """``source``, a zstd stream, read decompressed."""
    return zstd.ZstdFile(source, "r")


def data_files(data_dir: Path, leave_out: list[Path]) -> list[tuple[str, Path]]:
    """Every file of ``data_dir`` that goes into a backup: (its path in the archive, its path on disk), sorted. Not those
    under ``leave_out`` (the backups' own folder, the database and its log, what a restore set aside), nor links, nor
    files or folders whose names start with a dot (an upload under way, the scripts' folders)."""
    left = {p.resolve() for p in leave_out}
    found = []
    for root, dirs, files in os.walk(data_dir):
        here = Path(root)
        dirs[:] = sorted(d for d in dirs if (here / d).resolve() not in left and not (here / d).is_symlink()
                         and not d.startswith("."))
        for name in sorted(files):
            path = here / name
            if name.startswith(".") or path.is_symlink() or path.resolve() in left or not path.is_file():
                continue
            found.append((path.relative_to(data_dir).as_posix(), path))
    return found


def write(out: BinaryIO, database: tuple[str, Path], files: list[tuple[str, Path]], version: str, progress: Progress,
          recipients: list[str] | None = None, keys: dict[str, str] | None = None) -> dict[str, Any]:
    """Write the archive's tar to the stream ``out``, which need not seek (a compressor, a pipe): the database snapshot
    ``database`` (its name in the archive, its path), then ``files``, then ``keys`` (a sealed archive's: by name, as
    KeyStore.load answers them), then the manifest, which records the ``recipients`` it is sealed to. A file gone
    meanwhile is left out, and a streamed one that shrank while it was packed goes in padded with zeros; both are
    named in the manifest's ``skipped``, and a restore leaves them out. What the manifest says."""
    members = [database, *files]
    progress.total = sum(_size(path) for _, path in members)
    entries: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    with tarfile.open(fileobj=out, mode="w|", format=tarfile.PAX_FORMAT, bufsize=CHUNK) as tar:
        for name, path in members:
            try:
                f = open(path, "rb")
            except FileNotFoundError:
                skipped.append({"path": name, "error": "gone before it was read"})
                continue
            with f:
                info = tar.gettarinfo(fileobj=f, arcname=name)
                if info.size <= WHOLE:
                    # Read before it is packed: one rewritten meanwhile (a running job's) goes in as it was then.
                    data = f.read()
                    info.size = len(data)
                    reader = Reading(io.BytesIO(data), progress)
                else:
                    # Streamed: one that grows meanwhile goes in at the size it had, whole up to there, so it is not
                    # named in skipped. Files this large are a bucket's, written once, or a job's, which it appends to
                    # or writes anew (truncated first, so caught as short): none is rewritten in place.
                    reader = Reading(f, progress, pad=True)
                tar.addfile(info, reader)
            if reader.short:
                skipped.append({"path": name, "error": "it shrank while it was packed: what it held is not whole"})
            else:
                entries.append({"path": name, "size": info.size, "sha256": reader.sha.hexdigest()})
        manifest: dict[str, Any] = {"format": FORMAT, "version": version, "created": time.time(),
                                    "database": database[0], "files": entries, "skipped": skipped}
        if recipients:
            manifest["recipients"] = recipients
        if keys is not None:
            body = json.dumps(keys).encode()
            _add(tar, KEYS, body)
            manifest["keys"] = {"size": len(body), "sha256": hashlib.sha256(body).hexdigest(), "count": len(keys)}
        _add(tar, MANIFEST, json.dumps(manifest, indent=1).encode())
    return manifest


def _add(tar: tarfile.TarFile, name: str, body: bytes) -> None:
    """A member the backup makes, readable by its owner only."""
    info = tarfile.TarInfo(name)
    info.size, info.mtime, info.mode = len(body), int(time.time()), 0o600
    tar.addfile(info, io.BytesIO(body))


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0
