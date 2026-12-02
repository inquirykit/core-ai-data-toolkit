"""GET /db/{workspace}/{table}/_export: every row the filters select, as CSV, JSON Lines or Parquet, read a page at a
time."""

import csv
import io
import json

import duckdb
import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants
from api import app as app_module
from ingest import exports
from core.config import Config
from .waits import until


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        assert c.post("/db", json={"name": "out"}).status_code == 201
        schema = {"fields": [{"name": "n", "type": "integer"}, {"name": "title", "type": "string"},
                             {"name": "tags", "type": "string", "list": True}]}
        assert c.put("/db/out/items/_schema", json=schema).status_code == 200
        rows = [{"id": f"r{i:03}", "n": i, "title": f"row, \"{i}\"", "tags": ["a"] if i % 2 else [],
                 **({"extra": {"deep": i}} if i == 3 else {}), **({"flag": True} if i == 4 else {})}
                for i in range(25)]
        assert c.put("/db/out/items/_bulk", json={"rows": rows}).status_code == 204
        yield c


@pytest.fixture
def small_pages(monkeypatch):
    """Pages of 4 rows, so an export of 25 reads 7."""
    monkeypatch.setattr(exports, "PAGE", 4)


def test_csv_has_every_row_by_id_with_the_declared_fields_first(client, small_pages):
    r = client.get("/db/out/items/_export")
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("text/csv")
    assert 'filename="items.csv"' in r.headers["content-disposition"]
    rows = list(csv.reader(io.StringIO(r.text)))
    assert rows[0] == ["id", "n", "tags", "title", "extra", "flag"]
    assert [row[0] for row in rows[1:]] == [f"r{i:03}" for i in range(25)]
    by_id = {row[0]: dict(zip(rows[0], row)) for row in rows[1:]}
    assert by_id["r003"] == {"id": "r003", "n": "3", "tags": '["a"]', "title": 'row, "3"', "extra": '{"deep": 3}',
                             "flag": ""}
    assert by_id["r004"]["flag"] == "true" and by_id["r004"]["tags"] == "[]"


def test_jsonl_has_the_rows_as_the_list_gives_them_filtered(client, small_pages):
    r = client.get("/db/out/items/_export?_format=jsonl&n:gte=10&n:lt=20&tags=a")
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/jsonl")
    lines = [json.loads(line) for line in r.text.splitlines()]
    assert [row["id"] for row in lines] == ["r011", "r013", "r015", "r017", "r019"]
    assert lines[0] == {"id": "r011", "n": 11, "title": 'row, "11"', "tags": ["a"]}


def parquet_rows(content: bytes, tmp_path) -> tuple[list[tuple[str, str]], list[dict]]:
    """A Parquet file's columns, each with its type, and its rows."""
    path = tmp_path / "rows.parquet"
    path.write_bytes(content)
    con = duckdb.connect(":memory:")
    try:
        columns = [(name, kind) for name, kind, *_ in con.execute("DESCRIBE SELECT * FROM read_parquet($p)",
                                                                  {"p": str(path)}).fetchall()]
        records = con.execute("SELECT * FROM read_parquet($p)", {"p": str(path)}).fetchall()
    finally:
        con.close()
    return columns, [dict(zip([name for name, _ in columns], record)) for record in records]


def test_parquet_is_typed_by_the_schema_and_by_the_values_filtered(client, small_pages, tmp_path):
    r = client.get("/db/out/items/_export?_format=parquet")
    assert r.status_code == 200 and r.headers["content-type"] == "application/vnd.apache.parquet"
    assert 'filename="items.parquet"' in r.headers["content-disposition"]
    columns, rows = parquet_rows(r.content, tmp_path)
    # The id, the declared fields (a list as JSON), then the others by name: an object JSON, a boolean BOOLEAN.
    assert columns == [("id", "VARCHAR"), ("n", "BIGINT"), ("tags", "JSON"), ("title", "VARCHAR"), ("extra", "JSON"),
                       ("flag", "BOOLEAN")]
    assert [row["id"] for row in rows] == [f"r{i:03}" for i in range(25)]
    assert rows[3] == {"id": "r003", "n": 3, "tags": '["a"]', "title": 'row, "3"', "extra": '{"deep":3}', "flag": None}
    some = client.get("/db/out/items/_export?_format=parquet&n:gte=10&n:lt=20&tags=a")
    assert [row["id"] for row in parquet_rows(some.content, tmp_path)[1]] == ["r011", "r013", "r015", "r017", "r019"]
    none = client.get("/db/out/items/_export?_format=parquet&n:gt=100")
    assert parquet_rows(none.content, tmp_path) == ([("id", "VARCHAR"), ("n", "BIGINT"), ("tags", "JSON"),
                                                     ("title", "VARCHAR")], [])


def test_a_parquet_file_that_cannot_be_made_is_refused_before_it_starts(client):
    # Name and name are two fields of a row, but would be one column of a Parquet file.
    assert client.put("/db/out/cased/_bulk", json={"rows": [{"id": "a", "Name": "x", "name": "y"}]}).status_code == 204
    r = client.get("/db/out/cased/_export?_format=parquet")
    assert r.status_code == 400 and "differ only in case" in r.json()["detail"]
    assert client.get("/db/out/cased/_export?_format=jsonl").status_code == 200


def test_a_bad_filter_is_refused_before_the_file_starts(client):
    assert client.get("/db/out/items/_export?n:gt=many").status_code == 400
    assert client.get("/db/out/items/_export?_format=xml").status_code == 422
    assert client.get("/db/out/items/_export?_limit=3").status_code == 400


def test_a_table_with_no_rows_is_a_header_alone(client):
    r = client.get("/db/out/items/_export?n:gt=100")
    assert r.status_code == 200 and r.text.strip() == "id,n,tags,title"
    assert client.get("/db/out/items/_export?_format=jsonl&n:gt=100").text == ""


def test_a_client_key_with_read_exports(client, own_db, monkeypatch):
    keys = ClientKeys(own_db)
    monkeypatch.setattr(app_module.app.state, "client_keys", keys)
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    _, token = keys._make("reader", grants=Grants(tables={"out.items": ["read"]}))
    headers = {"Authorization": f"Bearer {token}"}
    assert client.get("/db/out/items/_export?_format=jsonl", headers=headers).status_code == 200
    assert client.get("/db/out/other/_export", headers=headers).status_code == 403


# What a round trip carries: a declared field of each type, and undeclared values that a CSV's text could take for
# others (a text that looks like a number, true or null, a list or an object, spaces, quotes, a formula).
TRIP_FIELDS = [{"name": "s", "type": "string"}, {"name": "i", "type": "integer"}, {"name": "x", "type": "number"},
               {"name": "b", "type": "boolean"}, {"name": "tags", "type": "string", "list": True},
               {"name": "nums", "type": "integer", "list": True}, {"name": "o", "type": "object"},
               {"name": "a", "type": "any"}, {"name": "owner", "type": "ref", "to": "people"}]
TRIP_ROWS = [
    {"id": "30", "s": "30", "i": 7, "x": 2.5, "b": True, "tags": ["a", "b,c"], "nums": [1, 2], "o": {"k": [1]},
     "a": "30", "owner": "p1"},
    {"id": "007", "s": "null", "i": 0, "x": 1e21, "b": False, "tags": [], "nums": [], "o": {}, "a": [1, 2]},
    {"id": "d3", "s": "=1+1", "a": {"z": 1}, "x": -0.5},
    {"id": "d4", "s": "line\nbreak, \"q\"", "a": "true"},
    {"id": "d5", "s": " padded ", "a": " 3 "},
    {"id": "d6", "s": "", "a": "", "u": "", "n": None},
    *({"id": f"u{i}", "u": value} for i, value in enumerate([
        "30", "true", "null", "1.0", "1e5", "-1", " 3 ", '"quoted"', "[1, 2]", '{"a": 1}', "a, b", "l1\nl2",
        "=SUM(A1)", "@x", "+1", "007", "1,5", "NaN", "é", 30, 1.5, True, [1, 2], {"a": 1}, [], {}])),
    {"id": "names", "First Name": "x"},
]


def trip(client, format: str) -> tuple[dict, dict]:
    """TRIP_ROWS exported from one table and imported into another of the same schema: both tables' rows by id."""
    source, target = f"trip_{format}", f"back_{format}"
    assert client.put("/db/out/people/_bulk", json={"rows": [{"id": "p1"}]}).status_code == 204
    for table in (source, target):
        assert client.put(f"/db/out/{table}/_schema", json={"fields": TRIP_FIELDS}).status_code == 200
    assert client.put(f"/db/out/{source}/_bulk", json={"rows": TRIP_ROWS}).status_code == 204
    file = client.get(f"/db/out/{source}/_export?_format={format}").content
    task = client.post(f"/db/out/{target}/_import?_format={format}", content=file).json()

    def ended():
        found = client.get(f"/queue?kind=import&ref=out/{target}").json()["tasks"]
        done = next(t for t in found if t["id"] == task["id"])
        return done if done["status"] not in ("queued", "running") else None

    done = until(ended, what="the import of the export")
    assert done["status"] == "succeeded" and done["result"]["skipped"] == 0, done
    by_id = lambda table: {r["id"]: r for r in client.get(f"/db/out/{table}?_limit=1000").json()["rows"]}
    return by_id(source), by_id(target)


def test_a_csv_export_imports_back_as_its_rows(client):
    before, after = trip(client, "csv")
    # But for what exports.py names: an empty text and a null are no value, and a name the import changes.
    expected = {id: {k: v for k, v in row.items() if v not in ("", None)} for id, row in before.items()}
    expected["names"] = {"id": "names", "First_Name": "x"}
    assert after == expected


def test_a_json_lines_export_imports_back_exactly(client):
    before, after = trip(client, "jsonl")
    assert after == before


def test_a_parquet_export_imports_back_as_its_rows(client):
    before, after = trip(client, "parquet")
    # But that a null is no value, as Parquet has no field missing from a row.
    assert after == {id: {k: v for k, v in row.items() if v is not None} for id, row in before.items()}


def test_a_csv_export_whose_names_become_one_field_is_not_imported(client):
    # x and x_ are both the field x once the import names its columns (exports.py): the file is refused whole.
    assert client.put("/db/out/twins/_bulk", json={"rows": [{"id": "a", "x": 1, "x_": 2}]}).status_code == 204
    file = client.get("/db/out/twins/_export").content
    task = client.post("/db/out/twins_back/_import?_format=csv", content=file).json()

    def ended():
        found = client.get("/queue?kind=import&ref=out/twins_back").json()["tasks"]
        done = next(t for t in found if t["id"] == task["id"])
        return done if done["status"] not in ("queued", "running") else None

    done = until(ended, what="the import of the export")
    assert done["status"] == "failed" and "Two columns are the field x" in done["error"]
