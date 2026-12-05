"""
A backup's archive: one tar file holding a copy of the database and every
other file of the data folder, with a manifest of their sizes and SHA-256
hashes, which a restore checks before it changes anything (restore.py).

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
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from core.uploads import synced

# The manifest's path in the archive, its last member: what restore.py reads first.
MANIFEST = "backup-manifest.json"
FORMAT = 1


class Stopped(Exception):
    """The backup was asked to stop (a cancel, its timeout, the service stopping)."""


@dataclass
class Progress:
    """How far an archive has got, read by the task from another thread to report it."""
    total: int = 0
    done: int = 0
    stop: threading.Event = field(default_factory=threading.Event)

    def fraction(self) -> float | None:
        return self.done / self.total if self.total else None


# Files up to this size are read whole before they are packed; larger ones (a bucket's, written once) are streamed.
WHOLE = 64 * 1024 * 1024


class _Hashing:
    """A file read into the archive, hashed as it is read, and stopped between reads when asked."""

    def __init__(self, f: Any, progress: Progress):
        self.f, self.progress, self.sha = f, progress, hashlib.sha256()
        # Whether a read ended before the bytes it asked for: the file is shorter than when it was looked at.
        self.short = False

    def read(self, n: int = -1) -> bytes:
        if self.progress.stop.is_set():
            raise Stopped()
        data = self.f.read(n)
        self.short = self.short or 0 <= len(data) < n
        self.sha.update(data)
        self.progress.done += len(data)
        return data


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


def write(out: Path, database: tuple[str, Path], files: list[tuple[str, Path]], version: str,
          progress: Progress) -> dict[str, Any]:
    """Write the archive to ``out`` (readable by its owner only: it holds the evidence's signing key and the encrypted
    keys), flushed to the disk: the database snapshot ``database`` (its name in the archive, its path), then
    ``files``, then the manifest. A file gone meanwhile, or a streamed one that shrank while it was packed, is left
    out and named in the manifest's ``skipped``. What the manifest says."""
    members = [database, *files]
    progress.total = sum(_size(path) for _, path in members)
    entries: list[dict[str, Any]] = []
    skipped: list[dict[str, str]] = []
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as raw:
        with tarfile.open(fileobj=raw, mode="w", format=tarfile.PAX_FORMAT) as tar:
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
                        reader = _Hashing(io.BytesIO(data), progress)
                    else:
                        reader = _Hashing(f, progress)
                    start = tar.offset
                    try:
                        tar.addfile(info, reader)
                    except OSError as e:
                        if not reader.short:
                            raise
                        # Streamed, it ended short of the size its header gave: what was written of it is taken
                        # back, so the archive goes on whole after the member before.
                        raw.seek(start)
                        raw.truncate()
                        tar.offset = start
                        skipped.append({"path": name, "error": f"changed while it was packed: {e}"})
                        continue
                entries.append({"path": name, "size": info.size, "sha256": reader.sha.hexdigest()})
            manifest = {"format": FORMAT, "version": version, "created": time.time(), "database": database[0],
                        "files": entries, "skipped": skipped}
            body = json.dumps(manifest, indent=1).encode()
            info = tarfile.TarInfo(MANIFEST)
            info.size, info.mtime, info.mode = len(body), int(time.time()), 0o600
            tar.addfile(info, io.BytesIO(body))
        synced(raw)
    return manifest


def _size(path: Path) -> int:
    try:
        return path.stat().st_size
    except FileNotFoundError:
        return 0
