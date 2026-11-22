"""
Importing a file of rows into a /db table: CSV (or TSV), JSON Lines, or a JSON
array of objects.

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
before it ("First Name" is First_Name). A column named id is the row's id. A
cell is text: a declared field's is read as its type (an integer, a number, a
boolean as true/false/1/0/yes/no; a list, an object or a vector as JSON); an
undeclared field's as a filter reads it (a number, true, false as such, else the
text), so ?n=3 finds the row whose CSV gave n 3. An empty cell is no value. A
JSON Lines or JSON row is an object, taken as written.

A row without an id gets one made from the task's start and the row's place in
the file: a UUIDv7, as the routes make, so the rows sort after those made
before the import, in the file's order. Made again for the same row, it is the
same: a resumed import writes no row twice. A row with an id replaces the
table's row of that id, as a bulk write does.

A row that does not fit (a cell not of its field's type, a rule, a unique
value taken, a ref to no row) is skipped and counted, the first MAX_ERRORS
kept with their line. A batch the table refuses is halved until the rows it
refuses are found, so the others are written. What stops the whole import: a
file that cannot be read (not UTF-8, a CSV without a header, JSON that is not an
array of objects), a table it may not write (a bucket, a kept table, the
service's own, past VECTOR_MAX_ROWS), or the service.

Each batch written is checkpointed (the rows of the file done, and the
counts), so an import the service stopped under resumes after its last batch.
A cancel stops it between batches: the rows written stay. Its file is deleted
once it ends (``_ended``); ``prune``, hourly, deletes those of imports that
ended or were deleted while the service was down, and uploads cut short.
"""

import asyncio
import contextlib
import csv
import hashlib
import io
import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, BinaryIO, TextIO
from collections.abc import AsyncIterator, Iterator

from core.csvfiles import dialect
from core.errors import Conflict, Forbidden, NotFound, Refused, TooLarge
from core.priorities import LOW
from db.tables import TableStore, check_name, filter_value
from models.events import RequestContext, request_context
from tasks.runner import FINISHED, Kind, TaskFailed, TaskRunner

logger = logging.getLogger(__name__)

KIND = "import"
# The formats a file may be in: a CSV, the same with tabs, a JSON object a line, or a JSON array of objects.
FORMATS = ("csv", "tsv", "jsonl", "json")
# What a file's media type says its format is.
MEDIA_TYPES = {"text/csv": "csv", "text/tab-separated-values": "tsv", "application/jsonl": "jsonl",
               "application/x-ndjson": "jsonl", "application/x-jsonlines": "jsonl", "application/json": "json"}
# Rows a write takes: one statement.
BATCH = 1000
# Rows that did not fit kept on the task, with their line: the first ones.
MAX_ERRORS = 10
# Imports running at once, each into its table (two into one table run side by side too).
CONCURRENCY = 2
# Days an ended import is kept (TaskRunner.prune deletes it then).
KEEP_DAYS = 30
# Bytes gathered from the request before each write: a thread hop per mebibyte, not per network read.
WRITE_BYTES = 1024 * 1024
# Seconds after which an upload's partial file, left by a service that stopped during it, is deleted.
PARTIAL_S = 86400.0
# What a row that does not fit is refused with; anything else stops the import.
ROW_ERRORS = (Refused, Conflict)
BOOLEANS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}
NOT_NAME = re.compile(r"[^A-Za-z0-9_]+")

Row = dict[str, Any]


class Unreadable(Exception):
    """The file cannot be read as its format: the import stops."""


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


def _cell(text: str, field: dict[str, Any] | None, decimal: str = ".") -> Any:
    """A CSV cell as its field's type (ValueError when it is not one), or as a filter reads it on an undeclared field.
    ``decimal`` is the file's decimal mark."""
    if field is None:
        try:
            return filter_value(text)
        except RecursionError:
            raise ValueError(f"{text[:100]!r} is nested too deeply") from None
    kind = field["type"]
    try:
        if field.get("list") or kind in ("object", "vector"):
            return json.loads(text)
        if kind == "integer":
            return int(text)
        if kind == "number":
            return float(text.replace(",", ".") if decimal == "," else text)
        if kind == "boolean":
            return BOOLEANS[text.strip().lower()]
    except (ValueError, KeyError, RecursionError):
        what = f"a list of {kind}" if field.get("list") else kind
        raise ValueError(f"{field['name']}: {text[:100]!r} is not {what}") from None
    return filter_value(text) if kind == "any" else text


class Reader:
    """A file of rows read a row at a time, each ``(where, row)``: the row, or why it does not fit (a text). Its
    progress is how far into the file's bytes it has read. Blocking."""

    def __init__(self, path: Path, format: str, fields: dict[str, dict[str, Any]]):
        self.raw: BinaryIO = open(path, "rb")
        self.size = max(1, os.fstat(self.raw.fileno()).st_size)
        self.text: TextIO = io.TextIOWrapper(self.raw, encoding="utf-8-sig", newline="")
        # A cell may be as long as the file (a page's text exported as CSV); Python's csv stops at 128 KiB by default.
        csv.field_size_limit(max(csv.field_size_limit(), self.size))
        if format in ("csv", "tsv"):
            # As the trainers and a data file's summary split it (core/csvfiles.py): a spreadsheet saved in many
            # locales writes ";" between fields and "1,5" in numbers.
            self.rows = self._csv(fields, *dialect(str(path), "\t" if format == "tsv" else ","))
        else:
            self.rows = {"jsonl": self._lines, "json": self._array}[format](fields)

    def batch(self, size: int) -> list[tuple[str, Row | str]]:
        """The next ``size`` rows at most; none at the end."""
        out = []
        try:
            for item in self.rows:
                out.append(item)
                if len(out) == size:
                    break
        except UnicodeDecodeError:
            raise Unreadable("The file is not UTF-8 text") from None
        except csv.Error as e:
            raise Unreadable(f"The CSV cannot be read: {e}") from None
        return out

    def skip(self, n: int) -> None:
        """Pass the first ``n`` rows: those a resumed import has done."""
        while n > 0:
            done = self.batch(min(n, BATCH))
            if not done:
                break
            n -= len(done)

    def fraction(self) -> float:
        return min(1.0, self.raw.tell() / self.size)

    def close(self) -> None:
        self.text.close()

    def _csv(self, fields: dict[str, dict[str, Any]], delimiter: str, decimal: str) -> Iterator[tuple[str, Row | str]]:
        reader = csv.reader(self.text, delimiter=delimiter)
        header = next(reader, None)
        if header is None:
            return
        names = [field_name(c) for c in header]
        twice = next((n for n in names if names.count(n) > 1), None)
        if twice:
            raise Unreadable(f"Two columns are the field {twice}: name them apart")
        for record in reader:
            where = f"line {reader.line_num}"
            if not any(record):
                continue
            if len(record) > len(names):
                yield where, f"{len(record)} cells, where the header names {len(names)}"
                continue
            try:
                yield where, {n: (cell if n == "id" else _cell(cell, fields.get(n), decimal)) for n, cell in zip(names, record)
                              if cell != ""}
            except ValueError as e:
                yield where, str(e)

    def _lines(self, fields: dict[str, dict[str, Any]]) -> Iterator[tuple[str, Row | str]]:
        for number, line in enumerate(self.text, 1):
            if not line.strip():
                continue
            try:
                row = json.loads(line)
            except ValueError as e:
                yield f"line {number}", f"not JSON: {e}"
                continue
            except RecursionError:
                yield f"line {number}", "nested too deeply"
                continue
            yield f"line {number}", row if isinstance(row, dict) else "not a JSON object"

    def _array(self, fields: dict[str, dict[str, Any]]) -> Iterator[tuple[str, Row | str]]:
        """The objects of a JSON array, decoded one at a time from a window of the file, never all of it at once."""
        decoder, text, at, ended, number = json.JSONDecoder(), "", 0, False, 0

        def more() -> bool:
            nonlocal text, at, ended
            chunk = self.text.read(1 << 16)
            text, at, ended = text[at:] + chunk, 0, not chunk
            return bool(chunk)

        def next_char() -> str:
            nonlocal at
            while True:
                while at < len(text) and text[at] in " \t\r\n":
                    at += 1
                if at < len(text) or not more():
                    return text[at] if at < len(text) else ""

        if next_char() != "[":
            raise Unreadable("The JSON is not an array of rows: it starts with " + repr(next_char() or "nothing"))
        at += 1
        if next_char() == "]":
            return
        while True:
            # raw_decode takes no space before its value.
            next_char()
            while True:
                try:
                    value, end = decoder.raw_decode(text, at)
                    break
                except RecursionError:
                    raise Unreadable(f"The JSON cannot be read after row {number}: nested too deeply") from None
                except ValueError as e:
                    if ended or not more():
                        raise Unreadable(f"The JSON cannot be read after row {number}: {e}") from None
            at, number = end, number + 1
            yield f"row {number}", value if isinstance(value, dict) else "not a JSON object"
            sign = next_char()
            if sign == "]":
                return
            if sign != ",":
                raise Unreadable(f"The JSON cannot be read after row {number}: {sign or 'the end'} where , or ] goes")
            at += 1


def _write(out: BinaryIO, parts: list[bytes]) -> None:
    out.write(b"".join(parts))


def _discard(out: BinaryIO, path: Path) -> None:
    try:
        out.close()
    finally:
        path.unlink(missing_ok=True)


class Imports:
    """The imports of files of rows into the /db tables of ``tables``: the "import" kind of task on ``tasks``, their
    files kept in ``folder`` (DATA_DIR/imports) while they run, each at most ``max_bytes`` (MAX_FILE_BYTES)."""

    def __init__(self, tables: TableStore, tasks: TaskRunner, folder: Path, max_bytes: int):
        self.tables = tables
        self.tasks = tasks
        self.folder = Path(folder)
        self.max_bytes = max_bytes
        tasks.add(Kind(KIND, run=self._run, concurrency=CONCURRENCY, finished=self._ended, on_interrupt="resume",
                       keep_s=KEEP_DAYS * 86400, event="import.finished"))

    def _path(self, task_id: str) -> Path:
        return self.folder / task_id

    async def check(self, workspace: str, table: str) -> None:
        """Refuse, before a byte is read, an import into a table it may not write: a workspace that is not there
        (NotFound), the service's own or a kept table (Forbidden), a bucket, a bad name (TableError)."""
        check_name("table", table)
        schema = await self.tables.schema(workspace, table, 0)
        if await self.tables.owner(workspace) or self.tables.keeper(table):
            raise Forbidden(f"{workspace}/{table} is kept by the service: it is not written here")
        if schema["bucket"]:
            raise Refused(f"{workspace}/{table} is a bucket: its rows are its files, uploaded to .../_files")

    async def submit(self, workspace: str, table: str, format: str, body: AsyncIterator[bytes],
                     length: int | None = None) -> dict[str, Any]:
        """Keep the file ``body`` yields and queue its import into ``workspace``/``table``: the task. ``length``, the
        size the request says, past ``max_bytes`` is refused before a byte is read (TooLarge), as a longer body is
        when it gets there. Nothing is kept of a file whose import is not queued."""
        if format not in FORMATS:
            raise Refused(f"Say the file's format: one of {', '.join(FORMATS)}")
        await self.check(workspace, table)
        if length is not None and length > self.max_bytes:
            raise TooLarge(f"The file is larger than MAX_FILE_BYTES ({self.max_bytes} bytes): {length} bytes")
        task_id = uuid.uuid4().hex[:16]
        size = await self._receive(task_id, body)
        try:
            return await self.tasks.submit(KIND, id=task_id, ref=f"{workspace}/{table}",
                                           params={"workspace": workspace, "table": table, "format": format,
                                                   "bytes": size})
        except BaseException:
            await asyncio.to_thread(self._path(task_id).unlink, missing_ok=True)
            raise

    async def _receive(self, task_id: str, body: AsyncIterator[bytes]) -> int:
        """Write the body to the task's file as it arrives, off the event loop; its size."""
        await asyncio.to_thread(self.folder.mkdir, parents=True, exist_ok=True)
        partial = self.folder / f".{task_id}"
        out = await asyncio.to_thread(open, partial, "wb")
        size, held, waiting = 0, [], 0
        try:
            async for chunk in body:
                size += len(chunk)
                if size > self.max_bytes:
                    raise TooLarge(f"The file is larger than MAX_FILE_BYTES ({self.max_bytes} bytes)")
                held.append(chunk)
                waiting += len(chunk)
                if waiting >= WRITE_BYTES:
                    await asyncio.to_thread(_write, out, held)
                    held, waiting = [], 0
            await asyncio.to_thread(_write, out, held)
            await asyncio.to_thread(out.close)
            await asyncio.to_thread(os.replace, partial, self._path(task_id))
        except BaseException:
            # Run to its end on its thread even if this request is cancelled meanwhile.
            await asyncio.to_thread(_discard, out, partial)
            raise
        return size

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
        # A vector field's embeddings, as a fill's: low priority, not traced.
        request_context.set(RequestContext(skip=True, priority=LOW, source="data"))
        try:
            await self.check(workspace, table)
            schema = await self.tables.schema(workspace, table, 0)
        except (Forbidden, NotFound, Refused) as e:
            raise TaskFailed(str(e), retry=False) from None
        fields = {f["name"]: f for f in schema["fields"]}
        started_ms = int(task["created"] * 1000)
        salt = int(hashlib.sha256(task["id"].encode()).hexdigest()[:9], 16)
        reader = await asyncio.to_thread(Reader, path, params["format"], fields)
        try:
            await asyncio.to_thread(reader.skip, done)
            while batch := await asyncio.to_thread(reader.batch, BATCH):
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
                await self.tasks.checkpoint(task["id"], {"done": done, **counts, "errors": errors})
                await self.tasks.progress(task["id"], reader.fraction(),
                                          f"{counts['written']} rows written, {counts['skipped']} skipped")
        except Unreadable as e:
            raise TaskFailed(f"{e} ({counts['written']} rows written before)", retry=False) from None
        finally:
            await asyncio.to_thread(reader.close)
        return {**counts, "errors": errors}

    async def _there(self, workspace: str, table: str) -> bool:
        try:
            return await self.tables.table_there(workspace, table)
        except NotFound:  # the workspace went
            return False

    async def _put(self, workspace: str, table: str, rows: list[tuple[str, Row]]) -> list[str]:
        """Write the rows, all at once when they fit, else halves of them down to the rows that do not: what each
        of those is refused with, by where it is in the file."""
        if not rows:
            return []
        try:
            await self.tables.bulk_put(workspace, table, [row for _, row in rows])
            return []
        except ROW_ERRORS as e:
            if len(rows) == 1:
                return [f"{rows[0][0]}: {e}"]
        half = len(rows) // 2
        return [*await self._put(workspace, table, rows[:half]), *await self._put(workspace, table, rows[half:])]

    # ------------------------------------------------------------------ files
    async def _ended(self, task: dict[str, Any]) -> None:
        """An import ended: its file goes."""
        await asyncio.to_thread(self._path(task["id"]).unlink, missing_ok=True)

    async def prune(self) -> int:
        """Delete the files of imports that ended or are no longer there (deleted, or ended while the service was
        stopping), and partial uploads older than PARTIAL_S; how many. Hourly, in api/app.py's lifespan."""
        names = await asyncio.to_thread(lambda: os.listdir(self.folder) if self.folder.is_dir() else [])
        deleted = 0
        for name in names:
            path = self.folder / name
            if name.startswith("."):
                stale = await asyncio.to_thread(_older, path, PARTIAL_S)
            else:
                task = await self.tasks.lookup(name)
                stale = task is None or task["status"] in FINISHED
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
