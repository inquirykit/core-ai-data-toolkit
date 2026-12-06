"""
Restoring a backup, with the service stopped (``python main.py restore
<archive>``; main.py refuses while another process has the database open).

The archive is checked whole first, read once front to back as the stream it
was written as: its manifest names every file, with its size and SHA-256, and
a file missing, changed or not named (or an archive cut short) refuses the
restore before anything moves. A file the manifest names as ``skipped`` (one
that shrank while it was packed) is not unpacked. Then what the data folder
holds is moved aside, into ``before-restore-<time>`` inside it, never deleted,
and the archive is unpacked in its place, each file with the mode it was
packed with (the evidence's read-only files stay so). The backups' own folder
stays where it is, wherever it is in the data folder, as do the folders
earlier restores set aside and a folder mounted there. A restore that fails
part way (a full disk) puts what it moved aside back, and takes away what it
unpacked.

A sealed archive (age) opens only with an identity of its recipients. It is
read as a stream both times, so nothing of it is written in plain but the
files it unpacks; the saved keys it holds are handed back, never unpacked.
"""

import hashlib
import json
import os
import shutil
import tarfile
import time
from compression import zstd
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO

from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey

from .archive import CHUNK, FORMAT, KEYS, MANIFEST, Progress, Reading, decompressing
from .seal import VERSION, Opening, SealError

# What opens a sealed archive: the identities that may (a restore's), or the file key that sealed it (the runner's,
# reading back what it wrote). None for a plain archive.
Key = list[X25519PrivateKey] | bytes | None


# A bare tar, an archive of the format before, says so at byte 257 of its first header.
USTAR_AT, USTAR = 257, b"ustar"


class RestoreError(Exception):
    """The archive cannot be restored: it is not a backup, or does not hold what its manifest says."""


def _opened(source: BinaryIO, key: Key) -> BinaryIO:
    """The archive's compressed tar as it reads from ``source``: opened with ``key`` first when it is sealed."""
    if key is None:
        return source
    return Opening(source, file_key=key) if isinstance(key, bytes) else Opening(source, identities=key)


def check(source: BinaryIO, key: Key = None) -> dict[str, Any]:
    """The manifest of the archive read from ``source`` (its bytes as written; ``key`` opens a sealed one), once every
    file it names is in the archive with its size and hash, nothing else is but what it skipped and its keys, and
    nothing follows it. RestoreError otherwise. ``source`` is read once, to its end."""
    try:
        with decompressing(_opened(source, key)) as tar_bytes:
            ending = _Ending(tar_bytes)
            with tarfile.open(fileobj=ending, mode="r|", bufsize=CHUNK) as tar:
                manifest = _checked(tar)
                # Read to the end, which checks the compressed stream's own end too: past the tar's last member there
                # are only zeros.
                while ending.read(CHUNK):
                    pass
                if ending.last > tar.offset:
                    raise RestoreError("The archive goes on past its end")
    except SealError as e:
        raise RestoreError(str(e)) from None
    except (OSError, EOFError, KeyError, tarfile.TarError, zstd.ZstdError) as e:
        raise RestoreError(f"This is not a backup archive, or it is damaged: {e!s}") from None
    return manifest


class _Ending:
    """A tar's bytes as tarfile reads them (ahead of where it is), noting where the last byte that is not zero was."""

    def __init__(self, f: BinaryIO):
        self.f, self.read_to, self.last = f, 0, 0

    def read(self, n: int = -1) -> bytes:
        data = self.f.read(n)
        if kept := len(data.rstrip(b"\0")):
            self.last = self.read_to + kept
        self.read_to += len(data)
        return data


def _checked(tar: tarfile.TarFile) -> dict[str, Any]:
    """``check`` of the archive open as ``tar``, a stream: each member is hashed as it passes, and the manifest, the
    last, is held against them."""
    held: dict[str, tuple[bool, int, str]] = {}
    manifest = None
    for member in tar:
        if manifest is not None:
            raise RestoreError(f"The archive goes on past its manifest ({member.name})")
        source = tar.extractfile(member) if member.isfile() else None
        if member.name == MANIFEST and source is not None:
            try:
                manifest = json.loads(source.read())
            except ValueError:
                raise RestoreError("The archive's manifest is not JSON") from None
            continue
        if member.name in held:
            raise RestoreError(f"The archive holds {member.name} twice")
        sha = hashlib.sha256()
        while source is not None and (chunk := source.read(CHUNK)):
            sha.update(chunk)
        held[member.name] = (member.isfile(), member.size, sha.hexdigest())
    if not isinstance(manifest, dict):
        raise RestoreError(f"The archive has no backup manifest ({MANIFEST})")
    if manifest.get("format") != FORMAT:
        raise RestoreError(f"This is a backup of format {manifest.get('format')!r}; this service reads {FORMAT}")
    recipients = manifest.get("recipients", [])
    if not isinstance(manifest.get("version"), str) or not (
            isinstance(recipients, list) and all(isinstance(r, str) for r in recipients)):
        raise RestoreError("The archive's manifest is not one a backup writes (its version or recipients)")
    named = {f["path"]: f for f in manifest["files"]}
    if "keys" in manifest:
        named[KEYS] = manifest["keys"]
    skipped = {s["path"] for s in manifest["skipped"]}
    if held.keys() - skipped != named.keys():
        extra, missing = sorted(held.keys() - skipped - named.keys()), sorted(named.keys() - held.keys())
        raise RestoreError(f"The archive and its manifest disagree: not named {extra[:5]}, missing {missing[:5]}")
    for path, entry in named.items():
        if held[path] != (True, entry["size"], entry["sha256"]):
            raise RestoreError(f"{path} is not the file the manifest names: the archive is damaged")
    return manifest


def sealed(archive: Path) -> bool:
    """Whether the file ``archive`` is sealed (age), whatever its name."""
    with open(archive, "rb") as f:
        return f.read(len(VERSION) + 1) == VERSION + b"\n"


def checked(archive: Path, identities: list[X25519PrivateKey] | None = None) -> tuple[dict[str, Any], str]:
    """``check`` of the file ``archive``, opened with one of ``identities`` if it is sealed: its manifest and the
    file's SHA-256. RestoreError for a sealed one without them."""
    with open(archive, "rb") as f:
        f.seek(USTAR_AT)
        if f.read(len(USTAR)) == USTAR:
            raise RestoreError(f"{archive.name} is an archive of the format before (an uncompressed tar), which this "
                               "version does not restore: restore it with the version that made it")
    is_sealed = sealed(archive)
    if is_sealed and not identities:
        raise RestoreError(f"{archive.name} is sealed: give the identity that opens it (--identity key.txt)")
    with open(archive, "rb") as f:
        read = Reading(f, Progress())
        return check(read, identities if is_sealed else None), read.sha.hexdigest()


@dataclass
class Restored:
    """What a restore did: the archive's manifest, its SHA-256, where the data folder's old files went, and the saved
    keys a sealed archive held, opened (never written: for the caller to save again under its master key)."""
    manifest: dict[str, Any]
    sha256: str
    aside: Path
    keys: dict[str, str] | None


def restore(archive: Path, data_dir: Path, keep: list[Path],
            identities: list[X25519PrivateKey] | None = None) -> Restored:
    """Restore ``archive`` into ``data_dir`` once ``check`` passes (``identities`` open a sealed one), after moving what
    is there aside; ``keep`` (the backups' folder, the settings file) stays in place, and nothing of the archive is
    unpacked over it. The archive is read twice, to check it and to unpack it, and nothing of it is written but the
    files it unpacks. RestoreError when it fails part way, once what was there is back (or, should that fail too,
    saying where it is)."""
    manifest, sha256 = checked(archive, identities)
    key = identities if sealed(archive) else None
    where = archive.resolve()
    if where.is_relative_to(data_dir.resolve()) and not any(where.is_relative_to(p.resolve()) for p in keep):
        # It would be moved aside with the rest before it is unpacked.
        raise RestoreError(f"{archive} is inside {data_dir}: move it out, or into the backups' folder, first")
    data_dir.mkdir(parents=True, exist_ok=True)
    base = time.strftime("before-restore-%Y%m%d-%H%M%S")
    aside, n = data_dir / base, 1
    while aside.exists():  # a restore earlier in the same second
        n += 1
        aside = data_dir / f"{base}-{n}"
    aside.mkdir()
    stay = {p.resolve() for p in keep} | {aside.resolve()}
    # A folder mounted inside it (the image's read-only images/, say) cannot move: it stays, and what the archive holds
    # of it is not unpacked over it.
    mounted = {entry.name for entry in data_dir.iterdir() if entry.is_dir() and entry.is_mount()}
    named = {f["path"] for f in manifest["files"]}
    moved: list[str] = []
    unpacked: list[tarfile.TarInfo] = []
    keys: list[dict[str, str]] = []

    def members(tar: tarfile.TarFile):
        """The members to unpack as they pass, each kept in ``unpacked`` before it is; the keys read, not unpacked."""
        for m in tar:
            if m.name == KEYS and "keys" in manifest:
                keys.append(json.loads(tar.extractfile(m).read()))  # type: ignore[union-attr]
            elif m.name in named and m.name.split("/", 1)[0] not in mounted and \
                    not any((data_dir / m.name).resolve().is_relative_to(p) for p in stay):
                unpacked.append(m)
                yield m

    try:
        _set_aside(data_dir, data_dir, aside, stay, mounted, moved)
        with open(archive, "rb") as source, decompressing(_opened(source, key)) as tar_bytes, \
                tarfile.open(fileobj=tar_bytes, mode="r|", bufsize=CHUNK) as tar:
            tar.extractall(data_dir, members=members(tar), filter="data")
        # The "data" filter makes each file writable by its owner: back to the mode it was packed with.
        for m in unpacked:
            os.chmod(data_dir / m.name, m.mode & 0o777)
    except BaseException as e:  # a full disk, or Ctrl-C
        try:
            _put_back(data_dir, aside, moved, [m.name for m in unpacked])
        except OSError as again:
            raise RestoreError(f"Unpacking failed part way ({e!r}), and putting back what was there failed too "
                               f"({again}): {data_dir} is incomplete, and what it held is in {aside}") from None
        if not isinstance(e, (OSError, EOFError, tarfile.TarError, zstd.ZstdError, SealError)):
            raise
        raise RestoreError(f"Unpacking failed part way ({e}): {data_dir} is as it was") from None
    return Restored(manifest, sha256, aside, keys[0] if keys else None)


def _set_aside(data_dir: Path, folder: Path, aside: Path, stay: set[Path], mounted: set[str],
               moved: list[str]) -> None:
    """Move what ``folder`` (of ``data_dir``) holds into ``aside``, each path moved added to ``moved``, but for what
    stays: a folder that holds one stays, its other entries moved."""
    for entry in sorted(folder.iterdir()):
        where = entry.resolve()
        if where in stay or (folder == data_dir and (entry.name in mounted or entry.name.startswith("before-restore-"))):
            continue
        if entry.is_dir() and not entry.is_symlink() and any(p.is_relative_to(where) for p in stay):
            (aside / entry.name).mkdir()
            _set_aside(data_dir, entry, aside / entry.name, stay, mounted, moved)
        else:
            shutil.move(entry, aside / entry.name)
            moved.append(entry.relative_to(data_dir).as_posix())


def _put_back(data_dir: Path, aside: Path, moved: list[str], unpacked: list[str]) -> None:
    """Undo a restore that failed part way: the files it unpacked go, with the folders that left empty, what it moved
    aside comes back, and the folder it was moved to goes."""
    for name in unpacked:
        (data_dir / name).unlink(missing_ok=True)
        for parent in PurePosixPath(name).parents[:-1]:
            try:
                (data_dir / parent).rmdir()
            except OSError:
                break  # not there, or holding more
    for name in moved:
        os.rename(aside / name, data_dir / name)
    for root, _dirs, _files in os.walk(aside, topdown=False):
        os.rmdir(root)
