"""
A /db table's rows as a file to save, a page at a time: CSV, which imports.py reads back, or JSON Lines.
"""

import csv
import io
import json
from typing import Any, Literal
from collections.abc import AsyncIterator

from core.errors import NotFound
from db.tables import Filters, TableStore

# Rows read for each part of the file sent.
PAGE = 1000


def _cell(value: Any) -> str:
    """A value as a CSV cell: text as it is, a list or an object as its JSON, nothing (null) empty."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)


def _csv(lines: list[list[str]]) -> str:
    out = io.StringIO()
    csv.writer(out).writerows(lines)
    return out.getvalue()


async def exported(tables: TableStore, workspace: str, table: str, format: Literal["csv", "jsonl"],
                   filters: Filters, search: str | None) -> AsyncIterator[str]:
    """The text of the file of the rows ``filters`` and ``search`` select, by id, as it is to be sent: CSV (a header
    of id, the declared fields, then the others by name) or JSON Lines. The first page is read before this returns,
    so a bad filter is refused before any of the file is sent; NotFound for a table that is not there."""
    if not await tables.table_there(workspace, table):
        raise NotFound(f"No table {workspace}/{table}")
    first = await tables.page_after(workspace, table, filters, search, None, PAGE)
    columns: list[str] = []
    if format == "csv":
        schema = await tables.schema(workspace, table, 0)
        vector = next((f["name"] for f in schema["fields"] if f["type"] == "vector"), None)
        declared = [f["name"] for f in schema["fields"] if f["name"] != vector]
        columns = ["id", *declared, *await tables.undeclared(workspace, table, filters, search)]

    async def lines() -> AsyncIterator[str]:
        page = first
        if columns:
            yield _csv([columns])
        while page:
            yield (_csv([[_cell(row.get(c)) for c in columns] for row in page]) if columns else
                   "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in page))
            if len(page) < PAGE:
                break
            page = await tables.page_after(workspace, table, filters, search, page[-1]["id"], PAGE)

    return lines()
