"""Feedback on traces: a model route's reply names its trace (X-Trace-Id), the client that sent the request says how
good the answer was (POST /traces/{trace_id}/feedback), the request log filters by it, and a trace copied into a
dataset takes it as its reference."""

import time

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants
from api import app as app_module
from core.config import Config
from models.families.generic.transformers_model import TransformersModel
from tests.fakes import FakeModel, registered, swapped

ADMIN = {"X-API-Key": "admin-key"}


class Streaming(FakeModel):
    """Writes its reply in two pieces through on_text."""

    async def predict(self, request, on_text=None):
        for piece in ("Hel", "lo."):
            on_text(piece)
        return {"text": "Hello."}


@pytest.fixture
def keys(own_db, monkeypatch):
    store = ClientKeys(own_db)
    store._keys()  # read now, off the event loop (the grants tests' keys are read when one is made)
    monkeypatch.setattr(app_module.app.state, "client_keys", store)
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    return store


@pytest.fixture
def client(keys):
    with swapped(TransformersModel, FakeModel), registered(Streaming, task="text-generation", match="stream:*"), \
            TestClient(app_module.app) as c:
        yield c


def key(keys):
    _, token = keys._make("app", grants=Grants())
    return {"Authorization": f"Bearer {token}"}


def infer(client, text, headers=ADMIN):
    return client.post("/inference", headers=headers,
                       json={"model_id": "fb/model", "task": "text-generation", "input": {"text": text}})


def feedback(client, trace_id, body, headers=ADMIN):
    return client.post(f"/traces/{trace_id}/feedback", json=body, headers=headers)


def test_a_model_routes_reply_names_its_trace(client):
    r = infer(client, "hello")
    assert r.status_code == 200 and r.headers["x-trace-id"] == r.json()["trace_id"]
    chat = {"model": "fb/model", "messages": [{"role": "user", "content": "hi"}]}
    r = client.post("/v1/chat/completions", json=chat, headers=ADMIN)
    assert r.status_code == 200 and r.headers["x-trace-id"]
    streamed = client.post("/v1/chat/completions", json={**chat, "model": "stream:a", "stream": True}, headers=ADMIN)
    assert streamed.status_code == 200 and "Hel" in streamed.text
    client.app.state.monitoring.flush()
    trace = client.get(f"/admin/traces/{streamed.headers['x-trace-id']}", headers=ADMIN).json()
    assert trace["model_id"] == "stream:a" and trace["feedback"] is None
    # Only a model route's reply, and only while traces are kept.
    assert "x-trace-id" not in client.get("/admin/requests", headers=ADMIN).headers


def test_no_trace_is_named_while_traces_are_off(client, monkeypatch):
    monkeypatch.setattr(client.app.state.monitoring, "trace_days", 0)
    r = infer(client, "not kept")
    assert r.status_code == 200 and "x-trace-id" not in r.headers
    assert feedback(client, r.json()["trace_id"], {"score": 1}).status_code == 404


def test_feedback_is_kept_replaced_and_filtered(client):
    good, bad = infer(client, "a good one"), infer(client, "a bad one")
    # Given at once: the trace still on the writer's queue is written first.
    r = feedback(client, good.headers["x-trace-id"], {"score": 1, "comment": "spot on"})
    assert r.status_code == 200, r.text
    assert r.json()["score"] == 1 and r.json()["key_id"] is None
    bad_id = bad.headers["x-trace-id"]
    assert feedback(client, bad_id, {"score": 0}).status_code == 200
    assert feedback(client, bad_id, {"score": 0.2, "correction": {"text": "the right one"}}).status_code == 200
    trace = client.get(f"/admin/traces/{bad_id}", headers=ADMIN).json()
    assert trace["feedback"]["score"] == 0.2 and trace["feedback"]["correction"] == {"text": "the right one"}
    assert trace["feedback"]["comment"] is None  # replaced whole, not merged

    def ids(which):
        rows = client.get(f"/admin/requests?feedback={which}&model=fb/model", headers=ADMIN).json()["requests"]
        return {row["trace_id"] for row in rows}

    assert ids("good") == {good.headers["x-trace-id"]} and ids("bad") == {bad_id} and ids("corrected") == {bad_id}
    assert ids("any") == {good.headers["x-trace-id"], bad_id}
    row = client.get("/admin/requests?feedback=corrected&q=bad", headers=ADMIN).json()["requests"][0]
    assert row["feedback_score"] == 0.2 and row["corrected"] is True
    assert client.get("/admin/requests?feedback=nice", headers=ADMIN).status_code == 422


def test_feedback_needs_something_and_a_kept_trace(client):
    trace_id = infer(client, "x").headers["x-trace-id"]
    assert feedback(client, trace_id, {}).status_code == 422
    assert feedback(client, trace_id, {"score": 2}).status_code == 422
    assert feedback(client, trace_id, {"correction": "x" * 70_000}).status_code == 422
    assert feedback(client, "no-such-trace", {"score": 1}).status_code == 404


def test_a_client_key_reaches_only_its_own_traces(client, keys):
    mine, other = key(keys), key(keys)
    trace_id = infer(client, "from the app", headers=mine).headers["x-trace-id"]
    assert feedback(client, trace_id, {"score": 1}, headers=other).status_code == 404
    r = feedback(client, trace_id, {"score": 1}, headers=mine)
    assert r.status_code == 200 and r.json()["key_id"]
    admins = infer(client, "from the admin").headers["x-trace-id"]
    assert feedback(client, admins, {"score": 1}, headers=mine).status_code == 404
    assert feedback(client, trace_id, {"score": 0}).status_code == 200  # the admin reaches every trace


def test_api_key_reaches_the_traces_no_client_key_made(client, keys, monkeypatch):
    monkeypatch.setattr(Config, "API_KEY", "shared-key")
    shared = {"X-API-Key": "shared-key"}
    apps = infer(client, "from an app", headers=key(keys)).headers["x-trace-id"]
    own = infer(client, "with the shared key", headers=shared).headers["x-trace-id"]
    assert feedback(client, apps, {"score": 0}, headers=shared).status_code == 404
    assert feedback(client, own, {"score": 1}, headers=shared).status_code == 200


def test_a_good_score_on_an_output_cut_when_kept_labels_nothing(client, monkeypatch):
    monkeypatch.setattr(client.app.state.monitoring, "trace_max_chars", 10)
    cut = infer(client, "short in").headers["x-trace-id"]  # its output, "echo: short in", is cut at 10
    feedback(client, cut, {"score": 1})
    dataset = client.post("/admin/datasets", json={"name": "cut"}, headers=ADMIN).json()["id"]
    client.post(f"/admin/datasets/{dataset}/examples", json={"trace_ids": [cut]}, headers=ADMIN)
    examples = client.get(f"/admin/datasets/{dataset}/examples", headers=ADMIN).json()["examples"]
    assert examples[0]["reference"] is None


def test_first_feedbacks_given_at_once_are_one_row(client):
    import asyncio

    store = client.app.state.monitoring
    ids = [infer(client, f"raced {i}").headers["x-trace-id"] for i in range(10)]

    async def race():
        return await asyncio.gather(*(store.give_feedback(t, {"score": s, "correction": None, "comment": None})
                                      for t in ids for s in (0, 1)))

    client.portal.call(race)
    for trace_id in ids:
        assert client.get(f"/admin/traces/{trace_id}", headers=ADMIN).json()["feedback"]["score"] in (0, 1)


def test_a_traces_feedback_labels_the_example_copied_from_it(client):
    corrected, good, bad, none = (infer(client, t).headers["x-trace-id"] for t in ("c", "g", "b", "n"))
    feedback(client, corrected, {"score": 0, "correction": "the label"})
    feedback(client, good, {"score": 0.9})
    feedback(client, bad, {"score": 0, "comment": "wrong"})
    dataset = client.post("/admin/datasets", json={"name": "from-feedback"}, headers=ADMIN).json()["id"]
    r = client.post(f"/admin/datasets/{dataset}/examples", json={"trace_ids": [corrected, good, bad, none]},
                    headers=ADMIN)
    assert r.json()["added"] == 4
    examples = client.get(f"/admin/datasets/{dataset}/examples", headers=ADMIN).json()["examples"]
    references = {e["source_trace_id"]: e["reference"] for e in examples}
    assert references[corrected] == "the label" and references[bad] is None and references[none] is None
    assert references[good]["text"] == "echo: g"  # the output it got, as scoring reads it (reference_text)


def test_feedback_goes_with_its_trace(client):
    from monitoring.store import FEEDBACK, TRACE

    store = client.app.state.monitoring
    trace_id = infer(client, "short lived").headers["x-trace-id"]
    assert feedback(client, trace_id, {"score": 1}).status_code == 200
    store._command(f"UPDATE {TRACE} SET ts = $ts WHERE id = $id", {"ts": time.time() - 400 * 86400, "id": trace_id})
    store._prune()
    assert store._one(f"SELECT * FROM {FEEDBACK} WHERE trace_id = $id", {"id": trace_id}) is None
