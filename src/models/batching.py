"""
Micro-batching: single requests that reach a model together share one forward
pass.

An in-process model answers one request at a time (one slot), and a
classifier's forward pass over 32 texts costs about a ninth per text of 32
passes over one. So when a model can answer several requests in one call
(``predict_batch``), its single requests wait in one queue, and one worker
answers them: it takes the model's slot, then takes everything waiting (up to
``max_size`` items) as one ``run_batch()``.

An item is what a forward pass counts: a request's text, or each of its texts
for a model that takes several (an embedding's, a reranker's documents:
``BaseModel.items_in``). So a bulk request of 256 texts is a batch of its own,
and a request someone waits on is never more than that batch behind.

Requests that arrive while the model is busy go out together in the next batch,
so batches grow with the load. Before taking the slot, the worker waits for
company only while the oldest request is younger than ``wait_s``
(``BATCH_WAIT_MS``) and the batch is not full: in practice, only when the model
was idle. This is how Triton, TF Serving and TEI form batches. Forming the
batch on a timer first, then waiting for the slot, would line up batches of one
under load.

Each request keeps its own result, its own trace and its own count. A batch
that one request spoils is answered again one by one, so only that request
fails. A request whose caller stopped waiting is left out of the next batch;
one whose batch is under way waits for it to end, since nothing stops the
pass in the model's thread, and the request holds the model until then.
``POST /inference/batch`` is unchanged: its inputs already share a pass.

Batches, and the requests that go alone, wait for the model's slots
(``Slots``), the requests it runs at once, most urgent first. A request someone
waits on (HIGH) goes before an eval run's or a bulk client's already waiting,
and those go as soon as nothing more urgent does. The batcher takes the most
urgent waiting requests first too, and asks for the slot at the most urgent
priority among them, moving up when a more urgent one joins while it waits.

A loaded model's ``Line`` holds its slots and its batcher, and is the one way
its requests reach it (the cache's entry holds it, models/cache.py). It keeps
one average, of a pass's time: a batch's time over its passes, and a request
that goes alone the same way (a bulk request of POST /inference/batch is
several passes). From it comes the wait a request joining now can expect: the
passes that go before it, at that average, shared among the slots. The
dashboard shows that wait, and a request that would wait longer than
``MODEL_WAIT_TIMEOUT`` is refused (``Overloaded``, 503). Only the requests that
go before it count: those as urgent or more.
"""

import asyncio
import contextlib
import contextvars
import heapq
import itertools
import logging
import math
import time
from collections import deque
from typing import Any, NamedTuple
from collections.abc import Awaitable, Callable

from core.background import through_cancels
from core.errors import Unavailable
from core.priorities import HIGH, LOW

from .events import ClientLeft, check_left, unless_left

logger = logging.getLogger(__name__)


class Overloaded(Unavailable):
    """More is waiting for the model than a new request should wait for; Retry-After says when to try again."""


class Slots:
    """A model's slots: a semaphore whose waiters go most urgent first (core/priorities.py: HIGH, NORMAL, LOW), then in the
    order they asked. While requests someone waits on keep coming, less urgent ones wait; that is what they
    are for."""

    def __init__(self, size: int):
        self.size = max(1, size)
        self._free = self.size
        # (-priority, order asked, the future set when the slot is handed over, the passes it will run)
        self._waiters: list[tuple[int, int, asyncio.Future[None], int]] = []
        self._asked = itertools.count()

    def take(self, priority: int = HIGH, passes: int = 1) -> "Ask":
        """One slot, held for an ``async with`` block, waited for behind the more urgent and the earlier requests.
        ``passes``: the forward passes it will run, which those behind it wait for (``ahead``); the batcher's wait
        carries none, since the requests it waits for are counted in its queue."""
        return Ask(self, priority, passes)

    @property
    def full(self) -> bool:
        """Whether every slot is held: a request asking now waits."""
        return self._free == 0

    @property
    def waiting(self) -> int:
        """The waits for a slot now."""
        return len(self._asks(LOW))

    def ahead(self, priority: int) -> int:
        """The passes of the waits for a slot that go before one asking at ``priority`` now: those as urgent or more."""
        return sum(self._asks(priority).values())

    def _asks(self, priority: int) -> dict[int, int]:
        """The waits as urgent as ``priority`` or more, each once (one that hurried is in the heap twice): their
        passes."""
        return {id(handed): passes for p, _, handed, passes in self._waiters if -p >= priority and not handed.done()}

    def _wait(self, priority: int, handed: "asyncio.Future[None]", passes: int) -> None:
        heapq.heappush(self._waiters, (-priority, next(self._asked), handed, passes))

    def _release(self) -> None:
        while self._waiters:
            handed = heapq.heappop(self._waiters)[2]
            if not handed.done():  # not one that stopped waiting
                handed.set_result(None)
                return
        self._free += 1


class Ask:
    """A wait for one of a model's slots (``Slots.take``), then the slot held for an ``async with`` block. ``hurry``
    makes the wait more urgent while it lasts: the batcher's, as a more urgent request joins those it waits for."""

    def __init__(self, slots: Slots, priority: int, passes: int = 1):
        self.slots, self.priority, self.passes = slots, priority, passes
        self._handed: asyncio.Future[None] | None = None

    def hurry(self, priority: int) -> None:
        """Wait from now on as a request of ``priority`` would, if that is more urgent: it is asked for again at that
        priority, and whichever of its places in the line comes first is handed the slot."""
        if priority > self.priority:
            self.priority = priority
            if self._handed is not None and not self._handed.done():
                self.slots._wait(priority, self._handed, self.passes)

    async def __aenter__(self) -> None:
        slots = self.slots
        check_left()
        # A free slot means nobody waits: a slot that frees goes straight to the next waiter.
        if slots._free > 0:
            slots._free -= 1
            return
        self._handed = handed = asyncio.get_running_loop().create_future()
        slots._wait(self.priority, handed, self.passes)
        try:
            await unless_left(handed)
        except asyncio.CancelledError:
            if handed.done() and not handed.cancelled():
                slots._release()  # handed the slot just as it stopped waiting: the next one gets it
            raise

    async def __aexit__(self, *_: Any) -> None:
        self.slots._release()


class Waiting(NamedTuple):
    request: Any
    future: "asyncio.Future[Any]"
    arrived: float  # time.monotonic()
    priority: int
    items: int  # what a forward pass counts of it (BaseModel.items_in)


class Batcher:
    """The requests waiting on one loaded model, answered a batch at a time by one worker task. ``note`` is told each
    pass's time."""

    def __init__(self, model: Any, slots: Slots, note: Callable[[float], None], wait_s: float,
                 max_size: int = 32):
        self.model = model
        self.slots = slots
        self.note = note
        self.wait_s = wait_s
        self.max_size = max(1, max_size)
        # The requests waiting, by priority, each in the order they came.
        self._pending: dict[int, deque[Waiting]] = {}
        self._worker: asyncio.Task[None] | None = None
        # The worker's wait for a slot, while it waits: a more urgent request joining hurries it.
        self._asking: Ask | None = None
        # Set when a full batch is waiting, so a worker waiting for company stops waiting.
        self._full = asyncio.Event()
        # How many batches went out, and of how many requests: what /models/status could show.
        self.batches = 0
        self.requests = 0
        # The passes of the batch running now (a bulk request's batch is several); 0 while none runs.
        self.running = 0
        # The batch being answered (its pass, then one by one if it failed), and a future set once it has been.
        self._answering: tuple[list[Waiting], asyncio.Future[None]] | None = None

    @property
    def waiting(self) -> int:
        """Requests waiting for a batch (not those whose caller stopped waiting, which the next batch leaves out)."""
        return sum(1 for waiting in self._pending.values() for w in waiting if not w.future.done())

    @property
    def asking(self) -> bool:
        """Whether its worker waits for one of the model's slots now."""
        return self._asking is not None

    def items_at(self, priority: int = LOW) -> int:
        """The items of the requests waiting that go before one of ``priority`` joining now (not those whose caller
        stopped waiting, which the next batch leaves out)."""
        return sum(w.items for p, waiting in self._pending.items() if p >= priority for w in waiting if not w.future.done())

    async def run(self, request: Any, priority: int = HIGH) -> Any:
        """The result of ``request``, answered in the next batch the model runs that has room for it after the
        more urgent requests."""
        check_left()
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        items = max(1, self.model.items_in(request))
        self._pending.setdefault(priority, deque()).append(Waiting(request, future, time.monotonic(), priority, items))
        if self._asking is not None:
            self._asking.hurry(priority)
        if self.items_at() >= self.max_size:
            self._full.set()
        if self._worker is None or self._worker.done():
            # Of no request's, though started from one's: a client leaving stops its own wait, never the worker's.
            self._worker = asyncio.create_task(self._work(), context=contextvars.Context())
        try:
            return await unless_left(future)
        except (asyncio.CancelledError, ClientLeft):
            # Its batch under way goes on in the model's thread, which nothing stops: the request waits for it, so what
            # it holds (its place in the cache) is not given up while the model works on it.
            answering = self._answering
            if answering is not None and any(w.future is future for w in answering[0]):
                await through_cancels(answering[1])
            raise

    async def _work(self) -> None:
        """Answer what is waiting, a batch at a time, until nothing is."""
        batch: list[Waiting] = []
        try:
            while self.waiting:
                await self._linger()
                self._asking = self.slots.take(self._most_urgent(), passes=0)
                async with self._asking:
                    self._asking = None
                    batch = self._take()
                    if not batch:
                        continue
                    self._answering = (batch, asyncio.get_running_loop().create_future())
                    self.batches += 1
                    self.requests += len(batch)
                    self.running = max(1, math.ceil(sum(w.items for w in batch) / self.max_size))
                    started = time.perf_counter()
                    try:
                        results = await self.model.run_batch([w.request for w in batch])
                        failed = None
                    except Exception as e:
                        failed = e
                    else:
                        # The time of a pass of up to max_size items.
                        self.note((time.perf_counter() - started) * 1000 / self.running)
                    finally:
                        self.running = 0
                if failed is None:
                    for waiting, result in zip(batch, results):
                        _settle(waiting.future, result)
                else:
                    await self._one_by_one(batch, failed)
                self._answered()
                batch = []
        except BaseException:
            # Stopped by something other than an empty queue (the service stopping): nobody is left waiting.
            self._asking = None
            for waiting in [*batch, *(w for queue in self._pending.values() for w in queue)]:
                _settle(waiting.future, error=Unavailable("The model stopped answering"))
            self._pending.clear()
            self._answered()
            raise

    def _answered(self) -> None:
        """The batch under way has been answered: the requests that stopped waiting for it meanwhile go."""
        if self._answering is not None:
            self._answering[1].set_result(None)
            self._answering = None

    async def _linger(self) -> None:
        """Wait for company until the oldest request has waited ``wait_s``, or a full batch is waiting."""
        if self.items_at() >= self.max_size:
            return
        oldest = min(queue[0].arrived for queue in self._pending.values() if queue)
        left = oldest + self.wait_s - time.monotonic()
        if left <= 0:
            return
        self._full.clear()
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._full.wait(), left)

    def _most_urgent(self) -> int:
        """The highest priority among the requests waiting (not those whose caller stopped waiting)."""
        return max((p for p, queue in self._pending.items() if any(not w.future.done() for w in queue)), default=LOW)

    def _take(self) -> list[Waiting]:
        """Requests of up to ``max_size`` items in all (a larger one alone), the most urgent first and each priority's
        oldest first, leaving out those whose caller stopped waiting. The first that does not fit ends the batch, so
        none goes before it."""
        batch: list[Waiting] = []
        items = 0
        for priority in sorted(self._pending, reverse=True):
            queue = self._pending[priority]
            while queue:
                if queue[0].future.done():
                    queue.popleft()
                    continue
                if batch and items + queue[0].items > self.max_size:
                    return batch
                waiting = queue.popleft()
                batch.append(waiting)
                items += waiting.items
        return batch

    async def _one_by_one(self, batch: list[Waiting], error: Exception) -> None:
        """A failed batch: one of them may be the one at fault, so each on its own, and the others still get answers."""
        if len(batch) == 1:
            _settle(batch[0].future, error=error)
            return
        logger.info("A batch of %d failed (%s: %s); answering them one by one", len(batch), type(error).__name__, error)
        for waiting in batch:
            if waiting.future.done():
                continue
            try:
                async with self.slots.take(waiting.priority):
                    result = await self.model.run(waiting.request)
            except Exception as one:
                _settle(waiting.future, error=one)
            else:
                _settle(waiting.future, result)


class Line:
    """A loaded model's line of requests: its slots, its batcher when it answers several requests in one call
    (``batch_wait_s`` above 0), the running average of a pass's time, and the wait a request joining now can expect.
    ``max_wait_s`` (MODEL_WAIT_TIMEOUT) is the longest a request is expected to wait before it is refused; None: never.
    """

    def __init__(self, model: Any, batch_wait_s: float = 0.0, max_wait_s: float | None = None):
        self.model = model
        self.slots = Slots(model.max_concurrency)
        self.max_wait_s = max_wait_s
        # The items of a pass, for a model that answers several requests in one call; None: each request is a pass.
        self._size = max(1, getattr(model, "batch_size", 32)) if model.batches else None
        self.batcher = (Batcher(model, self.slots, self._note, batch_wait_s, self._size)
                        if batch_wait_s > 0 and self._size is not None else None)
        # Running average of a pass's time in ms, recent ones weighing more; None until one finishes.
        self.avg_ms: float | None = None
        # The passes of the requests running now alone (the batcher's batch counts its own).
        self._running = 0

    @property
    def max_concurrency(self) -> int:
        """Requests it runs at once."""
        return self.slots.size

    @property
    def batch_size(self) -> int | None:
        """The most single requests' items it answers in one pass, when it batches them; None otherwise."""
        return self.batcher.max_size if self.batcher is not None else None

    @property
    def waiting(self) -> int:
        """Requests waiting for the model now: for a slot, and when it batches, for a batch too (the batcher's own wait
        for a slot is for those, so it is not counted again)."""
        if self.batcher is None:
            return self.slots.waiting
        return self.batcher.waiting + self.slots.waiting - int(self.batcher.asking)

    @property
    def wait_ms(self) -> float | None:
        """How long a single request arriving now would wait for the model, in ms; None before a pass has finished."""
        wait = self._wait_s(LOW, self.batcher is not None)
        return None if wait is None else wait * 1000

    async def run(self, requests: list[Any], call: Callable[[Any, list[Any]], Awaitable[list[Any]]],
                  priority: int = HIGH, grouped: bool = False) -> list[Any]:
        """The results of ``call(model, requests)``, run in one of the model's slots behind the more urgent and the
        earlier requests. With ``grouped``, the one request goes through the batcher instead, when there is one,
        sharing a pass with others arriving now. Overloaded (503) when it would wait longer than ``max_wait_s``."""
        batched = grouped and self.batcher is not None
        self._admit(priority, batched)
        if batched:
            return [await self.batcher.run(requests[0], priority)]
        passes = self._passes(requests)
        async with self.slots.take(priority, passes):
            self._running += passes
            started = time.perf_counter()
            try:
                results = await call(self.model, requests)
            finally:
                self._running -= passes
            self._note((time.perf_counter() - started) * 1000 / passes)
        return results

    def _passes(self, requests: list[Any]) -> int:
        """The passes ``requests`` take together: their items a batch at a time, for a model that answers several in
        one call; else one each, since it answers them in turn."""
        if self._size is None:
            return max(1, len(requests))
        return max(1, math.ceil(sum(max(1, self.model.items_in(r)) for r in requests) / self._size))

    def _note(self, ms: float) -> None:
        """Fold one pass's time into the running average."""
        self.avg_ms = ms if self.avg_ms is None else 0.8 * self.avg_ms + 0.2 * ms

    def _ahead(self, priority: int, batched: bool) -> int:
        """The passes a request of ``priority`` joining now waits for: with every slot held, those running (at least
        one) and those of the waits for a slot that go before it. One that joins the batcher waits for the full
        batches ahead of the one it joins too; one that goes alone takes a free slot at once, and else waits for the
        batcher's next batch only if the batcher asked for a slot before it, since it asks a batch at a time."""
        passes = 0
        if self.slots.full:
            running = self._running + (self.batcher.running if self.batcher is not None else 0)
            passes = max(1, running) + self.slots.ahead(priority)
        if self.batcher is not None:
            items = self.batcher.items_at(priority)
            if batched:
                passes += items // self.batcher.max_size
            elif self.slots.full and self.batcher.asking and items:
                passes += 1
        return passes

    def _wait_s(self, priority: int, batched: bool) -> float | None:
        """How long a request of ``priority`` joining now would wait: the passes ahead of it at the average pass,
        shared among the slots. None before a pass has finished."""
        if self.avg_ms is None:
            return None
        return self._ahead(priority, batched) * self.avg_ms / self.slots.size / 1000

    def _admit(self, priority: int, batched: bool) -> None:
        """Overloaded (503), with a Retry-After, when a request of ``priority`` would wait longer than
        ``max_wait_s``. Before a pass has finished nothing says how long one takes, so nothing is refused."""
        expected = self._wait_s(priority, batched)
        if self.max_wait_s and expected is not None and expected > self.max_wait_s:
            raise Overloaded(
                f"{self._ahead(priority, batched)} passes of the model are ahead of this request, about {expected:.0f} s"
                " of work",
                headers={"Retry-After": str(max(1, math.ceil(expected - self.max_wait_s)))},
            )


def _settle(future: "asyncio.Future[Any]", result: Any = None, error: BaseException | None = None) -> None:
    """Give the request its answer, unless it stopped waiting (the client left)."""
    if future.done():
        return
    if error is not None:
        future.set_exception(error)
    else:
        future.set_result(result)
