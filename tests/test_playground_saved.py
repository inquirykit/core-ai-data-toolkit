"""Saved conversations and prompt presets of the playground, and turning a conversation into an eval example."""

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from playground import example_from
from core.config import Config
from core.errors import Refused


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        yield c


CHAT = {
    "title": "Capitals",
    "settings": {"system": "Be brief.", "temperature": 0.2, "max_tokens": 64},
    "columns": [
        {"model": "org/a", "log": [
            {"role": "user", "content": "Capital of France?"},
            {"role": "assistant", "content": "Paris.", "model": "org/a"},
            {"role": "user", "content": "And Spain?"},
            {"role": "assistant", "content": "Madrid.", "model": "org/a"},
        ]},
        {"model": "org/b", "log": [{"role": "user", "content": "Capital of France?"}]},
    ],
}


def test_conversations_are_saved_listed_replaced_and_deleted(client):
    r = client.post("/playground/conversations", json=CHAT)
    assert r.status_code == 201, r.text
    saved = r.json()
    assert saved["title"] == "Capitals" and saved["columns"][0]["log"][1]["model"] == "org/a"
    assert saved["created"] == saved["updated"]

    # Only this test's: another test of this process (the API's schema tests) may have saved some.
    listed = [c for c in client.get("/playground/conversations").json()["conversations"] if c["id"] == saved["id"]]
    assert listed == [{"id": saved["id"], "title": "Capitals", "created": saved["created"], "updated": saved["updated"],
                       "models": ["org/a", "org/b"], "turns": 2}]
    assert client.get(f"/playground/conversations/{saved['id']}").json()["settings"]["system"] == "Be brief."

    r = client.put(f"/playground/conversations/{saved['id']}", json={**CHAT, "title": "Renamed"})
    assert r.status_code == 200, r.text
    assert r.json()["title"] == "Renamed" and r.json()["created"] == saved["created"] and r.json()["updated"] >= saved["updated"]
    assert client.put("/playground/conversations/nope", json=CHAT).status_code == 404

    assert client.delete(f"/playground/conversations/{saved['id']}").status_code == 204
    assert client.get(f"/playground/conversations/{saved['id']}").status_code == 404
    assert saved["id"] not in {c["id"] for c in client.get("/playground/conversations").json()["conversations"]}

    bad = {**CHAT, "columns": [{"model": "m", "log": [{"role": "system", "content": "x"}]}]}
    assert client.post("/playground/conversations", json=bad).status_code == 422
    assert client.post("/playground/conversations", json={**CHAT, "columns": []}).status_code == 422


def test_a_chat_saved_under_higher_limits_is_still_read_and_renamed(client):
    """MAX_GENERATION_LENGTH (or MAX_INPUT_CHARS) lowered since a chat was saved: reading it back answers it as it
    was saved, and a rename changes its title alone, so nothing it holds is checked against today's limits."""
    store = client.app.state.playground
    over = {**CHAT, "settings": {**CHAT["settings"], "max_tokens": Config.MAX_GENERATION_LENGTH + 1}}
    over["columns"] = [{"model": "org/a", "log": [{"role": "user", "content": "x" * (Config.MAX_INPUT_CHARS + 1)}]}]
    row = client.portal.call(store.create, "conversations", over)
    try:
        r = client.get(f"/playground/conversations/{row['id']}")
        assert r.status_code == 200, r.text
        assert r.json()["settings"]["max_tokens"] == Config.MAX_GENERATION_LENGTH + 1
        r = client.patch(f"/playground/conversations/{row['id']}", json={"title": "Renamed"})
        assert r.status_code == 200, r.text
        assert r.json()["title"] == "Renamed" and r.json()["columns"] == over["columns"]
        assert r.json()["updated"] >= row["updated"]
        assert client.patch("/playground/conversations/nope", json={"title": "x"}).status_code == 404
        assert client.patch(f"/playground/conversations/{row['id']}", json={"title": ""}).status_code == 422
        # A whole save is checked against today's limits.
        assert client.put(f"/playground/conversations/{row['id']}", json=over).status_code == 422
    finally:
        client.portal.call(store.delete, "conversations", row["id"])


def test_the_list_pages_the_most_recently_saved_first(client):
    ids = [client.post("/playground/conversations", json={**CHAT, "title": f"Chat {n}"}).json()["id"] for n in range(5)]
    client.put(f"/playground/conversations/{ids[0]}", json={**CHAT, "title": "Chat 0 again"})
    walked, cursor = [], None
    while True:
        page = client.get("/playground/conversations", params={"limit": 2, "cursor": cursor}).json()
        assert len(page["conversations"]) <= 2
        walked += [c["id"] for c in page["conversations"]]
        if not (cursor := page.get("next")):
            break
    assert [i for i in walked if i in ids] == [ids[0], *reversed(ids[1:])]


def test_presets_are_saved_by_name(client):
    r = client.post("/playground/presets", json={"name": "Terse", "system": "One word answers.", "temperature": 0.1, "max_tokens": 16})
    assert r.status_code == 201, r.text
    terse = r.json()
    chatty = client.post("/playground/presets", json={"name": "Chatty", "system": "Elaborate."}).json()
    # Only this test's: another test of this process (the API's schema tests) may have saved some.
    mine = {terse["id"], chatty["id"]}
    presets = [p for p in client.get("/playground/presets").json()["presets"] if p["id"] in mine]
    assert [p["name"] for p in presets] == ["Chatty", "Terse"]
    assert presets[0]["temperature"] == 0.7 and presets[0]["max_tokens"] == 256, "defaults"

    r = client.put(f"/playground/presets/{terse['id']}", json={"name": "Terse", "system": "Two words.", "temperature": 0.1, "max_tokens": 16})
    assert r.status_code == 200 and r.json()["system"] == "Two words."
    for id in mine:
        assert client.delete(f"/playground/presets/{id}").status_code == 204
    assert not mine & {p["id"] for p in client.get("/playground/presets").json()["presets"]}


def test_the_saved_chats_are_the_admins(client, monkeypatch):
    # As under /db/playground: a client key, a machine's, neither reads nor changes them.
    monkeypatch.setattr(Config, "API_KEY", "client")
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin")
    saved = client.post("/playground/conversations", json=CHAT, headers={"X-API-Key": "admin"}).json()
    as_client = {"X-API-Key": "client"}
    assert client.get("/playground/conversations", headers=as_client).status_code == 401
    assert client.get(f"/playground/conversations/{saved['id']}", headers=as_client).status_code == 401
    assert client.delete(f"/playground/conversations/{saved['id']}", headers=as_client).status_code == 401
    assert client.get("/playground/presets", headers=as_client).status_code == 401
    assert client.get("/playground/presets").status_code == 401
    assert client.get(f"/playground/conversations/{saved['id']}", headers={"X-API-Key": "admin"}).status_code == 200
    assert client.delete(f"/playground/conversations/{saved['id']}", headers={"X-API-Key": "admin"}).status_code == 204


def test_example_from_a_conversation():
    example = example_from(CHAT, 0, None)
    assert example["reference"] == "Madrid."
    assert example["input"]["messages"] == [
        {"role": "system", "content": "Be brief."},
        {"role": "user", "content": "Capital of France?"},
        {"role": "assistant", "content": "Paris."},
        {"role": "user", "content": "And Spain?"},
    ]
    assert example["input"]["text"] == "System: Be brief.\nUser: Capital of France?\nAssistant: Paris.\nUser: And Spain?\nAssistant:"
    assert example["task"] == "text-generation" and example["tags"] == ["playground", "org/a"]
    # A column without a reply: the whole chat is the input and the reference is the caller's.
    example = example_from(CHAT, 1, "Paris")
    assert example["reference"] == "Paris" and example["input"]["messages"][-1]["content"] == "Capital of France?"
    with pytest.raises(Refused):
        example_from(CHAT, 2, None)
    with pytest.raises(Refused):
        example_from({"columns": [{"model": "m", "log": [{"role": "assistant", "content": "hi"}]}]}, 0, None)


def test_a_conversation_becomes_a_dataset_example(client, monkeypatch):
    saved = client.post("/playground/conversations", json=CHAT).json()
    dataset = client.post("/admin/datasets", json={"name": "from-playground"}).json()
    monkeypatch.setattr(Config, "API_KEY", "client")
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin")
    path = f"/playground/conversations/{saved['id']}/example"
    assert client.post(path, json={"dataset_id": dataset["id"]}, headers={"X-API-Key": "client"}).status_code == 401
    r = client.post(path, json={"dataset_id": dataset["id"], "reference": "Madrid"}, headers={"X-API-Key": "admin"})
    assert r.status_code == 200, r.text
    assert r.json()["added"] == 1 and r.json()["example"]["reference"] == "Madrid"
    examples = client.get(f"/admin/datasets/{dataset['id']}/examples", headers={"X-API-Key": "admin"}).json()["examples"]
    assert len(examples) == 1 and examples[0]["reference"] == "Madrid" and "playground" in examples[0]["tags"]
    assert client.post(path, json={"dataset_id": "nope"}, headers={"X-API-Key": "admin"}).status_code == 404
    assert client.post(path, json={"dataset_id": dataset["id"], "column": 5}, headers={"X-API-Key": "admin"}).status_code == 400
    client.delete(f"/admin/datasets/{dataset['id']}", headers={"X-API-Key": "admin"})
    client.delete(f"/playground/conversations/{saved['id']}", headers={"X-API-Key": "admin"})


def test_the_playground_workspace_is_kept_by_the_service(client):
    """Saved chats and presets change through /playground only: /db shows them, read-only, from the start."""
    ns = client.get("/db/playground").json()
    assert ns["managed"]
    assert sorted((t["name"], t["graph"]) for t in ns["tables"]) == [("conversations", False), ("presets", False)]
    # A stray row could break the lists, and a dropped workspace every save after it: both are refused.
    assert client.put("/db/playground/conversations/junk", json={"hello": 1}).status_code == 403
    assert client.delete("/db/playground").status_code == 403
    assert client.post("/db", json={"name": "playground"}).status_code == 409
    assert client.get("/playground/conversations").status_code == 200

