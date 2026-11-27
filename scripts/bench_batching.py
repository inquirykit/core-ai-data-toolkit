"""
Measure a loaded model's line of requests (models/batching.py) with a fake model whose forward pass costs a fixed
time, so no torch is needed:

    .venv/bin/python scripts/bench_batching.py

- singles: many clients each sending single requests, as the /db embeds and a busy classifier get them. What
  batching buys: requests a second, and the requests' wait.
- overhead: a pass that costs nothing, so what is left is the service's own cost per request.
- bulk: 32 clients sending single requests while one sends POST /inference/batch's bulk requests (each 32 passes),
  with MODEL_WAIT_TIMEOUT 1 s, batched and with BATCH_WAIT_MS 0: how long the single ones wait, how many are refused
  (503), and the wait the dashboard showed when each was sent.
"""

import asyncio
import math
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from core.errors import Unavailable  # noqa: E402
from core.priorities import HIGH, LOW  # noqa: E402
from models import BaseModel, registry  # noqa: E402
from models.events import RequestContext, request_context  # noqa: E402
from models.manager import ModelManager  # noqa: E402

BATCH = 32  # items in a pass
PASS_MS = 5.0  # a pass's fixed cost
ITEM_MS = 0.1  # and each item's


class Fake(BaseModel):
    """A pass costs PASS_MS and ITEM_MS an item, slept in the worker thread as a real model's work would be."""

    items_field = "texts"
    batch_size = BATCH
    cost = True

    def load(self):
        pass

    def _work(self, items: int) -> None:
        if Fake.cost:
            time.sleep((math.ceil(items / BATCH) * PASS_MS + items * ITEM_MS) / 1000)

    def predict(self, request):
        self._work(len(request["texts"]))
        return len(request["texts"])

    def predict_batch(self, requests):
        self._work(sum(len(r["texts"]) for r in requests))
        return [len(r["texts"]) for r in requests]


def texts(n: int) -> dict:
    return {"texts": ["t"] * n}


async def client(mgr: ModelManager, count: int, priority: int, waits: list[float], refused: list[int],
                 call=None, shown: list[float] | None = None) -> None:
    request_context.set(RequestContext(priority=priority, skip=True))
    for _ in range(count):
        if shown is not None:
            details = mgr.get_cache_status()["model_details"]
            shown.extend(d["estimated_wait_ms"] or 0.0 for d in details.values())
        started = time.perf_counter()
        try:
            await (call(mgr) if call else mgr.run_inference("fake", "bench", texts(1)))
        except Unavailable:
            refused.append(1)
            await asyncio.sleep(0.05)
            continue
        waits.append((time.perf_counter() - started) * 1000)


def pct(values: list[float], p: int) -> float:
    return statistics.quantiles(values, n=100)[p - 1] if len(values) > 1 else (values or [0.0])[0]


async def singles() -> str:
    mgr = ModelManager(device="cpu", batch_wait_s=0.002)
    await client(mgr, 5, HIGH, [], [])  # warm
    waits: list[float] = []
    started = time.perf_counter()
    await asyncio.gather(*[client(mgr, 50, LOW, waits, []) for _ in range(64)])
    took = time.perf_counter() - started
    return (f"singles   3,200 requests from 64 clients: {len(waits) / took:,.0f}/s, "
            f"wait p50 {pct(waits, 50):.1f} ms, p95 {pct(waits, 95):.1f} ms")


async def overhead() -> str:
    Fake.cost = False
    try:
        took = []
        for wait_s in (0.002, 0):
            mgr = ModelManager(device="cpu", batch_wait_s=wait_s)
            await client(mgr, 100, HIGH, [], [])  # warm
            started = time.perf_counter()
            await asyncio.gather(*[client(mgr, 100, LOW, [], []) for _ in range(64)])
            took.append((time.perf_counter() - started) / 6400 * 1e6)
    finally:
        Fake.cost = True
    return f"overhead  a request's own cost, a pass costing nothing: {took[0]:.0f} µs batched, {took[1]:.0f} µs alone"


async def bulk(wait_s: float) -> str:
    mgr = ModelManager(device="cpu", batch_wait_s=wait_s, wait_timeout=1.0)
    await client(mgr, 5, HIGH, [], [])  # warm
    waits: list[float] = []
    refused: list[int] = []
    shown: list[float] = []

    def batch_route(mgr: ModelManager):
        return mgr.run_batch("fake", "bench", [texts(256)] * 4)  # 1,024 texts: 32 passes

    await asyncio.gather(client(mgr, 8, LOW, [], [], batch_route),
                         *[client(mgr, 20, LOW, waits, refused, shown=shown) for _ in range(32)])
    how = "batched" if wait_s else "alone  "
    return (f"bulk      {how} 640 single requests beside a bulk client: wait p50 {pct(waits, 50):.0f} ms, "
            f"p95 {pct(waits, 95):.0f} ms, {len(refused)} refused; the wait shown p50 {pct(shown, 50):.0f} ms, "
            f"p95 {pct(shown, 95):.0f} ms")


async def main() -> None:
    with registry.restored():
        registry.register(task="bench", fallback=True)(Fake)
        print(await singles())
        print(await overhead())
        print(await bulk(0.002))
        print(await bulk(0))


if __name__ == "__main__":
    asyncio.run(main())
