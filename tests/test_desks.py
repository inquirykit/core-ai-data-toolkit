"""Desks (desks/, api/desk_routes.py): what a desk may hold, keeping it, its pages, and the words of a file."""

import asyncio

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import api.app as app_module
from desks import Desks, DeskSpec
from desks.spec import MAX_TEXT


def file(id, **fields):
    return {"kind": "file", "id": id, "x": 0, "y": 0, "name": f"{id}.png", **fields}


def text(id, **fields):
    return {"kind": "text", "id": id, "x": 0, "y": 0, "name": id, "text": "words", **fields}


def spec(*nodes, title="Spring campaign"):
    return {"title": title, "nodes": list(nodes)}


@pytest.fixture
def client():
    with TestClient(app_module.app) as client:
        yield client


def test_a_desk_is_kept_replaced_and_deleted(client):
    scan = file("scan", target={"workspace": "default", "name": "photos"}, open=1,
                versions=[{"name": "Smaller", "settings": {"level": "smaller", "quality": 0.85}}])
    words = text("words", sources=["scan"], step={"action": "read", "model": "ocr", "prompt": "Read it"}, edited=True)
    made = client.post("/desks", json=spec(scan, words, {"kind": "note", "id": "n", "x": 1.5, "y": -2, "text": "due 12th"}))
    assert made.status_code == 201, made.text
    id = made.json()["id"]
    kept = client.get(f"/desks/{id}").json()
    assert kept == made.json()
    assert kept["nodes"][0]["versions"][0]["settings"] == {"level": "smaller", "quality": 0.85}
    assert kept["nodes"][1]["edited"] is True
    assert kept["nodes"][1]["sources"] == ["scan"] and kept["nodes"][1]["step"]["action"] == "read"
    assert kept["chat"] == {"conversation": None, "model": ""}

    changed = client.put(f"/desks/{id}", json=spec(scan, title="Autumn"))
    assert changed.json() == {"id": id, "title": "Autumn", "cards": 1, "created": kept["created"], "updated": changed.json()["updated"]}
    assert client.get(f"/desks/{id}").json()["nodes"][0]["id"] == "scan"
    assert client.delete(f"/desks/{id}").status_code == 204
    assert client.get(f"/desks/{id}").status_code == 404
    # Gone: a page still open on it does not bring it back.
    assert client.put(f"/desks/{id}", json=spec(scan)).status_code == 404


def test_a_save_over_another_pages_is_refused(client):
    made = client.post("/desks", json=spec(text("a"))).json()
    url = f"/desks/{made['id']}"
    first = client.put(url, params={"since": made["updated"]}, json=spec(text("a"), text("b")))
    assert first.status_code == 200, first.text
    # The other page read it before that save, and would drop its card.
    late = client.put(url, params={"since": made["updated"]}, json=spec(text("a"), title="Late"))
    assert late.status_code == 409
    assert len(client.get(url).json()["nodes"]) == 2
    # It goes on from the save's own answer, and one that says nothing of when replaces what is there.
    assert client.put(url, params={"since": first.json()["updated"]}, json=spec(text("c"))).status_code == 200
    assert client.put(url, json=spec(text("d"))).status_code == 200
    client.delete(url)
    assert client.put(url, params={"since": 1.0}, json=spec()).status_code == 404


@pytest.mark.parametrize("nodes, says", [
    ([file("a"), text("a")], "same id"),
    ([text("a", sources=["b"])], "not on the desk"),
    ([text("a", sources=["b"]), text("b", sources=["a"])], "made from each other"),
    ([text("a", sources=["a"])], "made from each other"),
    ([file("a", open=1)], "versions"),
    ([{**file("a"), "kind": "video"}], "kind"),
])
def test_a_desk_that_cannot_be_is_refused(client, nodes, says):
    answer = client.post("/desks", json=spec(*nodes))
    assert answer.status_code == 422
    assert says in answer.text


def test_cards_made_from_several_and_in_steps_are_taken():
    """A source used twice, and a chain listed last first, are no circle."""
    chain = [text("d", sources=["b", "c"]), text("c", sources=["a"]), text("b", sources=["a"]), file("a")]
    assert len(DeskSpec(**spec(*chain)).nodes) == 4


def test_a_place_is_a_number():
    with pytest.raises(ValidationError):
        DeskSpec(**spec({**text("a"), "x": float("nan")}))


def test_the_last_changed_comes_first_a_page_at_a_time(own_db):
    desks = Desks(own_db)

    async def scenario():
        made = [await desks.create(DeskSpec(**spec(text("a"), title=t)).model_dump()) for t in ("one", "two", "three")]
        await desks.update(made[0]["id"], DeskSpec(**spec(title="one again")).model_dump())
        first, cursor = await desks.list(2)
        rest, end = await desks.list(2, cursor)
        return first, rest, end

    first, rest, end = asyncio.run(scenario())
    assert [(d["title"], d["cards"]) for d in first] == [("one again", 0), ("three", 1)]
    assert [d["title"] for d in rest] == ["two"]
    assert end is None


def test_the_words_of_a_file_are_read_and_not_kept(client):
    page = client.post("/desks/text?name=a.html", content=b"<p>Call <b>Ann</b></p><script>x()</script>")
    assert page.json() == {"text": "Call Ann", "cut": False}
    long = client.post("/desks/text?name=a.txt", content=b"a" * (MAX_TEXT + 1)).json()
    assert long["cut"] and len(long["text"]) == MAX_TEXT
    refused = client.post("/desks/text?name=a.png", content=b"\x89PNG\r\n\x1a\n\xff\xfe")
    assert refused.status_code == 400 and "not text" in refused.json()["detail"]


def test_a_file_too_large_to_read_is_refused(client, monkeypatch):
    monkeypatch.setattr("api.desk_routes.TEXT_BYTES", 4)
    assert client.post("/desks/text?name=a.txt", content=b"words").status_code == 413
    # Sent in pieces, so no length is said first.
    assert client.post("/desks/text?name=a.txt", content=iter([b"wor", b"ds"])).status_code == 413
