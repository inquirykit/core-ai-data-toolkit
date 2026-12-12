"""
Model cache: LRU eviction against a memory budget and the memory free.

Each loaded model is an ``Entry`` with its size, counted against
``max_memory_gb``. The size is the model's own estimate, made before loading,
or what loading took when it has none. Room is made *before* a model loads,
so the old and new models never sit in memory together, and only one model
loads at a time, so two loads cannot both decide they fit.

Beside a CUDA GPU, the models on it and the models in RAM are counted apart
(``device.pool``, models/device.py): each memory up to ``max_memory_gb`` and within what it has
free, and a load evicts only models in its own and waits only behind loads for
its own. On a Mac there is one memory.

A model is never evicted while a request is using it: requests check an
entry out and back in, and eviction only takes entries nobody holds. A request
cancelled while the model works on it (its client gone, its task stopped)
checks in only once that pass ends, since nothing stops a pass in a worker
thread (models/base.py, models/batching.py). Nor is
one evicted the moment it goes idle: it keeps its place for ``keep_s``, since
its client's next request is usually on the way, and swapping two models on
every request costs a load each time. When no model can go, a load waits up
to ``wait_timeout`` seconds from when it was asked for, then fails with
``CapacityError`` (routes answer 503). A pinned entry is never evicted at
all; only an explicit unload removes it. An unload drains the model as a
load does (below), so steady requests cannot hold it off.

A waiting load may take a busy model's place when it outranks that model's
work (models/events.py): its priority is higher, or the same and it has waited
``turn_s``. The model is then drained: its requests finish, new ones wait
(up to ``wait_timeout``), and it is evicted once idle. Without draining, the busy model's next request
would always check it out before the waiting load woke up. Loads waiting for
room take turns the same way, by priority, then age, and none holds the load
slot while it waits: so an urgent load that comes later goes first, instead
of waiting behind one that may never get room.

Each entry holds its model's line of requests (``Line``, models/batching.py):
its slots and batcher, how long a pass takes, and the wait a request can
expect, which the stats show and which refuses a request that would wait
longer than ``wait_timeout``.
"""

import asyncio
import logging
import math
import time
from collections import OrderedDict
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from typing import Any
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence

from core.background import to_its_end
from core.errors import Unavailable
from core.priorities import HIGH

from . import device as devices, memory
from .base import BaseModel, ModelInfo, NullMonitor, Resolved
from .batching import Line
from .events import ModelState

logger = logging.getLogger(__name__)


class CapacityError(Unavailable):
    """No room for another model right now: every loaded model is busy.

    ``retry_after`` is a guess, in seconds, at when a slot frees up; the reply's Retry-After says it.
    """

    def __init__(self, message: str, retry_after: float = 5.0):
        super().__init__(message, headers={"Retry-After": str(math.ceil(retry_after))})
        self.retry_after = retry_after


@dataclass
class Entry:
    model: BaseModel
    info: ModelInfo
    size: int  # bytes counted against the budget
    line: Line  # its requests: slots, batcher, the wait (models/batching.py)
    inflight: int = 0  # requests holding this entry, waiting or running
    pinned: bool = False  # never evicted (idle timeout and room-making skip it)
    # How urgent its work is: the highest priority among the requests since it was last idle, kept while it is idle.
    priority: int = HIGH
    # When its last request finished (time.monotonic()).
    idle_since: float = 0.0
    # Taken by a load that outranks its work (``draining``).
    drained: bool = False
    # The unloads waiting for its requests to finish (remove_model; ``draining``).
    removing: int = 0

    @property
    def draining(self) -> bool:
        """Drained by a load, or being unloaded: new requests wait, and it goes once idle."""
        return self.drained or self.removing > 0

    @property
    def pool(self) -> str:
        return devices.pool(self.model.memory_device)

    @property
    def queued(self) -> int:
        """Requests holding this entry beyond those it runs at once (the metrics' model_queued)."""
        return max(0, self.inflight - self.line.max_concurrency)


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
        pool = pool or devices.pool(self.device)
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
                entry.drained = True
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
        waits = [wait for e in self.entries.values() if e.inflight and (wait := e.line.wait_ms)]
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
        self, key: str, create: Callable[[], Awaitable[Resolved]], on_load: Callable[..., Any] | None = None,
        priority: int = HIGH,
    ) -> tuple[Entry, bool]:
        """The entry for ``key``, loading it first if needed; (entry, whether it loaded now).

        ``create`` resolves the unloaded model: what runs it and the memory it
        will need (``BaseModel.resolve``). It may raise (an unsupported model,
        a model server entry no backend can serve now) before anything is
        evicted. The caller must ``checkin`` the entry when done.
        ``on_load(model, seconds)`` is told about each load. ``priority``
        (models/events.py) is how urgent the request is when it has to wait
        for room.
        """
        since = time.monotonic()
        async with self._one_at_a_time(key):
            entry = await self._usable(key, since)
            if entry is not None:
                self._touch(key, entry)
                entry.priority = priority if entry.inflight == 0 else max(entry.priority, priority)
                entry.inflight += 1
                return entry, False

            self.loads_pending += 1
            try:
                resolved = await create()
                model, estimate, device = resolved.model, resolved.estimate, resolved.model.memory_device
                async with self._room(estimate or 0, device, priority, since):
                    before = devices.device_bytes(device)
                    started = time.perf_counter()
                    await resolved.start()
                    took = time.perf_counter() - started
                    size = estimate if estimate is not None else max(0, devices.device_bytes(device) - before)
                    info = model.get_model_info()
                    info.model_id = resolved.model_id
                    info.loaded_at = info.last_used = time.time()
                    info.memory_usage = size / memory.GB
                    entry = Entry(model, info, size, Line(model, self.batch_wait_s, self.wait_timeout), inflight=1,
                                  priority=priority)
                    # Entered under the lock, so the next load counts this one.
                    self.entries[key] = entry
            finally:
                self.loads_pending -= 1
            if on_load is not None:
                on_load(model, took)
            logger.info("Loaded %s (%.2f GB)", key, size / memory.GB)
            return entry, True

    async def _usable(self, key: str, since: float) -> Entry | None:
        """The loaded entry for ``key``, or None to load it. A draining one is waited out: it is either evicted or
        unloaded (and loaded again), or kept, when the load that drained it got room elsewhere or gave up. Up to
        ``wait_timeout`` seconds from ``since``, as a load waits for room: then CapacityError."""
        entry = self.entries.get(key)
        if entry is None or not entry.draining:
            return entry
        try:
            async with self._changed:
                await asyncio.wait_for(
                    self._changed.wait_for(lambda: key not in self.entries or not self.entries[key].draining),
                    max(0.0, since + self.wait_timeout - time.monotonic()),
                )
        except TimeoutError:
            raise CapacityError(f"{key} is making way, and its requests have not finished", self._retry_after()) from None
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
        me, pool = object(), devices.pool(device)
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
            drained[1].drained = False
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
        pool = devices.pool(device)
        while True:
            free = devices.free_bytes(device)
            reason = self._shortfall(need, self.used(pool), free)
            if reason is None:
                return None, drained
            idle = self._victim(pool)
            if idle is not None:
                await self._unload(idle, "evict", reason)
                if reason == "free_memory":
                    after = devices.free_bytes(device)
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
        """Unload ``key`` once its requests have finished. It drains meanwhile, so steady requests cannot hold it off:
        new ones wait (``_usable``), then load it anew. KeyError if it is not loaded."""
        entry = self.entries.get(key)
        if entry is None:
            raise KeyError(f"Model {key} not found in cache")
        entry.removing += 1
        try:
            while True:
                await self._wait_idle(key)
                async with self._load_lock:
                    if self.entries.get(key) is not entry:
                        return  # evicted, or unloaded by another
                    # A request may have checked it out again while we waited for the lock.
                    if entry.inflight == 0:
                        await self._unload(key, kind, detail)
                        return
        finally:
            entry.removing -= 1
            if not entry.draining and self.entries.get(key) is entry:  # cancelled: it takes requests again
                await self._notify()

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
        pool = devices.pool(device)
        count = sum(e.pool == pool for e in self.entries.values())
        used, free = self.used(pool), devices.free_bytes(device)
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
    def held(self) -> list[str]:
        """The keys of the models loaded, loading or waiting to load."""
        return list(dict.fromkeys([*self.entries, *self._locks]))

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
        return "cuda" if devices.is_cuda(self.device) else self.device if self.device == "mps" else "rss"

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
            **devices.describe(self.device),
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
                    "max_concurrency": e.line.max_concurrency,
                    "batch_size": e.line.batch_size,
                    # Requests holding it beyond those it runs at once (the metrics' model_queued), those waiting for
                    # the model (for a slot, or a batch when it batches), and the wait the next one can expect.
                    "queued": e.queued,
                    "waiting": e.line.waiting,
                    "avg_request_ms": e.line.avg_ms,
                    "estimated_wait_ms": e.line.wait_ms,
                }
                for key, e in self.entries.items()
            },
        }
        if devices.pool(self.device) != "ram":
            # Beside a CUDA GPU, the models in RAM (each memory has the budget).
            free = devices.free_bytes("cpu")
            stats["ram_used_gb"] = self.used("ram") / memory.GB
            stats["free_ram_gb"] = None if free is None else free / memory.GB
        return stats
