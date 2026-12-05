"""Every reader of a data file reads it alike (core/datafiles.py): the rows ``records`` gives the trainers, an import
into a /db table, and the columns and first rows of the file's summary (DuckDB), for one table of sample files; what
pandas is told for them here, and pandas itself reading them in tests/test_autogluon_real.py."""

import json
from dataclasses import dataclass, field
from typing import Any

import duckdb
import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from core.datafiles import Rows, Unreadable, duckdb_source, format_of, pandas_read, records
from jobs.train.text_classifier import read_rows
from .waits import until

WORKSPACE = "datafiles"
TEXTS = [{"text": "great", "label": "pos"}, {"text": "awful", "label": "neg"}, {"text": "fine, thanks", "label": "pos"}]


@dataclass(frozen=True)
class Sample:
    """A data file, and what every reader finds in it: its columns and rows (a CSV's cells as text), and the rows as
    an import, a summary and pandas type them when that differs; or the refusal every reader gives. ``differs``: what
    one of those three ("import", "summary", "pandas") finds where it cannot find the same (the import leaves an
    empty cell out, a summary a row cut short, pandas gives an empty cell null)."""

    name: str
    body: bytes
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    typed: list[dict[str, Any]] | None = None
    refused: str | None = None
    differs: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def found(self, reader: str) -> list[dict[str, Any]]:
        return self.differs.get(reader, self.typed or self.rows)


def _lines(rows: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


SAMPLES = [
    Sample("excel.csv", b"\xef\xbb\xbftext;label\ngreat;pos\nawful;neg\nfine, thanks;pos\n", ["text", "label"], TEXTS),
    Sample("semicolons.csv", b"text;label\ngreat;pos\nawful;neg\nfine, thanks;pos\n", ["text", "label"], TEXTS),
    Sample("tabs.tsv", b"text\tlabel\ngreat\tpos\nawful\tneg\nfine, thanks\tpos\n", ["text", "label"], TEXTS),
    Sample("sheet.tab", b"text\tlabel\ngreat\tpos\nawful\tneg\nfine, thanks\tpos\n", ["text", "label"], TEXTS),
    Sample("notes.txt", b"note\nHe said no; she said yes\nfine\n", ["note"],
           [{"note": "He said no; she said yes"}, {"note": "fine"}]),
    Sample("lines.jsonl", _lines(TEXTS), ["text", "label"], TEXTS),
    Sample("lines.json", _lines(TEXTS), ["text", "label"], TEXTS),
    Sample("array.json", json.dumps(TEXTS).encode(), ["text", "label"], TEXTS),
    Sample("utf16.csv", "text,label\nhé,pos\n".encode("utf-16"), refused="not UTF-8"),
    # A ";" file whose numbers are written with a decimal comma: numbers to an import, a summary and pandas.
    Sample("decimal.csv", b"city;price\noslo;1,5\nrome;-12,25\n", ["city", "price"],
           [{"city": "oslo", "price": "1,5"}, {"city": "rome", "price": "-12,25"}],
           typed=[{"city": "oslo", "price": 1.5}, {"city": "rome", "price": -12.25}]),
    # A row with more cells than the header names is left out; one cut short has its missing cells empty.
    Sample("long.csv", b"text,label\ngreat,pos\nawful,neg,extra\nfine,pos\n", ["text", "label"],
           [{"text": "great", "label": "pos"}, {"text": "fine", "label": "pos"}]),
    Sample("short.csv", b"text,label\ngreat,pos\nawful\nfine,pos\n", ["text", "label"],
           [{"text": "great", "label": "pos"}, {"text": "awful", "label": ""}, {"text": "fine", "label": "pos"}],
           differs={"import": [{"text": "great", "label": "pos"}, {"text": "awful"}, {"text": "fine", "label": "pos"}],
                    "summary": [{"text": "great", "label": "pos"}, {"text": "fine", "label": "pos"}],
                    "pandas": [{"text": "great", "label": "pos"}, {"text": "awful", "label": None},
                               {"text": "fine", "label": "pos"}]}),
    # A header's names trimmed; one of no name, or two of one name, refused by every reader alike.
    Sample("spaced.csv", b" text , label\ngreat,pos\n", ["text", "label"], TEXTS[:1]),
    Sample("twice.csv", b"text,text,label\ngreat,awful,pos\n", refused="Two columns are named 'text'"),
    Sample("blank.csv", b"text,,label\ngreat,x,pos\n", refused="Column 2 has no name"),
    Sample("trailing.csv", b"text,label,\ngreat,pos,\n", refused="Column 3 has no name"),
]
IDS = [s.name for s in SAMPLES]


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        assert c.post("/db", json={"name": WORKSPACE}).status_code == 201
        yield c


@pytest.mark.parametrize("sample", SAMPLES, ids=IDS)
def test_records_and_the_trainers_read_a_sample(sample, tmp_path):
    path = tmp_path / sample.name
    path.write_bytes(sample.body)
    if sample.refused:
        with pytest.raises(Unreadable, match=sample.refused):
            records(path)
        return
    assert records(path) == sample.rows
    if "text" in sample.columns and "label" in sample.columns:
        # The rows with a text and a label: a trainer skips the others.
        assert read_rows(str(path), "text", "label") == [(r["text"], r["label"]) for r in sample.rows if r["label"]]


@pytest.mark.parametrize("sample", SAMPLES, ids=IDS)
def test_an_import_reads_a_sample(sample, client):
    table = "t_" + sample.name.replace(".", "_")
    r = client.post(f"/db/{WORKSPACE}/{table}/_import?_format={format_of(sample.name)}", content=sample.body)
    assert r.status_code == 202, r.text

    def ended():
        tasks = client.get(f"/queue?kind=import&ref={WORKSPACE}/{table}").json()["tasks"]
        task = next(t for t in tasks if t["id"] == r.json()["id"])
        return task if task["status"] not in ("queued", "running") else None

    task = until(ended, what=f"the import of {sample.name} to end")
    if sample.refused:
        assert task["status"] == "failed" and sample.refused in task["error"]
        return
    assert task["status"] == "succeeded", task["error"]
    got = client.get(f"/db/{WORKSPACE}/{table}?_limit=1000").json()["rows"]
    assert [{k: v for k, v in row.items() if k != "id"} for row in got] == sample.found("import")


@pytest.mark.parametrize("sample", SAMPLES, ids=IDS)
def test_a_summary_reads_a_sample(sample, client):
    assert client.post("/jobs/data", params={"name": sample.name}, content=sample.body).status_code == 201
    r = client.get(f"/jobs/data/{sample.name}/summary")
    if sample.refused:
        assert r.status_code == 400 and sample.refused in r.json()["detail"]
        return
    assert r.status_code == 200, r.text
    assert [c["name"] for c in r.json()["columns"]] == sample.columns
    assert r.json()["head"] == sample.found("summary")


def test_a_json_array_is_read_a_window_at_a_time_across_its_edges(tmp_path):
    # Rows of several sizes, so values fall across the 64 KiB windows the reader decodes from.
    data = [{"id": f"r{i}", "text": "x" * (i % 700), "deep": {"list": list(range(i % 9))}} for i in range(3000)]
    path = tmp_path / "rows.json"
    path.write_text("[\n  " + ",\n  ".join(json.dumps(row) for row in data) + "\n]\n")
    read = []
    with Rows(path) as rows:
        while batch := rows.batch(1000):
            read += [row for _, row in batch]
    assert read == data


def test_a_resumed_reader_goes_on_after_the_rows_it_skips(tmp_path):
    path = tmp_path / "words.csv"
    path.write_text("word\n" + "".join(f"w{i}\n" for i in range(5)))
    with Rows(path) as rows:
        rows.skip(3)
        assert rows.batch(10) == [("line 5", {"word": "w3"}), ("line 6", {"word": "w4"})]
        assert rows.fraction() == 1.0


def test_pandas_is_told_how_each_format_is_read(tmp_path):
    def told(name: str, body: bytes) -> tuple[str, dict[str, Any]]:
        (tmp_path / name).write_bytes(body)
        return pandas_read(tmp_path / name)

    csv = {"encoding": "utf-8-sig", "decimal": ".", "on_bad_lines": "skip"}
    assert told("excel.csv", SAMPLES[0].body) == ("read_csv", {**csv, "sep": ";", "header": 0, "names": ["text", "label"]})
    assert told("sheet.tab", b"a\tb\n1,5\t2\n") == ("read_csv", {**csv, "sep": "\t", "header": 0, "names": ["a", "b"]})
    assert told("lines.json", _lines(TEXTS)) == ("read_json", {"lines": True, "encoding": "utf-8-sig"})
    assert told("array.json", b" \n[]") == ("read_json", {"lines": False, "encoding": "utf-8-sig"})
    assert told("rows.parquet", b"PAR1") == ("read_parquet", {})
    with pytest.raises(Unreadable, match="give a CSV, TSV, JSON Lines, JSON or Parquet file"):
        told("photo.png", b"png")


def test_a_csv_is_split_by_its_own_delimiter_and_decimal_mark(tmp_path):
    def split(name: str, text: str) -> tuple[str, str]:
        (tmp_path / name).write_text(text)
        options = pandas_read(tmp_path / name)[1]
        return options["sep"], options["decimal"]

    assert split("semi.csv", "a;b;c\n1;2,5;x\n3;4,25;y\n") == (";", ",")
    assert split("semi_dots.csv", "age;income;city\n70;41.2;oslo\n57;42.9;rome\n") == (";", ".")
    assert split("numbers.csv", "a;b\n" + "1,5;2,5\n" * 30) == (";", ",")
    assert split("comma.csv", 'a,b\n"1;2",3\n4,5\n') == (",", ".")
    assert split("one.csv", "a\n1\n2\n") == (",", ".")
    # What the sniffer may misread: a header split only by ";", a column whose lines hold ";", a TSV's commas.
    assert split("said.csv", "id;text\n" + "".join(f"{i};she said, 'hi', then left\n" for i in range(20))) == (";", ".")
    assert split("notes.csv", "note\n" + "He said no; she said yes\n" * 20) == (",", ".")
    assert split("table.tsv", "a\tb\n" + "1,234\tx, y\n" * 20) == ("\t", ".")


def test_parquet_is_read_by_the_engines_only(client):
    from core.config import Config

    path = Config.JOB_DATA_DIR / "rows.parquet"
    path.parent.mkdir(parents=True, exist_ok=True)
    duckdb.connect().execute(f"COPY (SELECT 'great' AS text, 'pos' AS label) TO '{path}'")
    assert duckdb_source(path) == ("read_parquet($p)", {"p": str(path)})
    summary = client.get("/jobs/data/rows.parquet/summary").json()
    assert [c["name"] for c in summary["columns"]] == ["text", "label"] and summary["head"] == TEXTS[:1]
    with pytest.raises(Unreadable, match="give a CSV, TSV, JSON Lines or JSON file"):
        records(path)
    with pytest.raises(Unreadable, match="give a CSV, TSV, JSON Lines or JSON file"):
        read_rows(str(path), "text", "label")

