"""
What an alert rule may watch: one entry of ``MEASURES`` each, a number read
from the request log, the task queue or the host.

A measure says what it reads, its unit, which of a rule's filters it takes
(``model_id``, ``task`` and ``min_requests`` for the requests', ``kind`` for
the tasks'), which it cannot do without, and whether it looks back over the
rule's window. Its
``read`` answers the number now, None when there is nothing to judge (no
requests in the window to take a percentile of), or raises when it cannot be
read (the request log is off). So a new measure is one entry here, and the
rules, the routes and the page take it as they are.

The sources are handed in (``Sources``): the request log's window reader,
which create_app() takes from the monitoring store (None with monitoring off),
since a domain package does not import another, and how many days it keeps;
the task runner; and DATA_DIR.
"""

import asyncio
import math
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from collections.abc import Awaitable, Callable

from core.errors import Refused, Unavailable
from tasks.runner import FAILED, QUEUED, SUCCEEDED, TaskRunner

# What the request log answers for a window (monitoring/store.py, window): requests, errors, p95_ms.
RequestWindow = Callable[[float, float, str | None, str | None], Awaitable[dict[str, Any]]]


@dataclass(frozen=True)
class Sources:
    """Where the measures read from."""

    tasks: TaskRunner
    data_dir: Path
    requests: RequestWindow | None = None
    # How many days back the request log keeps (MONITORING_RETENTION_DAYS): a window must fit in them.
    requests_days: float = math.inf


@dataclass(frozen=True)
class Measure:
    label: str
    unit: str
    description: str
    read: Callable[[Sources, Any, float], Awaitable[float | None]]
    # The rule's filters it takes, and those it needs.
    takes: tuple[str, ...] = ()
    needs: tuple[str, ...] = ()
    # Whether it looks back over the rule's window_s, and whether it reads the request log.
    windowed: bool = False
    reads_requests: bool = False


def check_window(sources: Sources, rule: Any) -> None:
    """Refused when the rule's window reaches back past what the request log keeps: it would read less than it says.
    Checked when a rule is saved and at each read, since the retention may have been lowered since."""
    days = sources.requests_days
    if rule.window_s > days * 86400:
        raise Refused(f"A window of {rule.window_s:g} s is longer than the request log keeps "
                      f"(MONITORING_RETENTION_DAYS={days:g}, {days * 86400:g} s): it would read less than it says")


async def _requests(sources: Sources, rule: Any, now: float) -> dict[str, Any]:
    if sources.requests is None:
        raise Unavailable("The request log is off (MONITORING_RETENTION_DAYS=0)")
    check_window(sources, rule)
    return await sources.requests(now - rule.window_s, now, rule.model_id, rule.task)


def _enough(seen: dict[str, Any], rule: Any) -> bool:
    """Whether the window has the requests a rate or a percentile needs: one, or the rule's min_requests."""
    return seen["requests"] >= (rule.min_requests or 1)


async def _error_rate(sources: Sources, rule: Any, now: float) -> float | None:
    seen = await _requests(sources, rule, now)
    return 100 * seen["errors"] / seen["requests"] if _enough(seen, rule) else None


async def _p95(sources: Sources, rule: Any, now: float) -> float | None:
    seen = await _requests(sources, rule, now)
    return seen["p95_ms"] if _enough(seen, rule) else None


async def _count(sources: Sources, rule: Any, now: float) -> float | None:
    return (await _requests(sources, rule, now))["requests"]


async def _failed(sources: Sources, rule: Any, now: float) -> float | None:
    return sum((await sources.tasks.tally([FAILED], rule.kind, finished_since=now - rule.window_s)).values())


async def _queued(sources: Sources, rule: Any, now: float) -> float | None:
    return sum((await sources.tasks.tally([QUEUED], rule.kind)).values())


async def _since_ok(sources: Sources, rule: Any, now: float) -> float | None:
    # Never: endlessly long ago, so "more than 25 hours" fires before the first backup ever made.
    at = await sources.tasks.last_finished(rule.kind, SUCCEEDED)
    return (now - at) / 3600 if at is not None else math.inf


async def _disk_free(sources: Sources, rule: Any, now: float) -> float | None:
    # A system call, which a stalled disk can hold: on a thread, not the event loop.
    return (await asyncio.to_thread(shutil.disk_usage, sources.data_dir)).free / 1e9


REQUESTS = ("model_id", "task")
# A rate or a percentile of a few requests says little: one failed of one is 100 %.
SAMPLED = (*REQUESTS, "min_requests")
MEASURES: dict[str, Measure] = {
    "error_rate": Measure("Error rate", "%", "Requests that failed on the service's side, of all in the window",
                          _error_rate, takes=SAMPLED, windowed=True, reads_requests=True),
    "p95_ms": Measure("Latency p95", "ms", "The 95th percentile of the requests' durations in the window",
                      _p95, takes=SAMPLED, windowed=True, reads_requests=True),
    "requests": Measure("Requests", "requests", "How many requests came in the window (below a floor: traffic stopped)",
                        _count, takes=REQUESTS, windowed=True, reads_requests=True),
    "tasks_failed": Measure("Tasks failed", "tasks", "Background tasks (of one kind, or any) that failed in the window",
                            _failed, takes=("kind",), windowed=True),
    "tasks_queued": Measure("Tasks queued", "tasks", "Background tasks (of one kind, or any) waiting now",
                            _queued, takes=("kind",)),
    "hours_since_ok": Measure("Hours since it last succeeded", "h",
                              "Since a task of the kind last ended well: a backup's age, a schedule's last run",
                              _since_ok, takes=("kind",), needs=("kind",)),
    "disk_free_gb": Measure("Free disk", "GB", "Free space on the disk of the service's data folder", _disk_free),
}
