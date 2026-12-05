"""
Which remote each bucket names, and which of its files are copied there.

A bucket names a remote (remotes.py) or none, in the service's own type
``tk_bucket_remote``: a record per bucket that ever named one, with the
remote's name (null for none) and the number of its naming. The number goes up
by one each time the bucket names another remote, none, or the same one again.
A bucket's files say when each reached its remote (``copied``, a field of
db/schema.py's BUCKET). Naming another remote, or none, takes ``copied`` from
every file, so each is copied again to the new one. A file with no ``copied``
waits to be (``?copied=null`` lists them).

A copy (copies.py) marks its files against the naming it began with
(``mark_copied``), under the same lock a naming takes. So a copy begun before
the bucket's remote was named again (another, none, or the same after its place
was changed) never marks a file after it, and nothing is marked as copied to a
place it is not at. The number is kept with the naming, so this holds across
restarts.

Each delete of a file in a bucket that names a remote is kept, before the file
goes, in ``tk_bucket_deleted``: the file's id with the naming it was deleted
under (``deleted``). A copy deletes at the remote exactly those files' copies
(``deletes_due``, ``deletes_done``), and nothing else there: an object no
delete here names stays, so a database older than its remote (a backup put
back) never deletes what the remote holds of files it does not know. A delete
kept under an earlier naming is never sent to the remote named since: a naming
takes them all, as the old remote keeps its copies. One whose file is still
here (the delete failed after it was kept) is not made, and goes after
``STALE_S``.

A bucket's record goes when the bucket does (``forget``, which copies.py asks
for when files.py tells it). One left by an earlier bucket of the same name is
forgotten before a bucket is made, so a new bucket names no remote.

This module sets the ``copied`` of a bucket's rows itself, in SQL: it and the
file routes (files.py) are the only writers of those rows.
"""

import threading
from collections.abc import Sequence

from core.errors import NotFound
from db import Database, DocumentStore, on_long_pool, on_pool
from db.tables import SCAN_BATCH, TableStore, table_type

NAMING = "tk_bucket_remote"
DELETED = "tk_bucket_deleted"
# Seconds after which a delete kept whose file is still here (the delete failed after it was kept) is dropped.
STALE_S = 3600.0

# A bucket's remote and the number of its naming.
Naming = tuple[str, int]


class Namings(DocumentStore):
    """The buckets' remotes, in ``tk_bucket_remote``, and their files' ``copied``; ``tables`` says which buckets
    there are."""

    # A bucket's record, by its workspace and its name; and the deletes in a bucket to be made at its remote, each a
    # file's id with the version of the naming it was deleted under and when.
    SCHEMA = {NAMING: {"props": {"workspace": "VARCHAR", "name": "VARCHAR", "remote": "VARCHAR", "version": "BIGINT"},
                       "indexes": [("workspace, name", True), ("remote", False)]},
              DELETED: {"props": {"workspace": "VARCHAR", "name": "VARCHAR", "file": "VARCHAR", "version": "BIGINT",
                                  "deleted_at": "DOUBLE"},
                        "indexes": [("workspace, name, file", False)]}}

    def __init__(self, database: Database, tables: TableStore):
        super().__init__(database)
        self.tables = tables
        # Held by a naming and by a mark, so no copy marks a file against a naming that has changed.
        self._lock = threading.Lock()

    def _record(self, workspace: str, bucket: str) -> dict | None:
        return self._one(f"SELECT remote, version FROM {NAMING} WHERE workspace = $w AND name = $b",
                         {"w": workspace, "b": bucket})

    def _named(self, workspace: str, bucket: str) -> Naming | None:
        """The bucket's remote and the number of its naming; None without a remote."""
        row = self._record(workspace, bucket)
        return (row["remote"], int(row["version"])) if row and row.get("remote") else None

    named = on_pool(_named)

    async def remote_of(self, workspace: str, bucket: str) -> str | None:
        """The bucket's remote, by name; None without one."""
        naming = await self.named(workspace, bucket)
        return naming[0] if naming else None

    def _clear_copied(self, t: str) -> None:
        """Take ``copied`` from every file of the bucket's table ``t``, a batch per transaction."""
        while ids := [r["id"] for r in self._select(f"SELECT id FROM {t} WHERE copied IS NOT NULL LIMIT $n",
                                                    {"n": SCAN_BATCH})]:
            self._command(f"UPDATE {t} SET copied = NULL WHERE id = ANY($ids)", {"ids": ids})

    def _name(self, workspace: str, bucket: str, remote: str | None) -> bool:
        """Name the bucket's remote (None: none); whether that changed it. A change takes ``copied`` from every file
        first, a batch per transaction, and numbers the naming anew. The pass over the files holds no lock, so a copy
        marking files meanwhile is not held up for it; under the lock, what it marked is cleared before the naming
        changes. NotFound for a bucket that is not there (dropped since the caller checked it); that the remote exists
        is the caller's to check."""
        def record() -> dict | None:
            if not self.tables.has_table(workspace, bucket):
                raise NotFound(f"No bucket named {bucket!r} in {workspace!r}")
            return self._record(workspace, bucket)

        def unchanged(row: dict | None) -> bool:
            return (row.get("remote") if row else None) == remote

        if unchanged(record()):
            return False
        t = table_type(workspace, bucket)
        self._clear_copied(t)
        with self._lock:
            row = record()
            if unchanged(row):
                return False
            self._clear_copied(t)  # what was marked during the pass: few files, found by copied's index
            version = int(row["version"]) + 1 if row else 1
            db = self._db()
            self._commit(db, lambda: (
                db.execute(f"DELETE FROM {NAMING} WHERE workspace = $w AND name = $b", {"w": workspace, "b": bucket}),
                db.execute(f"DELETE FROM {DELETED} WHERE workspace = $w AND name = $b", {"w": workspace, "b": bucket}),
                self._insert(db, NAMING, {"workspace": workspace, "name": bucket, "remote": remote,
                                          "version": version})))
            return True

    # A pass over every file of the bucket: on the long calls' pool, so it never holds a thread the short calls need.
    name = on_long_pool(_name)

    @on_pool
    def deleted(self, workspace: str, bucket: str, file_id: str, when: float) -> None:
        """The file ``file_id`` of the bucket is about to be deleted: its copy at the bucket's remote, if it names one,
        is to be deleted too, under the naming of now."""
        self._command(f"INSERT INTO {DELETED} (workspace, name, file, version, deleted_at) SELECT workspace, name, $f, "
                      f"version, $when FROM {NAMING} WHERE workspace = $w AND name = $b AND remote IS NOT NULL",
                      {"w": workspace, "b": bucket, "f": file_id, "when": when})

    @on_pool
    def prune_due(self, workspace: str, bucket: str) -> int:
        """The deletes of the bucket not yet made at the remote it names."""
        row = self._one(f"SELECT count(*) AS n FROM {DELETED} d JOIN {NAMING} r ON r.workspace = d.workspace "
                        "AND r.name = d.name AND r.version = d.version WHERE d.workspace = $w AND d.name = $b",
                        {"w": workspace, "b": bucket})
        return int(row["n"]) if row else 0

    @on_pool
    def deletes_due(self, workspace: str, bucket: str, naming: Naming, after: str, limit: int) -> list[dict]:
        """The deletes of the bucket to be made at the remote of ``naming`` (``file``, ``deleted_at``), by file id,
        from the first after ``after``: a page of at most ``limit``."""
        return self._select(f"SELECT file, max(deleted_at) AS deleted_at FROM {DELETED} "
                            "WHERE workspace = $w AND name = $b AND version = $v AND file > $after "
                            "GROUP BY file ORDER BY file LIMIT $n",
                            {"w": workspace, "b": bucket, "v": naming[1], "after": after, "n": limit})

    @on_pool
    def deletes_done(self, workspace: str, bucket: str, naming: Naming, done: dict[str, float]) -> None:
        """The deletes at the remote of ``naming`` of these files (file id -> its ``deleted_at``, as ``deletes_due``
        read it) are made, or never will be: those kept up to that time go, not one kept since (the file deleted
        again meanwhile), and any kept under another naming (one that came in as the bucket was named again)."""
        self._command(f"DELETE FROM {DELETED} WHERE workspace = $w AND name = $b "
                      "AND (version <> $v OR deleted_at <= ($t)[list_position($f, file)])",
                      {"w": workspace, "b": bucket, "v": naming[1], "f": list(done), "t": list(done.values())})

    def _mark_copied(self, workspace: str, bucket: str, ids: list[str], naming: Naming, when: float) -> bool:
        """Say that the files with these ids reached the remote of ``naming`` (``named``, as the copy began) at
        ``when``; False, marking none, when the bucket's remote has been named again since (or it is gone)."""
        with self._lock:
            if self._named(workspace, bucket) != tuple(naming) or not self.tables.has_table(workspace, bucket):
                return False
            self._command(f"UPDATE {table_type(workspace, bucket)} SET copied = $copied WHERE id = ANY($ids)",
                          {"copied": when, "ids": ids})
            return True

    mark_copied = on_pool(_mark_copied)

    def _uncopied(self, workspace: str, bucket: str, after: str = "", limit: int = SCAN_BATCH) -> list[dict]:
        """The bucket's files not copied to its remote yet (``id``, ``size``, ``sha256``), by id, from the first
        after ``after``: a page of at most ``limit``; none for a bucket that is not there."""
        if not self.tables.has_table(workspace, bucket):
            return []
        return self._select(f"SELECT id, size, sha256 FROM {table_type(workspace, bucket)} WHERE copied IS NULL "
                            f"AND id > $last ORDER BY id LIMIT $n", {"last": after, "n": limit})

    uncopied = on_pool(_uncopied)

    def _buckets(self) -> dict[str, list[str]]:
        """Each remote a bucket names -> those buckets, as ``workspace/bucket``."""
        named: dict[str, list[str]] = {}
        for r in self._select(f"SELECT workspace, name, remote FROM {NAMING} WHERE remote IS NOT NULL "
                              "ORDER BY workspace, name"):
            named.setdefault(r["remote"], []).append(f"{r['workspace']}/{r['name']}")
        return named

    buckets = on_pool(_buckets)

    def forget(self, workspace: str, buckets: Sequence[str]) -> None:
        """Forget these buckets' remotes and the deletes waiting for them: dropped, or about to be made anew (their
        copies stay at the remote). Under the lock, so a naming that found
        the bucket still there, just before its drop, is forgotten after it, not left behind. Blocking."""
        if buckets:
            # Taken while the table store's schema lock is held (a bucket is made under it, buckets/files.py's
            # check_new), and a naming does not take that one: it reads which tables there are from memory.
            with self._lock:
                db = self._db()
                params = {"w": workspace, "b": list(buckets)}
                self._commit(db, lambda: (
                    db.execute(f"DELETE FROM {NAMING} WHERE workspace = $w AND name = ANY($b)", params),
                    db.execute(f"DELETE FROM {DELETED} WHERE workspace = $w AND name = ANY($b)", params)))
