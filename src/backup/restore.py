"""
Restoring a backup, with the service stopped (``python main.py restore
<archive>``; main.py refuses while another process has the database open).

The archive is checked whole first: its manifest names every file, with its
size and SHA-256, and a file missing, changed or not named refuses the
restore before anything moves. Then what the data folder holds is moved aside,
into ``before-restore-<time>`` inside it, never deleted, and the archive is
unpacked in its place. The backups' own folder stays where it is, as do the
folders earlier restores set aside and a folder mounted there.
"""

import hashlib
import json
import shutil
import tarfile
import time
from pathlib import Path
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
    and where the old data went."""
    manifest = check(archive)
    where = archive.resolve()
    if where.is_relative_to(data_dir.resolve()) and not any(where.is_relative_to(p.resolve()) for p in keep):
        # It would be moved aside with the rest before it is unpacked.
        raise RestoreError(f"{archive} is inside {data_dir}: move it out, or into the backups' folder, first")
    data_dir.mkdir(parents=True, exist_ok=True)
    aside = data_dir / time.strftime("before-restore-%Y%m%d-%H%M%S")
    aside.mkdir()
    stay = {p.resolve() for p in keep} | {aside.resolve()}
    # A folder mounted inside it (the image's read-only images/, say) cannot move: it stays, and what the archive holds
    # of it is not unpacked over it.
    mounted = {entry.name for entry in data_dir.iterdir() if entry.is_dir() and entry.is_mount()}
    for entry in data_dir.iterdir():
        if entry.resolve() in stay or entry.name in mounted or entry.name.startswith("before-restore-"):
            continue
        shutil.move(entry, aside / entry.name)
    with tarfile.open(archive, mode="r:") as tar:
        members = [m for m in tar.getmembers() if m.name != MANIFEST and m.name.split("/", 1)[0] not in mounted
                   and (data_dir / m.name).resolve() not in stay]
        tar.extractall(data_dir, members=members, filter="data")
    return manifest, aside
