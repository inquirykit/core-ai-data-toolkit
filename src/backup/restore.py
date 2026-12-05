"""
Restoring a backup, with the service stopped (``python main.py restore
<archive>``; main.py refuses while another process has the database open).

The archive is checked whole first: its manifest names every file, with its
size and SHA-256, and a file missing, changed or not named (or an archive cut
short) refuses the restore before anything moves. Then what the data folder
holds is moved aside, into ``before-restore-<time>`` inside it, never deleted,
and the archive is unpacked in its place, each file with the mode it was
packed with (the evidence's read-only files stay so). The backups' own folder
stays where it is, wherever it is in the data folder, as do the folders
earlier restores set aside and a folder mounted there. A restore that fails
part way (a full disk) puts what it moved aside back, and takes away what it
unpacked.
"""

import hashlib
import json
import os
import shutil
import tarfile
import time
from pathlib import Path, PurePosixPath
from typing import Any

from .archive import FORMAT, MANIFEST

CHUNK = 1 << 20


class RestoreError(Exception):
    """The archive cannot be restored: it is not a backup, or does not hold what its manifest says."""


def check(archive: Path) -> dict[str, Any]:
    """The archive's manifest, once every file it names is in the archive with its size and hash, and nothing else is.
    RestoreError otherwise."""
    try:
        tar = tarfile.open(archive, mode="r:")
    except (OSError, tarfile.TarError) as e:
        raise RestoreError(f"{archive} is not a backup archive: {e}") from None
    with tar:
        try:
            return _checked(archive, tar)
        except (OSError, tarfile.TarError) as e:
            raise RestoreError(f"{archive} is damaged: {e}") from None


def _checked(archive: Path, tar: tarfile.TarFile) -> dict[str, Any]:
    """``check`` of the archive open as ``tar``."""
    try:
        manifest = json.loads(tar.extractfile(MANIFEST).read())  # type: ignore[union-attr]
    except (KeyError, AttributeError, ValueError):
        raise RestoreError(f"{archive} has no backup manifest ({MANIFEST})") from None
    if manifest.get("format") != FORMAT:
        raise RestoreError(f"{archive} is a backup of format {manifest.get('format')!r}; this service reads {FORMAT}")
    named = {f["path"]: f for f in manifest["files"]}
    held = {m.name: m for m in tar.getmembers() if m.name != MANIFEST}
    if held.keys() != named.keys():
        extra, missing = sorted(held.keys() - named.keys()), sorted(named.keys() - held.keys())
        raise RestoreError(f"The archive and its manifest disagree: not named {extra[:5]}, missing {missing[:5]}")
    for path, entry in named.items():
        member = held[path]
        if not member.isfile() or member.size != entry["size"]:
            raise RestoreError(f"{path} is not the file the manifest names")
        sha = hashlib.sha256()
        source = tar.extractfile(member)
        assert source is not None
        while chunk := source.read(CHUNK):
            sha.update(chunk)
        if sha.hexdigest() != entry["sha256"]:
            raise RestoreError(f"{path} does not match its hash: the archive is damaged")
    return manifest


def restore(archive: Path, data_dir: Path, keep: list[Path]) -> tuple[dict[str, Any], Path]:
    """Restore ``archive`` into ``data_dir`` once ``check`` passes, after moving what is there aside; ``keep`` (the
    backups' folder, the settings file) stays in place, and nothing of the archive is unpacked over it. The manifest
    and where the old data went. RestoreError when it fails part way, once what was there is back (or, should that
    fail too, saying where it is)."""
    manifest = check(archive)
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
    moved: list[str] = []
    unpacked: list[str] = []
    try:
        _set_aside(data_dir, data_dir, aside, stay, mounted, moved)
        with tarfile.open(archive, mode="r:") as tar:
            members = [m for m in tar.getmembers() if m.name != MANIFEST and m.name.split("/", 1)[0] not in mounted
                       and not any((data_dir / m.name).resolve().is_relative_to(p) for p in stay)]
            unpacked = [m.name for m in members]
            tar.extractall(data_dir, members=members, filter="data")
            # The "data" filter makes each file writable by its owner: back to the mode it was packed with.
            for m in members:
                os.chmod(data_dir / m.name, m.mode & 0o777)
    except BaseException as e:  # a full disk, or Ctrl-C
        try:
            _put_back(data_dir, aside, moved, unpacked)
        except OSError as again:
            raise RestoreError(f"Unpacking failed part way ({e!r}), and putting back what was there failed too "
                               f"({again}): {data_dir} is incomplete, and what it held is in {aside}") from None
        if not isinstance(e, (OSError, tarfile.TarError)):
            raise
        raise RestoreError(f"Unpacking failed part way ({e}): {data_dir} is as it was") from None
    return manifest, aside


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
