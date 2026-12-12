"""
Importing a file of rows into a /db table: CSV (or TSV), JSON Lines, a JSON
array of objects, or Parquet.

An import is a task of the kind "import" (tasks/runner.py), on the ref
``<workspace>/<table>``. Its file is streamed to disk as it arrives
(``submit``), into ``folder`` (DATA_DIR/imports, named by the task's id), never
held in memory, and is at most ``max_bytes`` (MAX_FILE_BYTES). The task then
reads it a row at a time and writes the rows BATCH at a time, each batch one
checked write, as PUT .../_bulk is (the table store's ``bulk_put``: the
schema's types and rules, refs, unique values, a vector field embedded). A
table not there yet is made by its first rows, as any write makes it.

A CSV's first line names its columns. Each name is made a field's name: what is
not a letter, a digit or _ becomes _, and one starting with a digit gets f_
before it ("First Name" is First_Name). A column named id is the row's id (ID
is a field like any other, as in JSON). A
cell is text, read by the field it fills as cells.py says: a declared field's as
its type, an undeclared field's as a filter reads it, so ?n=3 finds the row
whose CSV gave n 3. In a file whose numbers are written with a decimal comma
(core/datafiles.py guesses it, for a ";" file), a cell written so ("-12,5") is
a number, for a number field or an undeclared one, as a data file's summary and
AutoGluon read it. An empty cell is no value. A JSON Lines or JSON row is an
object, taken as written, but for an id that is a number, which is its text. A
Parquet row is too: its columns by their names, their values as their types
give them (parquet.py), a null no value, and its id as text.

A row without an id gets one made from the task's start and the row's place in
the file: a UUIDv7, as the routes make, so the rows sort after those made
before the import, in the file's order. Made again for the same row, it is the
same: a resumed import writes no row twice. A row with an id replaces the
table's row of that id, as a bulk write does.

A row that does not fit (a cell not of its field's type, a rule, a unique
value taken, a ref to no row) is skipped and counted, the first MAX_ERRORS
kept with their line. A batch the table refuses is halved until the rows it
refuses are found, so the others are written, its vectors embedded once
(the table store's ``put_fitting``). What stops the whole import: a
file that cannot be read (core/datafiles.py, which reads it as the trainers
and a data file's summary do: not UTF-8, JSON cut short, two columns that
are one field), a table it may not write (a bucket, a kept table, the
service's own, past VECTOR_MAX_ROWS), or the service. A model with no room
for a batch's embeddings, or one that did not load (Unavailable), does not:
the import is tried again later (tasks/runner.py's ON_BUSY), its file kept,
and goes on from its last batch.

Each batch written is checkpointed (the rows of the file done, and the
counts), so an import the service stopped under resumes after its last batch.
A cancel stops it between batches: the rows written stay. Its file is deleted
once it ends (``_ended``); ``prune``, hourly, deletes those of imports that
ended or were deleted while the service was down, and uploads cut short.
"""

import asyncio
import contextlib
import hashlib
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any
from collections.abc import AsyncIterator

from core.datafiles import Rows, Unreadable
from core.errors import Conflict, NotFound, Refused, ServiceError, TooLarge, Unavailable
from core.uploads import receive
from db.tables import TableStore
from tasks.runner import FINISHED, ON_BUSY, Kind, TaskFailed, TaskRunner

from . import cells
from .parquet import MEDIA_TYPE, ParquetRows

logger = logging.getLogger(__name__)

KIND = "import"
# The formats a file may be in: a CSV, the same with tabs, a JSON object a line, a JSON array of objects, or Parquet.
FORMATS = ("csv", "tsv", "jsonl", "json", "parquet")
# What a file's media type says its format is.
MEDIA_TYPES = {"text/csv": "csv", "text/tab-separated-values": "tsv", "application/jsonl": "jsonl",
               "application/x-ndjson": "jsonl", "application/x-jsonlines": "jsonl", "application/json": "json",
               MEDIA_TYPE: "parquet"}
# Rows a write takes: one statement.
BATCH = 1000
# Rows that did not fit kept on the task, with their line: the first ones.
MAX_ERRORS = 10
# Imports running at once, each into its table (two into one table run side by side too).
CONCURRENCY = 2
# Days an ended import is kept (TaskRunner.prune deletes it then).
KEEP_DAYS = 30
# Seconds after which an upload's partial file, left by a service that stopped during it, is deleted.
PARTIAL_S = 86400.0
# Seconds a received file with no task is kept: its task is queued just after it is renamed into place.
UNQUEUED_S = 600.0
NOT_NAME = re.compile(r"[^A-Za-z0-9_]+")

Row = dict[str, Any]


def format_of(media_type: str | None) -> str | None:
    """The format a request's Content-Type says, or None."""
    return MEDIA_TYPES.get((media_type or "").split(";")[0].strip().lower())


def field_name(column: str) -> str:
    """A CSV column's name as a field's: First Name is First_Name, 2024 is f_2024."""
    name = NOT_NAME.sub("_", column.strip()).strip("_")[:120]
    return f"f_{name}" if not name or name[0].isdigit() else name


def row_id(started_ms: int, salt: int, n: int) -> str:
    """A UUIDv7 as 32 hex digits for the file's ``n``th row: the import's start in milliseconds, the version, 12
    then 22 bits of the task's own (``salt``), the variant, and ``n`` in the last 40 bits."""
    value = ((started_ms & (2 ** 48 - 1)) << 80 | 0x7 << 76 | (salt >> 22 & 0xFFF) << 64 | 0b10 << 62
             | (salt & (2 ** 22 - 1)) << 40 | n & (2 ** 40 - 1))
    return f"{value:032x}"


def _reader(path: Path, format: str, max_bytes: int) -> Rows | ParquetRows:
    """The file's rows, read as its format. A Parquet file is compressed, so a small one can hold any number of rows:
    it may hold as many as a text file of ``max_bytes`` could (a row of one character and its line break). Blocking."""
    return ParquetRows(path, max_rows=max_bytes // 2) if format == "parquet" else Rows(path, format)


def _columns(rows: Rows | ParquetRows) -> dict[str, str] | None:
    """A CSV's columns, each with the field it fills (``field_name``); None for JSON and Parquet, whose names are the
    fields. Unreadable when two columns would fill one field."""
    if rows.format not in ("csv", "tsv"):
        return None
    fields = [field_name(column) for column in rows.names]
    twice = next((n for n in fields if fields.count(n) > 1), None)
    if twice:
        raise Unreadable(f"Two columns are the field {twice}: name them apart")
    return dict(zip(rows.names, fields))


def _batch(rows: Rows | ParquetRows, columns: dict[str, str] | None, fields: dict[str, dict[str, Any]],
           size: int) -> list[tuple[str, Row | str]]:
    """The next ``size`` rows of the file as the table's rows, each ``(where, row)``: a CSV's columns as their fields,
    each cell of its field's type and an empty one no value; a Parquet row's id, or a JSON row's that is a number, as
    text; or why it does not fit (a text). None at the end. Blocking."""
    out = []
    for where, row in rows.batch(size):
        if isinstance(row, dict) and "id" in row and (
                rows.format == "parquet" or type(row["id"]) in (int, float)):  # not a bool
            row["id"] = str(row["id"])
        if columns is not None and isinstance(row, dict):
            try:
                row = {columns[c]: (cell if columns[c] == "id" else cells.read(cell, fields.get(columns[c]), rows.number))
                       for c, cell in row.items() if cell != ""}
            except ValueError as e:
                row = str(e)
        out.append((where, row))
    return out


class Imports:
    """The imports of files of rows into the /db tables of ``tables``: the "import" kind of task on ``tasks``, their
    files kept in ``folder`` (DATA_DIR/imports) while they run, each at most ``max_bytes`` (MAX_FILE_BYTES)."""

    def __init__(self, tables: TableStore, tasks: TaskRunner, folder: Path, max_bytes: int):
        self.tables = tables
        self.tasks = tasks
        self.folder = Path(folder)
        self.max_bytes = max_bytes
        # A vector field's embeddings are the data's, at the import's priority (low), not traced (models/events.py).
        tasks.add(Kind(KIND, run=self._run, concurrency=CONCURRENCY, finished=self._ended, on_interrupt="resume",
                       keep_s=KEEP_DAYS * 86400, event="import.finished", source="data"))

    def _path(self, task_id: str) -> Path:
        return self.folder / task_id

    async def submit(self, workspace: str, table: str, format: str, body: AsyncIterator[bytes],
                     length: int | None = None) -> dict[str, Any]:
        """Keep the file ``body`` yields and queue its import into ``workspace``/``table``: the task. ``length``, the
        size the request says, past ``max_bytes`` is refused before a byte is read (TooLarge), as a longer body is
        when it gets there. Nothing is kept of a file whose import is not queued."""
        if format not in FORMATS:
            raise Refused(f"Say the file's format: one of {', '.join(FORMATS)}")
        await self.tables.check_writable(workspace, table)
        if length is not None and length > self.max_bytes:
            raise TooLarge(f"The file is larger than MAX_FILE_BYTES ({self.max_bytes} bytes): {length} bytes")
        task_id = uuid.uuid4().hex[:16]
        size = await self._receive(task_id, body)
        try:
            return await self.tasks.submit(KIND, id=task_id, ref=f"{workspace}/{table}",
                                           params={"workspace": workspace, "table": table, "format": format,
                                                   "bytes": size}, priority="low", **ON_BUSY)
        except BaseException:
            await asyncio.to_thread(self._path(task_id).unlink, missing_ok=True)
            raise

    async def _receive(self, task_id: str, body: AsyncIterator[bytes]) -> int:
        """Write the body to the task's file as it arrives, off the event loop; its size."""
        await asyncio.to_thread(self.folder.mkdir, parents=True, exist_ok=True)
        partial = self.folder / f".{task_id}"
        out = await asyncio.to_thread(open, partial, "wb")
        return await receive(body, out, partial, self.max_bytes,
                             f"The file is larger than MAX_FILE_BYTES ({self.max_bytes} bytes)", final=self._path(task_id))

    # ------------------------------------------------------------------ a run
    async def _run(self, task: dict[str, Any]) -> dict[str, Any]:
        params, state = task["params"], task.get("state") or {}
        workspace, table = params["workspace"], params["table"]
        path = self._path(task["id"])
        if not await asyncio.to_thread(path.is_file):
            raise TaskFailed("The file to import is gone (deleted from DATA_DIR/imports)", retry=False)
        done = state.get("done", 0)
        counts = {k: state.get(k, 0) for k in ("written", "skipped")}
        # Once a batch is written the table is there; gone after, it was dropped to stop the import, which would
        # otherwise make it again with the next batch.
        made = bool(counts["written"])
        errors: list[str] = state.get("errors", [])
        await self.tables.check_writable(workspace, table)
        schema = await self.tables.schema(workspace, table, 0)
        fields = {f["name"]: f for f in schema["fields"]}
        started_ms = int(task["created"] * 1000)
        salt = int(hashlib.sha256(task["id"].encode()).hexdigest()[:9], 16)
        reader = await asyncio.to_thread(_reader, path, params["format"], self.max_bytes)
        try:
            columns = _columns(reader)
            await asyncio.to_thread(reader.skip, done)
            while batch := await asyncio.to_thread(_batch, reader, columns, fields, BATCH):
                if made and not await self._there(workspace, table):
                    raise TaskFailed(f"{workspace}/{table} was dropped while it was imported ({counts['written']} rows "
                                     "written before)", retry=False)
                rows = []
                for n, (where, row) in enumerate(batch, done):
                    if isinstance(row, str):
                        counts["skipped"] += 1
                        _note(errors, f"{where}: {row}")
                    else:
                        rows.append((where, {"id": row_id(started_ms, salt, n), **row} if "id" not in row else row))
                refused = await self.tasks.stoppable(task, self._put(workspace, table, rows))
                counts["written"] += len(rows) - len(refused)
                made = made or bool(counts["written"])
                counts["skipped"] += len(refused)
                for line in refused:
                    _note(errors, line)
                done += len(batch)
                await self.tasks.checkpoint(task["id"], {"done": done, **counts, "errors": errors}, reader.fraction(),
                                            f"{counts['written']} rows written, {counts['skipped']} skipped",
                                            progressed=True)
        except ServiceError as e:
            written = f"{e} ({counts['written']} rows written before)"
            raise TaskFailed(written, retry=isinstance(e, (Unavailable, Conflict))) from None
        finally:
            await asyncio.to_thread(reader.close)
        return {**counts, "errors": errors}

    async def _there(self, workspace: str, table: str) -> bool:
        try:
            return await self.tables.table_there(workspace, table)
        except NotFound:  # the workspace went
            return False

    async def _put(self, workspace: str, table: str, rows: list[tuple[str, Row]]) -> list[str]:
        """Write the rows that fit: what each of the others is refused with, by where it is in the file."""
        if not rows:
            return []
        refused = await self.tables.put_fitting(workspace, table, [row for _, row in rows])
        return [f"{rows[i][0]}: {why}" for i, why in refused]

    # ------------------------------------------------------------------ files
    async def _ended(self, task: dict[str, Any]) -> None:
        """An import ended: its file goes."""
        await asyncio.to_thread(self._path(task["id"]).unlink, missing_ok=True)

    async def prune(self) -> int:
        """Delete the files of imports that ended or are no longer there (deleted, or ended while the service was
        stopping), and partial uploads older than PARTIAL_S; how many. A file with no task is left UNQUEUED_S, as one
        just received waits for its task. Hourly, in api/app.py's lifespan."""
        names = await asyncio.to_thread(lambda: os.listdir(self.folder) if self.folder.is_dir() else [])
        deleted = 0
        for name in names:
            path = self.folder / name
            if name.startswith("."):
                stale = await asyncio.to_thread(_older, path, PARTIAL_S)
            else:
                task = await self.tasks.lookup(name)
                stale = task["status"] in FINISHED if task else await asyncio.to_thread(_older, path, UNQUEUED_S)
            if stale:
                await asyncio.to_thread(path.unlink, missing_ok=True)
                deleted += 1
        return deleted


def _older(path: Path, seconds: float) -> bool:
    """Whether the file was last written more than ``seconds`` ago (False once it is gone)."""
    with contextlib.suppress(FileNotFoundError):
        return time.time() - path.stat().st_mtime > seconds
    return False


def _note(errors: list[str], error: str) -> None:
    if len(errors) < MAX_ERRORS:
        errors.append(error[:500])
