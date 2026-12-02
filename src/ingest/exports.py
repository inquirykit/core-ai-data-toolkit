"""
A /db table's rows as a file to save, a page at a time: CSV, JSON Lines or
Parquet, each of which imports.py reads back.

Imported into a table of the same schema, an export is the same rows again
(cells.py writes each CSV cell as the import reads it back), but for:

- its vectors, which neither format holds: those made by a field's model are
  made again as the rows are written, those given are gone;
- in a CSV, an empty text and a null, which are both an empty cell, which is no
  value (so a row whose required field held "" is skipped);
- in a CSV, a field whose name the import makes another (imports.py's
  field_name): only a name of ASCII letters, digits and _ that starts with a
  letter, does not end with _ and is at most 120 characters comes back as it
  is. Any other is renamed: what is not an ASCII letter, a digit or _ becomes
  _, an _ at either end goes, one starting with a digit (or left empty) gets
  f_ before it, and it is cut to 120 characters (First Name is First_Name, x_
  and _x are x, 2024 is f_2024, é is f_). An export with two names that
  become one (x and x_, a b and a_b, a and " a") is not imported at all: the
  import refuses a file two of whose columns are one field.

JSON Lines brings every row back as it was, but for its vector, and Parquet
too, but for what parquet.py says. A Parquet file cannot be written as its rows
are read: the rows are written to a JSON Lines file first, made a Parquet file
once they all are, in a folder of their own in the system's temporary folder,
and only then is the answer started, so a file that cannot be made is an error,
not a cut download. The folder is deleted as the file is opened, before it is
sent: the open file is read to its end, and nothing is left if it never is.
Cells are written as they are: one that looks like a spreadsheet's formula
(=SUM(A1)) is that text, which a spreadsheet opening the file may run.
"""

import asyncio
import csv
import io
import json
import shutil
import tempfile
from pathlib import Path
from typing import Any, Literal
from collections.abc import AsyncIterator

from core.errors import NotFound
from db.tables import Filters, TableStore

from . import cells, parquet

# Rows read for each part of the file sent.
PAGE = 1000
# Bytes of a Parquet file sent at a time.
CHUNK = 1 << 20


def _csv(lines: list[list[str]]) -> str:
    out = io.StringIO()
    csv.writer(out).writerows(lines)
    return out.getvalue()


def _text(page: list[dict], columns: list[str], fields: dict[str, dict]) -> str:
    """A page of rows as the file's text: a CSV line of ``columns`` a row (cells.py writes each cell), or a JSON line a
    row when there are no columns. Blocking: a page of large cells takes seconds, so it runs on a thread."""
    if columns:
        return _csv([[cells.written(row.get(c), fields.get(c)) for c in columns] for row in page])
    return "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in page)


def _append(path: Path, page: list[dict], seen: dict[str, str]) -> None:
    """Add a page of rows to the JSON Lines file at ``path``, and their fields' types to ``seen`` (parquet.kinds).
    Blocking."""
    parquet.kinds(seen, page)
    with open(path, "a", encoding="utf-8") as f:
        f.write(_text(page, [], {}))


async def _parquet(tables: TableStore, workspace: str, table: str,
                   pages: AsyncIterator[list[dict[str, Any]]]) -> AsyncIterator[bytes]:
    """The Parquet file of the rows ``pages`` gives, made whole before this returns (Refused for fields Parquet
    cannot hold apart), then sent a chunk at a time from the open file, whose folder is already gone."""
    schema = await tables.schema(workspace, table, 0)
    folder = Path(await asyncio.to_thread(tempfile.mkdtemp, prefix="export-"))
    try:
        lines, out, seen = folder / "rows.jsonl", folder / "rows.parquet", {}
        await asyncio.to_thread(lines.touch)
        async for page in pages:
            await asyncio.to_thread(_append, lines, page, seen)
        await asyncio.to_thread(parquet.write, lines, parquet.columns(schema["fields"], seen), out)
        f = await asyncio.to_thread(open, out, "rb")
    finally:
        await asyncio.to_thread(shutil.rmtree, folder, ignore_errors=True)

    async def sent() -> AsyncIterator[bytes]:
        try:
            while chunk := await asyncio.to_thread(f.read, CHUNK):
                yield chunk
        finally:
            await asyncio.to_thread(f.close)

    return sent()


async def exported(tables: TableStore, workspace: str, table: str, format: Literal["csv", "jsonl", "parquet"],
                   filters: Filters, search: str | None) -> AsyncIterator[str | bytes]:
    """The file of the rows ``filters`` and ``search`` select, by id, as it is to be sent: CSV (a header of id, the
    declared fields, then the others by name), JSON Lines, or Parquet (its columns in the CSV's order). The first page
    is read before this returns, and a Parquet file made whole, so a bad filter or a file that cannot be made is
    refused before any of it is sent; NotFound for a table that is not there."""
    if not await tables.table_there(workspace, table):
        raise NotFound(f"No table {workspace}/{table}")
    first = await tables.page_after(workspace, table, filters, search, None, PAGE)

    async def pages() -> AsyncIterator[list[dict[str, Any]]]:
        page = first
        while page:
            yield page
            if len(page) < PAGE:
                break
            page = await tables.page_after(workspace, table, filters, search, page[-1]["id"], PAGE)

    if format == "parquet":
        return await _parquet(tables, workspace, table, pages())

    columns: list[str] = []
    fields: dict[str, dict] = {}
    if format == "csv":
        schema = await tables.schema(workspace, table, 0)
        vector = next((f["name"] for f in schema["fields"] if f["type"] == "vector"), None)
        declared = [f["name"] for f in schema["fields"] if f["name"] != vector]
        columns = ["id", *declared, *await tables.undeclared(workspace, table, filters, search)]
        # Each column's field, by which its cells are written; the id is a text the import takes as it is.
        fields.update({"id": {"name": "id", "type": "string"}, **{f["name"]: f for f in schema["fields"]}})

    async def lines() -> AsyncIterator[str]:
        if columns:
            yield _csv([columns])
        async for page in pages():
            yield await asyncio.to_thread(_text, page, columns, fields)

    return lines()
