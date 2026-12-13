"""/db's filters beyond equality: ``field:gt``, ``:gte``, ``:lt``, ``:lte``, ``:ne`` and ``:in``, on declared fields and on
those kept in ``_rest``, in the list, the count and a view."""

import pytest
from fastapi.testclient import TestClient

from api import app as app_module

ROWS = [
    {"id": "a", "price": 5, "day": "2026-01-03", "status": "open", "tags": ["x"], "loose": 1, "note": "b"},
    {"id": "b", "price": 10, "day": "2026-02-01", "status": "done", "tags": ["y"], "loose": 20, "note": "a"},
    {"id": "c", "price": 15, "day": "2026-03-15", "tags": ["x", "y"], "loose": "text"},
    {"id": "d", "price": 20.5, "day": "2025-12-31", "status": "open", "loose": 300},
]


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        assert c.post("/db", json={"name": "ops"}).status_code == 201
        schema = {"fields": [{"name": "price", "type": "number", "indexed": True}, {"name": "day", "type": "string"},
                             {"name": "status", "type": "string"}, {"name": "tags", "type": "string", "list": True}]}
        assert c.put("/db/ops/items/_schema", json=schema).status_code == 200
        assert c.put("/db/ops/items/_bulk", json={"rows": ROWS}).status_code == 204
        yield c


def ids(client, query):
    r = client.get(f"/db/ops/items?{query}")
    assert r.status_code == 200, r.text
    return [row["id"] for row in r.json()["rows"]]


@pytest.mark.parametrize("query,expected", [
    ("price:gt=10", ["c", "d"]), ("price:gte=10", ["b", "c", "d"]), ("price:lt=10", ["a"]),
    ("price:lte=10", ["a", "b"]), ("price:gte=10&price:lt=20", ["b", "c"]),
    # A text field compares as text: ISO days by their order.
    ("day:gte=2026-01-01&day:lt=2026-03-01", ["a", "b"]),
    # Not equal keeps the rows without the field; a list's ne, those whose list lacks it.
    ("status:ne=open", ["b", "c"]), ("status:ne=null", ["a", "b", "d"]), ("tags:ne=x", ["b", "d"]),
    # Undeclared: a number compares with the numbers, a text with the texts.
    ("loose:gt=10", ["b", "d"]), ("loose:lte=1", ["a"]), ("loose:gte=t", ["c"]), ("loose:ne=20", ["a", "c", "d"]),
    ("note:gt=a", ["a"]),
    # The id, as a declared string field (equality too).
    ("id:gt=b", ["c", "d"]), ("id=c", ["c"]),
    # One of a JSON list's values: on a declared field, a list field holding one, an undeclared field, null.
    ('status:in=["done","open"]', ["a", "b", "d"]), ("price:in=[5,15]", ["a", "c"]), ('tags:in=["y"]', ["b", "c"]),
    ('loose:in=[1,"text"]', ["a", "c"]), ('status:in=[null,"done"]', ["b", "c"]), ('id:in=["d","a"]', ["a", "d"]),
])
def test_an_operator_compares(client, query, expected):
    assert ids(client, query) == expected


def test_the_count_takes_them_too(client):
    assert client.get("/db/ops/items/_count?price:gte=10&status:ne=done").json() == {"count": 2}


@pytest.mark.parametrize("query", [
    "price:like=1",         # not an operator
    "price:gt=null",        # nothing to compare
    "loose:gt=true",        # nor a boolean
    "price:gt=cheap",       # not a number, on a number field
    "tags:gt=x",            # a list
    "price:gte%0A=5",       # an operator with a line break after it
    "price%0A=5",           # a field so
    "status:in=open",       # :in takes a list
    "status:in=[]",         # of one value at least
    'price:in=["5"]',       # each of the field's type
])
def test_a_bad_filter_is_refused(client, query):
    assert client.get(f"/db/ops/items?{query}").status_code == 400


def test_a_view_takes_operators(client):
    view = {"name": "pricey", "source": {"kind": "rows", "table": "items", "filters": {"price:gte": {"$param": "least"}}},
            "params": {"type": "object", "properties": {"least": {"type": "number"}}}}
    r = client.put("/db/ops/_views/pricey", json=view)
    assert r.status_code == 200, r.text
    r = client.post("/db/ops/_views/pricey", json={"params": {"least": 15}})
    assert r.status_code == 200, r.text
    assert [row["id"] for row in r.json()["rows"]] == ["c", "d"]
    some = {"name": "some", "source": {"kind": "rows", "table": "items", "filters": {"status:in": ["done", {"$param": "s"}]}},
            "params": {"type": "object", "properties": {"s": {"type": "string"}}, "required": ["s"]}}
    assert client.put("/db/ops/_views/some", json=some).status_code == 200
    r = client.post("/db/ops/_views/some", json={"params": {"s": "open"}})
    assert [row["id"] for row in r.json()["rows"]] == ["a", "b", "d"]
    for filters in ({"status": ["open", "done"]}, {"status:in": "open"}, {"status:in": []}, {"status:in": ["x"] * 101}):
        never = {"name": "never", "source": {"kind": "rows", "table": "items", "filters": filters}}
        assert client.put("/db/ops/_views/never", json=never).status_code == 422, filters
    maybe = {"name": "maybe", "source": {"kind": "rows", "table": "items", "filters": {"status:in": [{"$param": "s"}]}},
             "params": {"type": "object", "properties": {"s": {"type": "string"}}}}
    assert client.put("/db/ops/_views/maybe", json=maybe).status_code == 200
    r = client.post("/db/ops/_views/maybe", json={})
    assert r.status_code == 200 and len(r.json()["rows"]) == 4, r.text
    bad = {**view, "name": "bad", "source": {**view["source"], "filters": {"price:like": 1}}}
    assert client.put("/db/ops/_views/bad", json=bad).status_code == 422
