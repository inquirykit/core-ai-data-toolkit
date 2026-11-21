"""A client key's limits (access/grants.py's KeyLimits, access/limits.py): requests and inputs a minute and requests in
flight, refused 429 with Retry-After by the middleware."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants, KeyUsage
from access.grants import KeyLimits
from access.limits import Limiter, limited
from api import app as app_module
from core.config import Config
from models.events import Call, RequestContext, RequestEvent
from models.families.generic.transformers_model import TransformersModel
from tests.fakes import FakeModel, registered, swapped


def test_requests_a_minute_allow_a_burst_then_their_rate():
    limiter, limits = Limiter(), KeyLimits(requests_per_minute=2)
    assert limiter.admit("k", limits, now=0) is None and limiter.admit("k", limits, now=0) is None
    assert limiter.admit("k", limits, now=0) == 30
    assert limiter.admit("k", limits, now=29) == 1
    assert limiter.admit("k", limits, now=30) is None


def test_requests_in_flight_wait_for_one_to_end():
    limiter, limits = Limiter(), KeyLimits(in_flight=1)
    assert limiter.admit("k", limits, now=0) is None
    assert limiter.admit("k", limits, now=0) == 1
    limiter.release("k")
    assert limiter.admit("k", limits, now=0) is None


def test_inputs_are_taken_once_a_request_was_answered_and_the_next_waits_for_them():
    limiter, limits = Limiter(), KeyLimits(inputs_per_minute=10)
    assert limiter.admit("k", limits, now=0) is None
    limiter.charge("k", 25, now=0)
    assert limiter.admit("k", limits, now=0) == 96
    assert limiter.admit("k", limits, now=96) is None

    other = Limiter()
    assert other.admit("k", limits) is None

    def answered(status, inputs):
        other.on_request(RequestEvent("m", "t", status, 1.0, False, [Call("t", {})], context=RequestContext(key="k"),
                                      items=inputs if status == "ok" else None))

    answered("error", 4)
    assert other._keys["k"].inputs == 10
    answered("ok", 4)
    assert other._keys["k"].inputs == pytest.approx(6, abs=0.01)


def test_changing_the_limits_starts_the_key_afresh():
    limiter = Limiter()
    assert limiter.admit("k", KeyLimits(requests_per_minute=1), now=0) is None
    assert limiter.admit("k", KeyLimits(requests_per_minute=1), now=0) == 60
    assert limiter.admit("k", KeyLimits(requests_per_minute=2), now=0) is None
    assert limited(KeyLimits(in_flight=3)) and not limited(KeyLimits())
    limiter.forget("k")
    assert limiter._keys == {}


@pytest.fixture(scope="module")
def client():
    with swapped(TransformersModel, FakeModel), TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def keys(own_db, monkeypatch):
    """Stores of their own in place of the app's, so the keys made here lock no other test's client routes."""
    keys, usage = ClientKeys(own_db), KeyUsage(own_db, retention_days=90)
    keys._load()
    monkeypatch.setattr(app_module.app.state, "client_keys", keys)
    monkeypatch.setattr(app_module.app.state, "key_usage", usage)
    # The app's own limiter, which the model manager hands each request to, emptied.
    monkeypatch.setattr(app_module.app.state.limiter, "_keys", {})
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    return keys


ADMIN = {"X-API-Key": "admin-key"}


def test_a_key_over_its_requests_a_minute_gets_429_and_is_counted_throttled(client, keys):
    key, token = keys._make("worker", grants=Grants(limits=KeyLimits(requests_per_minute=2)))
    mine = {"Authorization": f"Bearer {token}"}
    assert [client.get("/tasks", headers=mine).status_code for _ in range(2)] == [200, 200]
    r = client.get("/tasks", headers=mine)
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 30
    assert "over its limits" in r.json()["detail"]
    # The admin's key is never limited.
    assert client.get("/tasks", headers=ADMIN).status_code == 200

    usage = app_module.app.state.key_usage
    asyncio.run(usage.flush())
    [row] = usage._select("SELECT * FROM tk_key_usage_hour")
    assert (row["key_id"], row["ok"], row["throttled"]) == (key.id, 2, 1)


def test_a_batch_counts_each_input_against_the_keys_inputs_a_minute(client, keys):
    _, token = keys._make("worker", grants=Grants(limits=KeyLimits(inputs_per_minute=2)))
    mine = {"Authorization": f"Bearer {token}"}
    batch = {"model_id": "limits/model", "task": "text-generation", "inputs": [{"text": "a"}, {"text": "b"}]}
    assert client.post("/inference/batch", json=batch, headers=mine).status_code == 200
    r = client.post("/inference/batch", json=batch, headers=mine)
    assert r.status_code == 429 and int(r.headers["Retry-After"]) >= 1


def test_a_request_holds_its_place_until_it_ends_whatever_its_answer(client, keys):
    key, token = keys._make("worker", grants=Grants(limits=KeyLimits(in_flight=1)))
    mine = {"Authorization": f"Bearer {token}"}
    assert [client.get(path, headers=mine).status_code for path in ("/tasks", "/admin/keys", "/no/such", "/tasks")] == [
        200, 401, 404, 200]
    assert app_module.app.state.limiter._keys[key.id].in_flight == 0


def test_a_request_refused_before_routing_names_its_route(client, keys):
    key, token = keys._make("worker", grants=Grants(limits=KeyLimits(requests_per_minute=1)))
    mine = {"Authorization": f"Bearer {token}"}
    started = time.time()
    assert client.get("/tasks", headers=mine).status_code == 200
    assert client.get("/tasks", headers={**mine, "X-Priority": "urgent"}).status_code == 400
    assert client.delete("/db/docs/notes/n1", headers=mine).status_code == 429

    app_module.app.state.audit.flush()
    entries = client.get("/admin/audit", params={"since": started, "key_id": key.id}, headers=ADMIN).json()["entries"]
    assert [(e["route"], e["status"]) for e in entries] == [("/db/{workspace}/{table}/{row_id}", 429)]
    usage = app_module.app.state.key_usage
    asyncio.run(usage.flush())
    counted = {r["route"]: (r["ok"], r["refused"], r["throttled"]) for r in usage._select("SELECT * FROM tk_key_usage_hour")}
    assert counted == {"GET /tasks": (1, 1, 0), "DELETE /db/{workspace}/{table}/{row_id}": (0, 0, 1)}


class Embedder(FakeModel):
    items_field = "texts"

    async def predict(self, request):
        return {"embeddings": [[0.5, 0.5] for _ in request.texts], "tokens": 1}


def test_an_embedding_counts_each_text_against_the_keys_inputs_a_minute(client, keys):
    key, token = keys._make("worker", grants=Grants(limits=KeyLimits(inputs_per_minute=3)))
    mine = {"Authorization": f"Bearer {token}"}
    with registered(Embedder, task="embedding", match="embed:*"):
        r = client.post("/v1/embeddings", json={"model": "embed:m", "input": ["a", "b", "c"]}, headers=mine)
        assert r.status_code == 200, r.text
        assert client.post("/v1/embeddings", json={"model": "embed:m", "input": "d"}, headers=mine).status_code == 429
    app_module.app.state.monitoring.flush()
    rows = client.get("/admin/requests", params={"key_id": key.id}, headers=ADMIN).json()["requests"]
    assert [r["inputs"] for r in rows] == [3]


def test_limits_are_changed_with_the_keys_grants_and_start_afresh(client, keys):
    key, token = keys._make("worker", grants=Grants(limits=KeyLimits(requests_per_minute=1)))
    mine = {"Authorization": f"Bearer {token}"}
    assert [client.get("/tasks", headers=mine).status_code for _ in range(2)] == [200, 429]
    r = client.patch(f"/admin/keys/{key.id}", json={"grants": {"limits": {"requests_per_minute": 5}}}, headers=ADMIN)
    assert r.status_code == 200 and r.json()["grants"]["limits"]["requests_per_minute"] == 5
    assert client.get("/tasks", headers=mine).status_code == 200
    # Taken off, they hold nothing.
    client.patch(f"/admin/keys/{key.id}", json={"grants": {}}, headers=ADMIN)
    assert client.get("/tasks", headers=mine).status_code == 200
    assert key.id not in app_module.app.state.limiter._keys
    r = client.patch(f"/admin/keys/{key.id}", json={"grants": {"limits": {"in_flight": 0}}}, headers=ADMIN)
    assert r.status_code == 422
