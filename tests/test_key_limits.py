"""A client key's limits (access/grants.py's KeyLimits, access/limits.py): requests and inputs a minute and requests in
flight, refused 429 with Retry-After by the middleware."""

import asyncio

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants, KeyUsage
from access.grants import KeyLimits
from access.limits import Limiter
from api import app as app_module
from core.config import Config
from models.families.generic.transformers_model import TransformersModel
from tests.fakes import FakeModel, swapped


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


def test_inputs_are_taken_once_a_request_ran_and_the_next_waits_for_them():
    limiter, limits = Limiter(), KeyLimits(inputs_per_minute=10)
    assert limiter.admit("k", limits, now=0) is None
    limiter.charge("k", 25, now=0)
    assert limiter.admit("k", limits, now=0) == 96
    assert limiter.admit("k", limits, now=96) is None


def test_a_key_without_limits_is_never_counted():
    limiter = Limiter()
    assert limiter.admit("k", KeyLimits()) is None
    limiter.charge("k", 1_000)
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


def test_a_key_over_its_requests_a_minute_gets_429_and_is_counted_throttled(client, keys):
    key, token = keys._make("worker", grants=Grants(limits=KeyLimits(requests_per_minute=2)))
    mine = {"Authorization": f"Bearer {token}"}
    assert [client.get("/tasks", headers=mine).status_code for _ in range(2)] == [200, 200]
    r = client.get("/tasks", headers=mine)
    assert r.status_code == 429 and 1 <= int(r.headers["Retry-After"]) <= 30
    assert "over its limits" in r.json()["detail"]
    # The admin's key is never limited.
    assert client.get("/tasks", headers={"X-API-Key": "admin-key"}).status_code == 200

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


def test_limits_are_changed_with_the_keys_grants(client, keys):
    key, _ = keys._make("worker")
    r = client.patch(f"/admin/keys/{key.id}", json={"grants": {"limits": {"in_flight": 4}}},
                     headers={"X-API-Key": "admin-key"})
    assert r.status_code == 200 and r.json()["grants"]["limits"]["in_flight"] == 4
    r = client.patch(f"/admin/keys/{key.id}", json={"grants": {"limits": {"in_flight": 0}}},
                     headers={"X-API-Key": "admin-key"})
    assert r.status_code == 422
