"""
Model cache: LRU eviction against a memory budget and the memory free.

Each loaded model is an ``Entry`` with its size, counted against
``max_memory_gb``. The size is the model's own estimate, made before loading,
or what loading took when it has none. Room is made *before* a model loads,
so the old and new models never sit in memory together, and only one model
loads at a time, so two loads cannot both decide they fit.

Beside a CUDA GPU, the models on it and the models in RAM are counted apart
(``memory.pool``): each memory up to ``max_memory_gb`` and within what it has
free, and a load evicts only models in its own and waits only behind loads for
its own. On a Mac there is one memory.

A model is never evicted while a request is using it: requests check an
entry out and back in, and eviction only takes entries nobody holds. Nor is
one evicted the moment it goes idle: it keeps its place for ``keep_s``, since
its client's next request is usually on the way, and swapping two models on
every request costs a load each time. When no model can go, a load waits up
to ``wait_timeout`` seconds from when it was asked for, then fails with
``CapacityError`` (routes answer 503). A pinned entry is never evicted at
all; only an explicit unload removes it.

A waiting load may take a busy model's place when it outranks that model's
work (models/events.py): its priority is higher, or the same and it has waited
``turn_s``. The model is then drained: its requests finish, new ones wait,
and it is evicted once idle. Without draining, the busy model's next request
would always check it out before the waiting load woke up. Loads waiting for
room take turns the same way, by priority, then age, and none holds the load
slot while it waits: so an urgent load that comes later goes first, instead
of waiting behind one that may never get room.

Each entry also keeps a running average of its request times, which the
stats turn into the wait a queued request can expect. A request that would
wait for its model longer than ``wait_timeout`` is refused (``Entry.admit``):
the same rule whether it waits for a slot or for a batch (models/batching.py).
"""

import asyncio
import logging
import math
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from typing import Any
from collections.abc import AsyncIterator, Callable, Sequence

from core.background import to_its_end
from core.errors import Unavailable
from core.priorities import HIGH, LOW

from . import memory
from .base import BaseModel, ModelInfo, NullMonitor
from .batching import Batcher, Slots
from .events import ModelState

logger = logging.getLogger(__name__)


class CapacityError(Unavailable):
    """No room for another model right now: every loaded model is busy.

    ``retry_after`` is a guess, in seconds, at when a slot frees up; the reply's Retry-After says it.
    """

    def __init__(self, message: str, retry_after: float = 5.0):
        super().__init__(message, headers={"Retry-After": str(math.ceil(retry_after))})
        self.retry_after = retry_after


class Overloaded(Unavailable):
    """More is waiting for the model than a new request should wait for; Retry-After says when to try again."""


@dataclass
class Entry:
    model: BaseModel
    info: ModelInfo
    size: int  # bytes counted against the budget
    inflight: int = 0  # requests holding this entry, waiting or running
    slots: Slots = field(default=None)  # requests running at once, given out most urgent first
    pinned: bool = False  # never evicted (idle timeout and room-making skip it)
    avg_ms: float | None = None  # running average request time; None until one finishes
    # Seconds a single request waits for others to share a forward pass with; 0 answers each alone.
    batch_wait_s: float = 0.0
    # The longest a request is expected to wait for the model before it is refused (the cache's wait_timeout); None: never.
    max_wait_s: float | None = None
    # Groups single requests for a model that answers several in one call (models/batching.py); None otherwise.
    batcher: Batcher | None = None
    # How urgent its work is: the highest priority among the requests since it was last idle, kept while it is idle.
    priority: int = HIGH
    # When its last request finished (time.monotonic()).
    idle_since: float = 0.0
    # Taken by a load that outranks its work: new requests wait, and it is evicted once idle.
    draining: bool = False

    def __post_init__(self):
        self.slots = Slots(self.model.max_concurrency)
        if self.batch_wait_s > 0 and self.model.batches:
            self.batcher = Batcher(self.model, self.slots, self.note, self.batch_wait_s,
                                   max_size=getattr(self.model, "batch_size", 32))

    @property
    def pool(self) -> str:
        return memory.pool(self.model.memory_device)

    @property
    def max_concurrency(self) -> int:
        return max(1, self.model.max_concurrency)

    @property
    def queued(self) -> int:
        """Requests waiting for a slot on this model."""
        return max(0, self.inflight - self.max_concurrency)

    @property
    def waiting(self) -> int:
        """Requests waiting for the model now: for a slot, and when it batches, for a batch too (the batcher's own wait
        for a slot is for those, so it is not counted again)."""
        if self.batcher is None:
            return self.queued
        return self.batcher.waiting + self.slots.ahead(LOW) - int(self.batcher.asking)

    @property
    def estimated_wait_ms(self) -> float | None:
        """How long the next request would wait for a slot; None before any request has finished. When the model
        batches, a batch running or waiting for a slot is one pass, however many it holds, and so is each request that
        waits for a slot of its own (the batch route's, a stream)."""
        if self.avg_ms is None:
            return None
        if self.batcher is not None:
            if not self.slots.full:
                return 0.0
            passes = self.slots.ahead(LOW) + self.batcher.items_at() // self.batcher.max_size + 1
            return passes * self.avg_ms / self.max_concurrency
        return (self.queued + 1) * self.avg_ms / self.max_concurrency if self.inflight >= self.max_concurrency else 0.0

    def note(self, ms: float) -> None:
        """Fold one request's time into the running average (recent ones weigh more)."""
        self.avg_ms = ms if self.avg_ms is None else 0.8 * self.avg_ms + 0.2 * ms

    def admit(self, batched: bool, priority: int = LOW) -> None:
        """Refuse a request of ``priority`` checked out of this entry that would wait longer than ``max_wait_s``:
        Overloaded (503), with a Retry-After. ``batched``: it joins the batcher's queue, which empties a batch at a
        time; else it waits for a slot. Either way only the requests as urgent or more go before it, so only theirs
        is its wait. Before a request has finished nothing says how long one takes, so nothing is refused."""
        if batched and self.batcher is not None:
            ahead, expected = self.batcher.waiting_at(priority), self.batcher.expected_wait_s(priority)
        else:
            # With every slot held, it waits for those ahead and then for a slot to free: each max_concurrency of them
            # is a request's time.
            ahead = self.slots.ahead(priority)
            expected = None if self.avg_ms is None else (
                (ahead + 1) * self.avg_ms / self.max_concurrency / 1000 if self.slots.full else 0.0)
        if self.max_wait_s and expected is not None and expected > self.max_wait_s:
            raise Overloaded(
                f"{ahead} requests are ahead of this one for the model, about {expected:.0f} s of work",
                headers={"Retry-After": str(max(1, math.ceil(expected - self.max_wait_s)))},
            )


class ModelCache:
    def __init__(
        self,
        max_memory_gb: float = 8.0,
        monitor: Any = None,
        device: str = "cpu",
        wait_timeout: float = 120.0,
        batch_wait_s: float = 0.0,
        keep_s: float = 0.0,
        turn_s: float = 0.0,
    ):
        # 0 or less: no budget, only the memory free.
        self.max_memory_gb = max_memory_gb
        self.monitor = monitor or NullMonitor()
        self.device = device
        self.wait_timeout = wait_timeout
        # Seconds an idle model keeps its place before another may take it (0: none).
        self.keep_s = keep_s
        # Seconds a load waits before it may drain a model whose work has the same priority (0: never).
        self.turn_s = turn_s
        # Seconds a single request waits for others to share a forward pass with (models/batching.py).
        self.batch_wait_s = batch_wait_s
        self.entries: OrderedDict[str, Entry] = OrderedDict()
        # Loads under way or waiting for room (the key's state() is "loading").
        self.loads_pending = 0
        # Per key: one load at a time for that model, and how many hold or wait for it (the lock goes with the last).
        self._locks: dict[str, tuple[asyncio.Lock, list[int]]] = {}
        # Across keys: one load (and the room-making before it) at a time.
        self._load_lock = asyncio.Lock()
        # Loads waiting for room -> (their memory's pool, -priority, since): in each pool the lowest makes room first.
        self._waiting: dict[object, tuple[str, int, float]] = {}
        # Notified whenever an entry is checked in or removed.
        self._changed = asyncio.Condition()

    # ------------------------------------------------------------- budget
    @property
    def budget(self) -> int | None:
        return int(self.max_memory_gb * memory.GB) if self.max_memory_gb > 0 else None

    def used(self, pool: str | None = None) -> int:
        """The budgeted sizes of the loaded models in ``pool``, by default the device's."""
        pool = pool or memory.pool(self.device)
        return sum(e.size for e in self.entries.values() if e.pool == pool)

    def _pools(self) -> list[str]:
        return sorted({e.pool for e in self.entries.values()})

    def _shortfall(self, need: int, used: int, free: int | None) -> str | None:
        """Why ``need`` more bytes do not fit beside models using ``used`` bytes with ``free`` bytes free, or None."""
        if self.budget is not None and used + need > self.budget:
            return "max_memory_gb"
        if need and free is not None and need > free:
            return "free_memory"
        return None

    def _victim(self, pool: str, skip: Sequence[str] = (), keep: bool = True) -> str | None:
        """The model in ``pool`` to evict next: idle, not pinned, least recently used, not in ``skip``; None if there
        is none.

        With ``keep``, a model idle for less than ``keep_s`` is not one yet, unless it is draining.
        """
        now = time.monotonic()
        for key, entry in self.entries.items():
            if entry.inflight or entry.pinned or key in skip or entry.pool != pool:
                continue
            if not keep or entry.draining or now - entry.idle_since >= self.keep_s:
                return key
        return None

    def _drain(self, priority: int, since: float, pool: str) -> tuple[str, Entry] | None:
        """Mark the least recently used model in ``pool`` whose work a load of ``priority``, waiting since ``since``,
        outranks.

        It outranks work of a lower priority at once, and work of the same priority once it has waited ``turn_s``,
        so a model with steady work cannot keep its place for ever. None when it outranks no model's work.
        """
        turn = self.turn_s > 0 and time.monotonic() - since >= self.turn_s
        for key, entry in self.entries.items():
            if entry.pinned or entry.draining or entry.pool != pool:
                continue
            if entry.priority < priority or (entry.priority == priority and turn):
                entry.draining = True
                logger.info("Draining %s for a waiting load", key)
                return key, entry
        return None

    def _next_change(self, since: float, now: float) -> float:
        """Seconds until something changes that nobody notifies: an idle model's ``keep_s`` ends, or the load's turn comes."""
        times = [e.idle_since + self.keep_s - now for e in self.entries.values()
                 if not e.inflight and not e.pinned and not e.draining]
        if self.turn_s > 0:
            times.append(since + self.turn_s - now)
        return min((t for t in times if t > 0), default=math.inf)

    def _retry_after(self, since: float | None = None) -> float:
        """Seconds until a busy model is likely free again, from their request times (5 when unknown); for a load waiting
        since ``since``, no sooner than its turn comes."""
        waits = [e.estimated_wait_ms for e in self.entries.values() if e.inflight and e.estimated_wait_ms]
        after = max(1.0, min(waits) / 1000) if waits else 5.0
        if since is not None and self.turn_s > 0:
            after = max(after, since + self.turn_s - time.monotonic())
        return after

    @asynccontextmanager
    async def _one_at_a_time(self, key: str) -> AsyncIterator[None]:
        """Hold ``key``'s lock. It is made for the first who asks and dropped when the last leaves, so a key nobody
        uses (one a client made up) leaves nothing behind."""
        held = self._locks.get(key)
        if held is None:
            held = self._locks[key] = (asyncio.Lock(), [0])
        lock, users = held
        users[0] += 1
        try:
            async with lock:
                yield
        finally:
            users[0] -= 1
            if not users[0]:
                del self._locks[key]

    # ----------------------------------------------------------- check out
    async def checkout(
        self, key: str, create: Callable[[], BaseModel], on_load: Callable[..., Any] | None = None,
        priority: int = HIGH,
    ) -> tuple[Entry, bool]:
        """The entry for ``key``, loading it first if needed; (entry, whether it loaded now).

        ``create`` builds the unloaded model; it may raise (an unsupported
        model) before anything is evicted. The caller must ``checkin`` the
        entry when done. ``on_load(model, seconds)`` is told about each load.
        ``priority`` (models/events.py) is how urgent the request is when it
        has to wait for room.
        """
        since = time.monotonic()
        async with self._one_at_a_time(key):
            entry = await self._usable(key)
            if entry is not None:
                self._touch(key, entry)
                entry.priority = priority if entry.inflight == 0 else max(entry.priority, priority)
                entry.inflight += 1
                return entry, False

            model = create()
            self.loads_pending += 1
            try:
                # None: unknown, so count what loading takes instead.
                estimate = await model.estimate_bytes()
                device = model.memory_device  # a model server's is known once it chose a backend, in the estimate
                async with self._room(estimate or 0, device, priority, since):
                    before = memory.device_bytes(device)
                    started = time.perf_counter()
                    await model.start()
                    took = time.perf_counter() - started
                    size = estimate if estimate is not None else max(0, memory.device_bytes(device) - before)
                    info = model.get_model_info()
                    info.loaded_at = info.last_used = time.time()
                    info.memory_usage = size / memory.GB
                    entry = Entry(model, info, size, inflight=1, batch_wait_s=self.batch_wait_s,
                                  max_wait_s=self.wait_timeout, priority=priority)
                    # Entered under the lock, so the next load counts this one.
                    self.entries[key] = entry
            finally:
                self.loads_pending -= 1
            if on_load is not None:
                on_load(model, took)
            logger.info("Loaded %s (%.2f GB)", key, size / memory.GB)
            return entry, True

    async def _usable(self, key: str) -> Entry | None:
        """The loaded entry for ``key``, or None to load it. A draining one is waited out: it is either evicted (and
        loaded again) or kept, when the load that drained it got room elsewhere or gave up."""
        entry = self.entries.get(key)
        if entry is None or not entry.draining:
            return entry
        async with self._changed:
            await self._changed.wait_for(lambda: key not in self.entries or not self.entries[key].draining)
        return self.entries.get(key)

    async def checkin(self, entry: Entry) -> None:
        entry.inflight -= 1
        entry.info.last_used = time.time()
        if entry.inflight == 0:
            entry.idle_since = time.monotonic()
        await self._notify()

    async def _notify(self) -> None:
        """Wake whoever waits for an entry to change: loads waiting for room, requests for a draining model, unloads."""
        async with self._changed:
            self._changed.notify_all()

    def _touch(self, key: str, entry: Entry) -> None:
        self.entries.move_to_end(key)
        entry.info.last_used = time.time()

    # -------------------------------------------------------------- evict
    @asynccontextmanager
    async def _room(self, need: int, device: str, priority: int, since: float) -> AsyncIterator[None]:
        """Hold the load slot (``_load_lock``) with room made for ``need`` bytes on ``device``, for a load of
        ``priority`` asked for at ``since``; CapacityError when there is none ``wait_timeout`` seconds after ``since``.

        The loads waiting for the same memory take turns by rank (priority, then age): only the first evicts and
        drains, and none holds the slot while it waits, so a more urgent load that comes later goes ahead of them.
        """
        me, pool = object(), memory.pool(device)
        self._waiting[me] = (pool, -priority, since)
        deadline = since + self.wait_timeout
        drained: tuple[str, Entry] | None = None
        reason: str | None = "more urgent loads are waiting"
        try:
            while True:
                async with self._load_lock:
                    same_pool = [w for w, rank in self._waiting.items() if rank[0] == pool]
                    if min(same_pool, key=self._waiting.__getitem__) is me:
                        reason, drained = await self._evict(need, device, priority, since, drained)
                        if reason is None:
                            await self._leave(me, drained)
                            yield
                            return
                now = time.monotonic()
                if now >= deadline:
                    raise CapacityError(
                        f"No room for another model ({reason}) and every loaded model is busy", self._retry_after(since)
                    )
                async with self._changed:
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(self._changed.wait(), min(deadline - now, self._next_change(since, now)))
        finally:
            await self._leave(me, drained)

    async def _leave(self, me: object, drained: tuple[str, Entry] | None) -> None:
        """A load stops waiting for room (it has it, or gave up): the next may go, and the model it drained, if still
        loaded, takes requests again."""
        self._waiting.pop(me, None)
        if drained is not None and self.entries.get(drained[0]) is drained[1]:
            drained[1].draining = False
        await self._notify()

    async def _evict(self, need: int, device: str, priority: int, since: float, drained: tuple[str, Entry] | None
                     ) -> tuple[str | None, tuple[str, Entry] | None]:
        """Evict idle models of ``device``'s memory, least recently used first, until ``need`` bytes fit: (None, the
        model drained) when they do, else (the limit in the way, the model drained) with only busy models left.

        Free memory is system-wide, so evicting a model may not raise it
        (the allocator keeps the pages, or another process holds the
        memory). When an eviction gains nothing, evicting more would not
        help: the load goes ahead instead. When nothing can go, the load
        drains a model whose work it outranks (``priority``, waiting since
        ``since``): one at a time for this load, the next once ``drained`` is
        gone. Another waiting load may have drained one of its own.
        """
        pool = memory.pool(device)
        while True:
            free = memory.free_bytes(device)
            reason = self._shortfall(need, self.used(pool), free)
            if reason is None:
                return None, drained
            idle = self._victim(pool)
            if idle is not None:
                await self._unload(idle, "evict", reason)
                if reason == "free_memory":
                    after = memory.free_bytes(device)
                    if after is not None and after <= free:
                        logger.warning(
                            "Evicting %s freed no memory; loading a model of %.2f GB with %.2f GB free",
                            idle, need / memory.GB, after / memory.GB,
                        )
                        return None, drained
                continue
            if all(e.pinned for e in self.entries.values() if e.pool == pool):
                # Nothing left to evict (none, or only pinned models): the
                # model alone exceeds the budget or free memory. Try anyway;
                # loading reports a real failure.
                logger.warning("Loading a model of %.2f GB that does not fit (%s)", need / memory.GB, reason)
                return None, drained
            if drained is None or self.entries.get(drained[0]) is not drained[1]:
                drained = self._drain(priority, since, pool)
                if drained is not None:
                    continue  # an idle one goes at once
            return reason, drained

    async def _unload(self, key: str, kind: str, detail: str) -> None:
        """Remove ``key`` (which must be idle) and free its model."""
        entry = self.entries.pop(key, None)
        if entry is None:
            return
        try:
            # To its end: a cancel (the request that evicts it went away) must not leave it half stopped, out of the cache.
            await to_its_end(entry.model.stop())
        except Exception:
            logger.exception("Error while unloading model %s", key)
        finally:
            self.monitor.record_event(kind=kind, model_key=key, detail=detail)
            logger.info("Unloaded model: %s (%s)", key, detail)
        await self._notify()

    async def _wait_idle(self, key: str) -> None:
        async with self._changed:
            await self._changed.wait_for(lambda: key not in self.entries or self.entries[key].inflight == 0)

    async def remove_model(self, key: str, kind: str = "unload", detail: str = "manual") -> None:
        """Unload ``key`` once its requests have finished. KeyError if it is not loaded."""
        if key not in self.entries:
            raise KeyError(f"Model {key} not found in cache")
        while True:
            await self._wait_idle(key)
            async with self._load_lock:
                entry = self.entries.get(key)
                # A request may have checked it out again while we waited for the lock.
                if entry is None or entry.inflight == 0:
                    await self._unload(key, kind, detail)
                    return

    def set_pinned(self, key: str, pinned: bool) -> None:
        """Keep ``key`` loaded until it is unloaded explicitly (or let it be evicted again). KeyError if not loaded."""
        self.entries[key].pinned = pinned
        self.monitor.record_event(kind="pin" if pinned else "unpin", model_key=key, detail="manual")

    async def discard(self, key: str, entry: Entry, detail: str) -> None:
        """Drop ``entry`` without waiting, e.g. after its model server died."""
        if self.entries.get(key) is entry:
            await self._unload(key, "unload", detail)

    async def set_limits(self, max_memory_gb: float) -> list[str]:
        """Change the budget now; returns the models evicted to meet it.

        A lower budget evicts idle models at once, least recently used first.
        Busy models stay until their requests finish; the next load makes
        room for itself as usual.
        """
        async with self._load_lock:
            self.max_memory_gb = max_memory_gb
            evicted = []
            for pool in self._pools():
                while self.budget is not None and self.used(pool) > self.budget:
                    idle = self._victim(pool, keep=False)
                    if idle is None:
                        break
                    await self._unload(idle, "evict", "max_memory_gb")
                    evicted.append(idle)
            return evicted

    def plan(self, key: str, need: int, device: str | None = None) -> dict[str, Any]:
        """What loading ``key`` (``need`` bytes on ``device``, by default the cache's) would do now, without doing it.

        Follows ``_evict``: idle models go least recently used first until
        the new one fits. ``outcome`` is "loaded" (nothing to do), "fits",
        "evicts" (``evicts`` lists the keys), "waits" (the rest are busy, so
        it would wait for them) or "too_big" (it does not fit even alone;
        loading is still tried). ``reason`` names the limit in the way.
        """
        if key in self.entries:
            return {"outcome": "loaded", "evicts": [], "reason": None}
        device = device or self.device
        pool = memory.pool(device)
        count = sum(e.pool == pool for e in self.entries.values())
        used, free = self.used(pool), memory.free_bytes(device)
        evicts: list[str] = []
        while True:
            reason = self._shortfall(need, used, free)
            if reason is None:
                return {"outcome": "evicts" if evicts else "fits", "evicts": evicts, "reason": None}
            victim = self._victim(pool, skip=evicts)
            if victim is None:
                outcome = "too_big" if count == 0 else "waits"
                return {"outcome": outcome, "evicts": evicts, "reason": reason}
            size = self.entries[victim].size
            evicts.append(victim)
            count, used = count - 1, used - size
            if free is not None:
                free += size

    def over_limits(self) -> bool:
        return self.budget is not None and any(self.used(pool) > self.budget for pool in self._pools())

    async def clear_cache(self) -> None:
        for key in list(self.entries):
            with suppress(KeyError):  # evicted or unloaded meanwhile
                await self.remove_model(key, detail="clear")
        logger.info("Cleared model cache")

    async def unload_idle(self, idle_seconds: float) -> None:
        """Unload models nobody has used for ``idle_seconds``."""
        cutoff = time.time() - idle_seconds
        for key, entry in list(self.entries.items()):
            if entry.inflight == 0 and not entry.pinned and (entry.info.last_used or 0) < cutoff:
                async with self._load_lock:
                    if self.entries.get(key) is entry and entry.inflight == 0:
                        await self._unload(key, "unload", "idle")

    # -------------------------------------------------------------- stats
    def state(self, key: str) -> ModelState:
        """"loaded", "loading" (or waiting to), or "unloaded"."""
        if key in self.entries:
            return "loaded"
        return "loading" if key in self._locks and self._locks[key][0].locked() else "unloaded"

    def get_model(self, key: str) -> BaseModel | None:
        entry = self.entries.get(key)
        return entry.model if entry is not None else None

    @property
    def model_info(self) -> dict[str, ModelInfo]:
        return {key: e.info for key, e in self.entries.items()}

    @property
    def memory_backend(self) -> str:
        return "cuda" if self.device.startswith("cuda") else self.device if self.device == "mps" else "rss"

    def get_cache_stats(self) -> dict[str, Any]:
        stats = {
            "cached_models": list(self.entries),
            "cache_size": len(self.entries),
            "memory_backend": self.memory_backend,
            # The budgeted sizes of the loaded models in the device's memory, what max_memory_gb limits.
            "memory_used_gb": self.used() / memory.GB,
            "max_memory_gb": self.max_memory_gb,
            # Loads under way or waiting for room; a 503 means they could not get it.
            "loads_pending": self.loads_pending,
            **memory.describe(self.device),
            "model_details": {
                key: {
                    "model_id": e.info.model_id,
                    "task": e.info.task,
                    "device": e.info.device,
                    "torch_dtype": e.info.torch_dtype,
                    "loaded_at": e.info.loaded_at,
                    "last_used": e.info.last_used,
                    "memory_usage": e.info.memory_usage,
                    "in_use": e.inflight,
                    "kind": e.model.kind,
                    "backend": e.model.backend,
                    "upstream": e.model.upstream,
                    "peer": e.model.peer,
                    "revision": e.model.revision,
                    "pinned": e.pinned,
                    "max_concurrency": e.max_concurrency,
                    "batch_size": e.batcher.max_size if e.batcher is not None else None,
                    # Requests waiting for a slot (the metrics' model_queued), those waiting for the model at all
                    # (for a batch, when it batches), and the wait the next one can expect.
                    "queued": e.queued,
                    "waiting": e.waiting,
                    "avg_request_ms": e.avg_ms,
                    "estimated_wait_ms": e.estimated_wait_ms,
                }
                for key, e in self.entries.items()
            },
        }
        if memory.pool(self.device) != "ram":
            # Beside a CUDA GPU, the models in RAM (each memory has the budget).
            free = memory.free_bytes("cpu")
            stats["ram_used_gb"] = self.used("ram") / memory.GB
            stats["free_ram_gb"] = None if free is None else free / memory.GB
        return stats
