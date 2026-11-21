"""GET /db/{workspace}/{table}/_export: every row the filters select, as CSV or JSON Lines, read a page at a time."""

import csv
import io
import json

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants
from api import app as app_module
from api import table_routes
from core.config import Config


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
    monkeypatch.setattr(table_routes, "EXPORT_PAGE", 4)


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
