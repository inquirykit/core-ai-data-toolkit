"""
Schedules: a task submitted again and again, on a cron expression or every
so many seconds. ``Scheduler`` keeps them and, every POLL_S seconds (an
every() loop api/app.py starts), submits the ones that are due.

A schedule names the kind of task it submits and what that kind runs (a job's
name, for "job"). Each kind that can be scheduled declares itself once
(``Scheduler.add``): how a schedule's name and params are checked, and how its
task is submitted. The schedules live with the tasks (store.py), so any kind
can be scheduled without importing the others. A schedule's cadence is a
``Cadence``, which every body that takes one builds on, and the scheduler keeps
the newest ``keep_last`` of the tasks a schedule made that ended, the older
deleted by their kind as one ends.

Cron is the classic five fields, minute hour day-of-month month day-of-week,
each ``*``, a number, a range ``a-b``, a list ``a,b`` or a step ``*/n`` /
``a-b/n``, read in the server's local time. As in cron, when both day fields
are restricted a day matches either. When the clock goes back, a time it
shows twice runs once. A schedule never overlaps itself: a run
that comes due while the previous task from the schedule is still queued or
running is skipped.
"""

import contextlib
import logging
import math
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, ClassVar, Self
from collections.abc import Awaitable, Callable, Sequence

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.errors import NotFound, Refused, ServiceError

from core.priorities import Priority
from .runner import Retries, TaskRunner
import builtins

logger = logging.getLogger(__name__)

FIELDS: Sequence[tuple[str, int, int]] = (
    ("minute", 0, 59), ("hour", 0, 23), ("day of month", 1, 31), ("month", 1, 12), ("day of week", 0, 7),
)
MIN_INTERVAL_S = 60
# Seconds between checks for schedules that are due; cron works to the minute.
POLL_S = 15.0
# A cron run this many seconds late (the service was down) is skipped: a nightly job should not start at noon.
CRON_DEADLINE_S = 3600.0
# How far ahead next_run() looks before giving up (a schedule for the 30th of February, say).
HORIZON_DAYS = 366 * 4


def _field(text: str, name: str, low: int, high: int) -> set[int]:
    values: set[int] = set()
    for item in text.split(","):
        step = 1
        if "/" in item:
            item, step_text = item.split("/", 1)
            if not step_text.isdigit() or int(step_text) < 1:
                raise ValueError(f"{name}: bad step in {text!r}")
            step = int(step_text)
        if item == "*":
            start, end = low, high
        elif "-" in item:
            a, b = item.split("-", 1)
            if not (a.isdigit() and b.isdigit()):
                raise ValueError(f"{name}: bad range {item!r}")
            start, end = int(a), int(b)
        elif item.isdigit():
            start = end = int(item)
            if step != 1:
                end = high  # "5/15" means from 5 on, every 15
        else:
            raise ValueError(f"{name}: {item!r} is not a number, range, list or *")
        if not (low <= start <= high and low <= end <= high and start <= end):
            raise ValueError(f"{name}: {item!r} is outside {low}-{high}")
        values.update(range(start, end + 1, step))
    return values


def parse_cron(expression: str) -> list[set[int]]:
    """The five fields as sets of allowed values; ValueError with the reason when it is not cron."""
    parts = expression.split()
    if len(parts) != 5:
        raise ValueError("a cron expression has five fields: minute hour day-of-month month day-of-week")
    fields = [_field(text, name, low, high) for text, (name, low, high) in zip(parts, FIELDS)]
    if 7 in fields[4]:  # Sunday, both ways
        fields[4].discard(7)
        fields[4].add(0)
    return fields


def next_run(expression: str, after: float) -> float:
    """The first time the expression matches after ``after`` (Unix seconds), to the minute, in local time."""
    minutes, hours, days, months, weekdays = parse_cron(expression)
    any_day = days == set(range(1, 32))
    any_weekday = weekdays == set(range(0, 7))
    start = datetime.fromtimestamp(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
    day = start.replace(hour=0, minute=0)
    for _ in range(HORIZON_DAYS):
        if day.month in months:
            # cron's weekday has Sunday as 0; Python's Monday as 0.
            weekday = (day.weekday() + 1) % 7
            day_ok, weekday_ok = day.day in days, weekday in weekdays
            matches = (day_ok or weekday_ok) if not (any_day or any_weekday) else (day_ok and weekday_ok)
            if matches:
                for hour in sorted(hours):
                    for minute in sorted(minutes):
                        candidate = day.replace(hour=hour, minute=minute)
                        # The timestamp too: in the hour the clock goes back, the first 01:15 is after the second 01:10.
                        if candidate >= start and candidate.timestamp() > after:
                            return candidate.timestamp()
        day += timedelta(days=1)
    raise ValueError("the expression never matches")


class Cadence(BaseModel):
    """When a schedule runs: on a cron expression (five fields that match some time) or every ``interval_s`` seconds
    (whole, at least MIN_INTERVAL_S), exactly one of them. It is checked as a body is read, so a bad one is a 422
    wherever it is given. The bodies that take one build on it (ScheduleSpec, a workflow's trigger, the eval and
    backup schedules' bodies), so its two fields stay flat in each."""

    # Whether neither may be given, for a body where neither means no schedule (the backups').
    OPTIONAL: ClassVar[bool] = False

    cron: str | None = Field(None, max_length=120, description="minute hour day-of-month month day-of-week, server "
                                                              "local time; or interval_s")
    interval_s: int | None = Field(None, ge=MIN_INTERVAL_S, description="Seconds between runs, at least 60; or cron")

    @field_validator("cron")
    @classmethod
    def _blank_is_none(cls, cron: str | None) -> str | None:
        return cron or None

    @model_validator(mode="after")
    def _exactly_one(self) -> Self:
        if self.cron and self.interval_s is not None:
            raise ValueError("give cron or interval_s, not both")
        if self.cron:
            next_run(self.cron, time.time())  # parses it, and finds that it matches
        elif self.interval_s is None and not self.OPTIONAL:
            raise ValueError("give cron or interval_s")
        return self

    @classmethod
    def kept(cls, schedule: dict[str, Any]) -> "Cadence":
        """A kept schedule's cadence, as it was checked when it was kept."""
        return cls.model_construct(cron=schedule["cron"], interval_s=schedule["interval_s"])

    def next(self, after: float) -> float:
        """Its first time after ``after`` (Unix seconds); ValueError for a cron expression that no longer matches."""
        return next_run(self.cron, after) if self.cron else after + self.interval_s

    def following(self, due: float, now: float) -> float:
        """The run after one that came due at ``due`` and was handled at ``now``. Cron's is its next time after now. An
        interval's stays on its own grid, ``due`` plus whole intervals, the first after now: counted from now, each run
        would start as late as the tick that found it (up to POLL_S) and the schedule would drift; runs missed while
        the service was down are not made one by one."""
        if self.cron:
            return next_run(self.cron, now)
        return due + (math.floor((now - due) / self.interval_s) + 1) * self.interval_s

    def describe(self) -> str:
        """In a few words: "cron 0 3 * * *", "every 2h"."""
        if self.cron:
            return f"cron {self.cron}"
        for unit, size in (("d", 86400), ("h", 3600), ("min", 60)):
            if self.interval_s % size == 0:
                return f"every {int(self.interval_s // size)}{unit}"
        return f"every {int(self.interval_s)}s"


# How many of the tasks a schedule made that ended it keeps, unless it says: an hourly job would leave 8,760 a year.
KEEP_LAST = 100


class ScheduleSpec(Retries, Cadence):
    """A schedule as it is given: what it submits (``job``, the name its kind knows it by, with its ``params``), its
    cadence, and the priority, webhook, retries and timeout of what it submits. Its kind says the rest
    (Schedulable.check)."""

    model_config = ConfigDict(extra="forbid")

    name: str = Field("", max_length=240, description="Shown in the dashboard; what it runs when empty")
    job: str = Field(..., min_length=1, max_length=128, description="What it runs: a job's name, for a job")
    params: dict[str, Any] = Field(default_factory=dict)
    enabled: bool = True
    webhook_url: str | None = Field(None, max_length=2000, description="POSTed to when what it submits finishes; a public address, "
                                                                       "unless WEBHOOK_ALLOW_PRIVATE")
    priority: Priority = Field("normal", description="The priority of what it submits")
    keep_last: int | None = Field(KEEP_LAST, ge=1, le=100_000,
                                     description="The latest of the tasks it made that ended are kept, the older "
                                                 "deleted as one ends (a job with its files, but one that trained a "
                                                 "model); null keeps every one")


@dataclass(frozen=True)
class Schedulable:
    """A kind of task that can be scheduled.

    ``check(name, params)`` gives back the name and params a schedule keeps, checked (a ValueError, or a Refused,
    for what is wrong). ``submit(name, params, **fields)`` queues the task and returns its row, or None when there is
    nothing to do this time (a workflow's new rows, when none came); ``fields`` are the
    schedule's ``schedule_id``, ``webhook_url``, ``priority``, ``retries``, ``retry_delay_s`` and ``timeout_s``.
    ``delete(task)`` deletes an ended task a schedule made, with what it made, once the schedule's ``keep_last`` keeps
    it no longer (NotFound when it is gone already). A kind without one keeps every one, and its schedules no
    ``keep_last``.
    """

    kind: str
    check: Callable[[str, dict[str, Any]], tuple[str, dict[str, Any]]]
    submit: Callable[..., Awaitable[dict[str, Any] | None]]
    delete: Callable[[dict[str, Any]], Awaitable[Any]] | None = None


class Scheduler:
    """The schedules in the task store. A due one is submitted by its kind's ``Schedulable``; when a task one
    submitted ends, the schedule's ended tasks past its newest ``keep_last`` are deleted by the kind."""

    def __init__(self, tasks: TaskRunner):
        self.store = tasks.store
        tasks.schedule_ended = self._ended
        self.kinds: dict[str, Schedulable] = {}

    def add(self, schedulable: Schedulable) -> None:
        self.kinds[schedulable.kind] = schedulable

    def check(self, kind: str, spec: ScheduleSpec) -> dict[str, Any]:
        """A schedule's fields as kept, checked as its spec's fields cannot be alone: its kind, and what it runs and
        the params (by the kind). Refused for any of it that is wrong."""
        if kind not in self.kinds:
            raise Refused(f"Tasks of kind {kind!r} cannot be scheduled here")
        schedulable = self.kinds[kind]
        try:
            name, params = schedulable.check(spec.job, spec.params)
        except ValueError as e:  # the params' ValidationError
            raise Refused(str(e)) from e
        # The tasks it submits wait among the others of their kind by its priority (runner.py).
        return {**spec.model_dump(), "name": spec.name.strip() or name, "kind": kind, "job": name, "params": params,
                "keep_last": spec.keep_last if schedulable.delete is not None else None,
                "webhook_url": (spec.webhook_url or "").strip() or None}

    async def _with_status(self, row: dict[str, Any]) -> dict[str, Any]:
        last = await self.store.get(row["last_task_id"]) if row.get("last_task_id") else None
        return {**row, "last_status": last["status"] if last else None}

    @staticmethod
    def _next(fields: dict[str, Any], now: float) -> float | None:
        return Cadence.kept(fields).next(now) if fields["enabled"] else None

    async def list(self, kind: str | None = None) -> list[dict[str, Any]]:
        """Every schedule, or those of ``kind``."""
        return [await self._with_status(row) for row in await self.store.schedules()
                if kind is None or row["kind"] == kind]

    async def get(self, id: str, kind: str | None = None) -> dict[str, Any]:
        """The schedule; NotFound for none, or, with ``kind``, for one of another kind."""
        row = await self.store.schedule(id)
        if row is None or (kind is not None and row["kind"] != kind):
            raise NotFound("No such schedule")
        return await self._with_status(row)

    async def create(self, spec: ScheduleSpec, kind: str = "job") -> dict[str, Any]:
        """A new schedule of ``kind``, checked (``check``)."""
        fields = self.check(kind, spec)
        now = time.time()
        row = {**fields, "id": uuid.uuid4().hex[:12], "created": now, "updated": now, "next_run": self._next(fields, now),
               "last_run": None, "last_task_id": None}
        logger.info("Schedule %s (%s): %s", row["id"], row["name"], Cadence.kept(row).describe())
        return await self._with_status(await self.store.put_schedule(row))

    async def update(self, id: str, spec: ScheduleSpec) -> dict[str, Any]:
        """Replace a schedule's fields with ``spec``'s, its kind kept. Its next run stays as planned unless its cadence
        changed or it was switched on or off, when it is worked out from now: else each save would push it a whole
        period out."""
        current = await self.get(id)
        fields = self.check(current["kind"], spec)
        now = time.time()
        changes = {**fields, "updated": now}
        # Its run as a tick marks it (next_run, last_run, last_task_id) is the tick's to write, unless the cadence moved.
        if not all(fields[k] == current[k] for k in ("cron", "interval_s", "enabled")) or current["next_run"] is None:
            changes["next_run"] = self._next(fields, now)
        row = await self.store.change_schedule(id, changes)
        if row is None:
            raise NotFound("No such schedule")
        return await self._with_status(row)

    async def delete(self, id: str) -> None:
        await self.get(id)
        await self.store.delete_schedule(id)

    async def keep(self, kind: str, job: str, spec: ScheduleSpec | None) -> dict[str, Any] | None:
        """The one schedule of ``kind`` that submits ``job`` (a workflow's trigger, the backups' cadence): made,
        changed to ``spec``, or deleted when it is None. The schedule, or None."""
        current = next((r for r in await self.store.schedules() if r["kind"] == kind and r["job"] == job), None)
        if spec is None:
            if current is not None:
                await self.store.delete_schedule(current["id"])
            return None
        if current is not None:
            return await self.update(current["id"], spec)
        return await self.create(spec, kind)

    async def run(self, id: str) -> dict[str, Any]:
        """Submit the schedule's task now, whatever its cadence; the next run stays as planned. Refused when its kind
        cannot be scheduled here (no kind of that name is declared)."""
        row = await self.get(id)
        if row["kind"] not in self.kinds:
            raise Refused(f"Tasks of kind {row['kind']!r} cannot be scheduled here")
        task = await self._submit(row)
        if task is None:
            raise Refused("Nothing to run now (no new rows for a workflow that reads only new ones)")
        await self.store.change_schedule(id, {"last_run": time.time(), "last_task_id": task["id"]})
        return task

    async def _ended(self, task: dict[str, Any]) -> None:
        """A task a schedule submitted ended (the task runner says): the schedule's ended tasks but its newest
        ``keep_last`` go, each as its kind deletes it. Those of a schedule that is gone, keeps every one, or is of a
        kind that cannot delete them stay."""
        schedule = await self.store.schedule(task["schedule_id"])
        schedulable = self.kinds.get(schedule["kind"]) if schedule is not None else None
        if schedulable is None or schedulable.delete is None or not schedule.get("keep_last"):
            return
        for old in await self.store.ended_for_schedule(schedule["id"], schedule["keep_last"]):
            with contextlib.suppress(NotFound):  # another of its tasks, ending at the same time, deleted it
                await schedulable.delete(old)

    def _submit(self, row: dict[str, Any]) -> Awaitable[dict[str, Any] | None]:
        """Submit the schedule's task, with its priority, webhook and retries."""
        return self.kinds[row["kind"]].submit(
            row["job"], row["params"], schedule_id=row["id"], webhook_url=row["webhook_url"], priority=row["priority"],
            retries=row["retries"], retry_delay_s=row["retry_delay_s"], timeout_s=row["timeout_s"])

    async def tick(self, now: float | None = None) -> builtins.list[dict[str, Any]]:
        """Submit every schedule that is due; returns the tasks submitted. A run missed while the service was down
        is made once; a schedule whose previous task is still going, or a cron run more than CRON_DEADLINE_S late,
        is skipped until its next time. One whose kind cannot be scheduled here (none of that name is declared) is left
        as it is."""
        now = time.time() if now is None else now
        submitted = []
        for row in await self.store.due_schedules(now):
            if row["kind"] not in self.kinds:
                continue
            try:
                next_run = Cadence.kept(row).following(row["next_run"], now)
            except ValueError as e:
                logger.warning("Schedule %s (%s) has no next run: %s", row["id"], row["name"], e)
                await self.store.mark_schedule_run(row["id"], now, None, None)
                continue
            task, late = None, now - row["next_run"]
            if row["cron"] and late > CRON_DEADLINE_S:
                logger.info("Schedule %s (%s): its run is %.0f minutes late, skipped until the next", row["id"],
                            row["name"], late / 60)
            elif await self.store.active_for_schedule(row["id"]):
                logger.info("Schedule %s (%s): its previous task is still going, skipped", row["id"], row["name"])
            else:
                try:
                    task = await self._submit(row)
                    if task is not None:
                        submitted.append(task)
                except Exception as e:  # whatever it is, this schedule's alone: the ones due after it still run
                    # A refusal (a workflow gone, a model no longer allowed) says why in a line; anything else is a bug.
                    logger.warning("Schedule %s (%s) could not submit its task: %s", row["id"], row["name"], e,
                                   exc_info=not isinstance(e, (ValueError, ServiceError)))
            await self.store.mark_schedule_run(row["id"], now, task and task["id"], next_run)
        return submitted
