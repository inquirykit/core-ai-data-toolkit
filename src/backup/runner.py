"""
Backups, taken while the service runs: a kind of task (``backup``) that
copies the database as one transaction sees it and packs it with every other
file of the data folder into one archive in the backups' folder (archive.py),
then deletes all but the newest ``keep``. An archive is written under a
partial name, read back whole and checked as a restore would, and only then
given its name: a backup that is listed reads back. A schedule of the
``backup`` kind takes one on a cron or an interval (at most one such
schedule: ``set_schedule``).

The database is copied first and the files after, so a file deleted between
the two (a bucket's, with its row) can be missing beside a row that names it:
the backup of a service at rest has none. Restoring is offline (restore.py).
"""

import asyncio
import builtins
import contextlib
import hashlib
import os
import re
import time
from pathlib import Path
from typing import Any

from core.errors import NotFound
from core.uploads import sync_folder, synced
from db import Database
from tasks.runner import Kind, TaskCancelled, TaskFailed, TaskRunner
from tasks.schedule import Schedulable, ScheduleSpec, Scheduler

from . import archive
from .restore import RestoreError, check

KIND = "backup"
# Every backup task works on this one ref, so two are never queued or run at once (Kind.one_per_ref).
REF = "data"
# A backup's file name: when it was begun, in UTC; a second one in the same second gets -2, -3...
NAME = re.compile(r"backup-\d{8}-\d{6}(-\d+)?\.tar\.zst")
# A backup's ended task is kept this long (its archive is kept by ``keep``, not by it).
KEEP_TASK_S = 30 * 86400
# How often a running backup reports how far it has got.
PROGRESS_S = 2.0


def _sha256(path: Path) -> str:
    """The SHA-256 of the file at ``path``. Blocking."""
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def _keep(partial: Path, final: Path) -> None:
    """Move the finished archive to its name, and flush the move to the disk. Blocking."""
    os.replace(partial, final)
    sync_folder(final.parent)


class Backups:
    """The backups in ``folder`` of ``data_dir`` and its ``database``, taken as tasks on ``tasks``, the newest ``keep``
    kept (0 keeps every one)."""

    def __init__(self, database: Database, tasks: TaskRunner, scheduler: Scheduler, data_dir: Path, folder: Path,
                 keep: int, version: str, settings_file: Path | None = None):
        if not database.snapshot_dir:
            raise ValueError("The database must be opened with a snapshot folder to take backups")
        self.database, self.tasks, self.scheduler = database, tasks, scheduler
        self.data_dir, self.folder, self.keep, self.version = data_dir, folder, keep, version
        # The .env file, inside DATA_DIR in the image: its keys are in plain text, so it is never packed.
        self.settings_file = settings_file
        # A backup the service stopped under is taken again when it starts, unless its archive was made (_run).
        tasks.add(Kind(KIND, run=self._run, one_per_ref=True, keep_s=KEEP_TASK_S,
                       event="backup.finished", on_interrupt="resume"))
        scheduler.add(Schedulable(KIND, check=lambda name, params: (KIND, {}), submit=self._scheduled))

    # ---------------------------------------------------------------- the list
    async def list(self) -> list[dict[str, Any]]:
        """Every backup, newest first: its name, size and when it was made."""
        return await asyncio.to_thread(self._list)

    def _list(self) -> builtins.list[dict[str, Any]]:
        if not self.folder.is_dir():
            return []
        found = []
        for path in self.folder.iterdir():
            if NAME.fullmatch(path.name) and path.is_file():
                stat = path.stat()
                found.append({"name": path.name, "size": stat.st_size, "created": stat.st_mtime})
        # By time: names of one second sort -2 before the first.
        return sorted(found, key=lambda b: (b["created"], b["name"]), reverse=True)

    def path(self, name: str) -> Path:
        """The file of the backup ``name``; 404 when there is none."""
        if not NAME.fullmatch(name) or not (self.folder / name).is_file():
            raise NotFound(f"No backup named {name!r}")
        return self.folder / name

    async def delete(self, name: str) -> None:
        """Delete a backup; 404 when there is none."""
        path = self.path(name)
        await asyncio.to_thread(path.unlink, missing_ok=True)

    # ------------------------------------------------------------ taking one
    async def start(self, priority: str = "normal") -> dict[str, Any]:
        """Queue a backup; the one queued already, if one is."""
        return await self.tasks.submit(KIND, ref=REF, priority=priority)

    async def latest(self) -> dict[str, Any] | None:
        """The newest backup task, whatever its status."""
        return await self.tasks.find(KIND, REF)

    async def _scheduled(self, name: str, params: dict[str, Any], **fields: Any) -> dict[str, Any]:
        return await self.tasks.submit(KIND, ref=REF, **fields)

    async def _run(self, task: dict[str, Any]) -> dict[str, Any]:
        made = (task.get("state") or {}).get("name")
        if made and (self.folder / made).is_file():
            # Resumed, and the archive it was making is there: the database is one restored from that archive, whose
            # snapshot caught this task as it ran, or the service stopped between the archive and the task's end.
            return {"name": made, "size": (self.folder / made).stat().st_size,
                    "sha256": await asyncio.to_thread(_sha256, self.folder / made)}
        # Its stop is set by a cancel or a timeout, which the steps below look at, and the packing thread too.
        progress = archive.Progress()
        await self.tasks.on_stop(task, progress.stop.set)
        started = time.monotonic()
        partial: Path | None = None
        snapshot: Path | None = None
        work: asyncio.Future | None = None
        try:
            name = await asyncio.to_thread(self._new_name)
            # Before the snapshot, so the copy's row of this task names its archive.
            await self.tasks.checkpoint(task["id"], {"name": name})
            partial = self.folder / f".{name}.partial"
            if progress.stop.is_set():
                raise TaskCancelled()
            await self.tasks.progress(task["id"], None, "Copying the database")
            snapshot = Path(await self.database.run(self.database.snapshot, name.split(".")[0] + ".duckdb", long=True))
            if progress.stop.is_set():
                raise TaskCancelled()
            await self.tasks.progress(task["id"], 0.0, "Packing the files")
            files = await asyncio.to_thread(archive.data_files, self.data_dir, self._left_out())
            database = (Path(self.database.path).relative_to(self.data_dir).as_posix(), snapshot)
            work = asyncio.ensure_future(asyncio.to_thread(self._pack, partial, database, files, progress))
            try:
                while not (await asyncio.wait({work}, timeout=PROGRESS_S))[0]:
                    await self.tasks.progress(task["id"], progress.fraction(), progress.step)
            except asyncio.CancelledError:
                progress.stop.set()  # the service is stopping: the thread stops at its next read
                raise
            try:
                manifest, sha256 = work.result()
            except archive.Stopped:
                raise TaskCancelled() from None
            # The archive was flushed to the disk as it was closed; its move is too.
            await asyncio.to_thread(_keep, partial, self.folder / name)
            deleted = await asyncio.to_thread(self._prune, name)
            return {"name": name, "size": (self.folder / name).stat().st_size, "sha256": sha256,
                    "files": len(manifest["files"]), "skipped": manifest["skipped"], "deleted": deleted,
                    "seconds": round(time.monotonic() - started, 1)}
        finally:
            # Not while the thread may still write it (the service stopping): the next backup clears it then.
            if partial is not None and (work is None or work.done()):
                partial.unlink(missing_ok=True)
            if snapshot is not None:
                snapshot.unlink(missing_ok=True)

    def _pack(self, partial: Path, database: tuple[str, Path], files: builtins.list[tuple[str, Path]],
              progress: archive.Progress) -> tuple[dict[str, Any], str]:
        """Write the archive to ``partial`` (readable by its owner only: it holds the evidence's signing key and the
        encrypted keys), flushed to the disk, then read it back whole and check it as a restore would. Its manifest
        and the SHA-256 of the file. Blocking."""
        fd = os.open(partial, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as raw:
            with archive.compressing(raw) as out:
                manifest = archive.write(out, database, files, self.version, progress)
            synced(raw)
        progress.step, progress.total, progress.done = "Checking the archive", partial.stat().st_size, 0
        with open(partial, "rb") as f:
            read = archive.Reading(f, progress)
            try:
                if check(read) != manifest:
                    raise RestoreError("its manifest is not the one written")
            except RestoreError as e:
                raise TaskFailed(f"The archive made did not read back, so it was deleted: {e}") from None
        return manifest, read.sha.hexdigest()

    def _left_out(self) -> builtins.list[Path]:
        """What of the data folder a backup does not pack: the backups, the live database and its write-ahead log
        (the snapshot stands for them), what restores set aside, and the settings file, should it be in it."""
        database = Path(self.database.path)
        return [self.folder, database, database.with_name(database.name + ".wal"),
                *self.data_dir.glob("before-restore-*"), *([self.settings_file] if self.settings_file else [])]

    def _new_name(self) -> str:
        """A name no backup has, and the folders made, with what an earlier backup left behind cleared: a partial
        archive or snapshot of one the service stopped under."""
        self.folder.mkdir(parents=True, exist_ok=True)
        for left in (*self.folder.glob(".backup-*.partial"), *Path(str(self.database.snapshot_dir)).glob("*")):
            with contextlib.suppress(OSError):
                left.unlink()
        base = time.strftime("backup-%Y%m%d-%H%M%S", time.gmtime())
        name, n = f"{base}.tar.zst", 1
        while (self.folder / name).exists():
            n += 1
            name = f"{base}-{n}.tar.zst"
        return name

    def _prune(self, made: str) -> builtins.list[str]:
        """Delete all but the newest ``keep`` backups, never the one just ``made``; their names."""
        if self.keep <= 0:
            return []
        old = [b["name"] for b in self._list()[self.keep:] if b["name"] != made]
        for name in old:
            (self.folder / name).unlink(missing_ok=True)
        return old

    # -------------------------------------------------------------- schedule
    async def schedule(self) -> dict[str, Any] | None:
        """The schedule that takes backups, if one does."""
        found = await self.scheduler.list(kind=KIND)
        return found[0] if found else None

    async def set_schedule(self, cron: str | None, interval_s: float | None) -> dict[str, Any] | None:
        """Take backups on ``cron`` or every ``interval_s`` seconds, or on neither (both None: the schedule goes). The
        archives go by BACKUP_KEEP, not by a keep_last."""
        spec = ScheduleSpec(job=KIND, name="Backup", cron=cron, interval_s=interval_s, priority="low") \
            if cron or interval_s else None
        return await self.scheduler.keep(KIND, KIND, spec)

