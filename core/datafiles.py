"""
How a data file (GLOSSARY.md) written as CSV is split: its delimiter and its decimal mark, guessed from its first lines.

A data file's summary (jobs/data.py, read by DuckDB), the AutoGluon jobs (jobs/autogluon/_common.py, read by
pandas, in another environment) and the jobs that read a file without pandas (``records``: the text classifier's
training) read a file by this one guess, and an import into a /db table (ingest/imports.py) splits by its
delimiter, so the columns the page shows are the columns training finds. A spreadsheet saved in many locales writes
";" between fields and "," in numbers ("1,5"); left to its own sniffer, DuckDB would split such a file on the
commas. The standard library only, so any environment can import it.
"""

import csv
import json
import os
import re
from typing import Any

HEAD_CHARS = 64 * 1024
DELIMITERS = ",;\t|"
_COMMA_DECIMAL = re.compile(r"-?\d+,\d+")
_DOT_DECIMAL = re.compile(r"-?\d+\.\d+")


def dialect(path: str) -> tuple[str, str]:
    """(delimiter, decimal mark) of the CSV file at ``path``. A .tsv is split by tabs. Another is split by the
    sniffer's guess when that splits its header, else by the first of DELIMITERS that does, else by ","; so a file of
    one column is split by nothing its lines hold. A decimal comma only in a file split by ";", the delimiter of the
    locales whose decimal mark is the comma, when its numbers are written with one: elsewhere "1,234" may be a
    thousand."""
    with open(path, encoding="utf-8-sig", errors="replace", newline="") as f:
        head = f.read(HEAD_CHARS)
    head = head[:head.rfind("\n")] or head  # whole lines only
    if path.lower().endswith(".tsv"):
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


def records(path: str) -> list[dict[str, Any]]:
    """The rows of a CSV, TSV or text file (split by ``dialect``, as the page's summary splits it), of JSON Lines or of
    a JSON array, each a dict of its fields: for a job that reads a data file without pandas. ValueError for a file of
    another kind (Parquet)."""
    suffix = os.path.splitext(path)[1].lower()
    if suffix in (".csv", ".tsv", ".txt"):
        delimiter, _ = dialect(path)
        with open(path, encoding="utf-8", newline="") as f:
            return list(csv.DictReader(f, delimiter=delimiter))
    if suffix in (".jsonl", ".ndjson"):
        with open(path, encoding="utf-8") as f:
            return [json.loads(line) for line in f if line.strip()]
    if suffix == ".json":
        with open(path, encoding="utf-8") as f:
            text = f.read()
        try:
            data = json.loads(text)
        except ValueError:  # JSON Lines under .json, which the summary's read_json reads too
            return [json.loads(line) for line in text.splitlines() if line.strip()]
        return data if isinstance(data, list) else [data]
    raise ValueError(f"{os.path.basename(path)}: give a CSV, TSV, JSON Lines or JSON file")
