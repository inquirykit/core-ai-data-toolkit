"""Every reader of a data file reads it alike (core/datafiles.py): the rows ``records`` gives the trainers, an import
into a /db table, and the columns and first rows of the file's summary, for one table of sample files."""

import json
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from core.datafiles import Rows, Unreadable, format_of, records
from jobs.train.text_classifier import read_rows
from .waits import until

WORKSPACE = "datafiles"
TEXTS = [{"text": "great", "label": "pos"}, {"text": "awful", "label": "neg"}, {"text": "fine, thanks", "label": "pos"}]


@dataclass(frozen=True)
class Sample:
    """A data file, and what every reader finds in it: its columns and rows (a CSV's cells as text), and the rows as
    an import and a summary type them when that differs; or the refusal every reader gives."""

    name: str
    body: bytes
    columns: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    typed: list[dict[str, Any]] | None = None
    refused: str | None = None


def _lines(rows: list[dict[str, Any]]) -> bytes:
    return "".join(json.dumps(row) + "\n" for row in rows).encode()


SAMPLES = [
    Sample("excel.csv", b"\xef\xbb\xbftext;label\ngreat;pos\nawful;neg\nfine, thanks;pos\n", ["text", "label"], TEXTS),
    Sample("semicolons.csv", b"text;label\ngreat;pos\nawful;neg\nfine, thanks;pos\n", ["text", "label"], TEXTS),
    Sample("tabs.tsv", b"text\tlabel\ngreat\tpos\nawful\tneg\nfine, thanks\tpos\n", ["text", "label"], TEXTS),
    Sample("lines.jsonl", _lines(TEXTS), ["text", "label"], TEXTS),
    Sample("lines.json", _lines(TEXTS), ["text", "label"], TEXTS),
    Sample("array.json", json.dumps(TEXTS).encode(), ["text", "label"], TEXTS),
    Sample("utf16.csv", "text,label\nhé,pos\n".encode("utf-16"), refused="not UTF-8"),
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
        assert read_rows(str(path), "text", "label") == [(r["text"], r["label"]) for r in sample.rows]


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
    assert [{k: v for k, v in row.items() if k != "id"} for row in got] == (sample.typed or sample.rows)


@pytest.mark.parametrize("sample", SAMPLES, ids=IDS)
def test_a_summary_reads_a_sample(sample, client):
    assert client.post("/jobs/data", files={"file": (sample.name, sample.body)}).status_code == 201
    r = client.get(f"/jobs/data/{sample.name}/summary")
    if sample.refused:
        assert r.status_code == 400 and sample.refused in r.json()["detail"]
        return
    assert r.status_code == 200, r.text
    assert [c["name"] for c in r.json()["columns"]] == sample.columns
    assert r.json()["head"] == (sample.typed or sample.rows)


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
