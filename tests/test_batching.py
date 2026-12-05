"""A loaded model's line of requests (models/batching.py): single requests arriving together share one predict_batch()
call, and the wait a request joining now can expect refuses one that would wait too long."""

import asyncio
import math
import threading
import time
from collections import Counter

import pytest

from models.batching import Line, Overloaded
from models.events import RequestContext, request_context
from models.manager import ModelManager
from core.priorities import HIGH, LOW, NORMAL
from tests.fakes import FakeModel, registered
from tests.waits import until_async


class BatchingModel(FakeModel):
    """Answers several requests in one call; a request saying "bad" fails."""

    batch_calls = Counter()

    def predict_batch(self, requests):
        BatchingModel.batch_calls["calls"] += 1
        BatchingModel.batch_calls["requests"] += len(requests)
        if any(r == "bad" for r in requests):
            raise RuntimeError("one of them is bad")
        return [f"{r}!" for r in requests]

    async def predict(self, request):
        self.calls["predict"] += 1
        if request == "bad":
            raise RuntimeError("bad request")
        return f"{request}!"


class SlowBatchingModel(BatchingModel):
    """A pass takes ``pass_s`` (in the worker thread, as a real model's would); records each batch's size."""

    pass_s = 0.2
    sizes = []
    seen = []

    def predict_batch(self, requests):
        SlowBatchingModel.sizes.append(len(requests))
        SlowBatchingModel.seen.append(list(requests))
        time.sleep(self.pass_s)
        return super().predict_batch(requests)


@pytest.fixture(autouse=True)
def fake_registry():
    BatchingModel.batch_calls.clear()
    SlowBatchingModel.sizes = []
    SlowBatchingModel.seen = []
    with registered(BatchingModel, task="t", fallback=True), registered(SlowBatchingModel, task="slow", fallback=True):
        yield


def make_manager(**kw):
    return ModelManager(device="cpu", batch_wait_s=0.02, **kw)


def details(mgr):
    """The one loaded model's figures, as GET /models/status shows them."""
    return next(iter(mgr.get_cache_status()["model_details"].values()))


def test_requests_arriving_together_share_one_call(monkeypatch):
    # A batch of six, waited for at length: it leaves as the sixth arrives, however slowly a busy machine sends them.
    monkeypatch.setattr(BatchingModel, "batch_size", 6, raising=False)

    async def scenario():
        mgr = ModelManager(device="cpu", batch_wait_s=5)
        results = await asyncio.gather(*[mgr.run_inference("m", "t", f"r{i}") for i in range(6)])
        assert [r["result"] for r in results] == [f"r{i}!" for i in range(6)]
        assert BatchingModel.batch_calls == {"calls": 1, "requests": 6}
        # Each request got its own trace.
        assert len({r["trace_id"] for r in results}) == 6

    asyncio.run(scenario())


def test_a_request_spoiling_the_batch_fails_alone():
    async def scenario():
        mgr = make_manager()
        outcomes = await asyncio.gather(
            mgr.run_inference("m", "t", "ok"), mgr.run_inference("m", "t", "bad"), mgr.run_inference("m", "t", "fine"),
            return_exceptions=True,
        )
        assert outcomes[0]["result"] == "ok!" and outcomes[2]["result"] == "fine!"
        assert isinstance(outcomes[1], RuntimeError)
        # The batch failed once, then each request ran on its own.
        assert BatchingModel.batch_calls["calls"] == 1
        assert FakeModel.instances[0].predict_calls == 3

    asyncio.run(scenario())


def test_a_lone_request_waits_the_window_at_most_and_a_full_batch_goes_at_once():
    async def scenario():
        mgr = make_manager()
        loop = asyncio.get_running_loop()
        t0 = loop.time()
        assert (await mgr.run_inference("m", "t", "solo"))["result"] == "solo!"
        assert loop.time() - t0 < 0.5
        BatchingModel.batch_calls.clear()
        # The model's batch_size caps a batch; it is read when the model loads, so a fresh manager.
        BatchingModel.batch_size = 2
        fresh = make_manager()
        try:
            await asyncio.gather(*[fresh.run_inference("m", "t", f"r{i}") for i in range(4)])
        finally:
            del BatchingModel.batch_size
        assert BatchingModel.batch_calls["calls"] == 2 and BatchingModel.batch_calls["requests"] == 4

    asyncio.run(scenario())


def test_requests_waiting_for_the_next_batch_are_reported_as_waiting():
    async def scenario():
        mgr = make_manager()
        first = asyncio.create_task(mgr.run_inference("m", "slow", "first"))
        await until_async(lambda: SlowBatchingModel.sizes, what="the first batch to start")
        assert details(mgr)["waiting"] == 0
        rest = [asyncio.create_task(mgr.run_inference("m", "slow", f"r{i}")) for i in range(3)]
        await until_async(lambda: details(mgr)["waiting"] == 3, what=lambda: f"3 waiting, not {details(mgr)['waiting']}")
        await asyncio.gather(first, *rest)
        assert details(mgr)["waiting"] == 0 and SlowBatchingModel.sizes == [1, 3]

    asyncio.run(scenario())


def test_the_next_batch_takes_the_most_urgent_requests_first():
    async def scenario():
        SlowBatchingModel.batch_size = 2
        mgr = make_manager()

        async def ask(text, priority):
            request_context.set(RequestContext(priority=priority))
            return (await mgr.run_inference("m", "slow", text))["result"]

        try:
            first = asyncio.create_task(ask("first", HIGH))
            await until_async(lambda: SlowBatchingModel.seen, what="the first batch to start")
            rest = [asyncio.create_task(ask(text, priority))
                    for text, priority in (("low1", LOW), ("low2", LOW), ("normal", NORMAL), ("high", HIGH))]
            assert await asyncio.gather(first, *rest) == ["first!", "low1!", "low2!", "normal!", "high!"]
        finally:
            del SlowBatchingModel.batch_size
        # Waiting together behind the first batch: the urgent ones go next, each priority oldest first.
        assert SlowBatchingModel.seen == [["first"], ["high", "normal"], ["low1", "low2"]]

    asyncio.run(scenario())


def test_a_batch_is_counted_in_items_so_a_bulk_request_does_not_carry_an_urgent_one():
    """An embedding request of many texts is that many items of a pass: two bulk ones fill batches of their own, and
    the urgent one-text request waiting with them goes alone, not in one long batch with both."""

    class Words(SlowBatchingModel):
        def items_in(self, request):
            return len(request.split())

    async def scenario():
        mgr = make_manager()

        async def ask(text, priority):
            request_context.set(RequestContext(priority=priority))
            return (await mgr.run_inference("m", "words", text))["result"]

        with registered(Words, task="words", fallback=True):
            Words.batch_size = 4
            first = asyncio.create_task(ask("first", HIGH))
            await until_async(lambda: SlowBatchingModel.seen, what="the first batch to start")
            rest = [asyncio.create_task(ask(text, priority))
                    for text, priority in (("a b c d", LOW), ("e f g h", LOW), ("urgent", HIGH))]
            await asyncio.gather(first, *rest)
            assert details(mgr)["waiting"] == 0
        assert SlowBatchingModel.seen == [["first"], ["urgent"], ["a b c d"], ["e f g h"]]

    asyncio.run(scenario())


def test_the_request_that_started_the_worker_leaving_stops_only_its_own_wait():
    """The worker starts from one request but is none's: that request's client leaving while its batch runs ends its
    wait alone, and the requests behind it are still answered."""
    from models.events import ClientLeft

    async def scenario():
        SlowBatchingModel.batch_size = 1
        mgr = make_manager()
        left = asyncio.Event()

        async def ask(text, leaves=None):
            request_context.set(RequestContext(priority=HIGH, left=leaves))
            return (await mgr.run_inference("m", "slow", text))["result"]

        try:
            first = asyncio.create_task(ask("first", left))
            await until_async(lambda: SlowBatchingModel.seen, what="the first batch to start")
            rest = [asyncio.create_task(ask(text)) for text in ("second", "third")]
            left.set()  # its client goes while its batch runs
            with pytest.raises(ClientLeft):
                await first
            assert await asyncio.gather(*rest) == ["second!", "third!"]
        finally:
            del SlowBatchingModel.batch_size

    asyncio.run(scenario())


def test_models_without_predict_batch_and_the_batch_route_are_untouched():
    async def scenario():
        with registered(FakeModel, task="plain", fallback=True):
            mgr = make_manager()
            await asyncio.gather(*[mgr.run_inference("p", "plain", f"r{i}") for i in range(3)])
            assert details(mgr)["batch_size"] is None
        # POST /inference/batch's inputs already share a pass: one call, not a batch of a batch.
        BatchingModel.batch_calls.clear()
        mgr = make_manager()
        out = await mgr.run_batch("m", "t", ["a", "b"])
        assert out["results"] == ["a!", "b!"] and BatchingModel.batch_calls == {"calls": 1, "requests": 2}
        # With the wait at 0 (BATCH_WAIT_MS=0) there is no batcher at all.
        mgr = ModelManager(device="cpu", batch_wait_s=0)
        await mgr.run_inference("m", "t", "x")
        assert details(mgr)["batch_size"] is None

    asyncio.run(scenario())


def test_requests_arriving_while_the_model_is_busy_go_out_together():
    # Spaced wider than the wait, as steady traffic is: a timer would send each alone and line them up.
    async def scenario():
        mgr = ModelManager(device="cpu", batch_wait_s=0.005)
        first = asyncio.create_task(mgr.run_inference("m", "slow", "r0"))
        await asyncio.sleep(0.03)  # r0's pass is under way
        later = []
        for i in range(1, 5):
            later.append(asyncio.create_task(mgr.run_inference("m", "slow", f"r{i}")))
            await asyncio.sleep(0.015)
        results = await asyncio.gather(first, *later)
        assert [r["result"] for r in results] == [f"r{i}!" for i in range(5)]
        assert SlowBatchingModel.sizes == [1, 4]

    asyncio.run(scenario())


def test_a_request_whose_caller_left_is_not_answered():
    async def scenario():
        mgr = ModelManager(device="cpu", batch_wait_s=0.005)
        first = asyncio.create_task(mgr.run_inference("m", "slow", "r0"))
        await asyncio.sleep(0.03)
        gone = asyncio.create_task(mgr.run_inference("m", "slow", "gone"))
        stays = asyncio.create_task(mgr.run_inference("m", "slow", "stays"))
        await asyncio.sleep(0.01)
        gone.cancel()
        assert (await stays)["result"] == "stays!"
        await first
        assert gone.cancelled()
        assert SlowBatchingModel.sizes == [1, 1]

    asyncio.run(scenario())


class BlockingModel(FakeModel):
    """A pass blocks in its worker thread, as a real model's does, until the test lets it go (``go``); the class
    records the most passes that ran at once and whether the model was unloaded during one."""

    go = threading.Event()
    running = 0
    most = 0
    unloaded_mid_pass = False
    lock = threading.Lock()

    @classmethod
    def reset(cls):
        cls.go, cls.running, cls.most, cls.unloaded_mid_pass = threading.Event(), 0, 0, False

    def _pass(self):
        cls = BlockingModel
        with cls.lock:
            cls.running += 1
            cls.most = max(cls.most, cls.running)
        try:
            cls.go.wait(10)
        finally:
            with cls.lock:
                cls.running -= 1

    def predict(self, request):
        self._pass()
        return f"{request}!"

    def predict_batch(self, requests):
        self._pass()
        return [f"{r}!" for r in requests]

    def unload(self):
        super().unload()
        if BlockingModel.running:
            BlockingModel.unloaded_mid_pass = True


def test_a_request_cancelled_mid_pass_holds_the_model_until_the_pass_ends():
    """A pass in a worker thread cannot be stopped. A request cancelled during one (its task cancelled, its eval run
    stopped) keeps the model's slot and its place in the cache until the pass ends: no other pass runs beside it on a
    model that runs one at a time, and the model is not unloaded under it."""
    BlockingModel.reset()

    async def scenario():
        mgr = ModelManager(device="cpu")  # no batcher: the request takes a slot itself
        first = asyncio.create_task(mgr.run_inference("m", "block", "first"))
        await until_async(lambda: BlockingModel.running, what="the first pass to start")
        first.cancel()
        second = asyncio.create_task(mgr.run_inference("m", "block", "second"))
        unload = asyncio.create_task(mgr.unload_model("m", "block"))
        await asyncio.sleep(0.05)  # room for a second pass or the unload to go, were the slot or the model let go
        assert not first.done() and mgr.cache.entries["m:block"].inflight == 2
        BlockingModel.go.set()
        assert (await second)["result"] == "second!"
        await unload
        with pytest.raises(asyncio.CancelledError):
            await first
        assert BlockingModel.most == 1 and not BlockingModel.unloaded_mid_pass

    with registered(BlockingModel, task="block", fallback=True):
        asyncio.run(scenario())


def test_a_request_that_stops_waiting_while_its_batch_runs_holds_the_model_until_the_batch_ends():
    """The batcher's worker runs the pass, so a caller that stops waiting for its answer during it (cancelled, or its
    client gone) still holds the model until the pass ends: the model is not unloaded or evicted under its pass."""
    from models.events import ClientLeft

    BlockingModel.reset()

    async def scenario():
        mgr = ModelManager(device="cpu", batch_wait_s=0.005)
        left = asyncio.Event()

        async def ask(text, leaves=None):
            request_context.set(RequestContext(priority=HIGH, left=leaves))
            return (await mgr.run_inference("m", "block", text))["result"]

        cancelled = asyncio.create_task(ask("cancelled"))
        leaving = asyncio.create_task(ask("leaving", left))
        await until_async(lambda: BlockingModel.running, what="the batch to start")
        cancelled.cancel()
        left.set()
        unload = asyncio.create_task(mgr.unload_model("m", "block"))
        await asyncio.sleep(0.05)  # room for the unload to go, were the model let go
        assert not cancelled.done() and not leaving.done() and mgr.cache.entries["m:block"].inflight == 2
        BlockingModel.go.set()
        await unload
        with pytest.raises(asyncio.CancelledError):
            await cancelled
        with pytest.raises(ClientLeft):
            await leaving
        assert not BlockingModel.unloaded_mid_pass

    with registered(BlockingModel, task="block", fallback=True):
        asyncio.run(scenario())


async def at(priority, call):
    """``call()`` as a request of ``priority`` makes it."""
    request_context.set(RequestContext(priority=priority, skip=True))
    return await call()


def test_a_request_joining_the_batcher_hurries_its_wait_for_the_model():
    """The batcher asks for the model at the priority of the most urgent request waiting; one more urgent that joins
    while it waits moves it up, so it does not wait behind less urgent callers of the model."""
    async def scenario():
        mgr = make_manager()
        await mgr.run_inference("m", "slow", "warm")
        SlowBatchingModel.seen.clear()
        first = asyncio.create_task(at(NORMAL, lambda: mgr.run_batch("m", "slow", ["n1a", "n1b"])))
        await asyncio.sleep(0.03)  # it holds the model
        low = asyncio.create_task(at(LOW, lambda: mgr.run_inference("m", "slow", "low")))
        await asyncio.sleep(0.05)  # the batcher waits for the model, as low
        second = asyncio.create_task(at(NORMAL, lambda: mgr.run_batch("m", "slow", ["n2a", "n2b"])))
        await asyncio.sleep(0.01)
        high = asyncio.create_task(at(HIGH, lambda: mgr.run_inference("m", "slow", "high")))
        await asyncio.gather(first, low, second, high)
        return [r for batch in SlowBatchingModel.seen for r in batch]

    order = asyncio.run(scenario())
    assert order.index("high") < order.index("n2a"), order



# --------------------------------------------------------------- the line alone
class Passes:
    """A model for a line alone: ``batch_size`` items to a pass when it batches (else none: each request is a pass), a
    pass taking ``pass_s``; while ``gate`` is clear, its calls wait for it, holding their slot."""

    def __init__(self, batch_size: int | None = None, max_concurrency: int = 1, pass_s: float = 0.0):
        self.batches = batch_size is not None
        if batch_size is not None:
            self.batch_size = batch_size
        self.max_concurrency = max_concurrency
        self.pass_s = pass_s
        self.gate = asyncio.Event()
        self.gate.set()

    def items_in(self, request):
        return len(request) if isinstance(request, list) else 1

    async def run_batch(self, requests):
        items = sum(self.items_in(r) for r in requests)
        await asyncio.sleep(self.pass_s * math.ceil(items / getattr(self, "batch_size", 1)))
        await self.gate.wait()
        return requests

    async def run(self, request):
        return (await self.run_batch([request]))[0]


def together(model, requests):
    """What POST /inference/batch runs: the requests in one call."""
    return model.run_batch(requests)


async def started(line, requests, priority=LOW, grouped=False):
    """``requests`` run on ``line`` as a request of ``priority``, as a task, once it has joined the line."""
    task = asyncio.create_task(line.run(requests, together, priority, grouped))
    await asyncio.sleep(0)
    return task


def test_the_wait_is_the_passes_ahead_at_the_average_pass_shared_among_the_slots():
    async def scenario():
        model = Passes(max_concurrency=2)
        line = Line(model)
        assert line.wait_ms is None  # nothing has been timed yet
        line.avg_ms = 100.0
        assert line.wait_ms == 0  # a slot is free
        model.gate.clear()
        calls = [await started(line, ["r"]) for _ in range(5)]
        # Two running and three waiting, a pass each: five passes before the next request's turn, two at a time.
        assert line.waiting == 3 and line.wait_ms == pytest.approx(250)
        model.gate.set()
        await asyncio.gather(*calls)
        assert line.waiting == 0 and line.wait_ms == 0

    asyncio.run(scenario())


def test_a_request_going_alone_is_its_passes_to_wait_for():
    """POST /inference/batch's requests skip the batcher and wait for the model's slot: each, running or waiting, is as
    many passes as its items make, not one."""
    async def scenario():
        model = Passes(batch_size=4)
        line = Line(model, batch_wait_s=0.005)
        line.avg_ms = 100.0
        model.gate.clear()
        running = await started(line, [list("abcd"), list("efgh")])
        waiting = [await started(line, [["a", "b"]]), await started(line, [list("abcd"), list("efgh")])]
        # 8 items running (two passes); one of 2 items waiting (a pass) and one of 8 (two).
        assert line.waiting == 2 and line.wait_ms == pytest.approx(500)
        model.gate.set()
        await asyncio.gather(running, *waiting)

    asyncio.run(scenario())


def test_a_running_batch_is_one_pass_to_wait_for_not_a_pass_per_request():
    async def scenario():
        # The pass starts once all 16 have joined, the batch full: a window of 5 ms could close, on a busy machine, with
        # some still to join, which would then wait for a pass the gate holds.
        model = Passes(batch_size=16)
        line = Line(model, batch_wait_s=5)
        line.avg_ms = 100.0
        model.gate.clear()
        batch = [await started(line, [f"r{i}"], grouped=True) for i in range(16)]
        await until_async(lambda: line.waiting == 0, what="the batch of 16 to start")
        # 16 running in one pass, none waiting: the next request waits about that pass, not 16 of them.
        assert line.wait_ms == pytest.approx(100)
        model.gate.set()
        await asyncio.gather(*batch)
        assert line.wait_ms == 0

    asyncio.run(scenario())


def test_a_bulk_request_is_timed_by_its_passes():
    """A bulk request of POST /inference/batch is many passes: its time over those is what the average takes, so the
    wait a single request reads after it is a pass's, not the bulk request's whole time."""
    async def scenario():
        model = Passes(batch_size=4, pass_s=0.02)
        line = Line(model, max_wait_s=0.1)
        await line.run([list("abcd")] * 16, together)  # 64 items: 16 passes, 0.32 s
        assert line.avg_ms < 100
        model.gate.clear()
        running = await started(line, ["r"])
        # One pass ahead of it, about 20 ms: it waits, where the bulk request's 320 ms would have refused it.
        alone = await started(line, ["s"])
        assert line.waiting == 1 and not alone.done()
        model.gate.set()
        assert await asyncio.gather(running, alone) == [["r"], ["s"]]

    asyncio.run(scenario())


def test_a_request_that_would_wait_too_long_for_a_slot_is_refused_for_those_that_go_before_it():
    async def scenario():
        model = Passes()
        line = Line(model, max_wait_s=0.25)
        line.avg_ms = 100.0
        model.gate.clear()
        calls = [await started(line, [f"low{i}"]) for i in range(3)]
        # One running and two waiting: a low one more would wait three passes, 0.3 s.
        with pytest.raises(Overloaded) as refused:
            await line.run(["low"], together, LOW)
        assert int(refused.value.headers["Retry-After"]) >= 1
        # A high one goes before them: it waits for the pass running alone.
        calls.append(await started(line, ["high"], HIGH))
        assert not calls[-1].done()
        model.gate.set()
        await asyncio.gather(*calls)

    asyncio.run(scenario())


def test_a_request_joining_the_batcher_is_refused_for_the_full_batches_ahead_of_its_own():
    async def scenario():
        model = Passes(batch_size=2)
        line = Line(model, batch_wait_s=0.005, max_wait_s=0.25)
        line.avg_ms = 100.0
        model.gate.clear()
        first = await started(line, ["first"], grouped=True)
        await until_async(lambda: line.waiting == 0, what="the first batch to start")
        # The first batch running and four waiting, two full batches: a fifth would wait three passes.
        joined = [await started(line, [f"r{i}"], grouped=True) for i in range(4)]
        with pytest.raises(Overloaded):
            await line.run(["late"], together, LOW, grouped=True)
        # A high one goes before them, in the next batch.
        joined.append(await started(line, ["high"], HIGH, grouped=True))
        assert line.waiting == 5
        model.gate.set()
        await asyncio.gather(first, *joined)

    asyncio.run(scenario())


def test_a_request_going_alone_waits_for_one_of_the_batchers_batches_not_all():
    """The batcher asks for a slot a batch at a time, so one that goes alone (the batch route, a stream) waits for the
    batch running, and the next only if the batcher asked first: not for every batch its queue holds."""
    async def scenario():
        model = Passes(batch_size=2)
        line = Line(model, batch_wait_s=0.005, max_wait_s=0.55)
        line.avg_ms = 100.0
        model.gate.clear()
        first = await started(line, ["first"], grouped=True)
        await until_async(lambda: line.waiting == 0, what="the first batch to start")
        # The first batch running and ten waiting, five batches: one more joining them would wait 0.6 s, but one
        # alone waits for the running batch only, 0.1 s.
        joined = [await started(line, [f"r{i}"], grouped=True) for i in range(10)]
        assert not any(j.done() for j in joined) and line.wait_ms == pytest.approx(600)
        alone = await started(line, ["alone"])
        assert not alone.done()
        model.gate.set()
        assert await alone == ["alone"]
        await asyncio.gather(first, *joined)

    asyncio.run(scenario())
