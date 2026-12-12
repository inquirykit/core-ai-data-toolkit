"""POST /db/{workspace}/{table}/_import: a file of rows (CSV, TSV, JSON Lines, a JSON array, Parquet) imported by a
task, a batch at a time, the rows that do not fit skipped and counted; and an import resumed writes no row twice."""

import asyncio
import json
import os
import re
import time
from pathlib import Path

import duckdb
import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants
from api import app as app_module
from core.config import Config
from db.tables import TableStore
from ingest import imports as imports_module
from ingest.imports import Imports, field_name, row_id
from .waits import until

ADMIN = {"X-API-Key": "admin-key"}


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        assert c.post("/db", json={"name": "inn"}).status_code == 201
        schema = {"fields": [{"name": "n", "type": "integer"}, {"name": "price", "type": "number"},
                             {"name": "ok", "type": "boolean"}, {"name": "tags", "type": "string", "list": True},
                             {"name": "code", "type": "string", "unique": True}]}
        assert c.put("/db/inn/goods/_schema", json=schema).status_code == 200
        yield c


def imported(client, table, body, query="", content_type="text/csv", status="succeeded"):
    """Import ``body`` into inn/``table`` and wait for its task to end: the task."""
    r = client.post(f"/db/inn/{table}/_import{query}", content=body, headers={"Content-Type": content_type})
    assert r.status_code == 202, r.text
    task_id = r.json()["id"]
    assert r.json()["kind"] == "import" and r.json()["ref"] == f"inn/{table}"

    def ended():
        tasks = client.get(f"/queue?kind=import&ref=inn/{table}").json()["tasks"]
        task = next(t for t in tasks if t["id"] == task_id)
        return task if task["status"] not in ("queued", "running") else None

    task = until(ended, what=f"the import {task_id} to end")
    assert task["status"] == status, task["error"]
    return task


def rows(client, table, query=""):
    return client.get(f"/db/inn/{table}?_limit=1000{query}").json()["rows"]


def parquet(path: Path, select: str) -> Path:
    """The Parquet file ``path`` of the rows ``select`` gives, as DuckDB writes one."""
    con = duckdb.connect(":memory:")
    try:
        con.sql(select).write_parquet(str(path))
    finally:
        con.close()
    return path


def test_a_csv_is_read_as_the_declared_types_and_the_rows_that_do_not_fit_are_skipped(client):
    csv = ("n,price,ok,tags,code,Other Name,zip\n"
           "1,2.5,yes,\"[\"\"a\"\"]\",A,3,02134\n"
           "x,1,true,[],B,,\n"            # n is no integer
           "3,,0,,C,true,\n"
           "4,4,maybe,,D,,\n"             # ok is no boolean
           "5,5,1,,A,,\n"                 # code A is taken
           "\n"
           "6,6,false,,F,,,extra\n")      # more cells than the header
    task = imported(client, "goods", csv.encode())
    result = task["result"]
    assert (result["written"], result["skipped"]) == (2, 4)
    assert [e.split(":")[0] for e in result["errors"]] == ["line 3", "line 5", "line 8", "line 6"]
    assert "n: 'x' is not integer" in result["errors"][0] and "code" in result["errors"][3]
    got = rows(client, "goods")
    assert [r["n"] for r in got] == [1, 3]
    # Undeclared: a number as a number (so ?Other_Name=3 finds it), a code with a leading 0 as text.
    assert got[0] == {"id": got[0]["id"], "n": 1, "price": 2.5, "ok": True, "tags": ["a"], "code": "A",
                      "Other_Name": 3, "zip": "02134"}
    assert got[1] == {"id": got[1]["id"], "n": 3, "ok": False, "code": "C", "Other_Name": True}
    assert re.fullmatch(r"[0-9a-f]{12}7[0-9a-f]{19}", got[0]["id"]) and got[0]["id"] < got[1]["id"]
    assert [r["n"] for r in rows(client, "goods", "&Other_Name=3")] == [1]


def test_json_lines_and_a_json_array_and_ids_replace(client):
    lines = b'{"id": "a", "n": 1}\n\n{"id": "b", "n": 2, "deep": {"x": [1]}}\nnot json\n[1]\n'
    task = imported(client, "j", lines, content_type="application/jsonl")
    assert (task["result"]["written"], task["result"]["skipped"]) == (2, 2)
    array = json.dumps([{"id": "a", "n": 10}, {"n": 3}]).encode()
    assert imported(client, "j", array, "?_format=json")["result"]["written"] == 2
    # A JSON file of an object a line is JSON Lines, as a data file's summary and the trainers read it.
    assert imported(client, "j", b'{"id": "c", "n": 4}\n', "?_format=json")["result"]["written"] == 1
    got = {r.get("id"): r for r in rows(client, "j")}
    assert got["a"] == {"id": "a", "n": 10} and got["b"]["deep"] == {"x": [1]} and got["c"] == {"id": "c", "n": 4}
    assert len(got) == 4


def test_a_number_for_an_id_is_its_text_in_json_as_in_parquet(client):
    task = imported(client, "numid", b'{"id": 5, "a": 1}\n{"id": "6", "a": 2}\n{"id": true, "a": 3}\n',
                    content_type="application/jsonl")
    assert (task["result"]["written"], task["result"]["skipped"]) == (2, 1)
    assert {r["id"]: r["a"] for r in rows(client, "numid")} == {"5": 1, "6": 2}


def test_only_a_csv_column_named_id_is_the_rows_id(client):
    """As in JSON: an ID column (a field of a table exported, a customer's number) is a field like any other."""
    task = imported(client, "upper", "\ufeffid,ID,First Name\nr1,7,Ann\n".encode())
    assert task["result"]["written"] == 1
    assert rows(client, "upper") == [{"id": "r1", "ID": 7, "First_Name": "Ann"}]


def test_a_tsv_and_a_new_table(client):
    task = imported(client, "fresh", b"id\tword\nw1\thello world\n", "?_format=tsv")
    assert task["result"]["written"] == 1
    assert rows(client, "fresh") == [{"id": "w1", "word": "hello world"}]


def test_a_csv_split_by_semicolons_and_one_of_a_column(client):
    task = imported(client, "goods", b"n;price;code\n7;1.5;S1\n8;2;S2\n")
    assert task["result"]["written"] == 2
    assert {r["code"]: r["price"] for r in rows(client, "goods", "&code=S1")} == {"S1": 1.5}
    # A ";" file whose numbers are written with a decimal comma, as its locales save one: a number field's 1,5 is 1.5,
    # as a data file's summary and AutoGluon read it; an integer's 1,0 is no integer.
    assert imported(client, "goods", b"n;price;code\n9;1,5;S3\n")["result"]["written"] == 1
    assert {r["code"]: r["price"] for r in rows(client, "goods", "&code=S3")} == {"S3": 1.5}
    assert imported(client, "goods", b"n;price;code\n1,0;2,5;S4\n")["result"]["skipped"] == 1
    # Undeclared: written so, a number too; with thousands separators, text, since nothing says what its dots mean.
    imported(client, "sums", b"city;sum\noslo;-12,25\nrome;1.234,5\nlima;3,5\n")
    assert {r["city"]: r["sum"] for r in rows(client, "sums")} == {"oslo": -12.25, "rome": "1.234,5", "lima": 3.5}
    said = b"note\n" + b"".join(b"He said no; she said yes %d\n" % i for i in range(40))
    assert imported(client, "notes", said)["result"]["written"] == 40
    # A header split only by ";", the lines' commas making the sniffer guess ",".
    quoted = b"id;text\n" + b"".join(b"%d;she said, 'hi', then left\n" % i for i in range(20))
    assert imported(client, "said", quoted)["result"]["written"] == 20


def test_a_parquet_file_is_read_by_its_columns_types(client, tmp_path):
    schema = {"fields": [{"name": "n", "type": "integer"}, {"name": "price", "type": "number"},
                         {"name": "tags", "type": "string", "list": True}]}
    assert client.put("/db/inn/pq/_schema", json=schema).status_code == 200
    body = parquet(tmp_path / "rows.parquet", """
        SELECT * FROM (VALUES
          (1, 7, 1.5::DECIMAL(4, 2), ['a', 'b'], {'k': [1]}, DATE '2024-01-02', '{"j": 1}'::JSON, 'hi'::BLOB, NULL),
          (2, NULL, 2.0::DECIMAL(4, 2), [], NULL, NULL, NULL, 'ok'::BLOB, NULL),
          (3, 9, 3.0::DECIMAL(4, 2), ['c'], NULL, NULL, NULL, '\\xFF'::BLOB, 'x')
        ) t(id, n, price, tags, deep, day, j, raw, note)""").read_bytes()
    # Its format from the Content-Type; a null is no value, a struct an object, a JSON column the JSON it holds, a
    # date its ISO text, binary its text, and an id that is a number its text.
    task = imported(client, "pq", body, content_type="application/vnd.apache.parquet")
    assert (task["result"]["written"], task["result"]["skipped"]) == (2, 1)
    assert task["result"]["errors"] == ["row 3: binary that is not UTF-8 text"]
    assert {r["id"]: r for r in rows(client, "pq")} == {
        "1": {"id": "1", "n": 7, "price": 1.5, "tags": ["a", "b"], "deep": {"k": [1]}, "day": "2024-01-02",
              "j": {"j": 1}, "raw": "hi"},
        "2": {"id": "2", "price": 2.0, "tags": [], "raw": "ok"},
    }


@pytest.mark.parametrize("body,fmt,error", [
    (b'[{"n": 1}, oops]', "json", "cannot be read"),
    (b"id,n\n1,2\n", "parquet", "cannot be read as Parquet"),
    (b"a,a\n1,2\n", "csv", "Two columns"),
    ("n\n1\n".encode("utf-16"), "csv", "not UTF-8"),
])
def test_a_file_that_cannot_be_read_fails_the_import(client, body, fmt, error):
    task = imported(client, "broken", body, f"?_format={fmt}", status="failed")
    assert error in task["error"]


def test_what_cannot_be_imported_is_refused_before_the_file_is_kept(client):
    folder = app_module.app.state.imports.folder
    before = set(folder.iterdir()) if folder.exists() else set()
    assert client.post("/db/inn/goods/_import", content=b"x").status_code == 400  # no format
    assert client.post("/db/nope/goods/_import?_format=csv", content=b"n\n1\n").status_code == 404
    assert client.post("/db/inn/bad__name/_import?_format=csv", content=b"n\n1\n").status_code == 400
    assert client.post("/db/inn/goods/_import?_format=xml", content=b"n\n1\n").status_code == 422
    assert client.post("/db/inn", json={"name": "files", "bucket": True}).status_code == 201
    assert client.post("/db/inn/files/_import?_format=csv", content=b"n\n1\n").status_code == 403
    assert client.post("/db/evals/datasets/_import?_format=csv", content=b"n\n1\n").status_code in (403, 404)
    assert (set(folder.iterdir()) if folder.exists() else set()) == before


def test_past_max_file_bytes_is_refused(client, monkeypatch):
    monkeypatch.setattr(app_module.app.state.imports, "max_bytes", 10)
    r = client.post("/db/inn/goods/_import?_format=csv", content=b"n\n" + b"1\n" * 20)
    assert r.status_code == 413


def test_a_parquet_file_holds_no_more_rows_than_a_text_file_of_its_limit_could(client, monkeypatch, tmp_path):
    # 5,000 rows compress to a few hundred bytes, within 2,000 bytes, which a text file fills with 1,000 rows.
    body = parquet(tmp_path / "many.parquet", "SELECT 1 AS n FROM range(5000)").read_bytes()
    monkeypatch.setattr(app_module.app.state.imports, "max_bytes", 2000)
    assert len(body) <= 2000
    task = imported(client, "many", body, "?_format=parquet", status="failed")
    assert "more than 1000" in task["error"]


def test_a_client_key_cannot_import(client, own_db, monkeypatch):
    keys = ClientKeys(own_db)
    monkeypatch.setattr(app_module.app.state, "client_keys", keys)
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    _, token = keys._make("writer", grants=Grants(tables={"inn.goods": ["read", "write"]}))
    r = client.post("/db/inn/goods/_import?_format=csv", content=b"n\n9\n", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code in (401, 403)


def test_the_prune_leaves_a_file_just_received_whose_task_is_not_queued_yet(client):
    """An upload is renamed into place, then its task is queued: a prune in between must not take its file."""
    imports = client.app.state.imports
    imports.folder.mkdir(parents=True, exist_ok=True)
    fresh, old = imports.folder / "0123456789abcdef", imports.folder / "fedcba9876543210"
    fresh.write_bytes(b"id\n1\n")
    old.write_bytes(b"id\n1\n")
    an_hour_ago = time.time() - 3600
    os.utime(old, (an_hour_ago, an_hour_ago))
    client.portal.call(imports.prune)
    assert fresh.is_file() and not old.exists()
    fresh.unlink()


def test_field_names_and_row_ids():
    assert [field_name(c) for c in ["First Name", "2024", " a-b ", "ok_", "é", "ID"]] == \
        ["First_Name", "f_2024", "a_b", "ok", "f_", "ID"]
    a, b = row_id(1_700_000_000_000, 12345, 0), row_id(1_700_000_000_000, 12345, 1)
    assert a < b and len(a) == 32 and a[12] == "7" and a[16] in "89ab"
    assert row_id(1_700_000_000_000, 12345, 1) == b != row_id(1_700_000_000_000, 54321, 1)


# ------------------------------------------------------------------ resuming
class Tasks:
    """What an import's run asks of the queue, kept here: its checkpoints. ``fail_at``: the checkpoint that fails
    instead of being kept, as when the service stops after a batch is written and before it is noted."""

    def __init__(self, fail_at: int | None = None):
        self.fail_at, self.state, self.checkpoints = fail_at, None, 0

    def add(self, kind):
        pass

    async def stoppable(self, task, work):
        return await work

    async def checkpoint(self, id, state, fraction=None, message=None, progressed=False):
        self.checkpoints += 1
        if self.checkpoints == self.fail_at:
            raise RuntimeError("the service stopped")
        self.state = state


@pytest.mark.parametrize("format", ["csv", "parquet"])
def test_an_import_resumed_writes_no_row_twice(own_db, tmp_path, monkeypatch, format):
    monkeypatch.setattr(imports_module, "BATCH", 2)
    tables = TableStore(own_db)
    (tmp_path / "imports").mkdir()
    if format == "csv":
        (tmp_path / "imports" / "t1").write_text("word\n" + "".join(f"w{i}\n" for i in range(5)))
    else:
        parquet(tmp_path / "imports" / "t1", "SELECT 'w' || range AS word FROM range(5)")
    task = {"id": "t1", "created": 1_700_000_000.0, "params": {"workspace": "default", "table": "words",
                                                               "format": format}}

    async def scenario():
        # Stopped after its second batch was written, before it was noted: the checkpoint says one batch is done.
        first = Tasks(fail_at=2)
        with pytest.raises(RuntimeError):
            await Imports(tables, first, tmp_path / "imports", 10_000)._run(task)
        assert first.state["done"] == 2 and await tables.count("default", "words") == 4
        # Resumed from it: the second batch is written again, as the same rows.
        again = Tasks()
        result = await Imports(tables, again, tmp_path / "imports", 10_000)._run({**task, "state": first.state})
        return result, await tables.count("default", "words")

    result, count = asyncio.run(scenario())
    assert count == 5 and result == {"written": 5, "skipped": 0, "errors": []}


def test_an_import_that_meets_a_busy_model_goes_on_from_its_last_batch(own_db, tmp_path, monkeypatch):
    """A model with no room for a batch's embeddings (Unavailable) is no fault of the file: the import is tried again
    later, its file kept, and goes on from its last batch, writing no row twice."""
    from core.errors import Unavailable
    from tasks import store as store_module
    from tasks.runner import TaskRunner
    from tasks.store import TaskStore
    from tests.waits import until_async

    monkeypatch.setattr(imports_module, "BATCH", 2)
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.01)
    tables = TableStore(own_db)

    async def body():
        yield ("word\n" + "".join(f"w{i}\n" for i in range(5))).encode()

    async def scenario():
        tasks = TaskRunner(TaskStore(own_db, tables))
        imports = Imports(tables, tasks, tmp_path / "imports", 10_000)
        put, calls = tables.put_fitting, []

        async def busy_once(*args, **more):
            calls.append(1)
            if len(calls) == 2:
                raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
            return await put(*args, **more)

        tables.put_fitting = busy_once
        await tasks.start()
        task = await imports.submit("default", "busy", "csv", body())
        done = await until_async(lambda: _ended(tasks, task["id"]), 10)
        await tasks.stop()
        return done, await tables.count("default", "busy")

    done, count = asyncio.run(scenario())
    # Tried again, and its batches after gave it its retries back.
    assert done["status"] == "succeeded" and done["retried"] == 0 and count == 5


async def _ended(tasks, id):
    row = await tasks.get(id)
    return row if row["status"] not in ("queued", "running") else None


def test_a_csv_cell_longer_than_pythons_default_limit_is_read(client):
    text = "y" * 200_000
    task = imported(client, "long", f"word\n{text}\n")
    assert task["result"]["written"] == 1 and rows(client, "long")[0]["word"] == text


def test_a_table_dropped_while_it_is_imported_is_not_made_again(own_db, tmp_path, monkeypatch):
    from tasks.runner import TaskFailed

    monkeypatch.setattr(imports_module, "BATCH", 2)
    tables = TableStore(own_db)
    (tmp_path / "imports").mkdir()
    (tmp_path / "imports" / "t2").write_text("word\n" + "".join(f"w{i}\n" for i in range(5)))
    task = {"id": "t2", "created": 1_700_000_000.0, "params": {"workspace": "default", "table": "gone",
                                                               "format": "csv"}}

    async def scenario():
        imports = Imports(tables, Tasks(), tmp_path / "imports", 10_000)
        put = imports._put

        async def put_then_drop(*args):
            refused = await put(*args)
            await tables.drop_table("default", "gone")  # an admin stopping a bad import
            return refused

        imports._put = put_then_drop
        with pytest.raises(TaskFailed, match="was dropped while it was imported"):
            await imports._run(task)
        return await tables.table_there("default", "gone")

    assert asyncio.run(scenario()) is False


def test_a_line_nested_too_deeply_is_skipped_not_the_import(client):
    deep = "[" * 100_000 + "]" * 100_000
    body = f'{{"id": "ok1", "word": "fine"}}\n{{"id": "deep", "word": {deep}}}\n'
    task = imported(client, "deep", body, query="?_format=jsonl", content_type="application/jsonl")
    assert (task["result"]["written"], task["result"]["skipped"]) == (1, 1)
    assert "nested too deeply" in task["result"]["errors"][0]


def test_a_number_that_is_not_finite_is_a_rows_error(client):
    # float() reads NaN and inf, which no row holds (db/schema.py's json_problem): the row is skipped, not the import.
    schema = {"fields": [{"name": "price", "type": "number"}]}
    assert client.put("/db/inn/finite/_schema", json=schema).status_code == 200
    task = imported(client, "finite", b"id,price,u\na,NaN,1\nb,inf,2\nc,1.5,[NaN]\n")
    assert (task["result"]["written"], task["result"]["skipped"]) == (1, 2)
    assert rows(client, "finite") == [{"id": "c", "price": 1.5, "u": "[NaN]"}]
