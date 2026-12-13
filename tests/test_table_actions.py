"""A table's actions: named changes of one row, declared beside its CRUD and run by a client (db/actions.py)."""

import threading
import time

import pytest
from fastapi.testclient import TestClient

from api import app as app_module

WS = "blog_actions"
ACTIONS = {
    "view": {"inc": {"views": 1}},
    "like": {"inc": {"likes": 1}, "set": {"liked_at": {"$now": True}}},
    "publish": {"if": {"status": "draft"}, "set": {"status": "published", "published_at": {"$now": True}}},
    "rename": {"params": {"type": "object", "properties": {"title": {"type": "string", "minLength": 1}},
                          "required": ["title"]},
               "set": {"title": {"$param": "title"}}},
    "rate": {"params": {"type": "object", "properties": {"by": {"type": "number"}}},
             "if": {"status:ne": "archived"}, "inc": {"score": {"$param": "by"}}},
    "close": {"if": {"due:lte": {"$now": True}}, "set": {"closed_at": {"$now": True}, "stamps": [{"$now": True}]}},
}


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        assert c.post("/db", json={"name": WS}).status_code == 201
        fields = [{"name": "title", "type": "string"}, {"name": "status", "type": "string"},
                  {"name": "views", "type": "integer"}, {"name": "likes", "type": "integer"},
                  {"name": "score", "type": "number"}, {"name": "published_at", "type": "number"},
                  {"name": "due", "type": "integer"}, {"name": "closed_at", "type": "integer"},
                  {"name": "stamps", "type": "integer", "list": True}]
        assert c.post(f"/db/{WS}", json={"name": "posts", "fields": fields}).status_code == 201
        r = c.put(f"/db/{WS}/posts/_actions", json={"actions": ACTIONS})
        assert r.status_code == 200, r.text
        yield c


def post(client, id, **row):
    assert client.put(f"/db/{WS}/posts/{id}", json={"title": "Hello", "status": "draft", **row}).status_code in (200, 201)


def act(client, id, name, **params):
    return client.post(f"/db/{WS}/posts/{id}/_actions/{name}", json={"params": params} if params else None)


def test_the_actions_are_kept_as_saved(client):
    r = client.get(f"/db/{WS}/posts/_actions")
    assert r.status_code == 200
    assert r.json()["actions"]["view"] == {"inc": {"views": 1}}
    assert r.json()["actions"]["publish"]["if"] == {"status": "draft"}
    assert client.get(f"/db/{WS}/nothing/_actions").json() == {"actions": {}, "params": {}}


def test_a_counter_counts_from_nothing_and_keeps_the_rows_write_number(client):
    post(client, "p1", views=None)
    tables = app_module.app.state.tables
    before = tables._last_write(WS, "posts")
    for n in (1, 2, 3):
        r = act(client, "p1", "view")
        assert r.status_code == 200, r.text
        assert r.json()["views"] == n
    assert tables._last_write(WS, "posts") == before
    assert client.get(f"/db/{WS}/posts/p1").json()["views"] == 3


def test_counts_at_once_are_all_kept(client):
    post(client, "p2")
    errors = []

    def run(name):
        for _ in range(25):
            r = act(client, "p2", name)
            if r.status_code != 200:
                errors.append(r.text)

    # An UPDATE in place (view) and a whole row written (like) on one row: without the table's action lock, some
    # clash every time they are tried.
    threads = [threading.Thread(target=run, args=("view" if i % 2 else "like",)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    row = client.get(f"/db/{WS}/posts/p2").json()
    assert (row["views"], row["likes"]) == (150, 150)


def test_counts_are_kept_while_the_row_is_written_otherwise(client):
    # A table with an index: DuckDB does not see an UPDATE in place clash with a write of the whole row there, and
    # counts were lost (about one in fifteen) while the row was patched or merged.
    fields = [{"name": "title", "type": "string", "indexed": True}, {"name": "views", "type": "integer"}]
    assert client.post(f"/db/{WS}", json={"name": "ranked", "fields": fields}).status_code == 201
    assert client.put(f"/db/{WS}/ranked/_actions", json={"actions": {"view": ACTIONS["view"]}}).status_code == 200
    assert client.put(f"/db/{WS}/ranked/r1", json={"title": "t"}).status_code in (200, 201)
    counted, patched = [], []

    def run(i):
        for n in range(30):
            if i % 2:
                r = client.post(f"/db/{WS}/ranked/r1/_actions/view")
                counted.append(r.status_code)
            else:
                r = client.patch(f"/db/{WS}/ranked/r1", json={"title": f"t{i}-{n}", f"f{i}_{n}": n})
                patched.append((r.status_code, f"f{i}_{n}"))

    threads = [threading.Thread(target=run, args=(i,)) for i in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    row = client.get(f"/db/{WS}/ranked/r1").json()
    # A clash past its retries is a 409, said; what was answered 200 is all there.
    assert row["views"] == counted.count(200) > 0
    assert all(field in row for status, field in patched if status == 200)


def test_the_time_is_whole_seconds_for_an_integer_field(client):
    post(client, "p11", due=int(time.time()) - 10)
    r = act(client, "p11", "close")
    assert r.status_code == 200, r.text
    assert isinstance(r.json()["closed_at"], int) and abs(r.json()["closed_at"] - time.time()) < 60
    assert r.json()["stamps"] == [r.json()["closed_at"]]
    post(client, "p12", due=int(time.time()) + 3600)
    assert act(client, "p12", "close").status_code == 409


def test_an_action_sets_fields_from_its_params_and_the_time(client):
    post(client, "p3")
    r = act(client, "p3", "rename", title="New title")
    assert r.status_code == 200 and r.json()["title"] == "New title"
    r = act(client, "p3", "like")
    assert r.json()["likes"] == 1 and abs(r.json()["liked_at"] - time.time()) < 60
    assert client.get(f"/db/{WS}/posts/p3").json()["likes"] == 1


def test_a_row_that_does_not_meet_the_condition_is_a_conflict(client):
    post(client, "p4")
    r = act(client, "p4", "publish")
    assert r.status_code == 200 and r.json()["status"] == "published" and "published_at" in r.json()
    assert act(client, "p4", "publish").status_code == 409
    post(client, "p5", status="archived")
    assert act(client, "p5", "rate", by=2).status_code == 409


def test_a_condition_takes_one_of_a_list(client):
    """``field:in`` holds a list of values, a parameter's among them, or a parameter that is a list."""
    actions = {**ACTIONS, "reopen": {"if": {"status:in": ["done", {"$param": "also"}]}, "set": {"status": "draft"}},
               "touch": {"if": {"status:in": {"$param": "among"}}, "inc": {"views": 1}}}
    r = client.put(f"/db/{WS}/posts/_actions", json={"actions": actions})
    assert r.status_code == 200, r.text
    assert r.json()["params"]["touch"]["properties"] == {"among": {"type": "array", "items": {"type": "string"}}}
    post(client, "p9", status="archived")
    assert act(client, "p9", "reopen", also="open").status_code == 409
    assert act(client, "p9", "reopen", also="archived").json()["status"] == "draft"
    assert act(client, "p9", "touch", among=["draft"]).json()["views"] == 1
    assert act(client, "p9", "touch", among=["open"]).status_code == 409
    bad = {**actions, "bad": {"if": {"status:in": "open"}, "set": {"title": "t"}}}
    assert client.put(f"/db/{WS}/posts/_actions", json={"actions": bad}).status_code == 422
    assert client.put(f"/db/{WS}/posts/_actions", json={"actions": ACTIONS}).status_code == 200


def test_an_optional_parameter_left_out_leaves_out_what_holds_it(client):
    post(client, "p6", score=1.5)
    assert act(client, "p6", "rate", by=2).json()["score"] == 3.5
    assert act(client, "p6", "rate").json()["score"] == 3.5


@pytest.mark.parametrize("params, says", [
    ({"title": ""}, "title"), ({}, "title"), ({"title": "x", "other": 1}, "other"), ({"title": 3}, "title")])
def test_bad_parameters_are_refused_by_name(client, params, says):
    post(client, "p7")
    r = client.post(f"/db/{WS}/posts/p7/_actions/rename", json={"params": params})
    assert r.status_code == 400 and says in r.json()["detail"]


def test_no_row_or_no_action_is_not_found(client):
    assert act(client, "nobody", "view").status_code == 404
    post(client, "p8")
    assert act(client, "p8", "nothing").status_code == 404


@pytest.mark.parametrize("action", [
    {"inc": {"title": 1}},           # not a number field
    {"inc": {"nobody": 1}},          # not declared
    {"inc": {"views": 1.5}},         # not whole, for an integer field
])
def test_inc_adds_to_declared_number_fields_only(client, action):
    r = client.put(f"/db/{WS}/posts/_actions", json={"actions": {**ACTIONS, "bad": action}})
    assert r.status_code == 400, r.text
    assert "bad" not in client.get(f"/db/{WS}/posts/_actions").json()["actions"]


@pytest.mark.parametrize("action", [
    {},                                                  # changes nothing
    {"set": {"id": "x"}},                                # an id never changes
    {"inc": {"views": "1"}},                             # not a number
    {"set": {"title": "x"}, "inc": {"title": 1}},        # set and added to
    {"if": {"status": ["a"]}, "set": {"title": "x"}},    # a condition on a list
])
def test_a_bad_action_is_refused_whole(client, action):
    assert client.put(f"/db/{WS}/posts/_actions", json={"actions": {"bad": action}}).status_code == 422


def test_a_schema_put_keeps_the_actions(client):
    schema = client.get(f"/db/{WS}/posts/_schema").json()
    fields = schema["fields"] + [{"name": "tags", "type": "string", "list": True}]
    assert client.put(f"/db/{WS}/posts/_schema", json={"fields": fields}).status_code == 200
    assert set(client.get(f"/db/{WS}/posts/_actions").json()["actions"]) == set(ACTIONS)


@pytest.mark.parametrize("body, start", [
    ('{"params": {"by": 1e999}}', 0),        # an infinite parameter
    ('{"params": {"by": 1e308}}', 1e308),    # a sum past the largest number
])
def test_a_sum_that_is_no_number_is_refused_and_changes_nothing(client, body, start):
    post(client, "p9", score=start)
    r = client.post(f"/db/{WS}/posts/p9/_actions/rate", content=body, headers={"Content-Type": "application/json"})
    assert r.status_code == 400, r.text
    assert client.get(f"/db/{WS}/posts/p9").json()["score"] == start


def test_a_count_past_the_largest_integer_is_refused(client):
    post(client, "p10", views=2 ** 63 - 1)
    assert act(client, "p10", "view").status_code == 400
    assert client.get(f"/db/{WS}/posts/p10").json()["views"] == 2 ** 63 - 1


def test_a_condition_takes_only_a_parameter_it_always_has():
    from db.tables import ActionSpec
    from pydantic import ValidationError

    def spec(**prop):
        return {"params": {"type": "object", "properties": {"owner": {"type": "string", **prop}}},
                "if": {"owner": {"$param": "owner"}}, "set": {"status": "taken"}}

    with pytest.raises(ValidationError, match="required"):
        ActionSpec.model_validate(spec())
    ActionSpec.model_validate(spec(default="nobody"))
    ActionSpec.model_validate({**spec(), "params": {**spec()["params"], "required": ["owner"]}})
    with pytest.raises(ValidationError):
        ActionSpec.model_validate({"inc": {"views": {"$param": 5}}})
    with pytest.raises(ValidationError, match="required"):  # a property schema of true
        ActionSpec.model_validate({**spec(), "params": {"type": "object", "properties": {"owner": True}}})
    with pytest.raises(ValidationError, match="param"):  # a $param naming no parameter, where it could be a value
        ActionSpec.model_validate({"set": {"meta": {"$param": ["a"]}}})


def test_a_refused_put_makes_no_table(client):
    r = client.put(f"/db/{WS}/newt/_actions", json={"actions": {"view": {"inc": {"views": 1}}}})
    assert r.status_code == 400
    assert "newt" not in [t["name"] for t in client.get(f"/db/{WS}").json()["tables"]]


def test_a_schema_put_cannot_drop_a_field_an_action_adds_to(client):
    fields = [f for f in client.get(f"/db/{WS}/posts/_schema").json()["fields"] if f["name"] != "views"]
    r = client.put(f"/db/{WS}/posts/_schema", json={"fields": fields})
    assert r.status_code == 400 and "view" in r.json()["detail"]


# ------------------------------------------------------------ parameters a $param implies
def test_a_param_not_declared_is_required_and_of_its_fields_type(client):
    assert client.post(f"/db/{WS}", json={"name": "notes", "fields": [
        {"name": "title", "type": "string"}, {"name": "rank", "type": "integer"},
        {"name": "tags", "type": "string", "list": True}, {"name": "done", "type": "boolean"}]}).status_code == 201
    actions = {"edit": {"if": {"rank:lte": {"$param": "most"}},
                        "set": {"title": {"$param": "title"}, "tags": [{"$param": "tag"}]}},
               "finish": {"params": {"type": "object", "properties": {"done": {"type": "boolean", "default": True}}},
                          "set": {"done": {"$param": "done"}}}}
    r = client.put(f"/db/{WS}/notes/_actions", json={"actions": actions})
    assert r.status_code == 200, r.text
    params = r.json()["params"]
    assert params["edit"]["properties"] == {"most": {"type": "integer"}, "title": {"type": "string"},
                                            "tag": {"type": "string"}}
    assert params["edit"]["required"] == ["most", "title", "tag"]
    assert params["finish"] == actions["finish"]["params"]  # declared: as given
    assert r.json()["actions"]["edit"] == actions["edit"]  # saved as written
    assert client.put(f"/db/{WS}/notes/n1", json={"rank": 2}).status_code == 201

    def run(name, **params):
        return client.post(f"/db/{WS}/notes/n1/_actions/{name}", json={"params": params})

    assert run("edit", most=5, title="x").status_code == 400  # tag missing
    r = run("edit", most=5, title=3, tag="t")
    assert r.status_code == 400 and "title" in r.json()["detail"]
    assert run("edit", most=1, title="x", tag="t").status_code == 409
    r = run("edit", most=5, title="x", tag="t")
    assert r.status_code == 200 and r.json()["tags"] == ["t"]
    assert run("finish").json()["done"] is True


def test_a_param_of_a_field_of_no_one_type(client):
    from db.actions import SCALAR
    actions = {"note": {"if": {"meta": {"$param": "kind"}}, "set": {"extra": {"$param": "extra"}}},
               "needs": {"params": {"type": "object", "required": ["title"]}, "set": {"title": {"$param": "title"}}}}
    r = client.put(f"/db/{WS}/notes/_actions", json={"actions": actions})
    assert r.status_code == 200, r.text
    params = r.json()["params"]
    # A condition compares a filter's value; an undeclared field takes any value; required names one once.
    assert params["note"]["properties"] == {"kind": SCALAR, "extra": {}}
    assert params["needs"]["required"] == ["title"]


def test_a_create_action_dropped_while_it_waited_makes_no_table(client, monkeypatch):
    tables = app_module.app.state.tables
    actions = {"add": {"create": True, "set": {"title": {"$param": "title"}}}}
    assert client.put(f"/db/{WS}/gone/_actions", json={"actions": actions}).status_code == 200
    embedded = tables._embedded

    async def dropping(workspace, puts, owner, **kw):
        await tables.drop_table(WS, "gone")
        return await embedded(workspace, puts, owner, **kw)

    monkeypatch.setattr(tables, "_embedded", dropping)
    r = client.post(f"/db/{WS}/gone/_actions/add", json={"params": {"title": "x"}})
    assert r.status_code == 404, r.text
    assert "gone" not in [t["name"] for t in client.get(f"/db/{WS}").json()["tables"]]


# ------------------------------------------------------------ checked when saved
def NEEDS(**properties):
    """A params schema requiring each of ``properties``."""
    return {"type": "object", "properties": properties, "required": list(properties)}


@pytest.mark.parametrize("action, says", [
    ({"set": {"views": "many"}}, "views"),                       # a value not of its field's type
    ({"set": {"title": {"$now": True}}}, "time"),                # the time in a text field
    ({"set": {"title": None, "x": 1}, "if": {"views": "x"}}, "views"),  # a condition not of its field's type
    ({"set": {"published_at": [1]}}, "published_at"),           # a list in a number field
    ({"set": {"status": {"$param": "v"}, "views": {"$param": "v"}}}, "$param v"),  # one parameter, two types
    ({"if": {"stamps": {"$param": "v"}}, "set": {"stamps": {"$param": "v"}}}, "$param v"),  # an item and a list
    ({"if": {"views:in": ["x"]}, "set": {"title": "t"}}, "views"),  # :in's values of the field's type
    ({"if": {"views:in": []}, "set": {"title": "t"}}, "views:in"),  # one at least
    ({"if": {"loose:in": []}, "set": {"title": "t"}}, "loose:in"),  # an undeclared field's too
    # A parameter params declares, of a type that never fits where it goes.
    ({"params": NEEDS(n={"type": "string"}), "set": {"views": {"$param": "n"}}}, "$param n is declared string"),
    ({"params": NEEDS(n={"type": "string"}), "inc": {"views": {"$param": "n"}}}, "$param n"),
    ({"params": NEEDS(n={"type": "string"}), "if": {"views:gte": {"$param": "n"}}, "set": {"title": "t"}}, "$param n"),
    ({"params": NEEDS(n={"type": "integer"}), "set": {"title": {"$param": "n"}}}, "$param n"),
    ({"params": NEEDS(n={"type": "array", "items": {"type": "string"}}), "set": {"stamps": {"$param": "n"}}},
     "list of integer"),
    ({"params": NEEDS(n={"type": "string"}), "set": {"stamps": {"$param": "n"}}}, "$param n"),
    ({"params": NEEDS(n={"type": "array", "items": True}), "set": {"title": {"$param": "n"}}}, "list of any"),
])
def test_an_action_that_could_never_run_is_refused_when_saved(client, action, says):
    r = client.put(f"/db/{WS}/posts/_actions", json={"actions": {**ACTIONS, "bad": action}})
    assert r.status_code == 400 and "Action bad" in r.json()["detail"] and says in r.json()["detail"], r.text
    assert "bad" not in client.get(f"/db/{WS}/posts/_actions").json()["actions"]


def test_a_declared_parameter_of_a_type_that_may_fit_is_saved(client):
    actions = {"count": {"params": NEEDS(n={"type": "number"}), "inc": {"views": {"$param": "n"}}},  # maybe whole
               "maybe": {"params": {"type": "object", "properties": {"t": {"type": ["integer", "null"]}}},
                         "set": {"title": {"$param": "t"}}},  # null leaves it out
               "any": {"params": NEEDS(v={}), "set": {"title": {"$param": "v"}}},
               "stamp": {"params": NEEDS(s={"type": "array", "items": {"type": "integer"}}),
                         "set": {"stamps": {"$param": "s"}}, "if": {"views:in": {"$param": "s"}}}}
    r = client.put(f"/db/{WS}/posts/_actions", json={"actions": {**ACTIONS, **actions}})
    assert r.status_code == 200, r.text
    assert client.put(f"/db/{WS}/posts/_actions", json={"actions": ACTIONS}).status_code == 200


def test_a_strict_table_refuses_an_action_on_a_field_it_lacks(client):
    fields = [{"name": "title", "type": "string", "required": True}, {"name": "status", "type": "string"}]
    assert client.post(f"/db/{WS}", json={"name": "strict", "strict": True, "fields": fields}).status_code == 201
    for action in ({"set": {"titel": "x"}}, {"if": {"stauts": "a"}, "set": {"title": "x"}},
                   {"create": True, "set": {"status": "new"}}):  # a create that leaves out a required field
        r = client.put(f"/db/{WS}/strict/_actions", json={"actions": {"bad": action}})
        assert r.status_code == 400, (action, r.text)
    good = {"create": True, "set": {"title": {"$param": "title"}, "status": "new"}}
    assert client.put(f"/db/{WS}/strict/_actions", json={"actions": {"add": good}}).status_code == 200
    # A field is made required before the action sets it: a run meanwhile says what is missing.
    owner = {"name": "owner", "type": "string", "required": True}
    r = client.put(f"/db/{WS}/strict/_schema", json={"strict": True, "fields": [*fields, owner]})
    assert r.status_code == 200, r.text
    r = client.post(f"/db/{WS}/strict/_actions/add", json={"params": {"title": "x"}})
    assert r.status_code == 400 and "owner" in r.json()["detail"]
    good["set"]["owner"] = {"$param": "owner"}
    assert client.put(f"/db/{WS}/strict/_actions", json={"actions": {"add": good}}).status_code == 200
    assert client.post(f"/db/{WS}/strict/_actions/add", json={"params": {"title": "x", "owner": "o"}}).status_code == 201


# ------------------------------------------------------------ create actions
def test_a_create_action_makes_the_row_it_says(client):
    fields = [{"name": "text", "type": "string", "required": True}, {"name": "status", "type": "string"},
              {"name": "created_at", "type": "integer", "required": True}]
    assert client.post(f"/db/{WS}", json={"name": "feedback", "fields": fields}).status_code == 201
    actions = {"submit": {"create": True, "set": {"text": {"$param": "text"}, "status": "new",
                                                   "created_at": {"$now": True}}},
               "vote": {"create": True, "set": {"id": {"$param": "voter"}, "text": "+1", "created_at": 0}},
               "close": {"set": {"status": "closed"}}}
    assert client.put(f"/db/{WS}/feedback/_actions", json={"actions": actions}).status_code == 200
    r = client.post(f"/db/{WS}/feedback/_actions/submit", json={"params": {"text": "Hello"}})
    assert r.status_code == 201, r.text
    row = r.json()
    assert len(row["id"]) == 32 and row["text"] == "Hello" and row["status"] == "new"
    assert isinstance(row["created_at"], int) and abs(row["created_at"] - time.time()) < 60
    assert r.headers["Location"].endswith(f"/db/{WS}/feedback/{row['id']}")
    assert client.post(f"/db/{WS}/feedback/_actions/submit", json={"params": {"text": "x", "status": "y"}}).status_code == 400
    # An id from a parameter makes its row once.
    assert client.post(f"/db/{WS}/feedback/_actions/vote", json={"params": {"voter": "u1"}}).status_code == 201
    assert client.post(f"/db/{WS}/feedback/_actions/vote", json={"params": {"voter": "u1"}}).status_code == 409
    assert client.post(f"/db/{WS}/feedback/_actions/vote", json={"params": {"voter": "_x"}}).status_code == 400
    # Each runs by its own route.
    r = client.post(f"/db/{WS}/feedback/{row['id']}/_actions/submit", json={"params": {"text": "x"}})
    assert r.status_code == 400 and "_actions/submit" in r.json()["detail"]
    assert client.post(f"/db/{WS}/feedback/_actions/close").status_code == 400
    assert client.post(f"/db/{WS}/feedback/_actions/nothing").status_code == 404


@pytest.mark.parametrize("action", [
    {"create": True, "set": {"title": "x"}, "inc": {"views": 1}},   # a create adds to nothing
    {"create": True, "set": {"title": "x"}, "if": {"status": "a"}},  # nor has a condition
    {"create": True},                                                # nor makes nothing
])
def test_a_create_action_only_sets(client, action):
    assert client.put(f"/db/{WS}/posts/_actions", json={"actions": {"bad": action}}).status_code == 422
