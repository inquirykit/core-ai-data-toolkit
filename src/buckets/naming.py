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

The record also counts the deletes in the bucket not yet done at its remote
(``prune``): each delete of a file adds one before the file goes (``deleted``),
a naming starts at one, as its remote may hold objects of files deleted while
it named none, and so does every bucket when the service starts, as the
database may be older than its remote (a backup put back).
A copy lists the remote only when the count is not 0 (``prune_due``), and sets
it back to 0 after, unless a delete came meanwhile (``pruned``). So an upload's
copy does not list every object the bucket has there.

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

# A bucket's remote and the number of its naming.
Naming = tuple[str, int]


class Namings(DocumentStore):
    """The buckets' remotes, in ``tk_bucket_remote``, and their files' ``copied``; ``tables`` says which buckets
    there are."""

    # A bucket's record, by its workspace and its name.
    SCHEMA = {NAMING: {"props": {"workspace": "VARCHAR", "name": "VARCHAR", "remote": "VARCHAR", "version": "BIGINT",
                                 "prune": "BIGINT"},
                       "indexes": [("workspace, name", True), ("remote", False)]}}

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
                self._insert(db, NAMING, {"workspace": workspace, "name": bucket, "remote": remote, "version": version,
                                         "prune": 1})))
            return True

    # A pass over every file of the bucket: on the long calls' pool, so it never holds a thread the short calls need.
    name = on_long_pool(_name)

    @on_pool
    def deleted(self, workspace: str, bucket: str) -> None:
        """A file of the bucket is deleted: its copy at the remote is to be deleted too."""
        self._command(f"UPDATE {NAMING} SET prune = coalesce(prune, 0) + 1 WHERE workspace = $w AND name = $b",
                      {"w": workspace, "b": bucket})

    @on_pool
    def all_deleted(self) -> None:
        """Every bucket that names a remote is to be listed there once more, as after a delete."""
        self._command(f"UPDATE {NAMING} SET prune = coalesce(prune, 0) + 1 WHERE remote IS NOT NULL")

    @on_pool
    def prune_due(self, workspace: str, bucket: str) -> int | None:
        """The deletes not yet done at the bucket's remote: 0 when there are none (None, from a record made before
        they were counted, is some)."""
        row = self._one(f"SELECT prune FROM {NAMING} WHERE workspace = $w AND name = $b",
                        {"w": workspace, "b": bucket})
        return row["prune"] if row else 0

    @on_pool
    def pruned(self, workspace: str, bucket: str, naming: Naming, seen: int | None) -> None:
        """The deletes counted as ``seen`` (``prune_due``, before the remote was listed) are done at the remote of
        ``naming``: the count goes back to 0, unless another came since or the bucket was named again."""
        self._command(f"UPDATE {NAMING} SET prune = 0 WHERE workspace = $w AND name = $b AND version = $v "
                      "AND prune IS NOT DISTINCT FROM $seen",
                      {"w": workspace, "b": bucket, "v": naming[1], "seen": seen})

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
        """Forget these buckets' remotes: dropped, or about to be made anew. Under the lock, so a naming that found
        the bucket still there, just before its drop, is forgotten after it, not left behind. Blocking."""
        if buckets:
            # Taken while the table store's schema lock is held (a bucket is made under it, buckets/files.py's
            # check_new), and a naming does not take that one: it reads which tables there are from memory.
            with self._lock:
                self._command(f"DELETE FROM {NAMING} WHERE workspace = $w AND name = ANY($b)",
                              {"w": workspace, "b": list(buckets)})
