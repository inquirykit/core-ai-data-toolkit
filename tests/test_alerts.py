"""Alert rules (alerts/): what the measures read, a rule firing once and resolving, its state kept across a restart,
and the routes."""

import asyncio
import math
import time

import pytest
from pydantic import ValidationError

from alerts import FIRED, RESOLVED, Alerts, Rule, Sources, rules
from db.tables import TableStore
from monitoring import MonitoringStore
from core.errors import Refused
from tasks.runner import Kind, TaskRunner
from tasks.store import Ended, TaskStore


class Heard:
    """The webhooks, as far as alerts use them: the events sent, and their webhook-ids."""

    def __init__(self):
        self.declared, self.sent, self.ids = [], [], []

    def declare(self, *events):
        self.declared.extend(events)

    async def send_each(self, event, items, extra_urls=(), only=None, ids=None, priority="normal"):
        self.sent.extend((event, data) for data in items)
        self.ids.extend(ids or ())
        return len(items)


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
    # Too few requests to judge: one of the five m's failed.
    assert asyncio.run(alerts.measure(rule(measure="error_rate", model_id="m", min_requests=6)))["value"] is None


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


def test_a_firing_rule_disabled_or_deleted_is_resolved(world):
    """A receiver's incident is closed when the rule that opened it stops being checked: alert.resolved, saying why,
    and the rule's state ok, so enabled again it fires again."""
    alerts, _, _, heard = world
    firing = rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)
    asyncio.run(alerts.put(firing))
    now = time.time()
    asyncio.run(alerts.tick(now))
    assert [e for e, _ in heard.sent] == [FIRED]

    off = asyncio.run(alerts.put(firing.model_copy(update={"enabled": False})))
    assert [e for e, _ in heard.sent] == [FIRED, RESOLVED]
    assert heard.sent[-1][1]["id"] == "disk" and heard.sent[-1][1]["reason"] == "disabled"
    assert off["state"] == "ok" and off["enabled"] is False
    asyncio.run(alerts.put(firing.model_copy(update={"enabled": False})))  # not firing: nothing more
    assert len(heard.sent) == 2

    asyncio.run(alerts.put(firing))
    asyncio.run(alerts.tick(now + 31))
    assert [e for e, _ in heard.sent] == [FIRED, RESOLVED, FIRED]
    asyncio.run(alerts.delete("disk"))
    assert [e for e, _ in heard.sent] == [FIRED, RESOLVED, FIRED, RESOLVED]
    assert heard.sent[-1][1]["reason"] == "deleted"

    asyncio.run(alerts.put(rule(name="quiet", measure="disk_free_gb", op="<", threshold=0)))
    asyncio.run(alerts.tick(now + 62))
    asyncio.run(alerts.delete("quiet"))  # ok: nothing to resolve
    assert len(heard.sent) == 4


def slow_reads(monkeypatch, alerts):
    """The measure's read waits for the gate (a slow window query); ``reading`` is set as it starts."""
    gate, reading = asyncio.Event(), asyncio.Event()
    read = alerts._read

    async def slow(r, now):
        reading.set()
        await gate.wait()
        return await read(r, now)

    monkeypatch.setattr(alerts, "_read", slow)
    return gate, reading


def test_a_firing_rule_disabled_while_it_is_checked_stays_resolved(world, monkeypatch):
    alerts, _, _, heard = world
    disk = rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)

    async def run():
        await alerts.put(disk)
        now = time.time()
        await alerts.tick(now)
        gate, reading = slow_reads(monkeypatch, alerts)
        check = asyncio.ensure_future(alerts.tick(now + 31))
        await reading.wait()
        off = asyncio.ensure_future(alerts.put(disk.model_copy(update={"enabled": False})))
        await asyncio.sleep(0.05)
        gate.set()
        await check
        assert (await off)["state"] == "ok" and (await alerts.get("disk"))["state"] == "ok"
        monkeypatch.undo()
        await alerts.put(disk)
        await alerts.tick(now + 62)
        assert [e for e, _ in heard.sent] == [FIRED, RESOLVED, FIRED]

    asyncio.run(run())


@pytest.mark.parametrize("change", ["delete", "disable"])
def test_a_rule_deleted_or_disabled_while_it_is_checked_does_not_fire(world, monkeypatch, change):
    alerts, _, _, heard = world
    disk = rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)

    async def run():
        await alerts.put(disk)
        gate, reading = slow_reads(monkeypatch, alerts)
        check = asyncio.ensure_future(alerts.tick(time.time()))
        await reading.wait()
        changed = asyncio.ensure_future(alerts.delete("disk") if change == "delete"
                                        else alerts.put(disk.model_copy(update={"enabled": False})))
        await asyncio.sleep(0.05)
        gate.set()
        await check
        await changed
        assert heard.sent == []
        if change == "disable":
            assert (await alerts.get("disk"))["state"] != "firing"

    asyncio.run(run())


def test_saves_contend_in_one_loop_then_in_another(world):
    """The app's lifespan runs in a new loop for each TestClient: the rules' lock serves whichever loop is running."""
    alerts, _, _, heard = world
    sending = heard.send_each

    async def slow_send(event, items, **kw):
        await asyncio.sleep(0.02)
        return await sending(event, items, **kw)

    heard.send_each = slow_send
    disk = rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)

    async def contended():
        await alerts.put(disk)
        await alerts.tick(time.time() + 3600)  # firing, so a disable sends, and holds the lock while it does
        off = disk.model_copy(update={"enabled": False})
        await asyncio.gather(alerts.put(off), alerts.put(off), alerts.delete("disk"))

    asyncio.run(contended())
    asyncio.run(contended())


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


def test_a_change_of_state_is_logged(world, caplog):
    import logging

    alerts, *_ = world
    asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)))
    now = time.time()
    with caplog.at_level(logging.INFO, logger="alerts.rules"):
        asyncio.run(alerts.tick(now))
        asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=1e12, every_s=30)))
        asyncio.run(alerts.tick(now + 31))
    said = [r.getMessage() for r in caplog.records if r.name == "alerts.rules"]
    assert len(said) == 2 and said[0].startswith("Alert disk fired") and said[1].startswith("Alert disk resolved")


def test_a_change_whose_event_could_not_be_sent_is_told_at_the_next_check(world):
    alerts, requests, tasks, heard = world
    sending = heard.send_each

    async def fails_once(event, items, **kw):
        heard.send_each = sending
        raise RuntimeError("the queue is down")

    heard.send_each = fails_once
    asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)))
    now = time.time()
    asyncio.run(alerts.tick(now))  # the loop logs the failure
    assert heard.sent == [] and asyncio.run(alerts.get("disk"))["state"] != "firing"
    asyncio.run(alerts.tick(now + 31))
    assert [e for e, _ in heard.sent] == [FIRED] and asyncio.run(alerts.get("disk"))["state"] == "firing"


def test_a_rule_fires_only_once_it_has_held_for_s_and_the_incident_names_its_messages(world):
    alerts, _, _, heard = world
    disk = rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30, for_s=60)
    asyncio.run(alerts.put(disk))
    now = time.time()
    asyncio.run(alerts.tick(now))
    asyncio.run(alerts.tick(now + 31))
    assert asyncio.run(alerts.get("disk"))["state"] == "pending" and heard.sent == []
    # Stopped holding before for_s: ok again, silently; then it holds afresh.
    asyncio.run(alerts.put(disk.model_copy(update={"threshold": 1e12})))
    asyncio.run(alerts.tick(now + 62))
    asyncio.run(alerts.put(disk))
    asyncio.run(alerts.tick(now + 93))
    asyncio.run(alerts.tick(now + 124))
    assert asyncio.run(alerts.get("disk"))["state"] == "pending" and heard.sent == []
    asyncio.run(alerts.tick(now + 155))
    saved = asyncio.run(alerts.get("disk"))
    assert saved["state"] == "firing" and saved["since"] == now + 155
    [(event, data)] = heard.sent
    assert event == FIRED and data["incident"] == saved["incident"] == f"disk-{round((now + 93) * 1000)}"

    asyncio.run(alerts.delete("disk"))
    assert heard.sent[-1][1]["incident"] == saved["incident"]
    assert heard.ids == [f"msg_{saved['incident']}_firing", f"msg_{saved['incident']}_ok"]


def test_a_change_told_again_keeps_its_webhook_id(world):
    alerts, _, _, heard = world
    asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)))
    note = alerts._note
    alerts._note = lambda name, state: (_ for _ in ()).throw(RuntimeError("the database is gone"))
    now = time.time()
    asyncio.run(alerts.tick(now))  # told, not kept
    alerts._note = note
    asyncio.run(alerts.tick(now + 31))
    assert [e for e, _ in heard.sent] == [FIRED, FIRED] and heard.ids[0] == heard.ids[1]


def test_a_rule_still_firing_is_told_again_every_repeat_s(world):
    alerts, _, _, heard = world
    asyncio.run(alerts.put(rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30, repeat_s=60)))
    now = time.time()
    for t in (0, 31, 62, 93, 124):
        asyncio.run(alerts.tick(now + t))
    assert [(e, d.get("repeat")) for e, d in heard.sent] == [(FIRED, None), (FIRED, True), (FIRED, True)]
    assert {d["incident"] for _, d in heard.sent} == {heard.sent[0][1]["incident"]} and len(set(heard.ids)) == 3
    assert heard.sent[1][1]["since"] == now and [c["state"] for c in asyncio.run(alerts.get("disk"))["history"]] == [
        "firing"], "a repeat is no change"


def test_a_rule_keeps_its_last_changes_told(world, monkeypatch):
    monkeypatch.setattr(rules, "HISTORY", 3)
    alerts, _, _, _ = world
    firing = rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30)
    now = time.time()
    for i in range(2):
        asyncio.run(alerts.put(firing))
        asyncio.run(alerts.tick(now + 100 * i))
        asyncio.run(alerts.put(firing.model_copy(update={"enabled": False})))
    history = asyncio.run(alerts.get("disk"))["history"]
    assert [(c["state"], c.get("reason")) for c in history] == [("ok", "disabled"), ("firing", None), ("ok", "disabled")]
    assert history[0]["incident"] == history[1]["incident"] != history[2]["incident"]
    assert history[1]["at"] == now + 100 and history[1]["value"] > 0


def test_a_disabled_pending_rule_starts_afresh(world):
    alerts, _, _, heard = world
    disk = rule(name="disk", measure="disk_free_gb", op=">", threshold=0, every_s=30, for_s=60)
    asyncio.run(alerts.put(disk))
    now = time.time()
    asyncio.run(alerts.tick(now))
    asyncio.run(alerts.put(disk.model_copy(update={"enabled": False})))
    assert asyncio.run(alerts.get("disk"))["state"] == "ok"
    asyncio.run(alerts.put(disk))
    asyncio.run(alerts.tick(now + 3600))
    assert asyncio.run(alerts.get("disk"))["state"] == "pending" and heard.sent == []


def test_no_data_and_an_unreadable_measure_do_as_the_rule_says(own_db, tmp_path):
    heard = Heard()
    alerts = Alerts(own_db, Sources(TaskRunner(TaskStore(own_db, TableStore(own_db))), tmp_path), heard)
    asyncio.run(alerts.put(rule(name="errors", measure="error_rate", threshold=5, unreadable="firing")))
    asyncio.run(alerts.tick())
    saved = asyncio.run(alerts.get("errors"))
    assert saved["state"] == "firing" and "request log is off" in saved["error"]
    assert heard.sent[0][1]["error"] == saved["error"]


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


def test_a_window_longer_than_the_request_log_keeps_is_refused(own_db, tmp_path):
    """The request log keeps MONITORING_RETENTION_DAYS: a longer window would read less than it says, silently."""
    requests = MonitoringStore(own_db)
    tasks = TaskRunner(TaskStore(own_db, TableStore(own_db)))
    alerts = Alerts(own_db, Sources(tasks, tmp_path, requests.window, requests_days=1), Heard())
    with pytest.raises(Refused, match="longer than the request log keeps"):
        asyncio.run(alerts.put(rule(name="slow", measure="p95_ms", window_s=2 * 86400)))
    assert asyncio.run(alerts.put(rule(name="slow", measure="p95_ms", window_s=86400)))
    # The task queue is not the request log.
    assert asyncio.run(alerts.put(rule(name="failing", measure="tasks_failed", window_s=2 * 86400)))
    # One saved while the log kept a week, read once it keeps a day (a restart): its check says why, and fires
    # nothing; it can still be disabled.
    week = Alerts(own_db, Sources(tasks, tmp_path, requests.window, requests_days=7), Heard())
    quiet = rule(name="quiet", measure="requests", op="<", threshold=1, window_s=2 * 86400)
    asyncio.run(week.put(quiet))
    heard = Heard()
    day = Alerts(own_db, Sources(tasks, tmp_path, requests.window, requests_days=1), heard)
    asyncio.run(day.tick(time.time()))
    saved = asyncio.run(day.get("quiet"))
    assert saved["state"] == "unknown" and "longer than the request log keeps" in saved["error"]
    assert heard.sent == []
    assert asyncio.run(day.put(quiet.model_copy(update={"enabled": False})))["enabled"] is False
    requests.close()


def test_a_rule_takes_only_the_filters_its_measure_does():
    with pytest.raises(ValidationError, match="disk_free_gb takes no kind"):
        rule(measure="disk_free_gb", kind="backup")
    with pytest.raises(ValidationError, match="hours_since_ok needs kind"):
        rule(measure="hours_since_ok")
    with pytest.raises(ValidationError):
        rule(measure="requests", threshold=math.inf)
    with pytest.raises(ValidationError, match="disk_free_gb takes no min_requests"):
        rule(measure="disk_free_gb", min_requests=5)
    assert rule(measure="error_rate", model_id="m", task="t").holds(None) is False
    # What a check with no value does: as the rule says.
    assert rule(measure="error_rate", no_data="firing").holds(None) is True
    assert rule(measure="error_rate", no_data="keep").holds(None) is None
    assert rule(measure="error_rate").holds(None, "off") is None
    assert rule(measure="error_rate", unreadable="ok").holds(3.0, "off") is False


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
