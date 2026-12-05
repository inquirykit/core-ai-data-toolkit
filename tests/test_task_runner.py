"""The task runner (tasks/runner.py): which queued task of a kind starts next, what a restart makes of them, and
retries and timeouts."""

import asyncio
import time

import pytest

from tasks import runner as tasks_module, store as store_module
from tasks.store import CANCELLED, FAILED, QUEUED, RUNNING, SUCCEEDED, Ended, TaskStore, after
from tasks.runner import Kind, TaskCancelled, TaskFailed, TaskRunner
from core.errors import Conflict, NotFound, Unavailable
from models import memory
from models.manager import ModelManager
from tests.fakes import FakeModel, registered
from tests.waits import until_async
from db.tables import TableStore


@pytest.fixture
def store(own_db):
    return TaskStore(own_db, TableStore(own_db))


class Recorder:
    """A kind whose tasks note their ref as they run; ``hold`` keeps each running until released, or stopped (a
    cancel, a timeout) when its kind was made by ``kind``."""

    def __init__(self, hold: bool = False):
        self.order = []
        self.hold = hold
        self.release = None
        self.stopped = []
        self.tasks = None

    def kind(self, tasks, name, **fields):
        """Its kind on ``tasks``, whose runs it asks to hear of a stop."""
        self.tasks = tasks
        return Kind(name, run=self.run, **fields)

    async def run(self, task):
        self.order.append(task["ref"])
        if self.hold:
            if self.tasks is not None:
                await self.tasks.on_stop(task, lambda: self.stop(task))
            await self.release.wait()
            if task["ref"] in self.stopped:
                raise TaskCancelled()
        return {"ref": task["ref"]}

    def stop(self, task):
        self.stopped.append(task["ref"])
        self.release.set()


def test_a_kind_starts_the_most_urgent_then_a_loaded_model_then_the_oldest(store):
    async def scenario():
        recorder = Recorder()
        tasks = TaskRunner(store, loaded=lambda model_id: model_id == "A")
        tasks.add(recorder.kind(tasks, "thing"))
        # Submitted before the runner starts, oldest first.
        for ref, priority, model in [("old-normal-C", "normal", "C"), ("normal-A", "normal", "A"),
                                     ("low-A", "low", "A"), ("high-C", "high", "C"), ("normal-none", "normal", None)]:
            await tasks.submit("thing", ref=ref, priority=priority, model_id=model)
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, len(recorder.order) == 5))
        await tasks.stop()
        return recorder.order

    assert asyncio.run(scenario()) == ["high-C", "normal-A", "normal-none", "old-normal-C", "low-A"]


def test_a_kind_with_a_source_tags_its_tasks_model_requests(store):
    """A task's run, and the work it starts, make their model requests as its kind's source, at the task's priority,
    untraced (models/events.py); a kind with no source is not tagged: its requests would be nobody's."""
    from core.priorities import LOW, NORMAL
    from models.events import background, request_context

    seen = {}

    async def run(task):
        # Seen from work the run starts, as a page's requests are.
        seen[task["ref"]] = await asyncio.ensure_future(asyncio.sleep(0, request_context.get()))

    async def scenario():
        tasks = TaskRunner(store, tag=background)
        tasks.add(Kind("fill", run=run, source="data", concurrency=3))
        tasks.add(Kind("delivery", run=run))
        for ref, kind, priority in [("low", "fill", "low"), ("mid", "fill", "normal"), ("plain", "delivery", "high")]:
            await tasks.submit(kind, ref=ref, priority=priority)
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, len(seen) == 3))
        await tasks.stop()

    asyncio.run(scenario())
    assert [(c.source, c.priority, c.skip) for c in (seen["low"], seen["mid"])] == [("data", LOW, True),
                                                                                   ("data", NORMAL, True)]
    assert seen["plain"] is None


def test_a_task_that_has_waited_long_goes_in_its_turn_whatever_its_model(store, monkeypatch):
    monkeypatch.setattr(tasks_module, "LOADED_FIRST_S", 0.5)

    async def scenario():
        recorder = Recorder()
        tasks = TaskRunner(store, loaded=lambda model_id: model_id == "A")
        tasks.add(recorder.kind(tasks, "thing"))
        await tasks.submit("thing", ref="waited-C", model_id="C")
        # Queued longer than LOADED_FIRST_S: no longer behind the work for the loaded model A that came after it.
        await asyncio.sleep(0.6)
        for ref, model in [("new-A", "A"), ("new-C", "C"), ("newer-A", "A")]:
            await tasks.submit("thing", ref=ref, model_id=model)
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, len(recorder.order) == 4))
        await tasks.stop()
        return recorder.order

    assert asyncio.run(scenario()) == ["waited-C", "new-A", "newer-A", "new-C"]


def test_a_one_per_ref_kind_queues_and_runs_one_task_of_a_ref_at_a_time(store):
    """A submit while a task of its ref waits is that task; one queued while another of its ref runs waits for it,
    leaving the kind's other place to another ref."""
    async def scenario():
        recorder = Recorder(hold=True)
        recorder.release = asyncio.Event()
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "copy", concurrency=2, one_per_ref=True))
        first = await tasks.submit("copy", ref="a")
        assert (await tasks.submit("copy", ref="a"))["id"] == first["id"]
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["a"]))
        assert tasks.running_on("copy", "a") == first["id"]
        # Asked again while it runs: one more, queued, which waits for it; asked once more, the same one.
        second = await tasks.submit("copy", ref="a")
        assert second["id"] != first["id"] and (await tasks.submit("copy", ref="a"))["id"] == second["id"]
        # Another ref takes the kind's other place meanwhile.
        await tasks.submit("copy", ref="b")
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["a", "b"]))
        await asyncio.sleep(0.1)
        waited = (await tasks.get(second["id"]))["status"]
        recorder.release.set()
        await until_async(lambda: asyncio.sleep(0, len(recorder.order) == 3))
        await until_async(lambda: asyncio.sleep(0, tasks.running_on("copy", "a") is None))
        ended = (await tasks.get(second["id"]))["status"]
        await tasks.stop()
        return waited, recorder.order, ended

    assert asyncio.run(scenario()) == (QUEUED, ["a", "b", "a"], SUCCEEDED)


def test_a_one_per_ref_task_that_fails_while_another_of_its_ref_waits_is_not_retried(store):
    """The one waiting does the work: a retry after it would do it again, as it was asked for before."""
    async def scenario():
        release, runs = asyncio.Event(), []

        async def run(task):
            runs.append(task["id"])
            if len(runs) == 1:
                await release.wait()
                raise TaskFailed("busy")
            return {}

        tasks = TaskRunner(store)
        tasks.add(Kind("copy", run=run, one_per_ref=True))
        first = await tasks.submit("copy", ref="a", retries=3, retry_delay_s=1)
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, len(runs) == 1))
        second = await tasks.submit("copy", ref="a")
        release.set()
        await until_async(lambda: _status(store, second["id"], SUCCEEDED))
        await tasks.stop()
        return await tasks.get(first["id"]), runs

    first, runs = asyncio.run(scenario())
    assert (first["status"], first["retried"], first["error"]) == (FAILED, 0, "busy")
    assert runs == [first["id"], runs[1]] and len(runs) == 2


def test_a_one_per_ref_task_asked_for_while_its_retry_waits_does_the_new_ask(store):
    """The task waiting for its retry is the one a new ask gets, but it does the work as asked now: what its earlier
    run kept is dropped (it read an older input), and it goes at the more urgent of the two priorities."""
    async def scenario():
        seen = []

        async def run(task):
            seen.append(task["state"])
            await tasks.checkpoint(task["id"], {"page": 1})
            if len(seen) == 1:
                raise TaskFailed("busy")
            return {}

        tasks = TaskRunner(store)
        tasks.add(Kind("fill", run=run, one_per_ref=True))
        await tasks.start()
        first = await tasks.submit("fill", ref="a", priority="low", retries=1, retry_delay_s=60)
        await until_async(lambda: asyncio.sleep(0, len(seen) == 1))
        await until_async(lambda: _status(store, first["id"], QUEUED))
        again = await tasks.submit("fill", ref="a", priority="high")
        await tasks.due_now(again["id"])
        await until_async(lambda: _status(store, first["id"], SUCCEEDED))
        await tasks.stop()
        return first, again, seen

    first, again, seen = asyncio.run(scenario())
    assert again["id"] == first["id"] and again["retried"] == 1
    assert again["state"] is None and again["priority"] == "high" and seen == [None, None]


def test_a_schedules_ask_that_joins_a_task_makes_it_the_schedules(store):
    """A schedule whose ask joined a queued task (one asked for by hand, waiting for its retry) sees it as its own
    still going, so its next tick leaves it alone rather than drop the task's state again: a task whose state each
    tick dropped would redo the same pages, each a checkpoint of work done, and never run out of retries."""
    async def scenario():
        tasks = TaskRunner(store)
        tasks.add(Kind("fill", run=lambda task: asyncio.sleep(0), one_per_ref=True))
        first = await tasks.submit("fill", ref="a")
        again = await tasks.submit("fill", ref="a", schedule_id="s1")
        active = await store.active_for_schedule("s1")
        later = await tasks.submit("fill", ref="a", schedule_id="s2")
        return first, again, later, active, await store.active_for_schedule("s2")

    first, again, later, active, newer = asyncio.run(scenario())
    assert again["id"] == first["id"] and again["schedule_id"] == "s1" and [t["id"] for t in active] == [first["id"]]
    # Another schedule's ask (the trigger removed and made again, its old schedule gone) makes it that one's.
    assert later["schedule_id"] == "s2" and [t["id"] for t in newer] == [first["id"]]


def test_a_one_per_ref_task_the_service_stops_under_is_not_queued_again_behind_a_newer_one(store):
    """Stopped under, a resumable task goes back in the queue, but not when a newer one of its ref waits there: that one
    does its work, and the older, going after it, would write what it read before over it."""
    async def scenario():
        recorder = Recorder(hold=True)
        recorder.release = asyncio.Event()
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "copy", one_per_ref=True, on_interrupt="resume"))
        await tasks.start()
        older = await tasks.submit("copy", ref="a")
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["a"]))
        newer = await tasks.submit("copy", ref="a")
        await tasks.stop()
        stopped = await tasks.get(older["id"]), await tasks.get(newer["id"])
        recorder.hold = False
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "copy", one_per_ref=True, on_interrupt="resume"))
        await tasks.start()
        await until_async(lambda: _status(store, newer["id"], SUCCEEDED))
        await tasks.stop()
        return stopped, recorder.order

    (older, newer), order = asyncio.run(scenario())
    # Cancelled, not failed: nothing went wrong with it (no failure to alert on), the newer one does its work.
    assert older["status"] == CANCELLED and "newer" in older["message"] and newer["status"] == QUEUED
    assert order == ["a", "a"]


def test_the_queue_is_read_a_window_at_a_time_in_its_order(store, monkeypatch):
    """Past the window the dispatcher reads: an urgent task queued last goes first, and the task of a ref that runs is
    not read, so another ref takes the kind's free place."""
    monkeypatch.setattr(tasks_module, "DUE_ROWS", 3)

    async def scenario():
        recorder = Recorder()
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "thing"))
        for i in range(5):
            await tasks.submit("thing", ref=f"normal-{i}")
        await tasks.submit("thing", ref="high", priority="high")
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, len(recorder.order) == 6))
        order = list(recorder.order)
        await tasks.stop()

        monkeypatch.setattr(tasks_module, "DUE_ROWS", 1)
        held = Recorder(hold=True)
        held.release = asyncio.Event()
        tasks = TaskRunner(store)
        tasks.add(held.kind(tasks, "copy", concurrency=2, one_per_ref=True))
        await tasks.start()
        await tasks.submit("copy", ref="a")
        await until_async(lambda: asyncio.sleep(0, held.order == ["a"]))
        # A window of one: the task of "a", which waits while "a" runs, is not in it, and "b" starts.
        await tasks.submit("copy", ref="a")
        await tasks.submit("copy", ref="b")
        await until_async(lambda: asyncio.sleep(0, held.order == ["a", "b"]))
        held.release.set()
        await tasks.stop()
        return order

    assert asyncio.run(scenario()) == ["high", *(f"normal-{i}" for i in range(5))]


def test_each_kind_runs_up_to_its_own_limit_whatever_the_others_do(store):
    async def scenario():
        slow, quick = Recorder(hold=True), Recorder(hold=True)
        slow.release, quick.release = asyncio.Event(), asyncio.Event()
        tasks = TaskRunner(store)
        tasks.add(slow.kind(tasks, "slow"))
        tasks.add(quick.kind(tasks, "quick", concurrency=2))
        for i in range(3):
            await tasks.submit("slow", ref=f"s{i}")
            await tasks.submit("quick", ref=f"q{i}")
        await tasks.start()
        # One slow one holds its kind; two quick ones run beside it, the third waits for one of them.
        await until_async(lambda: asyncio.sleep(0, len(slow.order) == 1 and len(quick.order) == 2))
        await asyncio.sleep(0.1)
        running = (list(slow.order), list(quick.order))
        quick.release.set()
        await until_async(lambda: asyncio.sleep(0, len(quick.order) == 3))
        stuck = list(slow.order)
        await tasks.stop()
        return running, stuck

    (slow_running, quick_running), slow_after = asyncio.run(scenario())
    # The two quick ones start together, each after its own write: either may note itself first.
    assert slow_running == ["s0"] and sorted(quick_running) == ["q0", "q1"]
    assert slow_after == ["s0"], "the quick ones finishing frees no room for a slow one"


class Slow(FakeModel):
    load_delay = 0.02
    predict_delay = 0.005
    size_bytes = memory.GB


def owners_case(store, prefer_loaded):
    """5 tasks for model A, 10 for B, 7 for C, submitted interleaved; room for two models, A and B loaded."""
    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=2)
        started = []

        async def run(task):
            started.append(task["model_id"])
            return await mgr.run_inference(task["model_id"], "t", task["ref"])

        tasks = TaskRunner(store, loaded=mgr.is_loaded if prefer_loaded else None)
        tasks.add(Kind("infer", run=run))
        await mgr.load_model("A", "t")
        await mgr.load_model("B", "t")
        counts = {"A": 5, "B": 10, "C": 7}
        n = 0
        while any(counts.values()):
            for model in "ABC":
                if counts[model]:
                    counts[model] -= 1
                    n += 1
                    await tasks.submit("infer", ref=f"{model}{n}", model_id=model)
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, len(started) == 22 and not tasks._running))
        await tasks.stop()
        return started, [model for kind, model in FakeModel.log if kind == "load"]

    FakeModel.log.clear()
    with registered(Slow, task="t", fallback=True):
        return asyncio.run(scenario())


def test_work_for_the_loaded_models_finishes_before_another_model_loads(store):
    started, loads = owners_case(store, prefer_loaded=True)
    assert loads == ["A", "B", "C"]
    # Every A and B task ran before the first C task.
    assert "".join(started) == "AB" * 5 + "B" * 5 + "C" * 7


def test_without_preferring_loaded_models_the_same_work_swaps_models_back_and_forth(store):
    _, loads = owners_case(store, prefer_loaded=False)
    assert len(loads) > 3


def test_a_restart_fails_running_tasks_and_starts_queued_ones(store):
    async def scenario():
        recorder = Recorder()
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "thing"))
        left_running = await tasks.submit("thing", ref="was-running")
        await store.claim(left_running["id"])  # as a service that stopped left it
        queued = await tasks.submit("thing", ref="was-queued")
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["was-queued"]))
        await until_async(lambda: _status(store, queued["id"], SUCCEEDED))
        await tasks.stop()
        return await tasks.get(left_running["id"])

    interrupted = asyncio.run(scenario())
    assert interrupted["status"] == FAILED and "Interrupted" in interrupted["error"]


def test_cancelling_a_running_task_asks_its_kind_to_stop_and_waits(store):
    async def scenario():
        recorder = Recorder(hold=True)
        recorder.release = asyncio.Event()
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "thing"))
        await tasks.start()
        running = await tasks.submit("thing", ref="long")
        waiting = await tasks.submit("thing", ref="next")
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["long"]))
        assert (await tasks.get(waiting["id"]))["status"] == QUEUED  # one at a time
        cancelled = await tasks.cancel(running["id"])
        await until_async(lambda: _status(store, waiting["id"], SUCCEEDED))
        await tasks.stop()
        return cancelled, recorder

    cancelled, recorder = asyncio.run(scenario())
    assert cancelled["status"] == CANCELLED and recorder.stopped == ["long"]
    assert recorder.order == ["long", "next"]


def test_a_cancel_that_lands_as_a_run_starts_stops_it(store, monkeypatch):
    """The cancel written after the run read its row, and answered before the run went on: its run does not begin. Once
    a kind's own stop found nothing to stop yet, and the run went on to succeed."""
    monkeypatch.setattr(tasks_module, "STOP_WAIT", 0.3)

    async def scenario():
        began = []

        async def run(task):
            began.append(task["id"])
            stop = asyncio.Event()
            await tasks.on_stop(task, stop.set)
            for _ in range(10):
                if stop.is_set():
                    raise TaskCancelled()
                await asyncio.sleep(0.05)
            return "done"

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        read, get = asyncio.Event(), store.get

        async def late_get(id):
            row = await get(id)
            if not read.is_set():  # the run's read of its row: its answer held back while the cancel lands
                read.set()
                await asyncio.sleep(0.05)
            return row

        store.get = late_get
        task = await tasks.submit("thing", ref="x")
        await tasks.start()
        await read.wait()
        await tasks.cancel(task["id"])
        await until_async(lambda: asyncio.sleep(0, task["id"] not in tasks._running))
        store.get = get
        await tasks.stop()
        return began, await tasks.get(task["id"])

    began, ended = asyncio.run(scenario())
    assert ended["status"] == CANCELLED and began == []


def test_a_stop_given_after_the_cancel_came_is_called_at_once(store):
    async def scenario():
        go, stopped = asyncio.Event(), asyncio.Event()

        async def run(task):
            await go.wait()  # not stoppable work: the cancel comes meanwhile
            await tasks.on_stop(task, stopped.set)
            await stopped.wait()
            raise TaskCancelled()

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        task = await tasks.submit("thing", ref="x")
        await until_async(lambda: asyncio.sleep(0, task["id"] in tasks._running))
        cancelling = asyncio.create_task(tasks.cancel(task["id"]))
        await until_async(lambda: asyncio.sleep(0, tasks._running[task["id"]].why == "cancel"))
        go.set()
        cancelled = await cancelling
        await tasks.stop()
        return cancelled

    assert asyncio.run(scenario())["status"] == CANCELLED


def test_a_stop_that_fails_is_logged_whenever_it_is_called(store, caplog):
    """Given after the cancel came, a stop that raises is logged as one called by the cancel is, not raised into the
    run (a job's would leave its process running, before the run's own clean-up)."""
    async def scenario():
        go = asyncio.Event()

        def broken():
            raise RuntimeError("cannot stop")

        async def run(task):
            await go.wait()
            await tasks.on_stop(task, broken)
            raise TaskCancelled()

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        task = await tasks.submit("thing", ref="x")
        await until_async(lambda: asyncio.sleep(0, task["id"] in tasks._running))
        cancelling = asyncio.create_task(tasks.cancel(task["id"]))
        await until_async(lambda: asyncio.sleep(0, tasks._running[task["id"]].why == "cancel"))
        go.set()
        cancelled = await cancelling
        await tasks.stop()
        return task["id"], cancelled

    with caplog.at_level("ERROR", logger="tasks.runner"):
        id, cancelled = asyncio.run(scenario())
    assert cancelled["status"] == CANCELLED
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [f"Stopping task {id} (thing) failed"]


def test_a_run_that_fails_of_its_own_as_the_service_stops_is_logged(store, caplog):
    """A run that turns the service's stop into an error of its own fails as it says, its traceback logged: it is no
    stop the runner asked of it."""
    async def scenario():
        started = asyncio.Event()

        async def run(task):
            started.set()
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                raise RuntimeError("closed under it") from None

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        task = await tasks.submit("thing", ref="x")
        await started.wait()
        await tasks.stop()
        return task["id"]

    with caplog.at_level("ERROR", logger="tasks.runner"):
        id = asyncio.run(scenario())
    assert [r.getMessage() for r in caplog.records if r.levelname == "ERROR"] == [f"Task {id} (thing) failed"]


def test_a_cancel_written_as_the_task_is_claimed_is_kept(store):
    # The claim and the cancel at once, on two threads: the claim's update of the status must not put cancel back,
    # and a task the cancel ended first is not claimed.
    async def scenario():
        kept = []
        for n in range(40):
            await store.insert(f"race-{n}", None, {}, kind="thing")
            claimed, _ = await asyncio.gather(store.claim(f"race-{n}"), store.cancel(f"race-{n}"))
            row = await store.get(f"race-{n}")
            kept.append(row["cancel"] and row["status"] == (RUNNING if claimed else CANCELLED))
        return kept

    assert all(asyncio.run(scenario()))


def test_a_cancel_flags_a_task_and_ends_a_queued_one_in_one_write(store):
    async def scenario():
        for id in ("queued", "running", "ended"):
            await store.insert(id, None, {}, kind="thing")
        await store.claim("running")
        await store.cancel("ended")  # queued: it ends cancelled
        return [await store.cancel(id) for id in ("queued", "running", "ended", "absent")]

    queued, running, ended, absent = asyncio.run(scenario())
    assert (queued["status"], queued["cancel"]) == (CANCELLED, True) and queued["finished"] is not None
    # A running one ends as its run does; one that ended, or is not there, is left as it is.
    assert (running["status"], running["cancel"]) == (RUNNING, True) and running["finished"] is None
    assert ended is None and absent is None


async def _status(store, id, status):
    return (await store.get(id))["status"] == status


async def _state(store, id, state):
    return (await store.get(id))["state"] == state


def test_a_stop_cancels_the_work_a_run_awaits_through_stoppable(store):
    """A kind needs no stop of its own for work it awaits: a cancel cancels that work, the run's finally still runs
    (to record what is done), and work it would start after the stop is never begun."""
    recorded, begun = [], []

    async def run(task):
        async def page(n):
            begun.append(n)
            await asyncio.sleep(30 if n == 1 else 0)

        try:
            await tasks.stoppable(task, page(1))
        finally:
            recorded.append("page 1")
            await tasks.stoppable(task, page(2))  # asked to stop already: not begun

    async def scenario():
        nonlocal tasks
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        task = await tasks.submit("thing", ref="long")
        await until_async(lambda: asyncio.sleep(0, begun == [1]))
        started = time.monotonic()
        cancelled = await tasks.cancel(task["id"])
        took = time.monotonic() - started
        await tasks.stop()
        return cancelled, took

    tasks = None
    cancelled, took = asyncio.run(scenario())
    assert cancelled["status"] == CANCELLED and took < 5
    assert recorded == ["page 1"] and begun == [1]


def test_a_timeout_stops_the_work_a_run_awaits_through_stoppable(store):
    async def run(task):
        await tasks.stoppable(task, asyncio.sleep(30))

    async def scenario():
        nonlocal tasks
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        task = await tasks.submit("thing", ref="slow", timeout_s=1)
        await until_async(lambda: _status(store, task["id"], FAILED), 10)
        await tasks.stop()
        return await tasks.get(task["id"])

    tasks = None
    failed = asyncio.run(scenario())
    assert "Timed out" in failed["error"]


def test_stopping_the_service_queues_resumable_tasks_again_and_fails_the_others(store):
    async def scenario():
        resumable, other = Recorder(hold=True), Recorder(hold=True)
        resumable.release = other.release = asyncio.Event()
        tasks = TaskRunner(store)
        tasks.add(resumable.kind(tasks, "resumable", on_interrupt="resume"))
        tasks.add(other.kind(tasks, "other"))
        await tasks.start()
        a = await tasks.submit("resumable", ref="a")
        b = await tasks.submit("other", ref="b")
        await until_async(lambda: asyncio.sleep(0, resumable.order == ["a"] and other.order == ["b"]))
        await tasks.stop()
        return await tasks.get(a["id"]), await tasks.get(b["id"])

    a, b = asyncio.run(scenario())
    # A stop is not the task's doing: it is not counted against it.
    assert a["status"] == QUEUED and a["attempts"] == 0
    assert b["status"] == FAILED and "Interrupted" in b["error"]


def test_a_task_being_cancelled_as_the_service_stops_ends_cancelled(store):
    async def scenario():
        recorder = Recorder(hold=True)
        recorder.release = asyncio.Event()
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=recorder.run, on_interrupt="resume"))
        await tasks.start()
        task = await tasks.submit("thing", ref="a")
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["a"]))
        await store.cancel(task["id"])  # as cancel() does before it waits for the run
        await tasks.stop()
        return await tasks.get(task["id"])

    # Queued again, it would wait for ever: nothing starts a task being cancelled.
    assert asyncio.run(scenario())["status"] == CANCELLED


@pytest.mark.parametrize("cancel_first", [True, False])
def test_a_cancel_as_the_service_stops_under_a_task_ends_it_cancelled_whichever_comes_first(store, cancel_first):
    """A cancel that comes as the service stops under a resumable task, before the stop settles it or after: the task
    ends cancelled, its kind hears it once, and the next start runs nothing. The stop used to read the task, then queue
    it again: a cancel between the two left it queued and flagged, which nothing started or ended."""
    async def scenario():
        recorder, ended = Recorder(hold=True), []
        recorder.release = asyncio.Event()

        async def finished(task):
            ended.append(task["status"])

        def runner():
            tasks = TaskRunner(store)
            tasks.add(Kind("thing", run=recorder.run, finished=finished, on_interrupt="resume"))
            return tasks

        tasks, settle, answered = runner(), store.settle, []

        async def with_a_cancel(id, how, *rest):
            if how.how != "interrupted":
                return await settle(id, how, *rest)
            if cancel_first:
                cancelling = asyncio.create_task(tasks.cancel(id))
                answered.append(cancelling)
                await until_async(lambda: _cancel_asked(store, id))
                return await settle(id, how, *rest)
            row = await settle(id, how, *rest)
            answered.append(asyncio.create_task(tasks.cancel(id)))
            await answered[0]
            return row

        store.settle = with_a_cancel
        await tasks.start()
        task = await tasks.submit("thing", ref="a")
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["a"]))
        await tasks.stop()
        cancelled = await answered[0]
        store.settle = settle
        again = runner()
        await again.start()
        await again.stop()
        return cancelled, await tasks.get(task["id"]), recorder.order, ended

    cancelled, later, order, ended = asyncio.run(scenario())
    assert cancelled["status"] == later["status"] == CANCELLED and later["cancel"]
    assert order == ["a"] and ended == ["cancelled"]


def test_a_run_settled_as_it_is_cancelled_ends_cancelled(store):
    """The stop settling a resumable task and a cancel at once, on two threads: whichever writes first, the task ends
    cancelled, never queued and flagged."""
    async def scenario():
        ends = []
        for n in range(40):
            await store.insert(f"race-{n}", None, {}, kind="thing")
            await store.claim(f"race-{n}")
            await asyncio.gather(store.settle(f"race-{n}", Ended("interrupted", resume=True)),
                                 store.cancel(f"race-{n}"))
            row = await store.get(f"race-{n}")
            ends.append((row["status"], row["cancel"]))
        return ends

    assert set(asyncio.run(scenario())) == {(CANCELLED, True)}


async def _cancel_asked(store, id):
    return (await store.get(id))["cancel"]


def test_a_task_left_running_by_a_service_that_died_resumes_at_most_twice(store):
    async def scenario():
        recorder = Recorder()
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "thing", on_interrupt="resume"))
        fresh = await tasks.submit("thing", ref="died once")
        tired = await tasks.submit("thing", ref="died thrice")
        for task, deaths in ((fresh, 0), (tired, 2)):
            for _ in range(deaths):  # resumed after each death so far
                await store.claim(task["id"])
                await store.settle(task["id"], Ended("interrupted", resume=True, died=True))
            await store.claim(task["id"])  # as a service that died left them
        await tasks.start()
        await until_async(lambda: _status(store, fresh["id"], SUCCEEDED))
        await tasks.stop()
        return recorder.order, await tasks.get(fresh["id"]), await tasks.get(tired["id"])

    order, fresh, tired = asyncio.run(scenario())
    assert order == ["died once"]
    assert fresh["attempts"] == 1
    assert tired["status"] == FAILED and "resumed 2 times already" in tired["error"]


class Flaky:
    """A kind whose tasks fail ``failures`` times, then succeed; it notes when each run starts and what ended."""

    def __init__(self, failures: int):
        self.failures = failures
        self.starts = []
        self.ended = []

    async def run(self, task):
        self.starts.append(time.monotonic())
        if len(self.starts) <= self.failures:
            raise TaskFailed(f"failure {len(self.starts)}")
        return {"runs": len(self.starts)}

    async def finished(self, task):
        self.ended.append(task["status"])


def test_a_failed_task_is_retried_after_a_delay_that_doubles_and_the_kind_hears_only_the_end(store, monkeypatch):
    delays = []

    def short(row):
        delays.append(store_module.retry_delay.__wrapped__(row))
        return 0.3

    short.__wrapped__ = store_module.retry_delay
    monkeypatch.setattr(store_module, "retry_delay", short)

    async def scenario():
        flaky = Flaky(failures=2)
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=flaky.run, finished=flaky.finished))
        await tasks.start()
        task = await tasks.submit("thing", ref="x", retries=3, retry_delay_s=10)
        await until_async(lambda: asyncio.sleep(0, len(flaky.starts) == 1))
        await until_async(lambda: _status(store, task["id"], QUEUED))
        waiting = await tasks.get(task["id"])
        await until_async(lambda: _status(store, task["id"], SUCCEEDED))
        await tasks.stop()
        return flaky, waiting, await tasks.get(task["id"])

    flaky, waiting, done = asyncio.run(scenario())
    # Queued again with the error kept, until its not_before.
    assert waiting["retried"] == 1 and waiting["error"] == "failure 1" and waiting["not_before"] > time.time() - 5
    assert "retry 1 of 3" in waiting["message"]
    # 10 s before the first retry, 20 s before the second (shortened here to 0.3 s, which each retry waited).
    assert delays == [10, 20]
    assert all(b - a >= 0.29 for a, b in zip(flaky.starts, flaky.starts[1:]))
    assert done["status"] == SUCCEEDED and done["retried"] == 2 and done["error"] is None
    assert flaky.ended == ["succeeded"]


def test_retries_run_out_and_the_delay_never_passes_an_hour(store, monkeypatch):
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.01)

    async def scenario():
        flaky = Flaky(failures=5)
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=flaky.run, finished=flaky.finished))
        await tasks.start()
        task = await tasks.submit("thing", ref="x", retries=2)
        await until_async(lambda: _status(store, task["id"], FAILED))
        await tasks.stop()
        return flaky, await tasks.get(task["id"])

    flaky, failed = asyncio.run(scenario())
    assert len(flaky.starts) == 3 and failed["retried"] == 2 and failed["error"] == "failure 3"
    assert flaky.ended == ["failed"]
    monkeypatch.undo()
    assert store_module.retry_delay({"retry_delay_s": 30, "retried": 0}) == 30
    assert store_module.retry_delay({"retry_delay_s": 30, "retried": 9}) == store_module.MAX_RETRY_DELAY_S


def test_a_checkpoint_of_work_done_gives_the_task_its_retries_again(store, monkeypatch):
    """Retries count failures in a row: a long run a busy model stops now and then is not ended while each try gets
    further. A checkpoint that is not of work done (a backup's name for its archive) does not count."""
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.01)

    async def scenario():
        pages = [True, True, True, False, False]

        async def run(task):
            await tasks.checkpoint(task["id"], {"try": len(pages)}, progressed=pages.pop(0))
            raise TaskFailed("busy")

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        task = await tasks.submit("thing", ref="x", retries=1)
        await until_async(lambda: _status(store, task["id"], FAILED))
        await tasks.stop()
        return pages, await tasks.get(task["id"])

    pages, failed = asyncio.run(scenario())
    # Three tries each got further; the fourth did not, the second failure in a row, past its one retry.
    assert pages == [False] and failed["retried"] == 1


def test_a_retry_is_queued_without_a_word_to_the_kind_which_hears_only_the_last_outcome(store, monkeypatch):
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.3)  # long enough to see it queued

    async def scenario():
        flaky, events = Flaky(failures=1), []
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=flaky.run, finished=flaky.finished, event="thing.finished"))

        async def announce(event, about, urls):
            events.append((event, about["status"]))

        tasks.announce = announce
        await tasks.start()
        task = await tasks.submit("thing", ref="x", retries=1)
        await until_async(lambda: _status(store, task["id"], QUEUED) if flaky.starts else asyncio.sleep(0, False))
        waiting = (await tasks.get(task["id"]), list(flaky.ended), list(events))
        await until_async(lambda: _status(store, task["id"], SUCCEEDED))
        await tasks.stop()
        return waiting, flaky.ended, events

    (row, heard, sent), ended, events = asyncio.run(scenario())
    assert row["retried"] == 1 and row["error"] == "failure 1" and heard == [] and sent == []
    assert ended == ["succeeded"] and events == [("thing.finished", "succeeded")]


@pytest.mark.parametrize("resume", [True, False])
@pytest.mark.parametrize("through_stoppable", [True, False])
def test_a_cancelled_error_of_the_runs_own_is_a_failure_not_a_stop_of_the_service(store, monkeypatch, resume,
                                                                                    through_stoppable):
    """Work a run awaits may be cancelled by something else: the run fails as for any error its kind did not foresee,
    and is not retried, rather than taken for the service stopping under it (which a resumable kind would resume at
    once, without end), or, through stoppable, for a cancel."""
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.01)
    starts = []

    async def scenario():
        tasks = TaskRunner(store)

        async def run(task):
            starts.append(task["id"])
            gone = asyncio.get_running_loop().create_future()
            gone.cancel()
            await (tasks.stoppable(task, gone) if through_stoppable else gone)

        tasks.add(Kind("thing", run=run, on_interrupt="resume" if resume else "fail"))
        await tasks.start()
        task = await tasks.submit("thing", ref="x", retries=1)
        await until_async(lambda: _status(store, task["id"], FAILED))
        await tasks.stop()
        return await tasks.get(task["id"])

    failed = asyncio.run(scenario())
    assert len(starts) == 1 and failed["retried"] == 0 and failed["error"].startswith("CancelledError")


def test_a_run_whose_result_is_not_json_fails_and_its_kind_hears_it(store):
    async def scenario():
        heard = []

        async def run(task):
            return {"made": object()} if task["ref"] == "object" else float("nan")

        async def finished(task):
            heard.append((task["ref"], task["status"]))

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run, finished=finished, concurrency=2))
        await tasks.start()
        ended = [await tasks.submit("thing", ref=ref, retries=2) for ref in ("object", "nan")]
        for task in ended:
            await until_async(lambda task=task: _status(store, task["id"], FAILED))
        await tasks.stop()
        return [await tasks.get(task["id"]) for task in ended], heard

    rows, heard = asyncio.run(scenario())
    # Not retried: the same run would give the same result.
    assert all("could not be stored as JSON" in row["error"] and row["retried"] == 0 for row in rows)
    assert sorted(heard) == [("nan", FAILED), ("object", FAILED)]


def test_a_run_that_fails_as_a_cancel_stops_it_logs_no_failure(store, caplog):
    """Work stopped for a cancel may fail as it goes (a closed connection, a killed process): that is the cancel, and
    no error is logged. A failure of its own is, with its traceback."""
    async def scenario():
        stopping = asyncio.Event()

        async def run(task):
            if task["ref"] == "broken":
                raise RuntimeError("broken")
            await tasks.on_stop(task, stopping.set)
            await stopping.wait()
            raise RuntimeError("the connection closed under it")

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run, concurrency=2))
        await tasks.start()
        stopped, broken = await tasks.submit("thing", ref="stopped"), await tasks.submit("thing", ref="broken")
        await until_async(lambda: _status(store, broken["id"], FAILED))
        await until_async(lambda: _status(store, stopped["id"], RUNNING))
        cancelled = await tasks.cancel(stopped["id"])
        await tasks.stop()
        return cancelled, broken["id"]

    with caplog.at_level("INFO", logger="tasks.runner"):
        cancelled, broken = asyncio.run(scenario())
    assert cancelled["status"] == CANCELLED
    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert [r.getMessage() for r in errors] == [f"Task {broken} (thing) failed"] and errors[0].exc_info


@pytest.mark.parametrize("policy", [{"retries": 11}, {"retries": -1}, {"retry_delay_s": 0.5},
                                    {"retry_delay_s": 7200}, {"timeout_s": 0}, {"timeout_s": float("inf")},
                                    {"priority": "urgent"}])
def test_retries_timeouts_and_priorities_out_of_range_are_refused(store, policy):
    tasks = TaskRunner(store)
    tasks.add(Kind("thing", run=Recorder().run))
    with pytest.raises(ValueError):
        asyncio.run(tasks.submit("thing", ref="x", **policy))


def test_a_task_past_its_timeout_is_stopped_fails_and_is_retried(store, monkeypatch):
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.3)  # long enough to see it queued

    class SlowOnce:
        """The first run waits until stopped and ends as a stopped kind's run does; the next finishes at once."""

        def __init__(self, tasks):
            self.tasks, self.runs, self.stops, self.stopped = tasks, 0, 0, asyncio.Event()

        async def run(self, task):
            self.runs += 1
            if self.runs == 1:
                await self.tasks.on_stop(task, self.stop)
                await self.stopped.wait()
                raise TaskCancelled()
            return {}

        def stop(self):
            self.stops += 1
            self.stopped.set()

    async def scenario():
        tasks = TaskRunner(store)
        slow = SlowOnce(tasks)
        tasks.add(Kind("thing", run=slow.run))
        await tasks.start()
        task = await tasks.submit("thing", ref="slow", retries=1, timeout_s=1)
        await until_async(lambda: _status(store, task["id"], QUEUED) if slow.stops else asyncio.sleep(0, False))
        waiting = await tasks.get(task["id"])
        await until_async(lambda: _status(store, task["id"], SUCCEEDED))
        await tasks.stop()
        return slow, waiting, await tasks.get(task["id"])

    slow, waiting, done = asyncio.run(scenario())
    # Stopped for its timeout, not for a cancel: a failure, so retried.
    assert "Timed out" in waiting["error"] and "1 seconds" in waiting["error"]
    assert slow.runs == 2 and slow.stops == 1 and done["retried"] == 1


def test_a_task_that_ignores_the_stop_after_its_timeout_is_cancelled(store, monkeypatch):
    monkeypatch.setattr(tasks_module, "STOP_WAIT", 0.1)

    async def forever(task):
        await asyncio.sleep(3600)

    async def scenario():
        tasks = TaskRunner(store)
        tasks.add(Kind("stubborn", run=forever))
        await tasks.start()
        task = await tasks.submit("stubborn", ref="x", timeout_s=1)
        await until_async(lambda: _status(store, task["id"], FAILED))
        running = dict(tasks._running)
        await tasks.stop()
        return running, await tasks.get(task["id"])

    running, failed = asyncio.run(scenario())
    assert "Timed out" in failed["error"] and "1 seconds" in failed["error"] and running == {}


def test_a_cancel_while_a_retry_waits_ends_it_for_good(store):
    async def scenario():
        flaky = Flaky(failures=5)
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=flaky.run, finished=flaky.finished))
        await tasks.start()
        task = await tasks.submit("thing", ref="x", retries=3, retry_delay_s=60)
        await until_async(lambda: _status(store, task["id"], QUEUED) if flaky.starts else asyncio.sleep(0, False))
        cancelled = await tasks.cancel(task["id"])
        await asyncio.sleep(0.1)
        await tasks.stop()
        return flaky, cancelled

    flaky, cancelled = asyncio.run(scenario())
    assert cancelled["status"] == CANCELLED and len(flaky.starts) == 1 and flaky.ended == ["cancelled"]


def test_a_waiting_retry_told_it_is_due_starts_at_once(store):
    async def scenario():
        flaky = Flaky(failures=1)
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=flaky.run))
        await tasks.start()
        task = await tasks.submit("thing", ref="x", retries=1, retry_delay_s=3600)
        await until_async(lambda: _status(store, task["id"], QUEUED) if flaky.starts else asyncio.sleep(0, False))
        told = await tasks.due_now(task["id"])
        await until_async(lambda: _status(store, task["id"], SUCCEEDED))
        # One that is not queued is left as it is.
        again = await tasks.due_now(task["id"])
        await tasks.stop()
        return flaky, told, again

    flaky, told, again = asyncio.run(scenario())
    assert told is True and again is False and len(flaky.starts) == 2


def test_a_retry_waits_out_its_delay_across_a_restart(store, monkeypatch):
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.5)

    async def scenario():
        flaky = Flaky(failures=0)
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=flaky.run))
        task = await tasks.submit("thing", ref="x", retries=1)
        await store.claim(task["id"])
        await store.settle(task["id"], Ended("failed", error="failure 1"))  # queued for its retry, then a restart
        started = time.monotonic()
        await tasks.start()
        await asyncio.sleep(0.2)
        early = list(flaky.starts)
        await until_async(lambda: _status(store, task["id"], SUCCEEDED))
        await tasks.stop()
        return early, flaky.starts[0] - started

    early, waited = asyncio.run(scenario())
    assert early == [] and waited >= 0.45


RUN = {"cancel": False, "retries": 0, "retried": 0, "retry_delay_s": 30.0, "attempts": 0}
NOW = 1000.0
INTERRUPTED = store_module.INTERRUPTED
REPLACED = store_module.REPLACED


@pytest.mark.parametrize("row, ended, becomes", [
    # A run that returned succeeds, a cancel asked meanwhile or not: its work is done.
    ({}, Ended("succeeded", result={"n": 1}),
     {"status": SUCCEEDED, "result": {"n": 1}, "error": None, "progress": 1.0, "message": "done", "finished": NOW}),
    ({"cancel": True}, Ended("succeeded", result=1), {"status": SUCCEEDED, "result": 1}),
    # Stopped for a cancel, or flagged for one however it ended: cancelled, never queued again.
    ({}, Ended("cancelled"), {"status": CANCELLED, "error": None, "finished": NOW}),
    ({"cancel": True}, Ended("failed", error="boom"), {"status": CANCELLED, "error": None}),
    # A cancel that came as a failed run was to be queued for its retry.
    ({"cancel": True, "retries": 3}, Ended("failed", error="boom"), {"status": CANCELLED}),
    # The service stopped under it while a cancel was asked: once read, then queued again, flagged, for ever.
    ({"cancel": True}, Ended("interrupted", resume=True), {"status": CANCELLED}),
    # A failure with retries left goes back after its delay, its error kept; without, or one a retry cannot fix, fails.
    ({"retries": 3, "retried": 1}, Ended("failed", error="boom"),
     {"status": QUEUED, "retried": 2, "not_before": NOW + 60.0, "error": "boom", "started": None,
      "message": "failed; retry 2 of 3 is queued"}),
    ({"retries": 3, "retried": 3}, Ended("failed", error="boom"), {"status": FAILED, "error": "boom", "finished": NOW}),
    ({"retries": 3}, Ended("failed", error="gone", retry=False), {"status": FAILED, "error": "gone"}),
    ({"retries": 3}, Ended("failed", error="busy", superseded=True), {"status": FAILED, "error": "busy"}),
    ({}, Ended("failed", error="x" * 3000), {"status": FAILED, "error": "x" * 2000}),
    # Interrupted: a resumable kind's goes back, a death counted, up to MAX_RESUMES deaths; any other fails.
    ({}, Ended("interrupted", resume=True), {"status": QUEUED, "attempts": 0, "message": "resumed after a restart"}),
    ({"attempts": 1}, Ended("interrupted", resume=True, died=True), {"status": QUEUED, "attempts": 2}),
    ({"attempts": 2}, Ended("interrupted", resume=True, died=True),
     {"status": FAILED, "error": f"{INTERRUPTED}, and it was resumed 2 times already"}),
    # A newer task of its ref waits (a one_per_ref kind's), which does its work: not queued again, nor failed.
    ({}, Ended("interrupted", resume=True, superseded=True),
     {"status": CANCELLED, "error": None, "message": REPLACED}),
    ({"retries": 3}, Ended("interrupted"), {"status": FAILED, "error": INTERRUPTED, "finished": NOW}),
])
def test_how_a_run_ended_says_what_its_task_becomes(row, ended, becomes):
    changes = after({**RUN, **row}, ended, NOW)
    assert {k: changes.get(k) for k in becomes} == becomes
    # A task that goes back in the queue has not finished; one that ended has.
    assert ("finished" in changes) == (changes["status"] != QUEUED)


def test_a_task_the_service_stops_or_dies_under_is_not_retried_and_its_kind_hears_it_failed(store):
    async def scenario():
        recorder, ended = Recorder(hold=True), []
        recorder.release = asyncio.Event()

        async def finished(task):
            ended.append((task["ref"], task["status"], task["retried"]))

        def runner():
            tasks = TaskRunner(store)
            tasks.add(recorder.kind(tasks, "thing", finished=finished))
            return tasks

        tasks = runner()
        await tasks.start()
        await tasks.submit("thing", ref="stopped", retries=3)
        await until_async(lambda: asyncio.sleep(0, recorder.order == ["stopped"]))
        await tasks.stop()
        died = await tasks.submit("thing", ref="died", retries=3)
        await store.claim(died["id"])  # as a service that died left it
        again = runner()
        await again.start()
        await again.stop()
        return ended

    assert asyncio.run(scenario()) == [("stopped", FAILED, 0), ("died", FAILED, 0)]


def test_a_run_that_ends_as_its_timeout_runs_out_is_stored_not_cut_short(store, monkeypatch):
    monkeypatch.setattr(tasks_module, "STOP_WAIT", 0.1)

    async def scenario():
        stopped, settle = asyncio.Event(), store.settle

        async def run(task):
            await tasks.on_stop(task, stopped.set)
            await stopped.wait()
            raise TaskCancelled()

        async def slow_settle(*args, **kwargs):
            await asyncio.sleep(0.3)  # longer than STOP_WAIT: a cancel would land here
            return await settle(*args, **kwargs)

        store.settle = slow_settle
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        task = await tasks.submit("thing", ref="x", timeout_s=1)
        await until_async(lambda: _status(store, task["id"], FAILED))
        await tasks.stop()
        return await tasks.get(task["id"])

    assert "Timed out" in asyncio.run(scenario())["error"]


def test_a_tasks_state_survives_a_restart_and_a_retry(store):
    """What a run keeps with checkpoint is on its row: read back as task["state"] when it resumes, or is retried."""
    async def scenario():
        seen = []

        async def run(task):
            seen.append(task["state"])
            await tasks.checkpoint(task["id"], {"page": (task["state"] or {}).get("page", 0) + 1})
            if len(seen) == 1:
                await asyncio.sleep(30)  # the service stops under it
            if len(seen) == 2:
                raise TaskFailed("once more")
            return "done"

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run, on_interrupt="resume"))
        task = await tasks.submit("thing", ref="t", retries=1, retry_delay_s=1)
        await tasks.start()
        # Stopped once the first run's checkpoint is stored, not merely begun.
        await until_async(lambda: _state(store, task["id"], {"page": 1}))
        await tasks.stop()
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run, on_interrupt="resume"))
        await tasks.start()
        await until_async(lambda: _status(store, task["id"], SUCCEEDED), 10)
        ended = await tasks.get(task["id"])
        await tasks.stop()
        return seen, ended

    seen, ended = asyncio.run(scenario())
    assert seen == [None, {"page": 1}, {"page": 2}] and ended["state"] == {"page": 3}


def test_a_checkpoint_notes_how_far_the_run_got_in_the_same_write(store):
    async def scenario():
        noted = []

        async def run(task):
            await tasks.checkpoint(task["id"], {"page": 1}, 0.5, "1 page")
            noted.append(await tasks.get(task["id"]))

        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.submit("thing", ref="t")
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, noted))
        await tasks.stop()
        return noted[0]

    row = asyncio.run(scenario())
    assert (row["state"], row["progress"], row["message"]) == ({"page": 1}, 0.5, "1 page")


def test_a_stop_waits_for_a_task_still_telling_its_kind_it_ended(store):
    """A task whose run ended is out of the running ones while it tells its kind: a stop then must still wait, or the
    kind never hears it (a job's webhook, at shutdown)."""
    heard, telling = [], asyncio.Event()

    async def done(task):
        return "ok"

    async def finished(task):
        telling.set()
        await asyncio.sleep(0.2)  # a slow hook: the stop comes while it is under way
        heard.append(task["status"])

    async def scenario():
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=done, finished=finished))
        await tasks.submit("thing", ref="x")
        await tasks.start()
        await telling.wait()
        assert tasks._running == {}  # out of the running ones, which a stop cancels
        await tasks.stop()

    asyncio.run(scenario())
    assert heard == ["succeeded"]


def test_a_refusal_fails_without_a_retry_but_a_busy_service_is_tried_again(store, monkeypatch, caplog):
    monkeypatch.setattr(store_module, "retry_delay", lambda row: 0.01)
    raised = {"gone": NotFound("Workflow 'w' not found"), "busy": Unavailable("The model is busy"),
              "not now": Conflict("Its weights are being deleted")}
    starts = []

    async def run(task):
        starts.append(task["ref"])
        raise raised[task["ref"]]

    async def scenario():
        tasks = TaskRunner(store)
        tasks.add(Kind("thing", run=run))
        await tasks.start()
        gone = await tasks.submit("thing", ref="gone", retries=2)
        busy = await tasks.submit("thing", ref="busy", retries=2)
        later = await tasks.submit("thing", ref="not now", retries=2)
        for task in (gone, busy, later):
            await until_async(lambda task=task: _status(store, task["id"], FAILED))
        await tasks.stop()
        return [await tasks.get(t["id"]) for t in (gone, busy, later)]

    gone, busy, later = asyncio.run(scenario())
    assert gone["retried"] == 0 and gone["error"] == "Workflow 'w' not found"
    assert busy["retried"] == 2 and busy["error"] == "The model is busy"
    assert later["retried"] == 2
    assert starts.count("gone") == 1 and starts.count("busy") == 3
    # A refusal is the task's error, not the service's: no traceback in the log.
    assert not [r for r in caplog.records if r.name == "tasks.runner" and r.levelname == "ERROR"]


def test_a_task_as_submitted_and_as_settled_is_the_task_as_read_back(store):
    async def scenario():
        tasks = TaskRunner(store)
        release = asyncio.Event()

        async def run(task):
            await release.wait()
            return {"ok": [1, 2]}

        tasks.add(Kind("thing", run=run))
        tasks.add(Kind("once", run=run, one_per_ref=True))
        await tasks.start()
        made = await tasks.submit("thing", ref="x", params={"a": {"b": [1, None]}}, retries=2, timeout_s=30,
                                  webhook_url="https://hooks.test/x", priority="high")
        read = await tasks.get(made["id"])
        queued = await tasks.submit("once", ref="y")
        again = await tasks.submit("once", ref="y", priority="high")
        release.set()
        await until_async(lambda: _status(store, made["id"], SUCCEEDED))
        settled = await store.settle(made["id"], Ended("succeeded"))  # no longer running: None
        await tasks.stop()
        return made, read, queued, again, await tasks.get(again["id"]), settled

    made, read, queued, again, again_read, settled = asyncio.run(scenario())
    assert {k: v for k, v in made.items() if k not in ("status", "started", "message")} == \
        {k: v for k, v in read.items() if k not in ("status", "started", "message")}
    assert set(made) == set(read)
    assert again["id"] == queued["id"] and again["priority"] == "high"
    assert settled is None and again_read["status"] in (RUNNING, SUCCEEDED, QUEUED)


def test_tasks_submitted_together_are_one_write_and_each_as_submitted_alone(store):
    async def scenario():
        recorder = Recorder()
        tasks = TaskRunner(store)
        tasks.add(recorder.kind(tasks, "thing"))
        tasks.add(Kind("once", run=recorder.run, one_per_ref=True))
        made = await tasks.submit_many("thing", [{"ref": "a", "params": {"n": 1}, "retries": 2},
                                                 {"ref": "b", "priority": "high"}])
        read = [await tasks.get(row["id"]) for row in made]
        with pytest.raises(ValueError, match="priority"):
            await tasks.submit_many("thing", [{"ref": "c"}, {"ref": "d", "priority": "urgent"}])
        with pytest.raises(ValueError, match="one_per_ref"):
            await tasks.submit_many("once", [{"ref": "e"}])
        await tasks.start()
        await until_async(lambda: asyncio.sleep(0, sorted(recorder.order) == ["a", "b"]))
        await tasks.stop()
        return made, read, await tasks.list(10)

    made, read, listed = asyncio.run(scenario())
    assert made == read and [r["ref"] for r in made] == ["a", "b"]
    assert made[0]["retries"] == 2 and made[0]["params"] == {"n": 1} and made[1]["priority"] == "high"
    assert {r["ref"] for r in listed} == {"a", "b"}  # the refused ask wrote nothing
