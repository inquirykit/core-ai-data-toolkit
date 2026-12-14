"""
A /db table's rows in a Parquet file, both ways: ``ParquetRows`` reads a file
an import is given (imports.py) as core/datafiles.py's ``Rows`` reads a text
one, and ``write`` makes the file an export sends (exports.py).

Each is done by DuckDB in a database of its own, in memory, held to the folder
of its file, never by the service's: nothing of the file reaches the service's
database but the rows the import writes, as any write writes them.

Read, a column's values are taken as its type gives them, as a JSON row's are:
a number, a boolean or a text as one; a list or a struct (or a map) as a JSON
list or object; a column of JSON (Parquet's JSON type) as the JSON it holds; a
date or a time as its ISO text (a time with a zone in UTC); a decimal as a
number, an interval as its seconds, a UUID as its text, and binary as its text
when it is UTF-8 (a row whose is not does not fit). A null is no value. The
rows are read by their place in the file a batch at a time, so a large file
takes little memory and a resumed import goes on at its row at once.

Written, the declared fields are typed by the schema (a list, an object or an
``any`` field as JSON), and each other field by the values the rows hold: one
type for all of them, else JSON. So an export imports back as the same rows, as
JSON Lines does, but that an undeclared field holding both whole numbers and
fractions (a DOUBLE column) has its whole numbers back as 2.0.
"""

import datetime
import decimal
import json
import uuid
from pathlib import Path
from typing import Any

import duckdb

from core.datafiles import Unreadable
from core.errors import Refused

# A Parquet file's media type (IANA).
MEDIA_TYPE = "application/vnd.apache.parquet"
# What a reading or writing database may hold in memory: a batch of rows, or a row group, not the file. One thread,
# so the rows keep the file's order (and the export's, by id) without DuckDB holding them back to order them.
MEMORY_LIMIT = "256MB"
THREADS = 1
# A written row group's size at most, whatever its rows hold: past the memory limit, a group of rows of long texts
# would not be written at all.
ROW_GROUP = "32MB"
# A declared field's column, by its type; a list field's is JSON.
DECLARED = {"string": "VARCHAR", "integer": "BIGINT", "number": "DOUBLE", "boolean": "BOOLEAN", "ref": "VARCHAR"}
INT64 = 2 ** 63

Row = dict[str, Any]


def _database(folder: Path) -> duckdb.DuckDBPyConnection:
    """A database in memory that reads and writes files in ``folder`` only, its times in UTC."""
    con = duckdb.connect(":memory:", config={"memory_limit": MEMORY_LIMIT, "threads": THREADS})
    try:
        con.execute("SET TimeZone = 'UTC'")
        con.execute("SET allowed_directories = $d", {"d": [str(folder.resolve()) + "/"]})
        con.execute("SET enable_external_access = false")
    except BaseException:
        con.close()
        raise
    return con


def plain(value: Any) -> Any:
    """A value DuckDB read as one a JSON row holds (the module's docstring). ValueError for binary that is not
    text."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (list, tuple)):
        return [plain(v) for v in value]
    if isinstance(value, dict):
        return {str(k): plain(v) for k, v in value.items()}
    if isinstance(value, decimal.Decimal):
        return float(value)
    if isinstance(value, (datetime.datetime, datetime.date, datetime.time)):
        return value.isoformat()
    if isinstance(value, datetime.timedelta):
        return value.total_seconds()
    if isinstance(value, (bytes, bytearray, memoryview)):
        try:
            return bytes(value).decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("binary that is not UTF-8 text") from None
    if isinstance(value, uuid.UUID):
        return str(value)
    return str(value)


def _said(error: Exception, path: Path) -> str:
    """What DuckDB said, its first line, without the path of the file on the service's disk."""
    return str(error).splitlines()[0].replace(str(path), path.name)[:300]


class ParquetRows:
    """A Parquet file's rows, as ``Rows`` reads a text file's (core/datafiles.py): ``names``, its columns; ``batch``,
    the next rows, each ``(where, row)``, the row a dict of its columns that hold a value, or why it does not fit (a
    text); ``skip``, ``fraction`` and ``close``. Unreadable for a file DuckDB cannot read as Parquet. Blocking."""

    format = "parquet"

    def __init__(self, path: str | Path, max_rows: int | None = None):
        self.path = path = Path(path)
        self.source = {"p": str(path)}
        self.con = _database(path.parent)
        try:
            described = self.con.execute("DESCRIBE SELECT * FROM read_parquet($p)", self.source).fetchall()
            self.total = max(1, (self.con.execute("SELECT count(*) FROM read_parquet($p)", self.source).fetchone() or (0,))[0])
        except duckdb.Error as e:
            self.con.close()
            raise Unreadable(f"The file cannot be read as Parquet: {_said(e, path)}") from None
        if max_rows is not None and self.total > max_rows:
            self.con.close()
            raise Unreadable(f"The file holds {self.total} rows, more than {max_rows}, which a text file within "
                             f"MAX_FILE_BYTES could")
        self.names = [name for name, *_ in described]
        self.json = {name for name, kind, *_ in described if kind == "JSON"}
        self.at = 0

    def batch(self, size: int) -> list[tuple[str, Row | str]]:
        """The next ``size`` rows at most, by their place in the file; none at the end."""
        try:
            # A range, not an ORDER BY ... LIMIT, whose sort would hold the batch in DuckDB's memory too.
            records = self.con.execute(
                "SELECT * EXCLUDE (file_row_number) FROM read_parquet($p, file_row_number = true) "
                "WHERE file_row_number >= $at AND file_row_number < $at + $n",
                {**self.source, "at": self.at, "n": size}).fetchall()
        except duckdb.Error as e:
            raise Unreadable(f"The Parquet file cannot be read after row {self.at}: {_said(e, self.path)}") from None
        out: list[tuple[str, Row | str]] = []
        for n, record in enumerate(records, self.at + 1):
            try:
                row = {name: json.loads(value) if name in self.json else plain(value)
                       for name, value in zip(self.names, record) if value is not None}
            except ValueError as e:
                out.append((f"row {n}", str(e)))
                continue
            out.append((f"row {n}", row))
        self.at += len(records)
        return out

    def skip(self, n: int) -> None:
        """Pass the first ``n`` rows: those a resumed import has done."""
        self.at += n

    def fraction(self) -> float:
        return min(1.0, self.at / self.total)

    def close(self) -> None:
        self.con.close()


def _kind(value: Any) -> str:
    """The column a value of an undeclared field fits: BOOLEAN, BIGINT, DOUBLE, VARCHAR, or JSON for any other."""
    if isinstance(value, bool):
        return "BOOLEAN"
    if isinstance(value, int):
        return "BIGINT" if -INT64 <= value < INT64 else "JSON"
    if isinstance(value, float):
        return "DOUBLE"
    return "VARCHAR" if isinstance(value, str) else "JSON"


def kinds(seen: dict[str, str], rows: list[Row]) -> None:
    """Add the rows' fields to ``seen``, each the column all its values fit so far: one type, a whole number and a
    number DOUBLE, else JSON."""
    for row in rows:
        for name, value in row.items():
            if value is None:
                continue
            kind, was = _kind(value), seen.get(name)
            if was is None or was == kind:
                seen[name] = kind
            else:
                seen[name] = "DOUBLE" if {was, kind} == {"BIGINT", "DOUBLE"} else "JSON"


def columns(fields: list[dict[str, Any]], seen: dict[str, str]) -> dict[str, str]:
    """A file's columns and their types: the id, the declared ``fields`` by their types (a list, an object or an
    ``any`` field JSON; not the vector field), then the other fields the rows hold (``seen``), by name, as a CSV
    export's."""
    out = {"id": "VARCHAR"}
    for field in fields:
        if field["type"] == "vector":  # rows are read without it
            continue
        out[field["name"]] = "JSON" if field.get("list") else DECLARED.get(field["type"], "JSON")
    for name in sorted(seen):
        out.setdefault(name, seen[name])
    # DuckDB's names are one whatever their case: Name and name would be one column.
    folded: dict[str, str] = {}
    for name in out:
        if (other := folded.setdefault(name.casefold(), name)) != name:
            raise Refused(f"The fields {other!r} and {name!r} differ only in case, which a Parquet file's columns "
                          f"cannot: export as JSON Lines")
    return out


def write(lines: Path, types: dict[str, str], out: Path) -> None:
    """Write ``lines``, a JSON Lines file of rows, as the Parquet file ``out`` of the columns ``types``; both in one
    folder. Blocking."""
    con = _database(out.parent)
    try:
        # Else DuckDB would ignore the row groups' size (the one thread keeps the rows' order).
        con.execute("SET preserve_insertion_order = false")
        con.sql("SELECT * FROM read_json($p, format = 'newline_delimited', columns = $c)",
                params={"p": str(lines), "c": types}).write_parquet(str(out), row_group_size_bytes=ROW_GROUP)
    finally:
        con.close()
