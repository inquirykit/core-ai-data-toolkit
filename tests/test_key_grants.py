"""A client key's grants (access/grants.py, checked by the guards in api/deps.py): the tables it may read, write and
delete in, the models it may use, and whether it manages models. A key without grants reaches what any client key
does."""

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants
from access.grants import MANAGE_MODELS, ROUTES, allows, check, reach
from api import app as app_module
from core.config import Config
from core.errors import Forbidden
from models.families.generic.transformers_model import TransformersModel
from .fakes import FakeModel, swapped
from .test_access import CLIENT_ROUTES, _routes
from .test_allowed_models import OTHER, REQUESTS

ADMIN = {"X-API-Key": "admin-key"}


@pytest.fixture
def keys(own_db, monkeypatch):
    """A store of its own in place of the app's, so the keys a test makes lock no other test's client routes."""
    store = ClientKeys(own_db)
    monkeypatch.setattr(app_module.app.state, "client_keys", store)
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    return store


@pytest.fixture
def client(keys):
    with swapped(TransformersModel, FakeModel), TestClient(app_module.app) as c:
        yield c


def key(keys, **grants):
    """The headers of a new key with these grants."""
    _, token = keys._make("worker", grants=Grants(**grants))
    return {"Authorization": f"Bearer {token}"}


# ------------------------------------------------------------------ the rule
def test_entries_add_up():
    tables = {"docs.*": ["read"], "docs.notes": ["write", "delete"], "*.*": ["read"]}
    assert allows(tables, "docs", "notes", "read") and allows(tables, "docs", "notes", "delete")
    assert allows(tables, "docs", "people", "read") and not allows(tables, "docs", "people", "write")
    assert allows(tables, "crm", "deals", "read") and not allows(tables, "crm", "deals", "delete")
    assert not allows({"docs.notes": ["read"]}, "docs", "people", "read")  # no entry: shut


def test_the_whole_workspace_takes_its_own_entry():
    assert allows({"docs.*": ["read"], "docs._evidence": []}, "docs", "*", "read")
    assert not allows({"docs.notes": ["read"], "docs.people": ["read"]}, "docs", "*", "read")
    assert not allows({"docs.*": ["read"]}, "*", "*", "read")  # every workspace: *.*
    assert allows({"*.*": ["read"]}, "*", "*", "read")


def test_what_a_route_reaches():
    assert reach("table", {"workspace": "docs", "table": "notes"}, {}) == ("docs", "notes")
    assert reach("table", {"workspace": "docs", "bucket": "pdfs"}, {}) == ("docs", "pdfs")
    assert reach("table", {"workspace": "docs", "table": "notes"}, {"_expand": "x"}) == ("docs", "*")
    assert reach("workspace", {"workspace": "docs", "table": "notes"}, {}) == ("docs", "*")
    assert reach("workspace", {}, {}) == ("*", "*")
    assert reach("evidence", {}, {}) == ("default", "_evidence")
    assert reach("evidence", {}, {"workspace": "crm"}) == ("crm", "_evidence")
    assert reach("view", {"workspace": "crm", "name": "deals"}, {}) == ("crm", "_views")
    assert ROUTES["GET /db/{workspace}/{table}/{row_id}/_neighbors"] == (("read",), "workspace")
    assert ROUTES["GET /evidence/public-key"] is None and ROUTES["POST /inference"] is None


def test_a_client_route_nobody_said_the_reach_of_is_shut_to_a_key_held_to_tables():
    with pytest.raises(Forbidden, match="may not use"):
        check(Grants(tables={"*.*": ["read"]}), "GET", "/db/{workspace}/_new_thing", {"workspace": "docs"}, {})
    check(Grants(), "GET", "/db/{workspace}/_new_thing", {"workspace": "docs"}, {})  # no tables: as any client key


def test_the_listed_routes_are_the_apps():
    """A route renamed would leave its line doing nothing: each one names a route as the app serves it."""
    served = {(level, name) for level, name, _ in _routes()}
    assert MANAGE_MODELS <= {name.split(" ", 1)[1] for level, name in served if level == "admin"}
    # A client route that deletes by POST must say so, or a key that may only write could delete through it.
    deleting = {name for level, name, _ in _routes() if level == "client" and "delete" in name and name.startswith("POST")}
    assert deleting and all("delete" in (ROUTES[name] or ((), ""))[0] for name in deleting)


# ------------------------------------------------------------------ through the app
def test_a_key_reaches_only_the_tables_and_actions_granted(client, keys):
    headers = key(keys, tables={"docs.notes": ["read"], "docs.drafts": ["write"]})
    assert client.get("/db/docs/notes", headers=headers).status_code != 403
    assert client.post("/db/docs/notes/_bulk-get", json={"ids": ["a"]}, headers=headers).status_code != 403
    refused = [
        ("POST", "/db/docs/notes", {"id": "a"}),
        ("DELETE", "/db/docs/notes/a", None),
        ("POST", "/db/docs/notes/_bulk-delete", {"ids": ["a"]}),
        ("GET", "/db/docs/people", None),  # no entry
        ("GET", "/db/crm/notes", None),
        ("PATCH", "/db/docs/drafts/a", {"x": 1}),  # it answers the row: write without read is not enough
    ]
    for method, path, body in refused:
        r = client.request(method, path, json=body, headers=headers)
        assert r.status_code == 403, f"{method} {path}: {r.status_code} {r.text[:200]}"
    assert client.put("/db/docs/drafts/a", json={"x": 1}, headers=headers).status_code != 403


def test_what_reaches_past_one_table_needs_the_whole_workspace(client, keys):
    one = key(keys, tables={"docs.notes": ["read", "write", "delete"]})
    whole = key(keys, tables={"docs.*": ["read", "write", "delete"]})
    for path in ("/db/docs", "/db/docs/notes?_expand=author", "/db/docs/notes/a/_neighbors", "/db/docs/_graph"):
        assert client.get(path, headers=one).status_code == 403, path
        assert client.get(path, headers=whole).status_code != 403, path
    body = {"puts": {"notes": [{"id": "a"}]}}
    assert client.post("/db/docs/_transaction", json=body, headers=one).status_code == 403
    assert client.get("/db", headers=whole).status_code == 403  # every workspace: *.*
    assert client.get("/db", headers=key(keys, tables={"*.*": ["read"]})).status_code == 200


def test_evidence_is_the_workspaces_evidence_entry(client, keys):
    headers = key(keys, tables={"default._evidence": ["read"]})
    assert client.get("/evidence/cases", headers=headers).status_code == 200
    assert client.get("/evidence/public-key", headers=key(keys, tables={"crm._evidence": ["read"]})).status_code != 403
    assert client.post("/evidence/cases", json={}, headers=headers).status_code == 403
    assert client.get("/evidence/cases", params={"workspace": "crm"}, headers=headers).status_code == 403
    assert client.get("/db/default/notes", headers=headers).status_code == 403


def test_a_key_without_grants_reaches_every_table(client, keys):
    _, token = keys._make("worker")
    assert client.get("/db", headers={"X-API-Key": token}).status_code == 200


@pytest.mark.parametrize("route", sorted(r for r in REQUESTS if r in CLIENT_ROUTES or r == "POST /models/load"))
def test_a_model_outside_the_keys_models_is_forbidden(route, client, keys):
    """Every client route that runs a model, as tests/test_allowed_models.py finds them, holds a key to its models."""
    headers = key(keys, models=["allowed/model"], manage_models=True)
    method, path = route.split(" ", 1)
    r = client.request(method, path, headers=headers, **REQUESTS[route])
    assert r.status_code == 403, f"{route}: {r.status_code} {r.text[:200]}"
    assert "this key's models" in r.json()["detail"]


def test_a_key_runs_its_own_models(client, keys):
    headers = key(keys, models=["allowed/model"])
    body = {"model_id": "allowed/model", "task": "text-generation", "input": {"text": "hi"}}
    assert client.post("/inference", json=body, headers=headers).status_code == 200
    assert client.post("/inference", json={**body, "model_id": OTHER}, headers=headers).status_code == 403


def test_manage_models_opens_load_unload_and_pin_only(client, keys):
    load = {"model_id": "some/model", "task": "text-generation"}
    plain = key(keys)
    assert client.post("/models/load", json=load, headers=plain).status_code == 401
    manager = key(keys, manage_models=True)
    assert client.post("/models/load", json=load, headers=manager).status_code == 200
    assert client.put("/models/some/model/text-generation/pin", json={"pinned": True}, headers=manager).status_code == 200
    assert client.delete("/models/some/model/text-generation", headers=manager).status_code == 200
    assert client.delete("/models/clear", headers=manager).status_code == 401
    assert client.get("/models/status", headers=manager).status_code == 401


def test_a_manager_of_some_models_unloads_and_pins_only_those(client, keys):
    assert client.post("/models/load", json={"model_id": OTHER, "task": "text-generation"}, headers=ADMIN).status_code == 200
    manager = key(keys, models=["allowed/model"], manage_models=True)
    assert client.put(f"/models/{OTHER}/text-generation/pin", json={"pinned": True}, headers=manager).status_code == 403
    assert client.delete(f"/models/{OTHER}/text-generation", headers=manager).status_code == 403
    assert client.delete(f"/models/{OTHER}/text-generation", headers=ADMIN).status_code == 200


# ------------------------------------------------------------------ the routes
def test_grants_are_made_changed_and_kept(client, keys, own_db):
    unlimited = {"limits": {"requests_per_minute": None, "inputs_per_minute": None, "in_flight": None}}
    none = {"tables": None, "models": None, "manage_models": False, **unlimited}
    for body in ({"name": "a"}, {"name": "b", "grants": {}}):
        assert client.post("/admin/keys", json=body, headers=ADMIN).json()["grants"] == none
    grants = {"tables": {"docs.*": ["read"]}, "models": None, "manage_models": False}
    r = client.post("/admin/keys", json={"name": "worker", "grants": grants}, headers=ADMIN)
    assert r.status_code == 201 and r.json()["grants"] == {**grants, **unlimited}
    made, headers = r.json(), {"X-API-Key": r.json()["token"]}
    assert client.get("/db/docs/notes", headers=headers).status_code != 403
    assert client.get("/db/crm/notes", headers=headers).status_code == 403

    changed = {"tables": {"crm.*": ["read"]}, "models": ["a/b"], "manage_models": True}
    r = client.patch(f"/admin/keys/{made['id']}", json={"grants": changed}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["grants"] == {**changed, **unlimited}
    assert client.get("/db/crm/notes", headers=headers).status_code != 403  # from the next request on
    assert client.get("/db/docs/notes", headers=headers).status_code == 403
    assert ClientKeys(own_db)._listed()[0].grants == Grants(**changed)

    assert client.patch(f"/admin/keys/{made['id']}", json={"grants": {}}, headers=ADMIN).json()["grants"] == none
    assert client.get("/db/docs/notes", headers=headers).status_code != 403
    assert client.patch("/admin/keys/nope", json={"grants": {}}, headers=ADMIN).status_code == 404


@pytest.mark.parametrize("grants", [
    {"tables": {"*.notes": ["read"]}},  # a table of every workspace is not an entry
    {"tables": {"docs": ["read"]}},
    {"tables": {"docs.notes": ["drop"]}},
    {"manage": True},
])
def test_bad_grants_are_refused(client, keys, grants):
    r = client.post("/admin/keys", json={"name": "w", "grants": grants}, headers=ADMIN)
    assert r.status_code == 422
    if "tables" in grants and "drop" not in repr(grants):
        assert "is not workspace.table, workspace.* or *.*" in r.text


def test_a_key_runs_a_tables_actions_only_when_granted_act(client, keys):
    reader, actor = key(keys, tables={"acts.posts": ["read"]}), key(keys, tables={"acts.posts": ["read", "act"]})
    assert client.post("/db", json={"name": "acts"}, headers=ADMIN).status_code == 201
    fields = [{"name": "views", "type": "integer"}]
    assert client.post("/db/acts", json={"name": "posts", "fields": fields}, headers=ADMIN).status_code == 201
    actions = {"actions": {"view": {"inc": {"views": 1}}}}
    assert client.put("/db/acts/posts/_actions", json=actions, headers=ADMIN).status_code == 200
    assert client.put("/db/acts/posts/p1", json={"views": 0}, headers=ADMIN).status_code == 201
    assert client.get("/db/acts/posts/_actions", headers=reader).status_code == 200
    assert client.post("/db/acts/posts/p1/_actions/view", headers=reader).status_code == 403
    r = client.post("/db/acts/posts/p1/_actions/view", headers=actor)
    assert r.status_code == 200 and r.json()["views"] == 1
    assert client.patch("/db/acts/posts/p1", json={"views": 9}, headers=actor).status_code == 403


def test_a_key_granted_one_action_runs_that_one_only(client, keys):
    """act:<name> lets a key run one of a table's actions, a create too, which needs no read: it answers only the
    row the action made."""
    viewer = key(keys, tables={"one.posts": ["read", "act:view"]})
    poster = key(keys, tables={"one.posts": ["act:submit"]})
    assert client.post("/db", json={"name": "one"}, headers=ADMIN).status_code == 201
    fields = [{"name": "views", "type": "integer"}, {"name": "status", "type": "string"}]
    assert client.post("/db/one", json={"name": "posts", "fields": fields}, headers=ADMIN).status_code == 201
    actions = {"view": {"inc": {"views": 1}}, "publish": {"set": {"status": "published"}},
               "submit": {"create": True, "set": {"status": "new", "views": 0}}}
    assert client.put("/db/one/posts/_actions", json={"actions": actions}, headers=ADMIN).status_code == 200
    assert client.put("/db/one/posts/p1", json={"views": 0}, headers=ADMIN).status_code == 201
    assert client.post("/db/one/posts/p1/_actions/view", headers=viewer).status_code == 200
    assert client.post("/db/one/posts/p1/_actions/publish", headers=viewer).status_code == 403
    assert client.post("/db/one/posts/_actions/submit", headers=viewer).status_code == 403
    r = client.post("/db/one/posts/_actions/submit", headers=poster)
    assert r.status_code == 201 and r.json()["status"] == "new"
    assert client.get(f"/db/one/posts/{r.json()['id']}", headers=poster).status_code == 403
    assert client.post("/db/one/posts", json={"status": "published"}, headers=poster).status_code == 403
    assert client.post("/db/one/posts/p1/_actions/view", headers=poster).status_code == 403


def test_a_grant_names_one_action_by_its_name():
    Grants(tables={"one.posts": ["act:view", "read"]})
    for bad in ("act:", "act:1x", "act:a b", "view", "act:view:x"):
        with pytest.raises(ValueError):
            Grants(tables={"one.posts": [bad]})


def test_a_key_granted_views_runs_them_without_the_tables(client, keys):
    """workspace._views read runs every view of the workspace, view:<name> that one: with the admin's rights, so the
    key reads none of the tables, nor anything else of the workspace."""
    every = key(keys, tables={"seen._views": ["read"]})
    one = key(keys, tables={"seen._views": ["view:total"]})
    workspace = key(keys, tables={"seen.*": ["read"]})
    assert client.post("/db", json={"name": "seen"}, headers=ADMIN).status_code == 201
    assert client.put("/db/seen/sales/s1", json={"total": 5}, headers=ADMIN).status_code == 201
    for name, source in (("total", {"kind": "sql", "query": "SELECT count(*) AS t FROM seen.sales"}),
                         ("rows", {"kind": "rows", "table": "sales"})):
        r = client.put(f"/db/seen/_views/{name}", json={"name": name, "source": source}, headers=ADMIN)
        assert r.status_code == 200, r.text
    run = {"json": {"params": {}}}
    for headers in (every, workspace):
        r = client.post("/db/seen/_views/total", headers=headers, **run)
        assert r.status_code == 200 and r.json()["rows"] == [{"t": 1}], r.text
        assert client.post("/db/seen/_views/rows", headers=headers, **run).status_code == 200
    assert client.post("/db/seen/_views/total", headers=one, **run).json()["rows"] == [{"t": 1}]
    assert client.post("/db/seen/_views/rows", headers=one, **run).status_code == 403
    assert client.post("/db/default/_views/total", headers=every, **run).status_code == 403
    for headers in (every, one):
        for path in ("/db/seen/sales", "/db/seen/sales/s1", "/db/seen", "/db"):
            assert client.get(path, headers=headers).status_code == 403, path
        assert client.post("/db/seen/_transaction", json={"puts": {"sales": [{"id": "s2"}]}},
                           headers=headers).status_code == 403


def test_a_workspaces_views_take_read_or_view_names_only():
    Grants(tables={"crm._views": ["read", "view:deals"], "crm.*": ["read"]})
    for entry, bad in (("crm._views", "write"), ("crm._views", "act:x"), ("crm._views", "delete"),
                       ("crm.deals", "view:x"), ("crm.*", "view:x"), ("*.*", "view:x"), ("crm._views", "view:")):
        with pytest.raises(ValueError):
            Grants(tables={entry: [bad]})


def test_a_key_not_given_a_broken_name_learns_nothing_of_what_it_names(client, keys):
    """A name that cannot run (another name's name) is the 503 of those allowed it; a key that is not gets its 403."""
    from models import servers
    from models.servers.entries import parse_entry

    with servers.restored():
        servers.register_specs({name: parse_entry(name, {"task": "text-generation", "same": same, "defaults": {"text": "hi"}})
                                for name, same in (("t", "org/secret-model"), ("n", "t"))})
        body = {"model_id": "n", "task": "text-generation", "input": {"text": "hello"}}
        r = client.post("/inference", json=body, headers=key(keys, models=["something/else"]))
        assert r.status_code == 403 and "secret" not in r.text, r.text
        r = client.post("/inference", json=body, headers=ADMIN)
        assert r.status_code == 503 and "point n at org/secret-model" in r.text, r.text
