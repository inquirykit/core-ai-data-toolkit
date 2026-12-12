import asyncio
import time

import pytest

from models import device as devices, memory
from models.base import Resolved
from models.cache import CapacityError, ModelCache
from tests.fakes import FakeModel
from tests.waits import until_async

GB = memory.GB


def run(coro):
    return asyncio.run(coro)


def maker(model_id, size_gb=1.0, cls=FakeModel, device="cpu"):
    async def create():
        m = cls(model_id, "t", device)
        m.size_bytes = int(size_gb * GB)
        return await Resolved.of(m)
    return create


async def use(cache, model_id, size_gb=1.0, cls=FakeModel):
    """Check a model out and straight back in."""
    entry, _ = await cache.checkout(model_id, maker(model_id, size_gb, cls, cache.device))
    await cache.checkin(entry)
    return entry.model


class RamModel(FakeModel):
    on_device = False


def test_lru_model_is_evicted_before_loading():
    async def scenario():
        cache = ModelCache(max_memory_gb=3)
        for name in ("m0", "m1", "m2"):
            await use(cache, name)
        await use(cache, "m0")  # touch m0 so m1 becomes LRU
        await use(cache, "m3")

        assert list(cache.entries) == ["m2", "m0", "m3"]
        m1 = next(m for m in FakeModel.instances if m.model_id == "m1")
        assert m1.unload_calls == 1 and not m1.is_loaded
        # m1 was gone before m3 started loading: never both in memory.
        assert FakeModel.log[-2:] == [("unload", "m1"), ("load", "m3")]

    run(scenario())


def test_memory_budget_counts_model_sizes():
    async def scenario():
        cache = ModelCache(max_memory_gb=10)
        await use(cache, "a", 4)
        await use(cache, "b", 4)
        await use(cache, "c", 4)  # 12 GB would not fit: a goes first
        assert list(cache.entries) == ["b", "c"]
        assert cache.get_cache_stats()["memory_used_gb"] == pytest.approx(8)
        await use(cache, "small", 1)  # fits next to b and c
        assert list(cache.entries) == ["b", "c", "small"]

    run(scenario())


def test_a_model_that_takes_no_memory_takes_no_room():
    # A model server running elsewhere, say: any number of them load beside the budget's models.
    async def scenario():
        cache = ModelCache(max_memory_gb=1)
        await use(cache, "a")
        for name in ("r1", "r2", "r3"):
            await use(cache, name, 0)
        assert list(cache.entries) == ["a", "r1", "r2", "r3"]

    run(scenario())


def test_model_larger_than_the_budget_still_loads_alone():
    async def scenario():
        cache = ModelCache(max_memory_gb=2)
        await use(cache, "a", 1)
        await asyncio.wait_for(use(cache, "huge", 5), timeout=2)
        assert list(cache.entries) == ["huge"]

    run(scenario())


def test_low_free_memory_evicts_too(monkeypatch):
    monkeypatch.setattr(devices, "free_bytes", lambda device: 3 * GB)

    async def scenario():
        cache = ModelCache(max_memory_gb=0)
        await use(cache, "a", 1)
        await use(cache, "b", 4)  # more than is free: a is evicted to try
        assert list(cache.entries) == ["b"]

    run(scenario())


def test_busy_models_are_skipped_and_full_cache_waits_then_fails():
    async def scenario():
        cache = ModelCache(max_memory_gb=2, wait_timeout=0.2)
        busy, _ = await cache.checkout("busy", maker("busy"))
        await use(cache, "idle")
        await use(cache, "new")  # evicts idle, never busy
        assert list(cache.entries) == ["busy", "new"]

        held, _ = await cache.checkout("new", maker("new"))
        with pytest.raises(CapacityError):
            await use(cache, "third")
        assert list(cache.entries) == ["busy", "new"]

        # Once one is checked back in, a waiting load takes its place.
        waiting = asyncio.create_task(use(cache, "third"))
        await asyncio.sleep(0.05)
        await cache.checkin(held)
        await asyncio.wait_for(waiting, timeout=1)
        assert list(cache.entries) == ["busy", "third"]
        await cache.checkin(busy)

    run(scenario())


def test_one_load_at_a_time():
    async def scenario():
        FakeModel.load_delay = 0.05
        cache = ModelCache()
        await asyncio.gather(use(cache, "a"), use(cache, "b"))
        # Loads did not interleave: each finished before the next began.
        assert [kind for kind, _ in FakeModel.log] == ["load", "load"]
        assert len(cache.entries) == 2

    run(scenario())


def test_remove_waits_for_requests_and_clear_unloads_all():
    async def scenario():
        cache = ModelCache()
        entry, _ = await cache.checkout("a", maker("a"))
        removal = asyncio.create_task(cache.remove_model("a"))
        await asyncio.sleep(0.05)
        assert not removal.done() and entry.model.is_loaded
        await cache.checkin(entry)
        await asyncio.wait_for(removal, timeout=1)
        assert entry.model.unload_calls == 1 and "a" not in cache.entries
        with pytest.raises(KeyError):
            await cache.remove_model("a")

        b = await use(cache, "b")
        await cache.clear_cache()
        assert b.unload_calls == 1
        assert cache.get_cache_stats()["cache_size"] == 0

    run(scenario())


def test_an_unload_is_not_held_off_by_steady_requests():
    async def scenario():
        cache = ModelCache()
        first, _ = await cache.checkout("a", maker("a"))
        removal = asyncio.create_task(cache.remove_model("a"))
        await asyncio.sleep(0)
        # A request that comes while the unload waits waits too, then loads the model anew.
        later = asyncio.create_task(cache.checkout("a", maker("a")))
        await asyncio.sleep(0.05)
        assert not later.done()
        await cache.checkin(first)
        await asyncio.wait_for(removal, timeout=1)
        entry, loaded = await asyncio.wait_for(later, timeout=1)
        assert loaded and entry is not first and first.model.unload_calls == 1
        await cache.checkin(entry)

    run(scenario())


def test_a_cancelled_unload_leaves_the_model_taking_requests():
    async def scenario():
        cache = ModelCache()
        first, _ = await cache.checkout("a", maker("a"))
        removal = asyncio.create_task(cache.remove_model("a"))
        await asyncio.sleep(0.01)
        removal.cancel()
        with pytest.raises(asyncio.CancelledError):
            await removal
        entry, loaded = await asyncio.wait_for(cache.checkout("a", maker("a")), timeout=1)
        assert entry is first and not loaded

    run(scenario())


def test_an_unload_cancelled_beside_another_leaves_that_one_draining():
    async def scenario():
        cache = ModelCache()
        first, _ = await cache.checkout("a", maker("a"))
        kept = asyncio.create_task(cache.remove_model("a"))
        dropped = asyncio.create_task(cache.remove_model("a"))
        await asyncio.sleep(0.01)
        dropped.cancel()
        await asyncio.sleep(0.01)
        assert first.draining
        later = asyncio.create_task(cache.checkout("a", maker("a")))
        await asyncio.sleep(0.01)
        assert not later.done()
        await cache.checkin(first)
        await asyncio.wait_for(kept, timeout=1)
        entry, loaded = await asyncio.wait_for(later, timeout=1)
        assert loaded and first.model.unload_calls == 1 and first.inflight == 0

    run(scenario())


def test_a_request_waits_for_a_model_making_way_no_longer_than_the_wait_timeout():
    async def scenario():
        cache = ModelCache(wait_timeout=0.1)
        first, _ = await cache.checkout("a", maker("a"))
        removal = asyncio.create_task(cache.remove_model("a"))
        await asyncio.sleep(0)
        started = time.monotonic()
        with pytest.raises(CapacityError, match="making way"):
            await cache.checkout("a", maker("a"))
        assert time.monotonic() - started < 0.5
        await cache.checkin(first)
        await asyncio.wait_for(removal, timeout=1)

    run(scenario())


def test_idle_models_are_unloaded():
    async def scenario():
        cache = ModelCache()
        old = await use(cache, "old")
        cache.entries["old"].info.last_used -= 100
        held, _ = await cache.checkout("held", maker("held"))
        cache.entries["held"].info.last_used -= 100
        await use(cache, "recent")
        await cache.unload_idle(50)
        assert old.unload_calls == 1
        assert list(cache.entries) == ["held", "recent"]
        await cache.checkin(held)

    run(scenario())


def test_stats_report_sizes_and_device_memory():
    async def scenario():
        cache = ModelCache()
        await use(cache, "a", 0.5)
        stats = cache.get_cache_stats()
        assert stats["memory_backend"] == "rss"
        assert stats["model_details"]["a"]["memory_usage"] == pytest.approx(0.5)
        assert stats["model_details"]["a"]["kind"] == "in-process"
        assert stats["device_memory_gb"] >= 0

    run(scenario())


def test_lower_limits_evict_idle_models_now():
    async def scenario():
        cache = ModelCache(max_memory_gb=10)
        for name in ("a", "b", "c"):
            await use(cache, name, 2)
        held, _ = await cache.checkout("a", maker("a"))  # a is busy, and now most recent
        assert await cache.set_limits(max_memory_gb=3) == ["b", "c"]
        # a stays while busy, though it alone keeps the cache within 3 GB.
        assert list(cache.entries) == ["a"]
        # Busy a is over 1 GB, and stays until checked in.
        assert await cache.set_limits(max_memory_gb=1) == [] and list(cache.entries) == ["a"]
        await cache.checkin(held)
        assert await cache.set_limits(max_memory_gb=1) == ["a"]

    run(scenario())


def test_plan_says_what_a_load_would_do_without_doing_it(monkeypatch):
    async def scenario():
        cache = ModelCache(max_memory_gb=10)
        assert cache.plan("a", 4 * GB) == {"outcome": "fits", "evicts": [], "reason": None}
        await use(cache, "a", 4)
        busy, _ = await cache.checkout("b", maker("b", 4))
        await use(cache, "c", 1)
        assert cache.plan("a", 4 * GB)["outcome"] == "loaded"
        assert cache.plan("d", 1 * GB) == {"outcome": "fits", "evicts": [], "reason": None}
        # Over the budget: the least recently used idle model goes, never the busy one.
        assert cache.plan("d", 2 * GB) == {"outcome": "evicts", "evicts": ["a"], "reason": None}
        assert cache.plan("d", 6 * GB) == {"outcome": "evicts", "evicts": ["a", "c"], "reason": None}
        assert cache.plan("d", 7 * GB) == {"outcome": "waits", "evicts": ["a", "c"], "reason": "max_memory_gb"}
        await cache.checkin(busy)
        assert cache.plan("d", 11 * GB) == {"outcome": "too_big", "evicts": ["a", "b", "c"], "reason": "max_memory_gb"}
        monkeypatch.setattr(devices, "free_bytes", lambda device: 2 * GB)
        assert cache.plan("d", 3 * GB)["evicts"] == ["a"], "evicting a frees its memory too"
        assert list(cache.entries) == ["a", "b", "c"], "planning unloads nothing"

    run(scenario())


def test_beside_a_cuda_gpu_its_memory_and_the_ram_are_counted_apart():
    async def scenario():
        cache = ModelCache(max_memory_gb=2, device="cuda")
        await use(cache, "gpu1", 2)
        await use(cache, "ram1", 2, RamModel)
        await use(cache, "gpu2", 1)  # only the GPU's model makes room
        assert list(cache.entries) == ["ram1", "gpu2"]
        stats = cache.get_cache_stats()
        assert (stats["memory_used_gb"], stats["ram_used_gb"]) == (1, 2)
        assert stats["model_details"]["ram1"]["device"] == "cpu"
        assert cache.plan("gpu3", 2 * GB, "cuda")["evicts"] == ["gpu2"]
        assert await cache.set_limits(max_memory_gb=1) == ["ram1"]

    run(scenario())


def test_beside_a_cuda_gpu_each_memory_is_checked_against_its_own_free(monkeypatch):
    monkeypatch.setattr(devices, "free_bytes", lambda device: {"cuda": 1 * GB, "cpu": 10 * GB}[device])

    async def scenario():
        cache = ModelCache(max_memory_gb=0, device="cuda")
        await use(cache, "gpu1", 1)
        await use(cache, "ram1", 3, RamModel)  # 3 GB of RAM fit, though the GPU has 1 GB free
        await use(cache, "gpu2", 2)
        assert list(cache.entries) == ["ram1", "gpu2"]
        assert cache.plan("ram2", 14 * GB, "cpu") == {"outcome": "too_big", "evicts": ["ram1"], "reason": "free_memory"}

    run(scenario())


def test_beside_a_cuda_gpu_a_load_waits_only_behind_loads_for_its_own_memory():
    async def scenario():
        cache = ModelCache(max_memory_gb=2, device="cuda", wait_timeout=5)
        await cache.checkout("busy", maker("busy", 2, device="cuda"))
        waiting = asyncio.create_task(cache.checkout("gpu", maker("gpu", 1, device="cuda")))
        await until_async(lambda: cache._waiting, what="the GPU load waiting for room")
        await asyncio.wait_for(use(cache, "rules", 0, RamModel), 1)
        assert not waiting.done()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting

    run(scenario())


def test_free_memory_eviction_stops_once_it_frees_nothing(monkeypatch):
    # Free memory is system-wide: when evicting a model does not raise it,
    # evicting the rest would not either, so the load goes ahead.
    monkeypatch.setattr(devices, "free_bytes", lambda device: 3 * GB)

    async def scenario():
        cache = ModelCache(max_memory_gb=0)
        await use(cache, "a", 1)
        await use(cache, "b", 1)
        await use(cache, "c", 4)
        assert list(cache.entries) == ["b", "c"]

    run(scenario())


def test_free_memory_eviction_continues_while_it_helps(monkeypatch):
    async def scenario():
        cache = ModelCache(max_memory_gb=0)
        monkeypatch.setattr(devices, "free_bytes", lambda device: 6 * GB - cache.used())
        await use(cache, "a", 1)
        await use(cache, "b", 1)
        await use(cache, "c", 6)  # needs both evicted; each eviction frees its size
        assert list(cache.entries) == ["c"]

    run(scenario())


def test_clear_cache_survives_a_concurrent_eviction():
    async def scenario():
        cache = ModelCache(max_memory_gb=2)
        a, _ = await cache.checkout("a", maker("a"))
        await use(cache, "b")
        clearing = asyncio.create_task(cache.clear_cache())
        await asyncio.sleep(0.02)  # waits for a's request to finish
        await use(cache, "c")  # evicts the idle b meanwhile
        await cache.checkin(a)
        await asyncio.wait_for(clearing, timeout=1)  # b's KeyError does not abort it
        assert list(cache.entries) == ["c"]

    run(scenario())


# ------------------------------------------------------------------ pinning
def test_pinned_models_are_never_evicted():
    async def scenario():
        cache = ModelCache(max_memory_gb=2)
        a = await use(cache, "a")
        cache.set_pinned("a", True)
        await use(cache, "b")
        await use(cache, "c")  # evicts b, the only candidate
        assert list(cache.entries) == ["a", "c"]
        assert cache.plan("d", GB)["evicts"] == ["c"]
        assert cache.get_cache_stats()["model_details"]["a"]["pinned"] is True
        await cache.unload_idle(0)  # the idle timeout skips it too
        assert list(cache.entries) == ["a"] and a.unload_calls == 0

        # Unpinned, it is an ordinary entry again; an explicit unload always works.
        cache.set_pinned("a", False)
        await cache.remove_model("a")
        assert a.unload_calls == 1
        with pytest.raises(KeyError):
            cache.set_pinned("a", True)

    run(scenario())


def test_only_pinned_models_left_means_the_load_goes_ahead():
    async def scenario():
        cache = ModelCache(max_memory_gb=1, wait_timeout=0.2)
        await use(cache, "a")
        cache.set_pinned("a", True)
        # Nothing to evict and nothing to wait for: load beyond the limit rather than fail.
        await use(cache, "b")
        assert list(cache.entries) == ["a", "b"]

    run(scenario())


# -------------------------------------------------------------- queue stats
def test_queue_and_expected_wait_are_reported():
    """The figures of a model's line (tests/test_batching.py has how they are made) and the requests holding it."""
    async def scenario():
        cache = ModelCache()
        entry, _ = await cache.checkout("a", maker("a"))
        details = lambda: cache.get_cache_stats()["model_details"]["a"]
        assert details()["estimated_wait_ms"] is None  # nothing has finished yet
        assert details()["queued"] == details()["waiting"] == 0 and details()["max_concurrency"] == 1
        second, _ = await cache.checkout("a", maker("a"))
        assert details()["in_use"] == 2 and details()["queued"] == 1

        async def call(model, requests):
            await asyncio.sleep(0.01)
            return requests

        await entry.line.run(["x"], call)
        assert details()["avg_request_ms"] >= 10 and details()["estimated_wait_ms"] == 0  # its one slot is free
        await cache.checkin(second)
        await cache.checkin(entry)
        assert details()["in_use"] == details()["queued"] == 0

    run(scenario())


def test_capacity_error_suggests_when_to_retry():
    async def scenario():
        cache = ModelCache(max_memory_gb=1, wait_timeout=0.05)
        busy, _ = await cache.checkout("busy", maker("busy"))
        held = asyncio.Event()

        async def call(model, requests):
            await held.wait()
            return requests

        running = asyncio.create_task(busy.line.run(["x"], call))
        await asyncio.sleep(0)
        with pytest.raises(CapacityError) as caught:
            await use(cache, "other")
        assert caught.value.retry_after == 5.0  # no request has finished: the default
        busy.line.avg_ms = 2500.0  # its request running takes a pass of 2.5 s
        with pytest.raises(CapacityError) as caught:
            await use(cache, "other")
        assert caught.value.retry_after == pytest.approx(2.5)
        assert cache.get_cache_stats()["loads_pending"] == 0
        held.set()
        await running

    run(scenario())


class ThreadLoaded(FakeModel):
    """Loads in a worker thread, as an in-process model does: a cancel cannot stop it."""

    def load(self):
        self.calls["load"] += 1
        time.sleep(0.2)
        self.weights = object()


class SlowToStop(FakeModel):
    """Takes a while to unload, as a model server does to stop."""

    async def unload(self):
        await asyncio.sleep(0.2)
        self.calls["unload"] += 1


def test_a_cancelled_load_is_undone():
    async def scenario():
        FakeModel.load_delay = 1.0
        cache = ModelCache()
        loading = asyncio.create_task(use(cache, "a"))
        await until_async(lambda: FakeModel.instances and FakeModel.instances[0].load_calls, what="the load to start")
        loading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loading
        model = FakeModel.instances[0]
        # Stopped at once, and undone: a model server it was starting would be stopped, not left running for nobody.
        assert model.unload_calls == 1 and not hasattr(model, "weights") and not model.is_loaded
        assert cache.entries == {} and cache.loads_pending == 0

    run(scenario())


def test_a_cancelled_load_in_a_thread_is_undone_once_the_thread_ends():
    async def scenario():
        cache = ModelCache()
        loading = asyncio.create_task(cache.checkout("a", lambda: Resolved.of(ThreadLoaded("a", "t"))))
        await until_async(lambda: FakeModel.instances and FakeModel.instances[0].load_calls, what="the load to start")
        loading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loading
        model = FakeModel.instances[0]
        # The thread ran to its end before the undoing, which left nothing of what it loaded.
        assert model.unload_calls == 1 and not hasattr(model, "weights")
        assert cache.entries == {}

    run(scenario())


def test_a_model_evicted_for_a_load_that_is_cancelled_is_stopped_all_the_same():
    async def scenario():
        cache = ModelCache(max_memory_gb=1)
        entry, _ = await cache.checkout("a", maker("a", cls=SlowToStop))
        await cache.checkin(entry)
        loading = asyncio.create_task(use(cache, "b"))
        await asyncio.sleep(0.05)  # a is being stopped to make room
        loading.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loading
        victim = FakeModel.instances[0]
        await until_async(lambda: victim.unload_calls, what="a's unload to finish")
        assert "a" not in cache.entries and not victim.is_loaded

    run(scenario())
