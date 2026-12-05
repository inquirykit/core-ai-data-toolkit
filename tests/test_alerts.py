"""Alert rules (alerts/): what the measures read, a rule firing once and resolving, its state kept across a restart,
and the routes."""

import asyncio
import math
import time

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from api import app as app_module
from alerts import FIRED, RESOLVED, Alerts, Rule, Sources
from db.tables import TableStore
from monitoring import MonitoringStore
from core.errors import Refused
from tasks.runner import Kind, TaskRunner
from tasks.store import Ended, TaskStore


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        yield c


class Heard:
    """The webhooks, as far as alerts use them: the events sent."""

    def __init__(self):
        self.declared, self.sent = [], []

    def declare(self, *events):
        self.declared.extend(events)

    async def send(self, event, data, extra_urls=()):
        self.sent.append((event, data))
        return 1


@pytest.fixture
def world(own_db, tmp_path):
    requests = MonitoringStore(own_db)
    tasks = TaskRunner(TaskStore(own_db, TableStore(own_db)))
    heard = Heard()
    yield Alerts(own_db, Sources(tasks, tmp_path, requests.window), heard), requests, tasks, heard
    requests.close()


def rule(**fields):
    return Rule(**{"name": "r", "threshold": 0, **fields})


def test_the_requests_measures_read_the_window(world):
    alerts, requests, _, _ = world
    for ms in (10, 20, 30):
        requests.record_request("m", "text-generation", "ok", ms, cold=False)
    requests.record_request("m", "text-generation", "error", 40, cold=False, error="RuntimeError")
    requests.record_request("m", "text-generation", "client_error", 5, cold=False, error="ValueError")
    requests.record_request("other", "text-generation", "ok", 1, cold=False)
    requests.flush()

    measured = asyncio.run(alerts.measure(rule(measure="error_rate", model_id="m", op=">", threshold=10)))
    assert measured == {"value": pytest.approx(20.0), "holds": True, "error": None}, "a client's error is not ours"
    assert asyncio.run(alerts.measure(rule(measure="requests")))["value"] == 6
    assert asyncio.run(alerts.measure(rule(measure="p95_ms", model_id="m", task="text-generation")))["value"] == pytest.approx(40, abs=4)
    # Nothing to judge: no requests of that model in the window.
    assert asyncio.run(alerts.measure(rule(measure="error_rate", model_id="none"))) == {
        "value": None, "holds": False, "error": None}


def test_the_task_measures_count_by_kind(world):
    alerts, _, tasks, _ = world

    async def scenario():
        tasks.add(Kind("probe", run=lambda task: None))
        failing, ok = await tasks.submit("probe"), await tasks.submit("probe")
        queued = await alerts.measure(rule(measure="tasks_queued", kind="probe"))
        never = await alerts.measure(rule(measure="hours_since_ok", kind="probe", threshold=25))
        for task, ended in ((failing, Ended("failed", error="broken")), (ok, Ended("succeeded"))):
            await tasks.store.claim(task["id"])
            await tasks.store.settle(task["id"], ended)
        return (queued, never, await alerts.measure(rule(measure="tasks_failed", kind="probe")),
                await alerts.measure(rule(measure="tasks_failed")),
                await alerts.measure(rule(measure="hours_since_ok", kind="probe", threshold=25)))

    queued, never, failed, failed_any, since = asyncio.run(scenario())
    assert queued["value"] == 2 and failed["value"] == 1 and failed_any["value"] == 1
    # Never succeeded is endlessly long ago: it fires (the API shows it as null).
    assert never == {"value": None, "holds": True, "error": None}
    assert since["value"] < 0.01 and since["holds"] is False


def test_a_rule_fires_once_resolves_and_keeps_its_state(world, own_db, tmp_path):
    alerts, requests, tasks, heard = world
    assert heard.declared == [FIRED, RESOLVED]
    asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)))
    now = time.time()

    asyncio.run(alerts.tick(now))
    [(event, data)] = heard.sent
    assert event == FIRED and data["id"] == "disk" and data["value"] > 0 and data["unit"] == "GB"
    state = asyncio.run(alerts.get("disk"))
    assert (state["state"], state["since"], state["checked"]) == ("firing", now, now)

    asyncio.run(alerts.tick(now + 5))  # not due
    asyncio.run(alerts.tick(now + 31))  # due, still firing: nothing sent
    assert len(heard.sent) == 1 and asyncio.run(alerts.get("disk"))["checked"] == now + 31

    # Changed, it keeps its state; the next check resolves it.
    asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=1e12, every_s=30)))
    assert asyncio.run(alerts.get("disk"))["state"] == "firing"
    asyncio.run(alerts.tick(now + 62))
    assert [e for e, _ in heard.sent] == [FIRED, RESOLVED]

    # A restart reads the state back: ok, sending nothing.
    again = Alerts(own_db, Sources(tasks, tmp_path, requests.window), Heard())
    assert asyncio.run(again.get("disk"))["state"] == "ok"
    asyncio.run(again.tick(now + 93))
    assert again.webhooks.sent == []


def test_the_disk_is_read_off_the_event_loop(world, monkeypatch):
    import shutil

    alerts, *_ = world
    seen = []
    disk_usage = shutil.disk_usage

    def reading(path):
        try:
            asyncio.get_running_loop()
            seen.append("on the loop")
        except RuntimeError:
            seen.append("on a thread")
        return disk_usage(path)

    monkeypatch.setattr(shutil, "disk_usage", reading)
    assert asyncio.run(alerts.measure(rule(measure="disk_free_gb")))["value"] > 0
    assert seen == ["on a thread"]


def test_a_change_whose_event_could_not_be_sent_is_told_at_the_next_check(world):
    alerts, requests, tasks, heard = world
    sending = heard.send

    async def fails_once(event, data, extra_urls=()):
        heard.send = sending
        raise RuntimeError("the queue is down")

    heard.send = fails_once
    asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)))
    now = time.time()
    asyncio.run(alerts.tick(now))  # the loop logs the failure
    assert heard.sent == [] and asyncio.run(alerts.get("disk"))["state"] != "firing"
    asyncio.run(alerts.tick(now + 31))
    assert [e for e, _ in heard.sent] == [FIRED] and asyncio.run(alerts.get("disk"))["state"] == "firing"


def test_a_measure_that_cannot_be_read_keeps_the_state_and_says_why(own_db, tmp_path):
    alerts = Alerts(own_db, Sources(TaskRunner(TaskStore(own_db, TableStore(own_db))), tmp_path), Heard())
    asyncio.run(alerts.put(rule(name="errors", measure="error_rate", threshold=5)))
    asyncio.run(alerts.tick())
    saved = asyncio.run(alerts.get("errors"))
    assert saved["state"] == "unknown" and "request log is off" in saved["error"] and saved["checked"]
    assert alerts.webhooks.sent == []
    # A disabled rule is not checked.
    asyncio.run(alerts.put(rule(name="errors", measure="error_rate", threshold=5, enabled=False)))
    checked = saved["checked"]
    asyncio.run(alerts.tick(checked + 3600))
    assert asyncio.run(alerts.get("errors"))["checked"] == checked


def test_a_rule_naming_a_kind_or_task_the_service_lacks_is_refused(world):
    alerts, _, tasks, _ = world
    tasks.add(Kind("backup", run=lambda task: None))
    with pytest.raises(Refused, match="No kind of task 'bakup': the kinds are backup"):
        asyncio.run(alerts.put(rule(name="old", measure="hours_since_ok", kind="bakup", threshold=25)))
    with pytest.raises(Refused, match="No task 'text-genration'"):
        asyncio.run(alerts.measure(rule(measure="error_rate", task="text-genration")))
    assert asyncio.run(alerts.put(rule(name="old", measure="hours_since_ok", kind="backup", threshold=25)))


def test_a_rule_takes_only_the_filters_its_measure_does():
    with pytest.raises(ValidationError, match="disk_free_gb takes no kind"):
        rule(measure="disk_free_gb", kind="backup")
    with pytest.raises(ValidationError, match="hours_since_ok needs kind"):
        rule(measure="hours_since_ok")
    with pytest.raises(ValidationError):
        rule(measure="requests", threshold=math.inf)
    assert rule(measure="error_rate", model_id="m", task="t").holds(None) is False


def test_the_routes(client, monkeypatch):
    body = {"name": "backup-age", "measure": "hours_since_ok", "kind": "backup", "threshold": 25,
            "description": "No backup for a day"}
    assert client.put("/admin/alerts/other", json=body).status_code == 400
    assert client.put("/admin/alerts/backup-age", json={**body, "model_id": "m"}).status_code == 422
    r = client.put("/admin/alerts/backup-age", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["state"] == "unknown" and r.json()["every_s"] == 60

    listed = client.get("/admin/alerts").json()
    assert [x["name"] for x in listed["rules"]] == ["backup-age"]
    assert {m["name"] for m in listed["measures"]} >= {"error_rate", "hours_since_ok", "disk_free_gb"}
    assert listed["events"] == ["alert.fired", "alert.resolved"]
    assert {"backup", "job", "run", "workflow", "webhook"} <= set(listed["kinds"])
    # Heard by WEBHOOK_URLS, or by an endpoint that names alert.fired (or nothing); the page says when nobody is.
    monkeypatch.setattr(client.app.state.webhooks, "urls", [])
    endpoints = client.get("/queue/webhooks").json()["endpoints"]
    heard = any(not e["events"] or "alert.fired" in e["events"] for e in endpoints)
    assert client.get("/admin/alerts").json()["heard"] is heard
    monkeypatch.setattr(client.app.state.webhooks, "urls", ["https://example.com/hook"])
    assert client.get("/admin/alerts").json()["heard"] is True
    # Rules' events are among those a webhook endpoint may name.
    assert {"alert.fired", "alert.resolved", "import.finished", "vectors.finished", "copy.finished"} <= set(
        client.get("/queue/webhooks").json()["events"])

    # A check reads now and changes nothing. It holds while no backup was ever made; one an earlier test of this process
    # made is seconds old.
    checked = client.post("/admin/alerts/check", json=body).json()
    assert checked["error"] is None and checked["holds"] is (checked["value"] is None), checked
    assert client.get("/admin/alerts").json()["rules"][0]["state"] == "unknown"

    assert client.delete("/admin/alerts/backup-age").status_code == 204
    assert client.delete("/admin/alerts/backup-age").status_code == 404
