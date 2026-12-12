"""
Copying the files of a bucket to its remote (remotes.py), and reading one back.

A bucket that names a remote has its files copied there, each to
``<workspace>/<bucket>/<file id>`` under the remote's root, by a task of the
kind "copy" (tasks/runner.py). A copy is asked for (``submit``):

- after each upload and each delete in such a bucket (``changed``);
- when its remote is set, or named again while its copy is behind
  (``set_remote``: the page's Copy now);
- when a remote that buckets name is saved (``remote_saved``);
- at startup, and then hourly, for each bucket whose copy is behind
  (``start``): files waiting with their bytes on disk, or a last copy
  that failed, was cancelled or waits for a retry.

So files uploaded while the remote failed are copied once it works again, at
the latest an hour after the last retry gave up, or after a restart. An admin's
ask (the remote set or saved) also starts at once a copy that waits for its
retry.

A bucket has one copy at a time: the kind is ``one_per_ref``, by the bucket's
ref (``<workspace>/<bucket>``). A change made while a copy runs is copied by
the next one, which waits for it.

A copy reads the bucket's files whose ``copied`` is null, by id, and copies
them one at a time: it streams each from disk to the remote on a thread
(``Remotes.write_file``), then marks it copied (naming.py's ``mark_copied``).
So a copy that failed or stopped copies nothing twice when it runs again. It
marks files against the naming of the bucket's remote it began with
(``Namings.named``), whose spec it read. Once the bucket's remote is named
again, nothing more is marked and the copy ends there; nothing is deleted at
the old remote.

Then it deletes at the remote the copies of the files deleted here, each
delete kept before its file went (naming.py's ``deleted``) and gone once made,
so a file deleted here is deleted there. Nothing else at the remote is
deleted: an object no delete here names (a file a database put back from a
backup does not know, what a bucket dropped left) stays, and the remote is
never listed. A remote that fails fails the task with its message, which the
runner retries RETRIES times, the wait doubling from RETRY_DELAY_S; the
deletes not made stay for the next copy.

Dropping a bucket, or its workspace, leaves its copies at the remote, as
clearing its remote does: they are deleted there by hand. A file whose bytes
are missing from disk is skipped, and stays waiting; the copy counts it
(``skipped``), and the bucket is not behind for it while its bytes stay
missing, so no copy is asked for it hourly; once the copy skipped some, the
bucket's state counts the waiting files with no bytes on disk (``missing``).
A file deleted while its copy is being written leaves an object, which this
copy, or the next, deletes.

A file whose bytes are missing from disk is read back from the remote, if it
was copied there, and checked against its row's size and SHA-256 (``fetch``,
which files.py's ``locate`` asks for).
"""

import asyncio
import hashlib
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any
from collections.abc import Sequence

from core.errors import NotFound, Unavailable
from tasks.runner import CANCELLED, FAILED, QUEUED, SUCCEEDED, Kind, TaskCancelled, TaskFailed, TaskRunner, public

from .files import BucketFiles
from .naming import STALE_S, Naming, Namings
from .remotes import RemoteError, Remotes, Spec, Stopped, key_of

logger = logging.getLogger(__name__)

# The kind of task a copy is.
KIND = "copy"
# Copies under way at once, each of another bucket (a bucket's change while its copy runs goes to its next one, which waits).
CONCURRENCY = 2
# Times a copy that failed is tried again, and the wait before the first retry (doubling): 1, 2, 4, 8 and 16 minutes.
RETRIES = 5
RETRY_DELAY_S = 60.0
# Seconds between two looks for buckets whose copy is behind (``start``, hourly in api/app.py's lifespan).
CHECK_S = 3600.0
# Days an ended copy is kept (TaskRunner.prune deletes it then): a task is queued per change.
KEEP_DAYS = 7
# Files waiting read at a time by a copy; and by the look for files waiting on disk, or for deletes due, at a time.
PAGE = 200
CHECK_BATCH = 1000
# The waiting files a bucket's state looks for on disk at most, once its last copy skipped some.
MISSING_CHECKS = 1000
# The shortest time between two progress notes of a copy.
PROGRESS_S = 1.0

def _ref(workspace: str, bucket: str) -> str:
    return f"{workspace}/{bucket}"


def _skipped(task: dict[str, Any] | None) -> int:
    """The files a copy that succeeded skipped, as their bytes were not on disk; 0 for any other task, or none."""
    return int((task.get("result") or {}).get("skipped", 0)) if task and task["status"] == SUCCEEDED else 0


class Copies:
    """The copies of the buckets' files at their remotes: the "copy" kind of task, and the reads back. Made with the
    files (``files``), the remotes, which remote each bucket names (``namings``) and the task queue; api/app.py
    tells the files and the remotes it is there (``files.copies``, ``remotes.copies``). Each copy is given
    ``retries`` and ``retry_delay_s``."""

    def __init__(self, files: BucketFiles, remotes: Remotes, namings: Namings, tasks: TaskRunner):
        self.files = files
        self.tables = files.tables
        self.remotes = remotes
        self.namings = namings
        self.tasks = tasks
        self.retries = RETRIES
        self.retry_delay_s = RETRY_DELAY_S
        tasks.add(Kind(KIND, run=self._run, concurrency=CONCURRENCY, on_interrupt="resume",
                       keep_s=KEEP_DAYS * 86400, one_per_ref=True, event="copy.finished"))

    # ------------------------------------------------------------ queueing
    async def submit(self, workspace: str, bucket: str, now: bool = False) -> None:
        """Have the bucket's files copied: by its copy queued already, else by a new one, which waits for the one
        running (``one_per_ref``). ``now`` (an admin's ask) starts a queued copy that waits for its retry as soon
        as there is room."""
        task = await self.tasks.submit(KIND, ref=_ref(workspace, bucket), params={"workspace": workspace,
                                                                                  "bucket": bucket},
                                       retries=self.retries, retry_delay_s=self.retry_delay_s)
        if now and task["status"] == QUEUED and (task["not_before"] or 0) > time.time():
            await self.tasks.due_now(task["id"])

    async def deleting(self, workspace: str, bucket: str, file_id: str) -> None:
        """A file of the bucket is about to be deleted: kept first (naming.py's ``deleted``), so its copy at the remote
        is deleted whatever stops its delete here after; one that cannot be kept is not made."""
        await self.namings.deleted(workspace, bucket, file_id, time.time())

    async def changed(self, workspace: str, bucket: str) -> None:
        """A file of the bucket was uploaded or deleted: ask for its copy, when it has a remote. One that cannot be
        asked for is logged, as the file is kept: the bucket's next change asks again, or the hourly look."""
        if await self.namings.remote_of(workspace, bucket) is None:
            return
        try:
            await self.submit(workspace, bucket)
        except Exception:
            logger.exception("Could not queue the copy of %s/%s to its remote: it is queued with the bucket's next "
                             "change, or within the hour", workspace, bucket)

    async def _behind(self, workspace: str, bucket: str) -> bool:
        """Whether the bucket's copy is behind: files wait whose bytes are on disk (one whose bytes are not would be
        skipped again), or deletes, or its last copy failed, was cancelled or waits for a retry."""
        last = await self.tasks.find(KIND, _ref(workspace, bucket))
        if last is not None and (last["status"] in (FAILED, CANCELLED)
                                 or (last["status"] == QUEUED and last["retried"] > 0)):
            return True
        if await self.namings.prune_due(workspace, bucket) != 0:
            return True
        if not await self.namings.uncopied(workspace, bucket, "", 1):
            return False
        if not _skipped(last):
            return True
        # Its last copy skipped files with no bytes on disk: behind once one waits whose bytes are there (put back).
        after = ""
        while rows := await self.namings.uncopied(workspace, bucket, after, CHECK_BATCH):
            after = rows[-1]["id"]
            if await asyncio.to_thread(self._missing, workspace, bucket, rows) < len(rows):
                return True
        return False

    def _missing(self, workspace: str, bucket: str, rows: list[dict[str, Any]]) -> int:
        """How many of these files of the bucket have no bytes on disk. Blocking."""
        return sum(not self.files.path(workspace, bucket, r["id"]).exists() for r in rows)

    async def start(self) -> None:
        """At startup, once the task queue runs, then hourly (CHECK_S): ask for the copy of each bucket with a remote
        whose copy is behind (``_behind``), such as one whose retries all failed while its remote was down. What the
        remote holds is not looked at: one that holds more than the database knows (a backup put back) keeps it."""
        for refs in (await self.namings.buckets()).values():
            for ref in refs:
                workspace, bucket = ref.split("/", 1)
                try:
                    if await self._behind(workspace, bucket):
                        await self.submit(workspace, bucket)
                except Exception:
                    logger.exception("Could not queue the copy of %s to its remote", ref)

    async def remote_saved(self, name: str) -> None:
        """The remote was saved (its secrets' variables changed, say): ask now for the copies of the buckets that
        name it whose copy is behind, in case it works now."""
        for ref in (await self.namings.buckets()).get(name, []):
            workspace, bucket = ref.split("/", 1)
            try:
                if await self._behind(workspace, bucket):
                    await self.submit(workspace, bucket, now=True)
            except Exception:
                logger.exception("Could not queue the copy of %s to its remote %s", ref, name)

    # ------------------------------------------------------- a bucket's remote
    async def set_remote(self, workspace: str, bucket: str, remote: str | None) -> dict[str, Any]:
        """Name the bucket's remote, or none (None): its files are copied to a new one, every one of them again,
        and stay where they are at the one before. Naming the one it names already asks for its copy now when that
        is behind (``_behind``). NotFound for a remote that is not there. ``state`` after."""
        await self.tables.check_bucket(workspace, bucket)
        async with self.remotes.naming:
            if remote is not None:
                await self.remotes.get(remote)
            changed = await self.namings.name(workspace, bucket, remote)
        if remote is not None and (changed or await self._behind(workspace, bucket)):
            await self.submit(workspace, bucket, now=True)
        return await self.state(workspace, bucket)

    async def state(self, workspace: str, bucket: str) -> dict[str, Any]:
        """The bucket's remote, its files, how many are copied there and waiting (null without a remote), and of
        those, once its last copy skipped some, how many have no bytes on disk, among the first MISSING_CHECKS (null
        otherwise); and its copy running here, else its latest (null before the first)."""
        await self.tables.check_bucket(workspace, bucket)
        remote = await self.namings.remote_of(workspace, bucket)
        count = await self.tables.count(workspace, bucket)
        waiting = await self.tables.count(workspace, bucket, [("copied", None)]) if remote is not None else None
        task = await self.tasks.current(KIND, _ref(workspace, bucket))
        missing = None
        if waiting and _skipped(task):
            rows = await self.namings.uncopied(workspace, bucket, "", MISSING_CHECKS)
            missing = await asyncio.to_thread(self._missing, workspace, bucket, rows)
        return {"remote": remote, "count": count, "copied": None if waiting is None else max(count - waiting, 0),
                "waiting": waiting, "missing": missing, "task": public(task) if task is not None else None}

    # ------------------------------------------------------------- copying
    async def _run(self, task: dict[str, Any]) -> dict[str, Any]:
        """One copy (its task's run): ``{remote, copied, deleted, skipped}``. TaskFailed with the remote's message,
        TaskCancelled once stopped."""
        workspace, bucket = task["params"]["workspace"], task["params"]["bucket"]
        done = {"remote": None, "copied": 0, "deleted": 0, "skipped": 0}
        # Set by a cancel or a timeout, between two pieces of a file: the file being written is deleted at the
        # remote, as far as it lets it.
        stop = threading.Event()
        await self.tasks.on_stop(task, stop.set)
        await self._copy(task["id"], workspace, bucket, stop, done)
        return done

    async def _copy(self, task_id: str, workspace: str, bucket: str, stop: threading.Event,
                    done: dict[str, Any]) -> None:
        """One pass: the files waiting copied, then what was deleted here deleted there; counted in ``done``."""
        # The naming first, then the spec, which is then the one of that naming: a remote's place does not change
        # while a bucket names it (Remotes.put), so the copy writes where the files it marks are.
        naming = await self.namings.named(workspace, bucket)
        if naming is None:
            return  # its remote was cleared, or the bucket dropped: nothing to copy
        done["remote"] = naming[0]
        spec = await self.remotes.get(naming[0])
        try:
            op = await asyncio.to_thread(self.remotes.operator, spec)
            if (await self._copy_files(task_id, spec, op, naming, workspace, bucket, stop, done)
                    and await self.namings.prune_due(workspace, bucket) != 0):
                await self.tasks.progress(task_id, None, "deleting what was deleted here")
                done["deleted"] += await self._prune(spec, op, naming, workspace, bucket, stop)
        except (RemoteError, Unavailable) as e:
            # The remote's own message (a variable not set, among them): what the task fails with.
            raise TaskFailed(str(e)) from None
        except Stopped:
            raise TaskCancelled() from None
        except NotFound:
            # The bucket's workspace dropped meanwhile: the table store finds no workspace to read. Nothing more to
            # copy then, as when the bucket alone is dropped.
            try:
                await self.tables.check_bucket(workspace, bucket)
            except NotFound:
                return
            raise

    async def _copy_files(self, task_id: str, spec: Spec, op: Any, naming: Naming, workspace: str, bucket: str,
                          stop: threading.Event, done: dict[str, Any]) -> bool:
        """Copy the files waiting, by id, marking each copied; counted in ``done``. False when the bucket's remote
        was named again meanwhile (or the bucket went)."""
        total = await self.tables.count(workspace, bucket, [("copied", None)])
        after, noted, copied = "", 0.0, 0
        while rows := await self.namings.uncopied(workspace, bucket, after, PAGE):
            for row in rows:
                after = row["id"]
                if stop.is_set():
                    raise Stopped()
                if not await self._write(spec, op, workspace, bucket, row["id"], stop):
                    done["skipped"] += 1
                    continue
                if not await self.namings.mark_copied(workspace, bucket, [row["id"]], naming, time.time()):
                    return False
                done["copied"] += 1
                copied += 1
                if time.monotonic() - noted >= PROGRESS_S:
                    noted = time.monotonic()
                    await self.tasks.progress(task_id, min(copied / max(total, 1), 1.0),
                                                    f"copied {copied} of {total}")
        return await self._still_named(workspace, bucket, naming)

    async def _still_named(self, workspace: str, bucket: str, naming: Naming) -> bool:
        """Whether the bucket is there and names its remote as ``naming`` says (its record goes a moment after the
        bucket, when its files' code is told it was dropped)."""
        try:
            await self.tables.check_bucket(workspace, bucket)
        except NotFound:
            return False
        return await self.namings.named(workspace, bucket) == naming

    async def _write(self, spec: Spec, op: Any, workspace: str, bucket: str, file_id: str,
                     stop: threading.Event) -> bool:
        """Copy one file to the remote, on a thread; False when its bytes are not on disk (deleted since it was
        read, or removed by hand). Cancelled (the service stopping), the thread is told to stop too."""
        try:
            await asyncio.to_thread(self._write_file, spec, op, workspace, bucket, file_id, stop)
        except asyncio.CancelledError:
            stop.set()
            raise
        except FileNotFoundError:
            logger.warning("The file %s of %s/%s has no bytes on disk: not copied to %s", file_id, workspace, bucket,
                           spec["name"])
            return False
        return True

    def _write_file(self, spec: Spec, op: Any, workspace: str, bucket: str, file_id: str,
                    stop: threading.Event) -> None:
        with open(self.files.path(workspace, bucket, file_id), "rb") as source:
            self.remotes.write_file(spec, op, key_of(workspace, bucket, file_id), source, stop)

    async def _prune(self, spec: Spec, op: Any, naming: Naming, workspace: str, bucket: str,
                     stop: threading.Event) -> int:
        """Delete at the remote of ``naming`` the copies of the files deleted here (naming.py's ``deletes_due``); how
        many. A delete whose file is still here (it failed after it was kept) is not made, and is dropped after
        STALE_S. Nothing more is deleted once the bucket's remote is named again (another, or none), or the bucket
        is dropped: its copies stay then."""
        after, deleted = "", 0
        while due := await self.namings.deletes_due(workspace, bucket, naming, after, CHECK_BATCH):
            after = due[-1]["file"]
            held = {row["id"] for row in await self.tables.bulk_get(workspace, bucket, [d["file"] for d in due])}
            # After the rows were read: a bucket dropped since reads as one with no files.
            if not await self._still_named(workspace, bucket, naming):
                return deleted
            stale = time.time() - STALE_S
            made = {d["file"]: d["deleted_at"] for d in due if d["file"] in held and d["deleted_at"] < stale}
            try:
                for d in due:
                    if d["file"] in held:
                        continue
                    if stop.is_set():
                        raise Stopped()
                    await asyncio.to_thread(self.remotes.delete_file, spec, op, key_of(workspace, bucket, d["file"]))
                    made[d["file"]] = d["deleted_at"]
                    deleted += 1
            finally:
                await self.namings.deletes_done(workspace, bucket, naming, made)
        return deleted

    # ---------------------------------------------------------- reading back
    async def fetch(self, workspace: str, bucket: str, row: dict[str, Any]) -> bool:
        """Read the file's bytes back from the bucket's remote into their place on disk: True once they are there;
        False for a bucket without a remote, or a file not copied to it. Unavailable when the remote fails, or what
        it holds is not the file (its size or SHA-256 differs); NotFound when the file was deleted, or its bucket
        dropped, while its bytes came back (which then go too)."""
        remote = await self.namings.remote_of(workspace, bucket)
        if remote is None or row.get("copied") is None:
            return False
        try:
            spec = await self.remotes.get(remote)
            path = await asyncio.to_thread(self._fetch, spec, workspace, bucket, row)
        except (NotFound, Unavailable) as e:
            raise Unavailable(f"The bytes of the file {row['id']} of {workspace}/{bucket} are missing from disk, "
                              f"and reading them back from its remote failed: {e}") from None
        except FileNotFoundError:
            # The bucket's folder went as its bytes came: dropped meanwhile.
            raise NotFound(f"No bucket {bucket!r} in {workspace!r}: it was dropped while a file of it was read back "
                           "from its remote") from None
        # A delete takes the row, then the bytes: one that took the row as these came finds no bytes yet to take.
        if not await self.tables.bulk_get(workspace, bucket, [row["id"]]):
            await asyncio.to_thread(path.unlink, missing_ok=True)
            raise NotFound(f"No file {row['id']!r} in {workspace}/{bucket}: it was deleted while it was read back "
                           "from its remote")
        logger.info("Read the file %s of %s/%s back from the remote %s", row["id"], workspace, bucket, remote)
        return True

    def forget(self, workspace: str, buckets: Sequence[str]) -> None:
        """Forget the remotes of these buckets of the workspace: dropped, or about to be made. Blocking."""
        self.namings.forget(workspace, buckets)

    def _fetch(self, spec: Spec, workspace: str, bucket: str, row: dict[str, Any]) -> Path:
        """The bytes read back into place: their path. Blocking."""
        op = self.remotes.operator(spec)
        out, temp, final = self.files.open_new(workspace, bucket, row["id"])
        hasher = hashlib.sha256()
        try:
            with out:
                size = self.remotes.read_file(spec, op, key_of(workspace, bucket, row["id"]), out, hasher)
            if (size, hasher.hexdigest()) != (row["size"], row["sha256"]):
                what = "size" if size != row["size"] else "SHA-256"
                raise RemoteError(f"what the remote {spec['name']} holds is not the file: its {what} differs")
            os.replace(temp, final)
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        return final
