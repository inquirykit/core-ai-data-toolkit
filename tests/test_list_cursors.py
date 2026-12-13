"""/db's lists page by place: a page's ``next`` names its last row's place in the order, so the next page goes on
from there, whatever was added or deleted before it (db/engine.py's Key and Where.beyond, db/schema.py's place_of)."""

import base64
import json

import pytest

from db.schema import encode_cursor, encode_place

WS = "paged"
ROWS = [
    {"id": "a", "n": 3, "s": "pear", "tags": ["x", "y"], "meta": {"k": 2}, "u": 5, "text": "red apple"},
    {"id": "b", "n": None, "s": "fig", "tags": [], "u": "five", "text": "green apple"},
    {"id": "c", "n": 1, "s": "pear", "tags": ["x"], "meta": {"k": 1}, "text": "apple pie"},
    {"id": "d", "n": 3, "tags": ["a"], "u": 1.5, "text": "plum"},
    {"id": "e", "n": 2, "s": "apple", "meta": None, "u": True, "text": "apple apple apple"},
    {"id": "f", "n": None, "s": None, "tags": ["x", "a"], "u": "five", "text": "crab apple"},
    {"id": "g", "n": 1, "s": "kiwi", "meta": {"k": 1}, "u": 5},
]
SORTS = ["", "-id", "n", "-n", "s,-n", "-s,n", "u", "-u", "meta", "-meta", "tags", "-tags,n", "n,u,-s"]


@pytest.fixture(scope="module")
def paged(client):
    assert client.post("/db", json={"name": WS}).status_code == 201
    fields = [{"name": "n", "type": "integer"}, {"name": "s", "type": "string"},
              {"name": "tags", "type": "string", "list": True}, {"name": "meta", "type": "object"},
              {"name": "text", "type": "string", "fulltext": True}]
    assert client.post(f"/db/{WS}", json={"name": "t", "graph": True, "fields": fields}).status_code == 201
    assert client.put(f"/db/{WS}/t/_bulk", json={"rows": ROWS}).status_code == 204
    return WS


def walk(client, path, key="rows", limit=2, cursor=None, **params):
    """Every page of a list by its cursors, from the one ``cursor`` names (the first when None): the items in order."""
    items = []
    while True:
        r = client.get(path, params={**params, "_limit": limit, **({"_cursor": cursor} if cursor else {})})
        assert r.status_code == 200, r.text
        items += r.json()[key]
        cursor = r.json().get("next")
        if cursor is None:
            return items


def ids(rows):
    return [r["id"] for r in rows]


@pytest.mark.parametrize("sort", SORTS)
def test_pages_of_rows_are_the_whole_list_in_order(client, paged, sort):
    params = {"_sort": sort} if sort else {}
    whole = ids(client.get(f"/db/{WS}/t", params={**params, "_limit": 100}).json()["rows"])
    assert sorted(whole) == sorted(r["id"] for r in ROWS)
    for limit in (1, 2, 3):
        assert ids(walk(client, f"/db/{WS}/t", limit=limit, **params)) == whole, (sort, limit)


def test_a_search_pages_by_its_score_too(client, paged):
    whole = ids(client.get(f"/db/{WS}/t", params={"_search": "apple", "_limit": 100}).json()["rows"])
    assert len(whole) == 5
    assert ids(walk(client, f"/db/{WS}/t", limit=2, _search="apple")) == whole


@pytest.mark.parametrize("sort", ["", "-id", "n", "-s,n", "u"])
def test_a_page_goes_on_where_the_last_stopped_while_rows_come_and_go(client, paged, sort):
    params = {"_sort": sort} if sort else {}
    table = f"/db/{WS}/m"
    assert client.put(f"{table}/_bulk", json={"rows": ROWS}).status_code == 204
    try:
        whole = ids(client.get(table, params={**params, "_limit": 100}).json()["rows"])
        first = client.get(table, params={**params, "_limit": 3}).json()
        assert ids(first["rows"]) == whole[:3]
        # Rows before the place go, and one comes: an offset would skip or repeat a row. The next pages are what
        # comes after the last row seen, in the order as it is now (the new row among them, if it sorts after it).
        r = client.post(f"/db/{WS}/_transaction", json={"deletes": {"m": whole[:2]},
                                                         "puts": {"m": [{"id": "0", "n": -1, "s": "", "u": -1}]}})
        assert r.status_code == 204, r.text
        now = ids(client.get(table, params={**params, "_limit": 100}).json()["rows"])
        assert ids(walk(client, table, cursor=first["next"], **params)) == now[now.index(whole[2]) + 1:], sort
        assert [i for i in now[now.index(whole[2]) + 1:] if i != "0"] == whole[3:]
    finally:
        client.delete(table)


def test_a_cursor_that_does_not_fit_the_order_is_refused(client, paged):
    def made(sort, **change):
        """A cursor the list gave for ``sort``, with ``change`` made to what it holds."""
        cursor = client.get(f"/db/{WS}/t", params={"_limit": 1, **({"_sort": sort} if sort else {})}).json()["next"]
        return base64.urlsafe_b64encode(json.dumps({**json.loads(base64.urlsafe_b64decode(cursor + "==")),
                                                    **change}).encode()).decode()

    assert client.get(f"/db/{WS}/t", params={"_sort": "n", "_cursor": made("n", p=[1, "a"])}).status_code == 200
    for cursor, sort in ((encode_cursor(2), ""), (encode_place("a"), ""), (made("n", p=["a"]), "n"),
                         (made("", p=[None]), ""), (made("n", p=["x", "a"]), "n"), (made("n", p=[True, "a"]), "n"),
                         (made("tags", p=[[1], "a"]), "tags"), (made("n", p=[2 ** 63, "a"]), "n"),
                         (made("", r=None), ""), (made("", r=5), ""), ("@@", "")):
        r = client.get(f"/db/{WS}/t", params={"_cursor": cursor, **({"_sort": sort} if sort else {})})
        assert r.status_code == 400 and "Bad cursor" in r.text, (cursor, sort, r.text)


def test_edges_page_by_place(client, paged):
    edges = [{"type": "near", "from": f"t/{a}", "to": f"t/{b}", **({"w": w} if w is not None else {})}
             for a, b, w in (("a", "b", 2), ("a", "c", None), ("b", "c", 1), ("c", "d", 2), ("d", "a", "x"),
                             ("e", "a", 1), ("f", "a", None))]
    assert client.put(f"/db/{WS}/_edges", json={"edges": edges}).status_code == 204
    for sort in ("", "w", "-w", "from,-w", "-to"):
        params = {"_sort": sort} if sort else {}
        whole = client.get(f"/db/{WS}/_edges/near", params={**params, "_limit": 100}).json()["edges"]
        assert len(whole) == 7
        assert walk(client, f"/db/{WS}/_edges/near", key="edges", **params) == whole, sort
    whole = client.get(f"/db/{WS}/t/a/_edges", params={"_limit": 100}).json()["edges"]
    assert len(whole) == 5 and walk(client, f"/db/{WS}/t/a/_edges", key="edges") == whole
    near = client.get(f"/db/{WS}/t/a/_neighbors", params={"_limit": 100}).json()["neighbors"]
    assert walk(client, f"/db/{WS}/t/a/_neighbors", key="neighbors") == near


def test_workspaces_and_views_page_by_name(client, paged):
    for name in ("pw_b", "pw_d"):
        assert client.post("/db", json={"name": name}).status_code == 201
    first = client.get("/db", params={"_limit": 1}).json()
    names = [w["name"] for w in first["workspaces"]]
    # One made before the place is not met again, and none is skipped.
    assert client.post("/db", json={"name": "aaa_" + names[0][:20]}).status_code == 201
    rest = [w["name"] for w in walk(client, "/db", key="workspaces", limit=1, cursor=first["next"])]
    assert names[0] not in rest and {"pw_b", "pw_d"} <= set(rest) and rest == sorted(rest)
    for name in ("v2", "v1", "v3"):
        spec = {"name": name, "source": {"kind": "sql", "query": "SELECT 1 AS one"}}
        assert client.put(f"/db/{WS}/_views/{name}", json=spec).status_code == 200
    assert [v["name"] for v in walk(client, f"/db/{WS}/_views", key="views", limit=1)] == ["v1", "v2", "v3"]


def test_a_cursor_of_another_order_is_refused(client, paged):
    after = client.get(f"/db/{WS}/t", params={"_sort": "n", "_limit": 2}).json()["next"]
    assert client.get(f"/db/{WS}/t", params={"_sort": "n", "_cursor": after}).status_code == 200
    for sort in ("-n", "s", "u"):
        r = client.get(f"/db/{WS}/t", params={"_sort": sort, "_cursor": after})
        assert r.status_code == 400 and "Bad cursor" in r.text, sort


def test_a_long_value_sorted_by_is_named_by_its_row(client, paged):
    table = f"/db/{WS}/long"
    rows = [{"id": f"r{i}", "body": chr(ord("a") + i) * 60000, "note": chr(ord("z") - i) * 60000} for i in range(4)]
    assert client.put(f"{table}/_bulk", json={"rows": rows}).status_code == 204
    try:
        for sort in ("body", "-body", "note"):
            whole = ids(client.get(table, params={"_sort": sort, "_limit": 100}).json()["rows"])
            first = client.get(table, params={"_sort": sort, "_limit": 1}).json()
            assert len(first["next"]) < 200
            assert ids(walk(client, table, limit=1, _sort=sort)) == whole, sort
        # The row it names gone, the walk cannot go on from it: start again.
        first = client.get(table, params={"_sort": "body", "_limit": 1}).json()
        assert client.delete(f"{table}/r0").status_code == 204
        r = client.get(table, params={"_sort": "body", "_cursor": first["next"]})
        assert r.status_code == 409 and "first page" in r.text, r.text
        # An edge type's edges sorted by a long property, too.
        edges = [{"type": "longer", "from": f"long/r{i}", "to": "long/r1", "p": chr(ord("a") + i) * 60000}
                 for i in (1, 2, 3)]
        r = client.put(f"/db/{WS}/_edges", json={"edges": edges})
        assert r.status_code == 204, r.text
        whole = client.get(f"/db/{WS}/_edges/longer", params={"_sort": "-p", "_limit": 100}).json()["edges"]
        assert [e["from"] for e in walk(client, f"/db/{WS}/_edges/longer", key="edges", limit=1, _sort="-p")] == \
            [e["from"] for e in whole] == ["long/r3", "long/r2", "long/r1"]
    finally:
        client.delete(table)
