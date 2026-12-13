"""
TaskRunner: the one queue for the service's background work.

A task is a row of the tasks table (tasks/store.py): its kind, its priority
and, if it needs one, the model it runs on. Each kind is declared once
(``Kind``), by the package whose work it is, and says how its tasks run, how
many run at once and how they are stopped. A finished task is kept until it is
deleted, or for its kind's ``keep_s`` (``prune``).

Each kind has its own limit, so a training job that takes hours does not hold
up an eval run. When a kind has room, it starts its most urgent queued task
(``priority``), then one whose model is loaded already, then the oldest. So the
work for the models in memory finishes before another model has to be loaded. A
task that has waited LOADED_FIRST_S counts as one on a loaded model, so a
steady stream of work for the models in memory cannot keep it waiting for ever.
It picks from the head of the kind's queue, the DUE_ROWS most urgent and oldest,
so a queue of thousands costs each start no more than one of hundreds; a loaded
model's task further back waits its turn.

The table is the queue: a task queued when the service stops is still there at
the next start. A task running when the service stops fails (interrupted),
unless its kind says ``on_interrupt="resume"``. Then it goes back in the queue,
and its run reads back what it kept with ``checkpoint`` to go on where it
stopped. A task left running by a service that died is resumed too, but at most
MAX_RESUMES times, so a task that brings the service down cannot do so at every
start.

``submit`` takes ``timeout_s``, ``retries`` and ``retry_delay_s``. A task that
runs past ``timeout_s`` is stopped and fails. A task that fails, by a timeout
or otherwise, goes back in the queue until it has been retried ``retries``
times in a row. The first retry waits ``retry_delay_s``, and each next one twice
as long as the last, up to MAX_RETRY_DELAY_S (``not_before`` on its row). A
checkpoint of work done (``progressed``) starts the count again, so a long run
that a busy model stops now and then is not ended while each try gets further. A cancel is
not retried, nor a stop of the service, nor a failure the run says a retry
cannot fix (``TaskFailed(retry=False)``), nor a refusal but "not now"
(Unavailable, Conflict), nor an error the kind did not foresee, which a retry
would meet again. The kind hears only of the last
outcome (``finished``).

What a run's end makes of its task is one rule, the store's (``after`` in
tasks/store.py): the runner only says how the run ended (``Ended``: it
returned, failed, stopped for a cancel, or was interrupted) and acts on the
task the store answers, telling the kind when it has ended. The store reads,
decides and writes in one transaction under its write lock (``settle``), and a
cancel is one write there too (``TaskStore.cancel``): it flags the task, and
ends one that is queued there and then. So a cancel never lands between a read
and a write, and no task is ever queued while flagged, which nothing would
start or end. A flagged task ends cancelled however its run ended, but for one
that succeeded.

A run is stopped one way: the runner notes why (a cancel, its timeout, the
service stopping) before it cancels anything, and how the run ended follows
from that, whatever the run raised. A cancel or a timeout cancels the work the
run awaits through ``stoppable``, and calls what the run asked to be called on
a stop (``on_stop``: work elsewhere, a process or a thread), at once when the
run asks after the stop came.

A kind whose tasks on one ``ref`` must not overlap (a bucket's copies) says
``one_per_ref``. At most one task of a ref waits in the queue, which the store
keeps so in its transactions (``insert``, ``settle``): a task submitted while
another of its ref waits is that one, which then does the work as asked now
(what an earlier run of it kept is dropped); and a run that fails or is
interrupted while another of its ref waits is not queued again, since that one
does its work. A queued task does not start while another of its ref runs: it
waits without taking one of its kind's places, and starts when that one ends.
So a change made during a run is taken up by the next task.
"""

import asyncio
import contextlib
import inspect
import logging
import math
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Literal
from collections.abc import Awaitable, Callable, Sequence

from pydantic import BaseModel, Field

from db.tables import decode_cursor, encode_cursor
from core.errors import Conflict, NotFound, ServiceError, Unavailable

from core.priorities import PRIORITIES
from .store import CANCELLED, FINISHED, MAX_RETRY_DELAY_S, QUEUED, RETRY_DELAY_S, RUNNING, Ended, TaskStore
# Also importable from here: what the packages above use of store.py, which they do not import (tests/test_layers.py,
# PUBLIC).
from .store import FAILED, SUCCEEDED, Status, public  # noqa: F401
import builtins

logger = logging.getLogger(__name__)

# Seconds a cancel waits for a running task to end.
STOP_WAIT = 15.0
# Seconds after which a queued task goes in its turn by age, its model loaded or not.
LOADED_FIRST_S = 600.0
# Queued tasks of a kind the dispatcher reads at a time, the most urgent and oldest: those it picks from.
DUE_ROWS = 256
# The most retries a task can be given (the longest wait before one is the store's MAX_RETRY_DELAY_S).
MAX_RETRIES = 10
# What the kinds whose work asks a model give their tasks, so one a busy model stopped (Unavailable) is tried again:
# after a minute, then two, then four, counted again from each checkpoint of work done.
ON_BUSY = {"retries": 3, "retry_delay_s": 60.0}


class Retries(BaseModel):
    """What happens to a task that fails or runs too long: the fields ``submit`` takes, and their bounds."""

    retries: int = Field(0, ge=0, le=MAX_RETRIES, description="Times in a row a task that fails (a timeout too) is "
                                                              "queued again; a checkpoint of work done starts the count again")
    retry_delay_s: float = Field(RETRY_DELAY_S, ge=1, le=MAX_RETRY_DELAY_S, allow_inf_nan=False,
                                 description="Seconds before the first retry; doubled before each next one, up to an hour")
    timeout_s: float | None = Field(None, ge=1, allow_inf_nan=False, description="Seconds a run may take; past them it is stopped and "
                                                               "fails. Unset: no limit")


def retry_policy(retries: int | None = 0, retry_delay_s: float | None = None,
                 timeout_s: float | None = None) -> dict[str, Any]:
    """The retry and timeout fields of a task, held to Retries' bounds: its ValidationError (a ValueError) for any
    out of range."""
    return Retries(retries=retries or 0, retry_delay_s=RETRY_DELAY_S if retry_delay_s is None else retry_delay_s,
                   timeout_s=timeout_s).model_dump()


class TaskFailed(Exception):
    """A task's work ended in failure; the message is the task's error. ``retry=False`` when trying again cannot help
    (a webhook's receiver answered that it is gone): the task fails whatever retries it has left."""

    def __init__(self, message: str = "", retry: bool = True):
        super().__init__(message)
        self.retry = retry


class TaskCancelled(Exception):
    """A task's work stopped because it was cancelled."""


def retryable(e: BaseException) -> bool:
    """Whether a task that failed with ``e`` is worth another try: a refusal that said "not now" (Unavailable,
    Conflict). Any other refusal would be refused again, and an error its kind did not foresee met again."""
    return isinstance(e, (Unavailable, Conflict))


@dataclass
class Kind:
    """One kind of task, declared once, by the package whose work it is: ``tasks.add(Kind(...))``."""

    name: str
    # Does the work of a claimed task (its row) and returns its result. It raises TaskFailed (or anything else) to
    # fail, and TaskCancelled when it stopped for a cancel. A cancel or a timeout cancels the work it awaits through
    # TaskRunner.stoppable, and calls what it gave TaskRunner.on_stop for work elsewhere (a process, a thread). On a
    # timeout, a run that has not ended STOP_WAIT seconds later is cancelled.
    run: Callable[[dict[str, Any]], Awaitable[Any]]
    # How many of its tasks run at once.
    concurrency: int = 1
    # Hears of each task that ended, as stored, one that failed because the service stopped under it too. Not of one
    # queued again, to resume or for a retry.
    finished: Callable[[dict[str, Any]], Awaitable[None]] | None = None
    # The webhook event each such task is POSTed as (tasks/webhooks.py), to WEBHOOK_URLS and its own webhook_url.
    event: str | None = None
    # What the event tells of a task; without it, the task itself. NotFound (its subject is gone) sends nothing.
    about: Callable[[dict[str, Any]], Awaitable[Any]] | None = None
    # What a task the service stopped under becomes: "fail", or "resume" to queue it again, its run reading back
    # what it kept with TaskRunner.checkpoint as task["state"].
    on_interrupt: str = "fail"
    # Seconds an ended task is kept before prune deletes it, for a kind that makes a task per event (a webhook
    # delivery). None keeps it until it is deleted.
    keep_s: float | None = None
    # No two of its tasks on one ref wait in the queue or run at once (the module's docstring).
    one_per_ref: bool = False
    # Where its tasks' model requests come from, as the request log keeps it ("eval", "workflow", "data"): the runner
    # tags each task's run so before it starts (TaskRunner's ``tag``), at the task's priority. None for a kind whose
    # tasks reach no model, or reach one through the API, which tags its own (the judge's).
    source: str | None = None

    def __post_init__(self):
        self.concurrency = max(1, self.concurrency)


# Why a run is stopped: a cancel, its timeout_s run out, or the service stopping.
Stop = Literal["cancel", "timeout", "shutdown"]
# The stops asked of the run itself: its stoppable() work is cancelled and its on_stop called. The service stopping
# cancels the whole run instead.
ASKED = ("cancel", "timeout")


@dataclass
class Running:
    """A task running here: its kind, its ref, the asyncio task running it, and why it is being stopped, if it is."""
    kind: str
    ref: str | None
    task: asyncio.Task
    # Why it is being stopped, set before anything is cancelled; the first reason stays, but the service stopping.
    why: Stop | None = None
    # The work its run awaits through stoppable(), which a cancel or a timeout cancels.
    work: asyncio.Future | None = None
    # What its run gave on_stop, called on a cancel or a timeout.
    hooks: list[Callable[[], Any]] = field(default_factory=list)


async def _called(fn: Callable[[], Any], id: str, kind: str) -> None:
    """Call what a run gave on_stop, and await what it returns if it is awaitable (a process's stop). One that fails
    is logged: the stop goes on, and the run is not cut short by it."""
    try:
        done = fn()
        if inspect.isawaitable(done):
            await done
    except Exception:
        logger.exception("Stopping task %s (%s) failed", id, kind)


class TaskRunner:
    def __init__(self, store: TaskStore, loaded: Callable[[str], bool] | None = None,
                 tag: Callable[[str, int], None] | None = None):
        self.store = store
        # Whether a model is loaded now (the model cache); tasks on loaded models go first.
        self.loaded = loaded or (lambda model_id: False)
        # Tags the model requests of a task's run, in its own asyncio task, as its kind's source at the task's priority
        # (models/events.py's background, which create_app() hands over); None tags nothing.
        self.tag = tag
        self.kinds: dict[str, Kind] = {}
        # Where a kind's event goes when one of its tasks ends: the webhooks' send(event, data, extra_urls), which
        # tasks/webhooks.py sets; None sends nothing.
        self.announce: Callable[[str, Any, list[str | None]], Awaitable[Any]] | None = None
        # Hears of each task a schedule submitted that ended, after its kind: the scheduler, which sets it and keeps
        # the schedule's newest keep_last (tasks/schedule.py); None for none.
        self.schedule_ended: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        # Task id -> what runs it.
        self._running: dict[str, Running] = {}
        # Made in start(), since an asyncio event belongs to one event loop.
        self._wake: asyncio.Event | None = None
        self._dispatcher: asyncio.Task | None = None
        # The asyncio tasks whose run has ended, storing how: neither a timeout nor a stop cancels them any more.
        # Kept apart from _running, whose entry goes as soon as the run ends, to free its kind's room.
        self._ending: set[asyncio.Task] = set()

    def add(self, kind: Kind) -> None:
        """Declare a kind."""
        self.kinds[kind.name] = kind

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        """Resume or fail the tasks a service that died left running, then start the queued ones as kinds have room."""
        for row in await self.store.with_status(RUNNING):
            await self._interrupted(row["id"], row["kind"], died=True)
        self._wake = asyncio.Event()
        self._wake.set()
        self._dispatcher = asyncio.create_task(self._dispatch(), name="task-dispatcher")

    async def stop(self) -> None:
        """Start no more tasks; running ones are cancelled and settled as interrupted (failed, or queued
        again when their kind resumes), and those whose run has
        ended store how first."""
        if self._dispatcher is not None:
            self._dispatcher.cancel()
            await asyncio.gather(self._dispatcher, return_exceptions=True)
            self._dispatcher = None
        running = [r.task for r in self._running.values()]
        for r in self._running.values():
            if r.task not in self._ending:
                r.why = "shutdown"
                r.task.cancel()
        # Those whose run ended are waited for too, out of _running or not yet: their kind still hears how they ended
        # (a job's webhook), which a stop must not cut short.
        await asyncio.gather(*{*running, *self._ending}, return_exceptions=True)
        self._wake = None

    # -------------------------------------------------------------- queries
    # What a kind's owner reads and notes of its tasks, rather than reaching into the store, whose other writes
    # (claim, cancel, settle) are the runner's alone.
    async def get(self, id: str) -> dict[str, Any]:
        row = await self.store.get(id)
        if row is None:
            raise NotFound("No such task")
        return row

    async def lookup(self, id: str) -> dict[str, Any] | None:
        """The task, or None."""
        return await self.store.get(id)

    async def find(self, kind: str, ref: str) -> dict[str, Any] | None:
        """The newest task of ``kind`` working on ``ref``."""
        return await self.store.latest(kind, ref)

    async def latest_of(self, kind: str, refs: list[str]) -> dict[str, dict[str, Any]]:
        """The newest task of ``kind`` working on each of ``refs`` that has one: ref -> task."""
        return await self.store.latest_of(kind, refs)

    async def list(self, limit: int = 50, *, kind: str | None = None, statuses: Sequence[str] = (),
                   ref: str | None = None) -> list[dict[str, Any]]:
        """The newest ``limit`` tasks, every kind or one, of any of ``statuses`` and ``ref``."""
        return await self.store.list(limit, statuses, kind, ref)

    async def tally(self, statuses: Sequence[str] = (), kind: str | None = None,
                    finished_since: float | None = None) -> dict[tuple[str, str], int]:
        """How many tasks there are by (kind, status), as ``TaskStore.tally`` filters them."""
        return await self.store.tally(statuses, kind, finished_since)

    async def last_finished(self, kind: str, status: str) -> float | None:
        """When the latest task of ``kind`` that ended ``status`` ended; None when none did."""
        return await self.store.last_finished(kind, status)

    async def page(self, limit: int, cursor: str | None = None, *, kind: str | None = None,
                   statuses: Sequence[str] = (), ref: str | None = None,
                   jobs: Sequence[str] = ()) -> tuple[builtins.list[dict[str, Any]], str | None]:
        """A page of the tasks, newest first, as ``list`` filters them (and of any of ``jobs``, when given), after the
        page whose ``next`` is ``cursor``; and this page's ``next`` (None on the last)."""
        before = decode_cursor(cursor, "s") if cursor else None
        rows = await self.store.list(limit + 1, statuses, kind, ref, before, jobs)
        return rows[:limit], encode_cursor(rows[limit - 1]["_seq"], "s") if len(rows) > limit else None

    async def progress(self, id: str, fraction: float | None, message: str) -> None:
        """Note how far a running task has got: ``fraction`` 0..1 or None, and what it is doing."""
        await self.store.progress(id, fraction, message)

    async def checkpoint(self, id: str, state: Any, fraction: float | None = None, message: str | None = None,
                         progressed: bool = False) -> None:
        """Keep a task's ``state`` (any JSON) on its row, which its run reads again as ``task["state"]`` when it
        resumes or is retried: how far it got, so it goes on from there. Kept as long as the task, but for a task of a
        one_per_ref kind that a new ask joins while it waits (it then starts afresh). With ``message``, also note how
        far it has got, as ``progress`` does, in the same write. ``progressed``: the state follows work done and kept
        (a page written), which gives the task its retries back."""
        await self.store.checkpoint(id, state, fraction, message, progressed)

    async def delete(self, id: str) -> None:
        """Forget a task: the owner says when (a job deleted)."""
        await self.store.delete(id)

    async def delete_of(self, kind: str, ref: str) -> int:
        """Forget the kind's ended tasks of ``ref`` (a workflow's runs, as it is deleted); how many."""
        return await self.store.delete_of(kind, ref)

    def running_on(self, kind: str, ref: str) -> str | None:
        """The id of a task of ``kind`` running here on ``ref``, if one is."""
        return next((id for id, r in self._running.items() if r.kind == kind and r.ref == ref), None)

    async def current(self, kind: str, ref: str) -> dict[str, Any] | None:
        """The task of ``kind`` running here on ``ref``, else its newest (of a one_per_ref kind, one may wait behind the
        one running); None before the first."""
        running = self.running_on(kind, ref)
        task = await self.store.get(running) if running is not None else None
        return task or await self.store.latest(kind, ref)

    async def prune(self) -> int:
        """Delete the tasks that ended longer ago than their kind keeps them (``keep_s``); how many. Hourly, in
        api/app.py's lifespan."""
        now, deleted = time.time(), 0
        for kind in self.kinds.values():
            if kind.keep_s is not None:
                deleted += await self.store.prune(kind.name, now - kind.keep_s)
        return deleted

    # ------------------------------------------------------------- commands
    async def submit(self, kind: str, *, id: str | None = None, job: str | None = None,
                     params: dict[str, Any] | None = None, priority: str = "normal", ref: str | None = None,
                     model_id: str | None = None, schedule_id: str | None = None,
                     webhook_url: str | None = None, retries: int = 0, retry_delay_s: float | None = None,
                     timeout_s: float | None = None) -> dict[str, Any]:
        """Queue a task of ``kind``; it starts when its kind has room and nothing more urgent waits. For a
        ``one_per_ref`` kind, the task of ``ref`` queued already, if there is one, rather than another (``insert`` in
        tasks/store.py). ValueError for a priority it does not know, or retries, retry_delay_s or timeout_s out of
        range (``retry_policy``)."""
        if kind not in self.kinds:
            raise KeyError(f"No kind of task {kind!r} is declared")
        if priority not in PRIORITIES:
            raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
        row = await self.store.insert(id or uuid.uuid4().hex[:16], job, params or {}, schedule_id, webhook_url,
                                      kind=kind, priority=priority, ref=ref, model_id=model_id,
                                      one_per_ref=self.kinds[kind].one_per_ref,
                                      **retry_policy(retries, retry_delay_s, timeout_s))
        self._poke()
        return row

    async def submit_many(self, kind: str, asks: Sequence[dict[str, Any]]) -> builtins.list[dict[str, Any]]:
        """``submit`` of several tasks of ``kind``, each ask its keyword arguments, in one write: none is queued when
        one is refused. Not for a ``one_per_ref`` kind, whose tasks of a ref merge (ValueError)."""
        if kind not in self.kinds:
            raise KeyError(f"No kind of task {kind!r} is declared")
        if self.kinds[kind].one_per_ref:
            raise ValueError(f"{kind} is one_per_ref: submit its tasks one at a time")
        rows = []
        for ask in asks:
            ask = dict(ask)
            if ask.get("priority", "normal") not in PRIORITIES:
                raise ValueError(f"priority must be one of {', '.join(PRIORITIES)}")
            policy = retry_policy(ask.pop("retries", 0), ask.pop("retry_delay_s", None), ask.pop("timeout_s", None))
            rows.append({"id": ask.pop("id", None) or uuid.uuid4().hex[:16], "job": ask.pop("job", None),
                         "params": ask.pop("params", None) or {}, **ask, **policy, "kind": kind})
        made = await self.store.insert_many(rows) if rows else []
        self._poke()
        return made

    async def due_now(self, id: str) -> bool:
        """Start a queued task that waits for its retry as soon as its kind has room, not at its ``not_before``
        (something its owner was told has changed, so it may work now); False when it is not queued."""
        if not await self.store.due_now(id):
            return False
        self._poke()
        return True

    async def cancel(self, id: str) -> dict[str, Any]:
        """Cancel a queued task, or stop a running one and wait for it to end. A finished one is left as is."""
        row = await self.store.cancel(id)
        if row is None:  # it had ended (NotFound: it is not there)
            return await self.get(id)
        if row["status"] == CANCELLED:  # it was queued: ended as it was flagged
            await self._finished(row)
            return row
        running = self._running.get(id)
        if running is not None:
            await self._stop(id, running, "cancel")
            await asyncio.wait({running.task}, timeout=STOP_WAIT)
        # A task claimed but not started yet sees the cancel as it starts.
        return await self.get(id)

    async def cancel_of(self, kind: str, ref: str) -> None:
        """Cancel the tasks of ``kind`` on ``ref`` that are queued or running, waiting for a running one to end
        (``cancel``): the queued first, so none starts as the running one ends."""
        rows = await self.store.list(100, (QUEUED, RUNNING), kind, ref)
        for row in sorted(rows, key=lambda row: row["status"] != QUEUED):
            await self.cancel(row["id"])

    async def stoppable(self, task: dict[str, Any], work: Awaitable[Any]) -> Any:
        """Await ``work`` for ``task``'s run, so that a stop of the task (a cancel, its timeout) cancels ``work`` alone
        and raises TaskCancelled. What the run does in its ``finally`` (record what is done, keep a checkpoint) still
        runs. A task asked to stop before ``work`` starts gets TaskCancelled at once. The service stopping cancels
        ``work`` too, but that goes on as a CancelledError, not TaskCancelled, as does a cancel of ``work`` by anything
        else."""
        running = self._running[task["id"]]
        if running.why in ASKED:
            if asyncio.iscoroutine(work):
                work.close()
            raise TaskCancelled()
        child = running.work = asyncio.ensure_future(work)
        try:
            return await child
        except asyncio.CancelledError:
            if running.why in ASKED:
                raise TaskCancelled() from None
            raise  # the service is stopping, or something else cancelled the work: a failure (_execute)
        finally:
            if running.work is child:
                running.work = None

    async def on_stop(self, task: dict[str, Any], fn: Callable[[], Any]) -> None:
        """Have ``fn`` (a function, which may return an awaitable) called when ``task``, running, is cancelled or runs
        past its timeout: for work its run does where cancelling what it awaits does not reach (a process, a thread).
        Called now when the stop came already, so a run gives it once it has what to stop, and no stop is lost. Not
        called when the service stops: the run is cancelled then (a CancelledError)."""
        running = self._running[task["id"]]
        running.hooks.append(fn)
        if running.why in ASKED:
            await _called(fn, task["id"], running.kind)

    async def _stop(self, id: str, running: Running, why: Stop) -> None:
        """Ask a running task to stop, for a cancel or its timeout; only the first ask does anything. The work it
        awaits through ``stoppable`` is cancelled, and what it gave ``on_stop`` called."""
        if running.why is not None:
            return
        running.why = why
        if running.work is not None:
            running.work.cancel()
        for fn in list(running.hooks):  # one given while these are called is called by on_stop
            await _called(fn, id, running.kind)

    # ------------------------------------------------------------ execution
    def _poke(self) -> None:
        if self._wake is not None:
            self._wake.set()

    def _busy(self, kind: str) -> int:
        return sum(1 for r in self._running.values() if r.kind == kind)

    def _order(self, row: dict[str, Any]) -> tuple[int, bool, float]:
        """Most urgent first, then a task whose model is loaded (or that needs none, or that has waited
        LOADED_FIRST_S), then the oldest."""
        ready = (row["model_id"] is None or time.time() - row["created"] >= LOADED_FIRST_S
                 or self.loaded(row["model_id"]))
        return -PRIORITIES[row["priority"]], not ready, row["created"]

    async def _dispatch(self) -> None:
        """Start queued tasks while their kinds have room; woken by a submit, by each task that ends, and when the
        first task waiting to be retried comes due."""
        assert self._wake is not None
        due_in: float | None = None
        while True:
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), due_in)
            self._wake.clear()
            due_in = None
            try:
                for kind in self.kinds.values():
                    # The head of the kind's queue: as many start from it as the kind has room for, and it is read
                    # again only when it ran out while the kind has room and there may be more.
                    while self._busy(kind.name) < kind.concurrency:
                        now = time.time()
                        # Not while another of its ref runs: its end wakes this loop again.
                        busy = ({r.ref for r in self._running.values() if r.kind == kind.name and r.ref is not None}
                                if kind.one_per_ref else set())
                        waiting, later = await self.store.due(kind.name, now, DUE_ROWS, sorted(busy))
                        if later is not None:
                            due_in = min(due_in or math.inf, later - now)
                        more = len(waiting) == DUE_ROWS
                        while waiting and self._busy(kind.name) < kind.concurrency:
                            row = min(waiting, key=self._order)
                            waiting.remove(row)
                            # False when it is no longer queued (cancelled, or claimed): the next one goes.
                            if await self.store.claim(row["id"]):
                                self._start(row)
                                # The store keeps one of a ref queued; a queue an older version left may hold more.
                                if kind.one_per_ref and row["ref"] is not None:
                                    waiting = [w for w in waiting if w["ref"] != row["ref"]]
                        if waiting or not more:
                            break
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Starting queued tasks failed; trying again shortly")
                await asyncio.sleep(1.0)
                self._poke()

    def _start(self, row: dict[str, Any]) -> None:
        kind = self.kinds[row["kind"]]
        task = asyncio.create_task(self._execute(kind, row["id"]), name=f"task-{row['id']}")
        task.add_done_callback(self._ending.discard)
        self._running[row["id"]] = Running(kind.name, row["ref"], task)

    async def _execute(self, kind: Kind, id: str) -> None:
        started = time.perf_counter()
        running = self._running[id]  # made by _start before this begins
        this = running.task
        row: dict[str, Any] = {}  # as claimed; a timeout's error names its timeout_s
        watchdog = None
        try:
            row = await self.get(id)
            # Cancelled between the claim and now (its row says so, or the cancel came after it was read): it ends
            # cancelled without running.
            if row["cancel"] or running.why == "cancel":
                raise TaskCancelled()
            if kind.source is not None and self.tag is not None:
                self.tag(kind.source, PRIORITIES[row["priority"]])
            if row["timeout_s"]:
                watchdog = asyncio.create_task(self._watch(row, running), name=f"timeout-{id}")
            result = await kind.run(row)
        except (Exception, asyncio.CancelledError) as e:
            if isinstance(e, asyncio.CancelledError) and running.why == "shutdown":
                await asyncio.shield(self._interrupted(id, kind.name, died=False))
                raise
            if this.cancelling() and running.why != "shutdown":
                # The watchdog cancelled it, as it ran past its timeout and did not stop when asked: it ends as any
                # other run, by why it was stopped (_outcome). (A run that made the service's stop an error of its
                # own ends by that error, the stop's cancel spent.)
                this.uncancel()
            self._ending.add(this)
            ended = await self._settle(kind, id, self._outcome(row, running, e))
            # A failure of its own (not one it said, a refusal, nor one of a stop it was asked) is logged with its
            # traceback, once the store has said it is no cancel: work stopped for one may fail as it goes.
            if ((ended is None or ended["status"] != CANCELLED) and running.why not in ASKED
                    and not isinstance(e, (TaskFailed, TaskCancelled, ServiceError))):
                logger.error("Task %s (%s) failed", id, kind.name, exc_info=e)
        else:
            self._ending.add(this)
            ended = await self._settle(kind, id, Ended("succeeded", result=result))
        finally:
            if watchdog is not None and running.why != "timeout":
                watchdog.cancel()
            # Its retry may be running already, under the same id, with an entry of its own.
            if self._running.get(id) is running:
                del self._running[id]
            self._poke()
        logger.info("Task %s (%s) %s after %.1fs", id, kind.name, ended["status"] if ended else "is gone",
                    time.perf_counter() - started)
        if ended is not None and ended["status"] in FINISHED:
            await self._finished(ended)

    def _outcome(self, row: dict[str, Any], running: Running, e: BaseException) -> Ended:
        """How a run that raised ``e`` ended: as it was stopped, if it was (its timeout: failed; a cancel: cancelled),
        else as it says (TaskCancelled, TaskFailed), else failed. A refusal (core/errors.py) fails in its own words,
        tried again only when ``retryable``; any other error is one its kind did not foresee: never tried again."""
        if running.why == "timeout":
            return Ended("failed", error=self._timeout_error(row))
        if running.why == "cancel" or isinstance(e, TaskCancelled):
            return Ended("cancelled")
        if isinstance(e, TaskFailed):
            return Ended("failed", error=str(e), retry=e.retry)
        if isinstance(e, ServiceError):
            return Ended("failed", error=str(e), retry=retryable(e))
        return Ended("failed", error=f"{type(e).__name__}: {e}", retry=False)

    async def _settle(self, kind: Kind, id: str, ended: Ended) -> dict[str, Any] | None:
        """The task as the store made it of how its run ended (tasks/store.py's ``after``); None when it is gone."""
        row = await self.store.settle(id, ended, kind.one_per_ref)
        if row is not None and row["status"] == QUEUED:
            logger.info("Task %s (%s) %s", id, kind.name, row["message"])
        return row

    @staticmethod
    def _timeout_error(row: dict[str, Any]) -> str:
        return f"Timed out: still running after its timeout_s of {row['timeout_s']:g} seconds"

    async def _watch(self, row: dict[str, Any], running: Running) -> None:
        """Stop a task once it has run for its timeout_s; cancel it if it has not ended STOP_WAIT seconds later."""
        await asyncio.sleep(row["timeout_s"])
        logger.warning("Task %s (%s) ran past its timeout of %gs; stopping it", row["id"], running.kind,
                       row["timeout_s"])
        await self._stop(row["id"], running, "timeout")
        await asyncio.wait({running.task}, timeout=STOP_WAIT)
        if not running.task.done() and running.task not in self._ending:
            running.task.cancel()

    async def _interrupted(self, id: str, kind_name: str, died: bool) -> None:
        """Settle a running task the service stopped under, or (``died``) left running when it died: one being
        cancelled ends cancelled; one whose kind resumes goes back in the queue, up to MAX_RESUMES times after a death
        (deaths are counted), unless a newer one of its ref waits there (one_per_ref); any other fails (interrupted).
        Its kind hears of it if it ended (``finished``)."""
        kind = self.kinds.get(kind_name)
        resume = kind is not None and kind.on_interrupt == "resume"
        row = await self.store.settle(id, Ended("interrupted", resume=resume, died=died),
                                      kind is not None and kind.one_per_ref)
        if row is None:
            return
        if row["status"] == QUEUED:
            logger.info("Task %s (%s) is queued again: the service stopped while it ran", id, kind_name)
        else:
            await self._finished(row)

    async def _finished(self, row: dict[str, Any]) -> None:
        """Tell the task's kind, its schedule and the webhooks that it ended (``row``, as stored)."""
        id = row["id"]
        kind = self.kinds.get(row["kind"])
        if kind is None:
            return
        if kind.finished is not None:
            try:
                await kind.finished(row)
            except Exception:
                logger.exception("Telling %s that task %s ended failed", kind.name, id)
        if row.get("schedule_id") and self.schedule_ended is not None:
            try:
                await self.schedule_ended(row)
            except Exception:
                logger.exception("Keeping the newest tasks of schedule %s failed", row["schedule_id"])
        if kind.event is not None and self.announce is not None:
            try:
                about = await kind.about(row) if kind.about is not None else public(row)
                await self.announce(kind.event, about, [row.get("webhook_url")])
            except NotFound:
                pass  # what it tells of is gone (a run deleted as it ended)
            except Exception:
                logger.exception("Sending %s for task %s failed", kind.event, id)
