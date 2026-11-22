"""The client keys' usage (access/usage.py): each key's requests by route and hour, counted by the middleware and
written each minute, and GET /admin/keys/usage."""

import asyncio
import time

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, KeyUsage
from access.usage import TABLE
from api import app as app_module
from core.config import Config

ADMIN = {"X-API-Key": "admin-key"}
HOUR = 3600


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def stores(own_db, monkeypatch):
    """Stores of their own in place of the app's, so the keys made here lock no other test's client routes."""
    keys, usage = ClientKeys(own_db), KeyUsage(own_db, retention_days=90)
    keys._load()
    monkeypatch.setattr(app_module.app.state, "client_keys", keys)
    monkeypatch.setattr(app_module.app.state, "key_usage", usage)
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    return keys, usage


def rows(usage):
    return {(r["key_id"], r["route"]): r for r in usage._select(f"SELECT * FROM {TABLE}")}


def test_counts_add_up_in_their_hour_and_a_failed_write_gives_them_back(own_db, monkeypatch):
    usage = KeyUsage(own_db, retention_days=1)
    at = 10 * HOUR + 5
    usage.count("k1", "GET /tasks", 200, 2.0, at)
    usage.count("k1", "GET /tasks", 429, 1.0, at)
    usage.count("k1", "POST /inference", 503, 4.0, at + HOUR)
    asyncio.run(usage.flush())
    usage.count("k1", "GET /tasks", 404, 3.0, at + 60)
    asyncio.run(usage.flush())
    tasks = [r for r in usage._select(f"SELECT * FROM {TABLE} ORDER BY hour, route")]
    assert [(r["hour"], r["route"], r["ok"], r["refused"], r["throttled"], r["failed"], r["duration_ms"]) for r in tasks] == [
        (10 * HOUR, "GET /tasks", 1, 1, 1, 0, 5.0), (11 * HOUR, "POST /inference", 0, 0, 0, 1, 4.0)]

    def broken(counts):
        raise RuntimeError("disk full")

    monkeypatch.setattr(usage, "add", broken)
    usage.count("k1", "GET /tasks", 200, 1.0, at)
    with pytest.raises(RuntimeError):
        asyncio.run(usage.flush())
    usage.count("k1", "GET /tasks", 200, 1.0, at)
    assert usage._counts == {(10 * HOUR, "k1", "GET /tasks"): [2, 0, 0, 0, 2.0]}

    # Hours older than the retention go, this one stays.
    monkeypatch.undo()
    usage.count("k1", "GET /tasks", 200, 1.0, time.time())
    usage._counts.pop((10 * HOUR, "k1", "GET /tasks"))
    asyncio.run(usage.flush())
    assert usage._prune() == 2
    assert [r["route"] for r in usage._select(f"SELECT * FROM {TABLE}")] == ["GET /tasks"]


def test_each_client_counts_under_its_key_and_the_admin_not_at_all(client, stores):
    keys, usage = stores
    live, live_token = keys._make("worker-1")
    revoked, revoked_token = keys._make("worker-2")
    keys._revoke(revoked.id)
    for headers in ({"Authorization": f"Bearer {live_token}"}, {"X-API-Key": live_token}):
        assert client.get("/tasks", headers=headers).status_code == 200
    assert client.get("/tasks", headers={"Authorization": f"Bearer {revoked_token}"}).status_code == 401
    assert client.get("/tasks", headers={"X-API-Key": "aitk_00000000_nope"}).status_code == 401
    assert client.get("/no/such/path", headers={"X-API-Key": live_token}).status_code == 404
    # A method the route does not take names no route: the client makes it up.
    assert client.request("FOO", "/tasks", headers={"X-API-Key": live_token}).status_code == 405
    assert client.get("/tasks", headers=ADMIN).status_code == 200
    assert client.get("/tasks").status_code == 401
    asyncio.run(usage.flush())

    counted = {k: (r["ok"], r["refused"]) for k, r in rows(usage).items()}
    assert counted == {(live.id, "GET /tasks"): (2, 0), (revoked.id, "GET /tasks"): (0, 1),
                       ("unknown", "GET /tasks"): (0, 1), (live.id, "(no route)"): (0, 2), ("none", "GET /tasks"): (0, 1)}


def test_api_key_counts_as_its_own(client, stores, monkeypatch):
    _, usage = stores
    monkeypatch.setattr(Config, "API_KEY", "plain-client-key")
    assert client.get("/tasks", headers={"X-API-Key": "plain-client-key"}).status_code == 200
    asyncio.run(usage.flush())
    assert list(rows(usage)) == [("api_key", "GET /tasks")]


def test_the_usage_route_names_each_key_over_a_range(client, stores):
    keys, usage = stores
    key, _ = keys._make("worker-1")
    now = time.time()
    usage.count(key.id, "GET /tasks", 200, 2.0, now)
    usage.count(key.id, "POST /inference", 200, 5.0, now)
    usage.count(key.id, "POST /inference", 200, 5.0, now)
    usage.count("unknown", "GET /tasks", 401, 1.0, now)
    usage.count(key.id, "GET /tasks", 200, 2.0, now - 3 * 86400)
    asyncio.run(usage.flush())

    body = client.get("/admin/keys/usage", headers=ADMIN).json()
    assert body["retention_days"] == 90
    assert [(r["key_id"], r["name"], r["route"], r["ok"]) for r in body["usage"]] == [
        (key.id, "worker-1", "POST /inference", 2), (key.id, "worker-1", "GET /tasks", 1), ("unknown", None, "GET /tasks", 0)]
    week = client.get("/admin/keys/usage", params={"since": now - 7 * 86400, "key_id": key.id}, headers=ADMIN).json()
    assert [(r["route"], r["ok"]) for r in week["usage"]] == [("GET /tasks", 2), ("POST /inference", 2)]
    assert client.get("/admin/keys/usage", params={"since": 1e300}, headers=ADMIN).json()["usage"] == []
    assert client.get("/admin/keys/usage", headers={"X-API-Key": "nope"}).status_code == 401
