"""
How a data file (GLOSSARY.md) is read, decided here once for everything that reads one: an import into a /db table
(ingest/imports.py) and the jobs that read one without pandas (``records``: the classifiers' training) read its rows
with ``Rows``; a data file's summary (jobs/data.py) reads it with DuckDB as ``duckdb_source`` says, and the AutoGluon
jobs (jobs/autogluon/_common.py, in another environment) with pandas as ``pandas_read`` says. So the columns the page
shows are the columns training finds, and an import reads a file as they do. Its format is its name's ending's
(FORMATS); Parquet is read by DuckDB and pandas only.

A data file is UTF-8 text, a byte order mark before it (Excel's "CSV UTF-8" writes one) left out; one in another
encoding is refused. A CSV's first line names its columns, each name trimmed of the spaces around it; a header with
a column of no name, or two of one name, is refused, which every reader would name its own way (DuckDB "a_1" and
"column1", pandas "a.1" and "Unnamed: 1"), so DuckDB and pandas are given the names. Its delimiter and decimal mark
are guessed from its first lines: a spreadsheet saved in many locales writes ";" between fields and "," in numbers ("1,5"); left to its own
sniffer, DuckDB would split such a file on the commas. A JSON file is an array of objects, or an object a line as JSON
Lines is. A CSV's row with more cells than its header names is left out, and one cut short has its missing cells
empty; DuckDB, which cannot do both in one read, leaves out both (and a cell, past the rows it typed the columns by,
that does not fit its column's type): a summary is a guide. The standard library only, so any environment can import
it.
"""

import codecs
import csv
import io
import json
import os
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO, TextIO

from core.errors import Refused

HEAD_CHARS = 64 * 1024
DELIMITERS = ",;\t|"
_COMMA_DECIMAL = re.compile(r"-?\d+,\d+")
_DOT_DECIMAL = re.compile(r"-?\d+\.\d+")
# A data file's format by its name's ending (the pages keep the same: tests/test_vocabularies.py).
FORMATS = {".csv": "csv", ".txt": "csv", ".tsv": "tsv", ".tab": "tsv", ".jsonl": "jsonl", ".ndjson": "jsonl",
           ".json": "json", ".parquet": "parquet", ".pq": "parquet"}
# The formats Rows reads: those of text.
TEXT = ("csv", "tsv", "jsonl", "json")
# The types DuckDB gives a summary's columns: numbers, dates and text only, since it would type a yes/no column BOOLEAN
# where pandas, and so AutoGluon, reads it as text.
DUCKDB_TYPES = "['BIGINT', 'DOUBLE', 'DATE', 'TIMESTAMP', 'VARCHAR']"
# The rows ``records`` reads at a time.
BATCH = 1000
NOT_UTF8 = "The file is not UTF-8 text"

Row = dict[str, Any]


class Unreadable(Refused):
    """A data file that cannot be read as its format (400)."""


def format_of(path: str | Path) -> str | None:
    """The format a file's name says (FORMATS), or None."""
    return FORMATS.get(os.path.splitext(str(path))[1].lower())


def duckdb_source(path: str | Path) -> tuple[str, dict[str, Any]]:
    """How DuckDB reads the data file at ``path`` as the other readers do: the table function to select from (its
    path the parameter ``$p``) and the parameters it takes. Unreadable for a file of no format FORMATS names."""
    format, source = _format(path), {"p": str(path)}
    if format in ("csv", "tsv"):
        source["delim"], source["decimal"], source["names"] = _csv(path, format)
        return ("read_csv($p, delim = $delim, decimal_separator = $decimal, header = true, names = $names, "
                f"ignore_errors = true, auto_type_candidates = {DUCKDB_TYPES})"), source
    if format == "parquet":
        return "read_parquet($p)", source
    return f"read_json($p, format = '{'array' if format == 'json' else 'newline_delimited'}')", source


def pandas_read(path: str | Path) -> tuple[str, dict[str, Any]]:
    """How pandas reads the data file at ``path`` as the other readers do: the name of its function (``read_csv``,
    ``read_json``, ``read_parquet``) and the arguments it takes besides the path. Unreadable for a file of no format
    FORMATS names."""
    format = _format(path)
    if format in ("csv", "tsv"):
        delimiter, decimal, names = _csv(path, format)
        return "read_csv", {"sep": delimiter, "decimal": decimal, "encoding": "utf-8-sig", "header": 0, "names": names,
                            "on_bad_lines": "skip"}
    if format == "parquet":
        return "read_parquet", {}
    return "read_json", {"lines": format == "jsonl", "encoding": "utf-8-sig"}


def _dialect(path: str) -> tuple[str, str]:
    """(delimiter, decimal mark) of the CSV file at ``path``. A .tsv is split by tabs. Another is split by the
    sniffer's guess when that splits its header, else by the first of DELIMITERS that does, else by ","; so a file of
    one column is split by nothing its lines hold. A decimal comma only in a file split by ";", the delimiter of the
    locales whose decimal mark is the comma, when its numbers are written with one: elsewhere "1,234" may be a
    thousand. Unreadable when its first lines are not UTF-8."""
    try:
        with open(path, encoding="utf-8-sig", newline="") as f:
            head = f.read(HEAD_CHARS)
    except UnicodeDecodeError:
        raise Unreadable(NOT_UTF8) from None
    head = head[:head.rfind("\n")] or head  # whole lines only
    if format_of(path) == "tsv":
        delimiter = "\t"
    else:
        header = head.splitlines()[0] if head else ""
        splits = lambda d: len(next(csv.reader([header], delimiter=d), [])) > 1  # noqa: E731
        try:
            delimiter = csv.Sniffer().sniff(head, delimiters=DELIMITERS).delimiter
        except csv.Error:
            delimiter = ","
        if not splits(delimiter):
            delimiter = next((d for d in DELIMITERS if splits(d)), ",")
    if delimiter != ";":
        return delimiter, "."
    fields = [field.strip().strip('"') for line in head.splitlines()[1:] for field in line.split(delimiter)]
    commas = sum(1 for field in fields if _COMMA_DECIMAL.fullmatch(field))
    dots = sum(1 for field in fields if _DOT_DECIMAL.fullmatch(field))
    return delimiter, "," if commas > dots else "."


class Rows:
    """A data file's rows, read a batch at a time and never the whole file at once, each ``(where, row)``: where it is
    in the file ("line 3", "row 3") and the row, a dict of its columns, or why it does not fit (a text). A CSV's row
    is its cells as text by the columns its header names (``names``), one cut short given its missing cells empty
    (``decimal``: its decimal mark, ``number``: a cell written with it as a number); a
    row with more cells than the header names does not fit. Unreadable for a header of a column of no name, or of two
    of one name. A JSON object is taken as written, anything else in its
    place does not fit.

    ``format`` is the file's, else its name's ending says it (FORMATS). Unreadable for a file that cannot be read as
    its format, when it is opened or at the batch that finds it. Its progress is how far into the file's bytes it has
    read. Blocking."""

    def __init__(self, path: str | Path, format: str | None = None):
        path = Path(path)
        self.format = format or format_of(path)
        if self.format not in TEXT:
            raise Unreadable(f"{path.name}: give a CSV, TSV, JSON Lines or JSON file")
        self.names: list[str] = []
        self.decimal = "."
        self.raw: BinaryIO = open(path, "rb")
        try:
            self.size = max(1, os.fstat(self.raw.fileno()).st_size)
            if self.format == "json" and not _starts_array(self.raw):
                self.format = "jsonl"
            self.text: TextIO = io.TextIOWrapper(self.raw, encoding="utf-8-sig", newline="")
            if self.format in ("csv", "tsv"):
                delimiter, self.decimal = _split(path, self.format)
                # A cell may be as long as the file (a page's text exported as CSV); Python's csv stops at 128 KiB.
                csv.field_size_limit(max(csv.field_size_limit(), self.size))
                self._csv_reader = csv.reader(self.text, delimiter=delimiter)
                self.names = _names(_reading(lambda: next(self._csv_reader, None)) or [])
            self._rows = {"csv": self._csv, "tsv": self._csv, "jsonl": self._lines, "json": self._array}[self.format]()
        except BaseException:
            self.raw.close()
            raise

    def batch(self, size: int) -> list[tuple[str, Row | str]]:
        """The next ``size`` rows at most; none at the end."""
        out: list[tuple[str, Row | str]] = []

        def fill() -> None:
            for item in self._rows:
                out.append(item)
                if len(out) == size:
                    break

        _reading(fill)
        return out

    def skip(self, n: int) -> None:
        """Pass the first ``n`` rows: those a resumed reader has done."""
        while n > 0:
            done = self.batch(min(n, BATCH))
            if not done:
                break
            n -= len(done)

    def number(self, cell: str) -> float | None:
        """A CSV's cell written as a number with the file's decimal comma (digits, a comma, digits: "-12,5"), as a
        number; None for any other cell, and in a file whose decimal mark is a dot. A cell with thousands separators
        ("1.234,5") is none, since nothing guessed what its dots mean."""
        if self.decimal != "," or not _COMMA_DECIMAL.fullmatch(cell := cell.strip()):
            return None
        return float(cell.replace(",", "."))

    def fraction(self) -> float:
        return min(1.0, self.raw.tell() / self.size)

    def close(self) -> None:
        self.text.close()

    def __enter__(self) -> "Rows":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _csv(self) -> Iterator[tuple[str, Row | str]]:
        names = self.names
        for record in self._csv_reader:
            where = f"line {self._csv_reader.line_num}"
            if not any(record):
                continue
            if len(record) > len(names):
                yield where, f"{len(record)} cells, where the header names {len(names)}"
                continue
            yield where, dict(zip(names, record + [""] * (len(names) - len(record))))

    def _lines(self) -> Iterator[tuple[str, Row | str]]:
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

    def _array(self) -> Iterator[tuple[str, Row | str]]:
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


def records(path: str | Path) -> list[Row]:
    """The rows of a data file that fit (``Rows``), each a dict of its columns, a CSV's cells as text: for a job that
    reads one without pandas. Unreadable for a file it cannot read, as for a Parquet file."""
    out: list[Row] = []
    with Rows(path) as rows:
        while batch := rows.batch(BATCH):
            out += [row for _, row in batch if isinstance(row, dict)]
    return out


def _format(path: str | Path) -> str:
    """The format of the data file at ``path``: its name's ending's, a .json file of an object a line JSON Lines.
    Unreadable for none."""
    format = format_of(path)
    if format is None:
        raise Unreadable(f"{Path(path).name}: give a CSV, TSV, JSON Lines, JSON or Parquet file")
    if format == "json":
        with open(path, "rb") as raw:
            return "json" if _starts_array(raw) else "jsonl"
    return format


def _split(path: str | Path, format: str) -> tuple[str, str]:
    """(delimiter, decimal mark) of a CSV or TSV file: a TSV's are a tab and a dot, whatever its name."""
    return ("\t", ".") if format == "tsv" else _dialect(str(path))


def _csv(path: str | Path, format: str) -> tuple[str, str, list[str]]:
    """(delimiter, decimal mark, columns) of a CSV or TSV file."""
    delimiter, decimal = _split(path, format)
    with open(path, encoding="utf-8-sig", newline="") as f:
        return delimiter, decimal, _names(_reading(lambda: next(csv.reader(f, delimiter=delimiter), None)) or [])


def _names(header: list[str]) -> list[str]:
    """A CSV's columns, as its header names them, each trimmed of the spaces around it. Unreadable for a column of no
    name (a header that ends in its delimiter has one) and for two of one name."""
    names = [name.strip() for name in header]
    blank = next((n for n, name in enumerate(names, 1) if not name), None)
    if blank:
        raise Unreadable(f"Column {blank} has no name: name it or delete it")
    twice = next((name for name in names if names.count(name) > 1), None)
    if twice:
        raise Unreadable(f"Two columns are named {twice!r}: name them apart")
    return names


def _starts_array(raw: BinaryIO) -> bool:
    """Whether the JSON file ``raw`` is an array: its first character, past a byte order mark and white space, is
    "[". It is left at its start."""
    head = raw.read(HEAD_CHARS).removeprefix(codecs.BOM_UTF8).lstrip()
    raw.seek(0)
    return head[:1] == b"["


def _reading(read: Callable[[], Any]) -> Any:
    """``read()``, a file read as UTF-8 text, with what stops it said as Unreadable."""
    try:
        return read()
    except UnicodeDecodeError:
        raise Unreadable(NOT_UTF8) from None
    except csv.Error as e:
        raise Unreadable(f"The CSV cannot be read: {e}") from None
