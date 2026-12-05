"""Schedules (cron and interval) and webhooks on finished jobs and runs."""

import asyncio
import json
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

import tests.fake_jobs  # noqa: F401  registers the test-* jobs
from api import app as app_module
from api.settings import check_secret_name
from tasks import schedule
from tasks.runner import TaskRunner
from tasks.store import Ended
from tests.test_jobs import wait
from tests.waits import until, until_async


# ---------------------------------------------------------------------- cron
def test_cron_fields_are_parsed():
    minutes, hours, days, months, weekdays = schedule.parse_cron("*/15 3,4 1-5 * 7")
    assert minutes == {0, 15, 30, 45} and hours == {3, 4} and days == {1, 2, 3, 4, 5}
    assert months == set(range(1, 13)) and weekdays == {0}, "7 is Sunday, like 0"
    assert schedule.parse_cron("5/20 * * * *")[0] == {5, 25, 45}
    for bad in ("* * *", "60 * * * *", "a * * * *", "*/0 * * * *", "5-3 * * * *", "* * 0 * *"):
        with pytest.raises(ValueError):
            schedule.parse_cron(bad)


def ts(*parts):
    return datetime(*parts).timestamp()


def test_next_run_follows_cron_in_local_time():
    # Daily at 03:00: from 2026-10-17 10:00 the next is the 18th at 03:00.
    assert schedule.next_run("0 3 * * *", ts(2026, 10, 17, 10, 0)) == ts(2026, 10, 18, 3, 0)
    # Every 15 minutes: the next quarter after 10:07 is 10:15; exactly on 10:15 moves to 10:30.
    assert schedule.next_run("*/15 * * * *", ts(2026, 10, 17, 10, 7)) == ts(2026, 10, 17, 10, 15)
    assert schedule.next_run("*/15 * * * *", ts(2026, 10, 17, 10, 15)) == ts(2026, 10, 17, 10, 30)
    # Mondays at 09:00 (2026-10-17 is a Saturday).
    assert schedule.next_run("0 9 * * 1", ts(2026, 10, 17, 10, 0)) == ts(2026, 10, 19, 9, 0)
    # Both day fields restricted: the 1st of the month OR a Monday, whichever first.
    assert schedule.next_run("0 9 1 * 1", ts(2026, 10, 17, 10, 0)) == ts(2026, 10, 19, 9, 0)
    assert schedule.next_run("0 9 18 * 1", ts(2026, 10, 17, 10, 0)) == ts(2026, 10, 18, 9, 0)
    with pytest.raises(ValueError):
        schedule.next_run("0 0 30 2 *", ts(2026, 1, 1))
    assert schedule.Cadence(interval_s=600).next(100.0) == 700.0
    assert schedule.Cadence(cron="0 3 * * *").describe() == "cron 0 3 * * *"
    assert schedule.Cadence(interval_s=7200).describe() == "every 2h"


@pytest.mark.parametrize("given, detail", [
    ({}, "give cron or interval_s"),
    ({"cron": "", "interval_s": None}, "give cron or interval_s"),
    ({"cron": "0 3 * * *", "interval_s": 60}, "not both"),
    ({"cron": "* *"}, "five fields"),
    ({"cron": "99 * * * *"}, "outside 0-59"),
    ({"cron": "0 0 30 2 *"}, "never matches"),
    ({"interval_s": 30}, "greater than or equal to 60"),
    # The pages show an interval in minutes, hours or days and save it back as whole seconds, so it stays as saved.
    ({"interval_s": 90.5}, "valid integer"),
])
def test_a_cadence_is_one_cron_that_matches_or_one_whole_interval_of_a_minute_or_more(given, detail):
    with pytest.raises(ValidationError, match=detail):
        schedule.Cadence(**given)
    assert schedule.Cadence(interval_s=90.0).interval_s == 90
    assert schedule.Cadence(cron="", interval_s=60).cron is None


ROUTES = {"POST /jobs/schedules": {"job": "test-echo", "params": {"text": "x"}},
          "POST /admin/evals/schedules": {"dataset_id": "d1", "model_id": "m"},
          "PUT /admin/backups/schedule": {},
          "POST /workflows": None}


@pytest.mark.parametrize("route", ROUTES)
def test_every_route_that_takes_a_cadence_refuses_a_bad_one_as_its_body_is_read(client, route):
    method, path = route.split()
    cadence = {"interval_s": 30}
    if ROUTES[route] is None:  # a workflow's, in its trigger
        from tests.test_workflows import edge, read, spec, write
        body = spec([read(), write("K", "x")], [edge("A", "K")], name="Every 30 s", trigger=cadence)
    else:
        body = {**ROUTES[route], **cadence}
    r = client.request(method, path, json=body)
    assert r.status_code == 422, r.text
    assert "interval_s" in r.json()["detail"][0]["loc"], r.text


@pytest.fixture
def new_york(monkeypatch):
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is Unix only")
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_next_run_when_the_clock_goes_back(new_york):
    # On 2026-11-01 New York's 01:00-02:00 comes twice.
    first, second = (datetime(2026, 11, 1, 1, 10, fold=fold).timestamp() for fold in (0, 1))
    assert schedule.next_run("*/15 * * * *", first) == datetime(2026, 11, 1, 1, 15).timestamp()
    assert schedule.next_run("*/15 * * * *", second) == datetime(2026, 11, 1, 2, 0).timestamp()


# -------------------------------------------------------------------- routes
@pytest.fixture
def client():
    with TestClient(app_module.app) as c:
        yield c


def test_schedules_are_created_run_and_deleted(client, monkeypatch):
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", True)  # its webhook_url is this host's
    r = client.post("/jobs/schedules", json={"name": "nightly", "job": "test-echo", "params": {"text": "hi", "steps": 1},
                                             "cron": "0 3 * * *", "webhook_url": "http://127.0.0.1:9/hook"})
    assert r.status_code == 201, r.text
    sched = r.json()
    assert sched["name"] == "nightly" and sched["enabled"] is True and sched["last_status"] is None
    assert sched["next_run"] > time.time() and sched["interval_s"] is None
    assert [s["id"] for s in client.get("/jobs/schedules").json()["schedules"]] == [sched["id"]]

    assert sched["retries"] == 0 and sched["timeout_s"] is None

    # Run now: the job carries the schedule, its webhook URL and retries; the planned next run stays.
    client.put(f"/jobs/schedules/{sched['id']}", json={**{k: sched[k] for k in ("name", "job", "params", "cron", "webhook_url")},
                                                       "retries": 2, "retry_delay_s": 5, "timeout_s": 600})
    r = client.post(f"/jobs/schedules/{sched['id']}/run")
    assert r.status_code == 202, r.text
    job = r.json()
    assert job["schedule_id"] == sched["id"] and job["webhook_url"] == "http://127.0.0.1:9/hook"
    assert (job["retries"], job["retry_delay_s"], job["timeout_s"]) == (2, 5, 600)
    wait(client, job["id"])
    again = client.get(f"/jobs/schedules/{sched['id']}").json()
    assert again["last_task_id"] == job["id"] and again["last_status"] == "succeeded"
    assert again["next_run"] == sched["next_run"]

    # Update: switch to an interval, disabled, which clears the next run.
    r = client.put(f"/jobs/schedules/{sched['id']}", json={"job": "test-echo", "params": {"text": "x"}, "interval_s": 3600, "enabled": False})
    assert r.status_code == 200, r.text
    assert r.json()["cron"] is None and r.json()["interval_s"] == 3600 and r.json()["next_run"] is None
    assert r.json()["name"] == "test-echo", "an empty name falls back to the job's"

    assert client.delete(f"/jobs/schedules/{sched['id']}").status_code == 204
    assert client.get(f"/jobs/schedules/{sched['id']}").status_code == 404
    assert client.get("/jobs/schedules").json()["schedules"] == []


def test_every_kinds_schedules_are_in_one_list(client):
    """GET /queue/schedules holds a job's schedule and the backup's alike, each with its kind; a kind's own list keeps
    to its own."""
    job = client.post("/jobs/schedules", json={"name": "all", "job": "test-echo", "params": {"text": "hi"},
                                               "cron": "0 3 * * *"}).json()
    backup = client.put("/admin/backups/schedule", json={"interval_s": 3600}).json()["schedule"]
    try:
        listed = {s["id"]: s for s in client.get("/queue/schedules").json()["schedules"]}
        assert (listed[job["id"]]["kind"], listed[job["id"]]["job"]) == ("job", "test-echo")
        assert listed[backup["id"]]["kind"] == "backup" and listed[backup["id"]]["next_run"] > time.time()
        assert backup["id"] not in {s["id"] for s in client.get("/jobs/schedules").json()["schedules"]}
    finally:
        client.delete(f"/jobs/schedules/{job['id']}")
        client.put("/admin/backups/schedule", json={})


def test_a_change_that_leaves_the_cadence_keeps_the_next_run(client, monkeypatch):
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", True)  # its webhook_url is this host's
    """Each save pushed the next run a whole period out: an hourly schedule saved more often never ran."""
    body = {"job": "test-echo", "params": {"text": "x"}, "interval_s": 3600}
    sched = client.post("/jobs/schedules", json=body).json()
    hooked = client.put(f"/jobs/schedules/{sched['id']}", json={**body, "webhook_url": "http://127.0.0.1:9/hook"})
    assert hooked.json()["next_run"] == sched["next_run"]
    # A new cadence counts from now; so does a schedule switched off and on again.
    assert client.put(f"/jobs/schedules/{sched['id']}", json={**body, "interval_s": 7200}).json()["next_run"] \
        == pytest.approx(time.time() + 7200, abs=5)
    assert client.put(f"/jobs/schedules/{sched['id']}", json={**body, "enabled": False}).json()["next_run"] is None
    assert client.put(f"/jobs/schedules/{sched['id']}", json=body).json()["next_run"] \
        == pytest.approx(time.time() + 3600, abs=5)
    client.delete(f"/jobs/schedules/{sched['id']}")


@pytest.mark.parametrize("body, detail", [
    ({"job": "test-echo", "params": {}, "interval_s": 60}, "text"),
    ({"job": "no-such-job", "params": {}, "interval_s": 60}, "no-such-job"),
])
def test_a_schedule_of_a_job_that_is_not_there_or_of_params_it_refuses_is_refused(client, body, detail):
    r = client.post("/jobs/schedules", json=body)
    assert r.status_code == 400, r.text
    assert detail in r.json()["detail"]


def test_due_schedules_submit_their_job_once(client):
    runner = client.app.state.jobs
    sched = client.post("/jobs/schedules", json={"job": "test-echo", "params": {"text": "tick", "steps": 1}, "interval_s": 60}).json()
    # Not due yet.
    assert client.portal.call(runner.scheduler.tick) == []
    client.portal.call(runner.tasks.store.mark_schedule_run, sched["id"], 0, None, time.time() - 1)
    submitted = client.portal.call(runner.scheduler.tick)
    assert [j["schedule_id"] for j in submitted] == [sched["id"]]
    row = client.get(f"/jobs/schedules/{sched['id']}").json()
    assert row["last_task_id"] == submitted[0]["id"] and row["next_run"] > time.time() + 50
    # Due again while that job is still going: skipped, next run moved on.
    client.portal.call(runner.tasks.store.mark_schedule_run, sched["id"], 0, None, time.time() - 1)
    client.portal.call(runner.tasks.store.claim, submitted[0]["id"])  # pretend it runs
    assert client.portal.call(runner.scheduler.tick) == []
    assert client.get(f"/jobs/schedules/{sched['id']}").json()["next_run"] > time.time() + 50
    client.portal.call(runner.tasks.store.settle, submitted[0]["id"], Ended("succeeded"))
    client.delete(f"/jobs/schedules/{sched['id']}")


def test_any_kind_that_declares_itself_is_scheduled_and_one_undeclared_is_left_alone(own_db):
    from core.errors import Refused
    from db.tables import TableStore
    from tasks.store import TaskStore

    store = TaskStore(own_db, TableStore(own_db))

    async def submit(name, params, **fields):
        return await store.insert(f"t{time.time_ns()}", name, params, schedule_id=fields["schedule_id"], kind="echo")

    def check(name, params):
        if not name.strip():
            raise ValueError("an echo needs something to say")
        return name.upper(), {**params, "checked": True}

    echo = schedule.Schedulable("echo", check=check, submit=submit)
    job = schedule.Schedulable("job", check=lambda name, params: (name, params), submit=submit)

    async def go():
        both = schedule.Scheduler(TaskRunner(store))
        both.add(echo)
        both.add(job)
        said = await both.create(schedule.ScheduleSpec(job="hello", params={"n": 1}, interval_s=60), "echo")
        assert (said["kind"], said["job"], said["params"], said["name"]) == ("echo", "HELLO", {"n": 1, "checked": True}, "HELLO")
        for kind, runs, detail in (("nope", "x", "cannot be scheduled"), ("echo", " ", "something to say")):
            with pytest.raises(Refused, match=detail):
                await both.create(schedule.ScheduleSpec(job=runs, interval_s=60), kind)
        # A schedule made without a kind is a job's.
        jobs = await both.create(schedule.ScheduleSpec(job="nightly", interval_s=60))
        assert jobs["kind"] == "job"

        # A service that declares only echo: the job's schedule is neither submitted nor moved on.
        only_echo = schedule.Scheduler(TaskRunner(store))
        only_echo.add(echo)
        later = time.time() + 120
        submitted = await only_echo.tick(now=later)
        assert [(t["kind"], t["job"], t["schedule_id"]) for t in submitted] == [("echo", "HELLO", said["id"])]
        assert (await store.schedule(jobs["id"]))["next_run"] == jobs["next_run"]
        with pytest.raises(Refused, match="cannot be scheduled"):
            await only_echo.run(jobs["id"])

    asyncio.run(go())


def test_a_schedule_saved_as_a_tick_marks_its_run_keeps_the_mark(own_db):
    """A save reads the schedule, then writes it: a tick between the two must not have its run put back as due, or
    the next tick submits that run again."""
    from db.tables import TableStore
    from tasks.store import TaskStore

    store = TaskStore(own_db, TableStore(own_db))
    submitted = []

    async def submit(name, params, **fields):
        submitted.append(name)
        return await store.insert(f"t{time.time_ns()}", name, params, schedule_id=fields["schedule_id"], kind="echo")

    async def go():
        scheduler = schedule.Scheduler(TaskRunner(store))
        scheduler.add(schedule.Schedulable("echo", check=lambda name, params: (name, params), submit=submit))
        made = await scheduler.create(schedule.ScheduleSpec(job="x", interval_s=3600, name="before"), "echo")
        due, read = made["next_run"], scheduler.get

        async def read_then_tick(id, kind=None):
            row = await read(id, kind)
            if not submitted:
                [task] = await scheduler.tick(now=due + 1)
                assert await store.claim(task["id"])
                await store.settle(task["id"], Ended("succeeded"))  # ended: the next tick would submit again
            return row

        scheduler.get = read_then_tick
        saved = await scheduler.update(made["id"], schedule.ScheduleSpec(job="x", interval_s=3600, name="after"))
        assert saved["name"] == "after" and saved["next_run"] == due + 3600 and saved["last_task_id"] is not None
        assert await scheduler.tick(now=due + 16) == [] and len(submitted) == 1

    asyncio.run(go())


def test_a_schedule_run_now_with_nothing_to_do_is_refused(own_db):
    from core.errors import Refused
    from db.tables import TableStore
    from tasks.store import TaskStore

    async def nothing(name, params, **fields):
        return None

    async def go():
        scheduler = schedule.Scheduler(TaskRunner(TaskStore(own_db, TableStore(own_db))))
        scheduler.add(schedule.Schedulable("idle", check=lambda name, params: (name, params), submit=nothing))
        made = await scheduler.create(schedule.ScheduleSpec(job="x", interval_s=3600), "idle")
        with pytest.raises(Refused):
            await scheduler.run(made["id"])
        assert (await scheduler.get(made["id"]))["last_run"] is None

    asyncio.run(go())


def test_a_schedule_whose_submit_fails_does_not_hold_up_the_others(own_db):
    from core.errors import NotFound
    from db.tables import TableStore
    from tasks.store import TaskStore

    store = TaskStore(own_db, TableStore(own_db))

    async def submit(name, params, **fields):
        if name == "gone":
            raise NotFound("No workflow 'gone'")  # not a ValueError: any refusal, or a database error
        return await store.insert(f"t{time.time_ns()}", name, params, schedule_id=fields["schedule_id"], kind="echo")

    async def go():
        scheduler = schedule.Scheduler(TaskRunner(store))
        scheduler.add(schedule.Schedulable("echo", check=lambda name, params: (name, params), submit=submit))
        broken = await scheduler.create(schedule.ScheduleSpec(job="gone", interval_s=60), "echo")
        healthy = await scheduler.create(schedule.ScheduleSpec(job="fine", interval_s=60), "echo")
        later = broken["next_run"] + 1
        submitted = await scheduler.tick(now=later)
        assert [t["schedule_id"] for t in submitted] == [healthy["id"]]
        # The failing one moved on to its next time, so it is not first again on every tick.
        assert (await store.schedule(broken["id"]))["next_run"] > later

    asyncio.run(go())


def test_a_schedule_keeps_its_newest_ended_tasks_and_its_kind_deletes_the_older_as_one_ends(own_db):
    from db.tables import TableStore
    from tasks.runner import Kind
    from tasks.store import TaskStore

    tasks = TaskRunner(TaskStore(own_db, TableStore(own_db)))
    scheduler = schedule.Scheduler(tasks)
    made, deleted = [], set()

    async def run(task):
        return None

    async def submit(name, params, **fields):
        made.append(f"{name}{len(made)}")
        return await tasks.submit(name, ref=made[-1], schedule_id=fields["schedule_id"])

    async def delete(task):
        # Counted once it is gone, and once: two tasks ending together may each prune the same one.
        await tasks.delete(task["id"])
        deleted.add(task["ref"])

    async def ended(n):
        """Until ``n`` tasks have ended, those deleted among them."""
        async def check():
            return len(await tasks.list(100, statuses=("succeeded",))) + len(deleted) >= n
        await until_async(check, what=f"{n} tasks to end")

    async def go():
        for kind in ("echo", "plain"):
            tasks.add(Kind(kind, run=run))
        scheduler.add(schedule.Schedulable("echo", check=lambda name, params: (name, params), submit=submit,
                                           delete=delete))
        scheduler.add(schedule.Schedulable("plain", check=lambda name, params: (name, params), submit=submit))
        echo = await scheduler.create(schedule.ScheduleSpec(job="echo", interval_s=600, keep_last=2), "echo")
        # A kind that cannot delete what its schedules made keeps every one: its schedules keep no count.
        plain = await scheduler.create(schedule.ScheduleSpec(job="plain", interval_s=600, keep_last=1), "plain")
        assert (echo["keep_last"], plain["keep_last"]) == (2, None)
        await tasks.start()
        try:
            for n in range(1, 5):
                await scheduler.run(echo["id"])
                await ended(n)
            for n in range(5, 7):
                await scheduler.run(plain["id"])
                await ended(n)
            # The oldest of echo's went as its third and fourth ended (in either order: each end's prune runs after the
            # task is stored as ended, so the fourth's may pass the third's); plain's both stay.
            await until_async(lambda: len(deleted) >= 2, what=lambda: f"deleted: {deleted}")
            assert deleted == {"echo0", "echo1"}
            # A task of a schedule that is gone: what it made stays.
            await scheduler.delete(echo["id"])
            await tasks.submit("echo", ref="late", schedule_id=echo["id"])
            await ended(7)
            assert deleted == {"echo0", "echo1"}
        finally:
            await tasks.stop()

    asyncio.run(go())


def test_a_job_schedule_deletes_its_older_jobs_with_their_files(client):
    runner = client.app.state.jobs
    sched = client.post("/jobs/schedules", json={"job": "test-echo", "params": {"text": "kept", "steps": 1},
                                                 "interval_s": 600, "keep_last": 1}).json()
    made = []
    for _ in range(2):
        job = client.portal.call(runner.scheduler.run, sched["id"])
        wait(client, job["id"])
        made.append(job["id"])
    until(lambda: client.get(f"/jobs/{made[0]}").status_code == 404, what="the older job to go")
    assert not runner.workdir(made[0]).exists() and runner.workdir(made[1]).exists()
    # Unless it says, a schedule keeps its last hundred.
    plain = client.post("/jobs/schedules", json={"job": "test-echo", "params": {"text": "x"}, "interval_s": 600}).json()
    assert plain["keep_last"] == schedule.KEEP_LAST == 100
    for s in (sched, plain):
        client.delete(f"/jobs/schedules/{s['id']}")


def test_interval_schedules_keep_their_pace(client):
    runner = client.app.state.jobs
    sched = client.post("/jobs/schedules", json={"job": "test-echo", "params": {"text": "pace", "steps": 1}, "interval_s": 600}).json()
    # The tick finds the run 12 s late (ticks come every POLL_S): the next run is still due + 600, not now + 600.
    due = time.time() - 12
    client.portal.call(runner.tasks.store.mark_schedule_run, sched["id"], 0, None, due)
    [job] = client.portal.call(runner.scheduler.tick)
    assert client.get(f"/jobs/schedules/{sched['id']}").json()["next_run"] == pytest.approx(due + 600, abs=0.01)
    wait(client, job["id"])
    client.delete(f"/jobs/schedules/{sched['id']}")
    # Runs missed while the service was down: one is made, and the next is the first on the grid still to come.
    every_10min = schedule.Cadence(interval_s=600)
    assert every_10min.following(due=1000.0, now=2900.0) == 3400.0
    assert every_10min.following(due=1000.0, now=1000.0) == 1600.0
    # Cron goes by the clock, as before.
    quarters = schedule.Cadence(cron="*/15 * * * *")
    assert quarters.following(ts(2026, 10, 17, 10, 15), ts(2026, 10, 17, 10, 15, 12)) == ts(2026, 10, 17, 10, 30)


# ------------------------------------------------------------------ webhooks
class Receiver(BaseHTTPRequestHandler):
    received = []
    raw = []  # the bodies as sent, which the signatures cover
    status = 200
    statuses = []  # answered in turn before ``status``

    def do_POST(self):
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        Receiver.received.append((dict(self.headers), json.loads(body)))
        Receiver.raw.append(body)
        self.send_response(Receiver.statuses.pop(0) if Receiver.statuses else Receiver.status)
        self.end_headers()

    def log_message(self, *args):
        pass


@pytest.fixture
def receiver(monkeypatch):
    # A receiver on this host: one the admin names is let through as WEBHOOK_ALLOW_PRIVATE lets it.
    monkeypatch.setattr(app_module.app.state.webhooks, "allow_private", True)
    server = HTTPServer(("127.0.0.1", 0), Receiver)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    Receiver.received = []
    Receiver.raw = []
    Receiver.status = 200
    Receiver.statuses = []
    yield f"http://127.0.0.1:{server.server_port}/hook"
    server.shutdown()


def wait_received(n, timeout=10.0):
    until(lambda: len(Receiver.received) >= n, timeout, lambda: f"received {Receiver.received}")


def test_a_webhook_url_the_admin_gives_reaches_no_private_address(client, monkeypatch):
    hook = "http://127.0.0.1:9/internal"
    job = {"job": "test-echo", "params": {"text": "hook", "steps": 1}, "webhook_url": hook}
    for r in (client.post("/jobs", json=job),
              client.post("/jobs/schedules", json={"name": "s", "job": "test-echo", "params": {"text": "x"},
                                                   "cron": "0 3 * * *", "webhook_url": hook})):
        assert r.status_code == 400 and "not a public address" in r.json()["detail"]
    # One given while WEBHOOK_ALLOW_PRIVATE was on is checked again at each try: refused there once it is off.
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", True)
    r = client.post("/jobs", json=job)
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", False)
    wait(client, r.json()["id"])

    def tried():
        found = [d for d in client.get("/queue/webhooks").json()["deliveries"] if d["about"] == r.json()["id"]]
        return found[0] if found and found[0]["error"] else None

    assert "not a public address" in until(tried)["error"]


def test_finished_jobs_are_posted_to_webhooks(client, receiver, monkeypatch):
    webhooks = client.app.state.webhooks
    monkeypatch.setattr(webhooks, "secret", "s3cret")
    r = client.post("/jobs", json={"job": "test-echo", "params": {"text": "hook", "steps": 1}, "webhook_url": receiver})
    assert r.status_code == 202, r.text
    job = wait(client, r.json()["id"])
    wait_received(1)
    headers, body = Receiver.received[0]
    assert headers["X-Toolkit-Event"] == "job.finished" and body["event"] == "job.finished"
    assert body["data"]["id"] == job["id"] and body["data"]["status"] == "succeeded" and body["data"]["result"]["echo"] == "hook"
    assert headers["webhook-signature"].startswith("v1,") and "X-Toolkit-Signature" not in headers

    # Cancelled jobs are reported too: one running, one still queued behind it.
    monkeypatch.setattr(webhooks, "urls", [receiver])
    ids = [client.post("/jobs", json={"job": "test-sleep", "params": {}}).json()["id"] for _ in range(2)]
    time.sleep(0.3)
    for id in ids:
        client.post(f"/jobs/{id}/cancel")
    wait_received(3)
    assert {b["data"]["status"] for _, b in Receiver.received[1:]} == {"cancelled"}

    describe = client.get("/queue/webhooks").json()
    assert describe["urls"] == [receiver] and describe["secret_set"] is True and "job.finished" in describe["events"]


def delivery(client, url, status):
    """The delivery to ``url`` once it is ``status``."""
    tasks = client.app.state.tasks
    return until(lambda: (task := client.portal.call(tasks.find, "webhook", url)) and task["status"] == status and task,
                 15, lambda: f"delivery {client.portal.call(tasks.find, 'webhook', url)}, received {Receiver.received}")


def test_a_failed_delivery_is_tried_again_with_its_id_and_a_fresh_signature(client, receiver, monkeypatch):
    import base64, hashlib, hmac
    import tasks.store

    hooks = client.app.state.webhooks
    monkeypatch.setattr(hooks, "secret", "s3cret")
    # Each retry 0.6 s after the try before: soon, yet the first and last tries' times, in whole seconds, still differ.
    monkeypatch.setattr(tasks.store, "retry_delay", lambda row: 0.6)
    # Down, then a redirect, which is not a delivery either (Standard Webhooks: only a 2xx is), then taken.
    Receiver.statuses = [503, 302]
    assert client.portal.call(hooks.send, "job.finished", {"id": "j1"}, [receiver]) == 1
    task = delivery(client, receiver, "succeeded")
    assert task["retried"] == 2 and task["result"] == {"status": 200} and len(Receiver.received) == 3

    # One message: the same id and body each time. Each try has its own time, signed with it, since a receiver
    # refuses a time far from its clock and later retries come hours after the first.
    ids = {headers["webhook-id"] for headers, _ in Receiver.received}
    times = [int(headers["webhook-timestamp"]) for headers, _ in Receiver.received]
    assert len(ids) == 1 and len(set(Receiver.raw)) == 1 and times == sorted(times) and times[-1] > times[0]
    for (headers, _), body in zip(Receiver.received, Receiver.raw):
        signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + body
        assert headers["webhook-signature"] == "v1," + base64.b64encode(hmac.new(b"s3cret", signed, hashlib.sha256).digest()).decode()


def test_a_delivery_answered_410_is_not_tried_again(client, receiver):
    Receiver.statuses = [410]
    client.portal.call(client.app.state.webhooks.send, "run.finished", {"id": "r1"}, [receiver])
    task = delivery(client, receiver, "failed")
    assert task["error"] == "HTTP 410" and task["retried"] == 0 and len(Receiver.received) == 1
    # The dashboard lists it among the latest deliveries.
    listed = {d["id"]: d for d in client.get("/queue/webhooks").json()["deliveries"]}
    assert {k: listed[task["id"]][k] for k in ("event", "about", "url", "status", "error", "retries")} == {
        "event": "run.finished", "about": "r1", "url": receiver, "status": "failed", "error": "HTTP 410", "retries": 10}


def test_a_delivery_outlives_a_restart(own_db, receiver):
    import asyncio
    from db.tables import TableStore
    from tasks.runner import TaskRunner
    from tasks.store import TaskStore
    from tasks.webhooks import Endpoints, Webhooks
    from tests.waits import until_async

    store = TaskStore(own_db, TableStore(own_db))

    async def scenario():
        # Two sent before the runner started: the service stopped first, and died while the second was going out.
        await Webhooks([receiver], tasks=TaskRunner(store), endpoints=Endpoints(own_db, check_secret=check_secret_name)).send("job.finished", {"id": "j1"})
        await Webhooks([receiver], tasks=TaskRunner(store), endpoints=Endpoints(own_db, check_secret=check_secret_name)).send("run.finished", {"id": "r1"})
        sent, _ = await store.due("webhook", time.time(), 100)
        assert await store.claim(sent[1]["id"])

        # The next start sends both.
        runner = TaskRunner(store)
        hooks = Webhooks([receiver], tasks=runner, endpoints=Endpoints(own_db, check_secret=check_secret_name))
        await runner.start()
        try:
            async def delivered():
                rows = [await store.get(row["id"]) for row in sent]
                return all(row["status"] == "succeeded" for row in rows) and rows

            return await until_async(delivered, 15, lambda: f"received {Receiver.received}")
        finally:
            await runner.stop()
            await hooks.close()

    rows = asyncio.run(scenario())
    assert sorted(body["event"] for _, body in Receiver.received) == ["job.finished", "run.finished"]
    assert rows[0]["attempts"] == 0 and rows[1]["attempts"] == 1, "the one under way counts as resumed"


def test_finished_deliveries_are_deleted_after_their_days(own_db):
    import asyncio
    from db.tables import TableStore
    from tasks.runner import TaskRunner
    from tasks.store import TaskStore
    from tasks.webhooks import Endpoints, Webhooks

    store = TaskStore(own_db, TableStore(own_db))
    runner = TaskRunner(store)
    Webhooks(tasks=runner, endpoints=Endpoints(own_db, check_secret=check_secret_name))

    async def scenario():
        delivered = await runner.submit("webhook", params={})
        waiting = await runner.submit("webhook", params={})
        job = await store.insert("j1", "test-echo", {})
        for row in (delivered, job):
            await store.claim(row["id"])
            await store.settle(row["id"], Ended("succeeded"))
        kept = await runner.prune()
        runner.kinds["webhook"].keep_s = 0
        pruned = await runner.prune()
        return kept, pruned, [await store.get(row["id"]) for row in (delivered, waiting, job)]

    kept, pruned, (delivered, waiting, job) = asyncio.run(scenario())
    assert (kept, pruned) == (0, 1), "kept KEEP_DAYS, then deleted"
    assert delivered is None and waiting["status"] == "queued" and job["status"] == "succeeded", "jobs are kept"


def test_webhook_test_reports_the_answer(client, receiver, monkeypatch):
    # A URL typed in is the admin's: not to the host's network, unless WEBHOOK_ALLOW_PRIVATE; WEBHOOK_URLS' may be.
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", False)
    r = client.post("/queue/webhooks/test", json={"url": receiver})
    assert r.status_code == 400 and "not a public address" in r.json()["detail"]
    monkeypatch.setattr(client.app.state.webhooks, "urls", [receiver])
    r = client.post("/queue/webhooks/test", json={"url": receiver})
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "status": 200, "error": None}
    assert Receiver.received[0][1]["event"] == "test"
    Receiver.status = 500
    assert client.post("/queue/webhooks/test", json={"url": receiver}).json()["ok"] is False
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", True)
    assert client.post("/queue/webhooks/test", json={"url": "http://127.0.0.1:9/nothing"}).json()["ok"] is False
    assert client.post("/queue/webhooks/test", json={"url": "ftp://x"}).status_code == 400
    assert client.post("/queue/webhooks/test", json={}).status_code == 400


def test_a_saved_endpoint_hears_only_the_events_it_names(client, receiver, monkeypatch):
    hooks = client.app.state.webhooks
    monkeypatch.setattr(hooks, "urls", [])
    monkeypatch.setattr(hooks, "allow_private", False)
    body = {"name": "ops", "url": receiver, "events": ["run.finished"]}
    # The admin's URL goes to public addresses only, unless WEBHOOK_ALLOW_PRIVATE.
    r = client.put("/queue/webhooks/endpoints/ops", json=body)
    assert r.status_code == 400 and "not a public address" in r.json()["detail"]
    monkeypatch.setattr(hooks, "allow_private", True)
    assert client.put("/queue/webhooks/endpoints/other", json=body).status_code == 400
    r = client.put("/queue/webhooks/endpoints/ops", json={**body, "events": ["run.finished", "nope.finished"]})
    assert r.status_code == 400 and "nope.finished" in r.json()["detail"]
    r = client.put("/queue/webhooks/endpoints/ops", json=body)
    assert r.status_code == 200, r.text
    assert r.json()["secret"] is None and r.json()["secret_set"] is False
    try:
        assert client.portal.call(hooks.send, "job.finished", {"id": "j1"}) == 0
        assert client.portal.call(hooks.send, "run.finished", {"id": "r1"}) == 1
        task = delivery(client, receiver, "succeeded")
        assert [b["event"] for _, b in Receiver.received] == ["run.finished"]
        listed = client.get("/queue/webhooks").json()
        assert [e["name"] for e in listed["endpoints"]] == ["ops"]
        assert next(d for d in listed["deliveries"] if d["id"] == task["id"])["endpoint"] == "ops"

        # Its address is checked again before each try: a name may resolve elsewhere since it was saved.
        monkeypatch.setattr(hooks, "allow_private", False)
        client.portal.call(hooks.send, "run.finished", {"id": "r2"})
        until(lambda: (t := client.portal.call(client.app.state.tasks.find, "webhook", receiver))
              and t["id"] != task["id"] and t["error"], 15)
        assert len(Receiver.received) == 1
    finally:
        assert client.delete("/queue/webhooks/endpoints/ops").status_code == 204
    assert client.delete("/queue/webhooks/endpoints/ops").status_code == 404


def test_a_body_template_is_filled_from_the_message():
    from tasks.webhooks import filled

    message = {"event": "alert.fired", "time": 1700000000.5,
               "data": {"name": "disk", "value": 3.5, "ok": False, "tags": ["a"], "note": "{event}", "none": None}}
    template = {"text": "{event}: {data.name} at {data.value} ({data.ok}) {data.tags} {data.missing}.",
                "blocks": [{"value": "{data.value}"}, "{data}", 7], "raw": "{not a placeholder} {data.note}"}
    assert filled(template, message) == {
        # In text: as text, an object or a list as JSON, nothing as empty.
        "text": 'alert.fired: disk at 3.5 (false) ["a"] .',
        # A string that is one placeholder keeps the value's type; other values stay as they are.
        "blocks": [{"value": 3.5}, message["data"], 7],
        # Braces that name nothing stay; a value holding a placeholder is not filled again.
        "raw": "{not a placeholder} {event}",
    }


def test_an_endpoints_body_template_shapes_its_deliveries_and_its_test(client, receiver, monkeypatch):
    hooks = client.app.state.webhooks
    monkeypatch.setattr(hooks, "urls", [])
    body = {"name": "slack", "url": receiver, "events": ["run.finished"],
            "body": {"text": "{event}: run {data.id} {data.status}"}}
    # Refused when it is saved, not when an event comes: a placeholder must be the message's.
    r = client.put("/queue/webhooks/endpoints/slack", json={**body, "body": {"text": "{evnt} {data.id} {secret}"}})
    assert r.status_code == 400 and "{evnt}, {secret}" in r.json()["detail"]
    r = client.put("/queue/webhooks/endpoints/slack", json={**body, "body": {"text": "x" * 10_001}})
    assert r.status_code == 400 and "longer" in r.json()["detail"]
    deep: dict = {"text": "{event}"}
    for _ in range(16):
        deep = {"a": deep}
    r = client.put("/queue/webhooks/endpoints/slack", json={**body, "body": deep})
    assert r.status_code == 400 and "deeper" in r.json()["detail"]
    r = client.put("/queue/webhooks/endpoints/slack", json={**body, "body": {}})
    assert r.status_code == 400 and "empty" in r.json()["detail"]
    r = client.put("/queue/webhooks/endpoints/slack", json=body)
    assert r.status_code == 200 and r.json()["body"] == body["body"], r.text
    try:
        client.portal.call(hooks.send, "run.finished", {"id": "r1", "status": "succeeded"})
        delivery(client, receiver, "succeeded")
        headers, sent = Receiver.received[0]
        assert sent == {"text": "run.finished: run r1 succeeded"}
        assert headers["X-Toolkit-Event"] == "run.finished" and headers["webhook-id"].startswith("msg_")
        assert client.post("/queue/webhooks/test", json={"endpoint": "slack"}).json()["ok"] is True
        assert Receiver.received[1][1] == {"text": "test: run  "}
        assert client.get("/queue/webhooks").json()["endpoints"][0]["body"] == body["body"]
    finally:
        client.delete("/queue/webhooks/endpoints/slack")


@pytest.mark.parametrize("variable", ["LD_PRELOAD", "DYLD_INSERT_LIBRARIES", "PYTHONPATH", "BASH_ENV", "NODE_OPTIONS",
                                      "GIT_SSH_COMMAND", "WEBHOOK_SECRET"])
def test_an_endpoints_secret_names_no_variable_that_steers_the_process(client, variable):
    body = {"name": "ops", "url": "https://example.com/hook", "secret": variable}
    r = client.put("/queue/webhooks/endpoints/ops", json=body)
    assert r.status_code == 400 and variable in r.json()["detail"]


def test_an_endpoint_signs_with_its_own_secret_and_waits_without_it(client, receiver, monkeypatch):
    import base64, hashlib, hmac
    import tasks.store

    hooks = client.app.state.webhooks
    monkeypatch.setattr(hooks, "urls", [])
    monkeypatch.setattr(hooks, "allow_private", True)
    monkeypatch.setattr(hooks, "secret", "the-service-secret")
    # Tried again soon once its secret is set.
    monkeypatch.setattr(tasks.store, "retry_delay", lambda row: 0.2)
    body = {"name": "signed", "url": receiver, "secret": "OPS_HOOK_SECRET"}
    # A service's setting is not an endpoint's to hold.
    assert client.put("/queue/webhooks/endpoints/signed", json={**body, "secret": "ADMIN_API_KEY"}).status_code == 400
    assert client.put("/queue/webhooks/endpoints/signed", json=body).status_code == 200
    try:
        # Not set yet: the delivery waits, never sent unsigned.
        client.portal.call(hooks.send, "job.finished", {"id": "j1"})
        until(lambda: (t := client.portal.call(client.app.state.tasks.find, "webhook", receiver)) and t["error"], 15)
        assert Receiver.received == []
        r = client.put("/queue/webhooks/endpoints/signed/secret", json={"value": "ops-secret"})
        assert r.json() == {"secret": "OPS_HOOK_SECRET", "secret_set": True}
        delivery(client, receiver, "succeeded")
        headers, _ = Receiver.received[0]
        signed = f"{headers['webhook-id']}.{headers['webhook-timestamp']}.".encode() + Receiver.raw[0]
        assert headers["webhook-signature"] == "v1," + base64.b64encode(
            hmac.new(b"ops-secret", signed, hashlib.sha256).digest()).decode()
        # The test is signed as its deliveries are.
        assert client.post("/queue/webhooks/test", json={"endpoint": "signed"}).json()["ok"] is True
        assert Receiver.received[1][0]["webhook-signature"] != Receiver.received[0][0]["webhook-signature"]
    finally:
        client.put("/queue/webhooks/endpoints/signed/secret", json={"value": ""})
        client.delete("/queue/webhooks/endpoints/signed")


def test_deliveries_are_signed_as_standard_webhooks_sign(own_db):
    from db.tables import TableStore
    from tasks.runner import TaskRunner
    from tasks.store import TaskStore
    from tasks.webhooks import Endpoints, Webhooks
    import base64, hashlib, hmac
    tasks = TaskRunner(TaskStore(own_db, TableStore(own_db)))
    hooks = Webhooks(["http://x"], secret="k", tasks=tasks, endpoints=Endpoints(own_db, check_secret=check_secret_name))
    body = hooks.body("test", {"a": 1})
    headers = hooks.headers("test", body, message_id="msg_1", sent_at=1700000000)
    # Standard Webhooks: v1,<base64 HMAC of "id.timestamp.body">, with the id and time in their own headers.
    assert headers["webhook-id"] == "msg_1" and headers["webhook-timestamp"] == "1700000000"
    signed = hmac.new(b"k", b"msg_1.1700000000." + body, hashlib.sha256).digest()
    assert headers["webhook-signature"] == "v1," + base64.b64encode(signed).decode()
    # Each message gets its own id; without a secret, no signature.
    plain = Webhooks(["http://x"], tasks=tasks, endpoints=Endpoints(own_db, check_secret=check_secret_name))
    first, second = plain.headers("test", body), plain.headers("test", body)
    assert first["webhook-id"].startswith("msg_") and first["webhook-id"] != second["webhook-id"]
    assert "webhook-signature" not in first
    assert Webhooks(["http://x", " ", "http://y"], tasks=tasks, endpoints=Endpoints(own_db, check_secret=check_secret_name)).urls == ["http://x", "http://y"]


def test_a_cron_run_more_than_an_hour_late_is_skipped(client):
    runner = client.app.state.jobs
    sched = client.post("/jobs/schedules", json={"job": "test-echo", "params": {"text": "late", "steps": 1},
                                                 "cron": "0 3 * * *"}).json()
    # Two hours late (the service was down): skipped, its next run the next 03:00.
    client.portal.call(runner.tasks.store.mark_schedule_run, sched["id"], 0, None, time.time() - 7200)
    assert client.portal.call(runner.scheduler.tick) == []
    row = client.get(f"/jobs/schedules/{sched['id']}").json()
    assert row["next_run"] > time.time() and row["last_task_id"] is None
    # Ten minutes late: made, once.
    client.portal.call(runner.tasks.store.mark_schedule_run, sched["id"], 0, None, time.time() - 600)
    submitted = client.portal.call(runner.scheduler.tick)
    assert [j["schedule_id"] for j in submitted] == [sched["id"]]
    wait(client, submitted[0]["id"])
    client.delete(f"/jobs/schedules/{sched['id']}")


def test_a_schedule_with_an_endless_timeout_or_interval_is_refused(client):
    """Infinity is no number of seconds: refused as the body is read (the 422 cannot echo it back, so a 400), rather
    than saved to fail at each run."""
    before = len(client.get("/jobs/schedules").json()["schedules"])
    for field in ("timeout_s", "interval_s"):
        body = f'{{"job": "test-echo", "params": {{"text": "x"}}, "interval_s": 600, "{field}": Infinity}}'
        r = client.post("/jobs/schedules", content=body.replace('"interval_s": 600, "interval_s"', '"interval_s"'),
                        headers={"Content-Type": "application/json"})
        assert r.status_code in (400, 422), (field, r.text)
    assert len(client.get("/jobs/schedules").json()["schedules"]) == before


class _Receiver(BaseHTTPRequestHandler):
    """Takes every delivery, but leaves the first ``hang`` of them unanswered (until ``let_go``): of those to the
    path ``only`` when it is set, so another path of the same server answers meanwhile."""
    hang, reached, let_go, only = 0, [], None, None

    def do_POST(self):
        self.rfile.read(int(self.headers["content-length"]))
        kind = type(self)
        kind.reached.append(self.path)
        if kind.only in (None, self.path) and len([p for p in kind.reached if kind.only in (None, p)]) <= kind.hang:
            kind.let_go.wait(10)
            return
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


def _deliver(own_db, hang, scenario, one_server=False):
    """Run ``scenario(hooks, store, slow, fast)`` with a URL ``slow`` that leaves its first ``hang`` deliveries
    unanswered and one ``fast`` that answers each (client timeout 0.5 s), on two servers or, ``one_server``, as two
    paths of one; what it returns, and what reached ``slow``'s server."""
    from http.server import ThreadingHTTPServer

    from db.tables import TableStore
    from tasks.store import TaskStore
    from tasks.webhooks import Endpoints, Webhooks

    slow_kind = type("Slow", (_Receiver,), {"hang": hang, "reached": [], "let_go": threading.Event(),
                                            "only": "/hang" if one_server else None})
    fast_kind = type("Fast", (_Receiver,), {"hang": 0, "reached": [], "let_go": threading.Event()})
    servers = [ThreadingHTTPServer(("127.0.0.1", 0), kind) for kind in (slow_kind, fast_kind)]
    for server in servers:
        threading.Thread(target=server.serve_forever, daemon=True).start()
    slow, fast = (f"http://127.0.0.1:{s.server_port}/" for s in servers)
    if one_server:
        slow, fast = f"{slow}hang", f"{slow}ok"
    store = TaskStore(own_db, TableStore(own_db))

    async def run():
        runner = TaskRunner(store)
        hooks = Webhooks([slow, fast], timeout=0.5, tasks=runner,
                         endpoints=Endpoints(own_db, check_secret=check_secret_name))
        await runner.start()
        try:
            return await scenario(hooks, store, slow, fast)
        finally:
            await runner.stop()
            await hooks.close()

    try:
        return asyncio.run(run()), slow_kind.reached
    finally:
        slow_kind.let_go.set()
        for server in servers:
            server.shutdown()


def test_a_receiver_that_does_not_answer_holds_one_delivery_slot_not_all(own_db):
    from tasks.runner import SUCCEEDED
    from tasks.webhooks import CONCURRENCY

    async def scenario(hooks, store, slow, fast):
        for n in range(12):
            await hooks.send("job.finished", {"id": f"j{n}"})

        async def ended():
            # Each fast one delivered, each to the slow one tried (or not) once and waiting for its retry.
            rows = await store.list(100, kind="webhook")
            return len(rows) == 24 and all(r["status"] == SUCCEEDED if r["params"]["url"] == fast else r["retried"] == 1
                                           for r in rows) and rows
        return await until_async(ended, timeout=20)

    rows, reached = _deliver(own_db, 100, scenario)
    # The tries under way when the first timed out, then one at a time; the others failed without a try.
    assert len(reached) <= CONCURRENCY + 2
    assert sum("did not answer" in (r["error"] or "") for r in rows) >= 12 - CONCURRENCY - 2


def test_a_receiver_that_answers_again_is_tried_at_once(own_db):
    from tasks.runner import SUCCEEDED

    async def scenario(hooks, store, slow, fast):
        await hooks.send("job.finished", {"id": "first"})

        async def first_failed():
            rows = await store.list(10, kind="webhook")
            return any(r["params"]["url"] == slow and r["retried"] == 1 for r in rows)
        await until_async(first_failed, timeout=10)
        for n in range(3):
            await hooks.send("job.finished", {"id": f"then{n}"})

        async def delivered():
            rows = [r for r in await store.list(20, kind="webhook") if r["params"]["url"] == slow]
            later = [r for r in rows if r["params"]["about"] != "first"]
            return len(later) == 3 and all(r["status"] == SUCCEEDED for r in later) and later
        return await until_async(delivered, timeout=10)

    later, reached = _deliver(own_db, 1, scenario)
    # One unanswered try costs the deliveries after it nothing: each was tried, and the receiver took it.
    assert all(r["retried"] == 0 for r in later) and len(reached) == 4


def test_a_url_that_hangs_does_not_hold_up_another_url_of_its_server(own_db):
    from tasks.runner import SUCCEEDED

    async def scenario(hooks, store, slow, fast):
        for n in range(8):
            await hooks.send("job.finished", {"id": f"j{n}"})

        async def ended():
            rows = await store.list(100, kind="webhook")
            return len(rows) == 16 and all(r["status"] == SUCCEEDED if r["params"]["url"] == fast else r["retried"] == 1
                                           for r in rows) and rows
        return await until_async(ended, timeout=20)

    rows, reached = _deliver(own_db, 100, scenario, one_server=True)
    # Each delivery to the URL that answers went at its first try, though its server's other URL hangs.
    assert all(r["retried"] == 0 for r in rows if r["params"]["url"].endswith("/ok"))
    assert reached.count("/ok") == 8


def test_a_last_retry_is_sent_while_its_url_is_slow(own_db):
    from tasks.runner import TaskFailed

    async def scenario(hooks, store, slow, fast):
        # As if a try at ``fast`` had timed out and another were under way.
        hooks._slow.add(fast)
        hooks._trying[fast] += 1
        params = {"event": "job.finished", "message_id": "msg_1", "body": "{}", "url": fast}
        with pytest.raises(TaskFailed, match="Not tried"):
            await hooks._attempt({"params": params, "retried": 9, "retries": 10})
        return await hooks._attempt({"params": params, "retried": 10, "retries": 10})

    assert _deliver(own_db, 0, scenario)[0] == {"status": 204}
