"""
RunExecutor: runs a model over a dataset, and judges runs.

A run is a kind of task (tasks/runner.py), one at a time. Each example goes
through the model manager like any request, so the model loads, is cached and
evicted as usual, at the task's priority, but with tracing off: the outputs are
the run's items, not traces.

Examples go a page (RUN_PAGE) at a time, as many at once as the model gets
through best (ModelManager.width): a full batch for one that answers several in
one pass (models/batching.py); as many as a model server runs at once; one at a
time for a model that answers one at a time, so a live request waits behind one
of the run's, not a page of them. Each example still has its own answer, error
and timing, and a page's are recorded in one transaction. The store walks the
dataset (EvalStore.every_example), so an example deleted meanwhile does not
make the run skip another, and counts what the run answered from its items.

A request the service refuses for want of room or for a model that did not
load (errors.Unavailable), or for a model no longer allowed (errors.Forbidden),
is no answer: the run stops there, failed, and resumes like one. A busy model
is worth waiting for: such a run is tried again later (tasks/runner.py's
ON_BUSY), as a workflow's is, or at once by a resume, and goes on from what it
answered; nothing else that fails a run is.

A run's status, when it started and ended, and why it failed are those of its
newest task: the run's row keeps only what it is and its total. A run resumes
where it stopped: the examples it has items for are skipped. One the service
stopped under resumes by itself, as far as the task queue allows
(tasks/store.py's MAX_RESUMES). After that, and for a failed or cancelled one, POST
/admin/runs/{id}/resume submits a new task.

A run of a dataset that holds some examples out for testing (its
``test_share``, evals/store.py) answers its test side by default, or its train
side, or every example (``split``), as the dataset split them when the run
was made: the run keeps that share, so one resumed after the share changed
answers the same side. A side, or a dataset, with no examples fails the run.

A schedule (tasks/schedule.py) makes a new run of a dataset on a cron
expression or every so many seconds, from a template (``RunTemplate``): the
model, its task and params, the split, and the threshold each run is checked
against.

Judging a run is a task too, of the "judge" kind (two at a time); judge.py
does the work, imported only then. The judge is a model ID, asked through this service's own /v1.
It judges a chunk of items at a time (JUDGE_CHUNK), each chunk's scores
written in place of those items' earlier ones: a judging that fails or is
cancelled keeps what it judged, the items it did not get to keep their earlier
scores, and the run says it stopped short (``judge_error``, ``judge_stopped``). One the service
stopped under goes on, skipping the items it scored itself.

What a run is now is one thing, computed from its row, its newest run task
and its newest judge task (``state``): its status (its run task's, so a run
being judged has succeeded), what is happening to it while more will
(``activity``: queued, running or being judged, and how far), and why its last
judging failed (``judge_error``). It reads the tasks, so it holds across a
restart.
"""

import asyncio
import importlib
import logging
import time
import uuid
from typing import Any, Literal
from collections.abc import Callable

import httpx
from pydantic import ConfigDict, Field

from core.bodies import NoExtra
from core.errors import Forbidden, Refused, Unavailable
from models import ModelManager
from tasks.runner import (CANCELLED, FAILED, FINISHED, ON_BUSY, QUEUED, RUNNING, Kind, TaskCancelled, TaskFailed,
                          TaskRunner)
from tasks.schedule import Schedulable, ScheduleSpec, Scheduler

from . import scoring
from .scoring import Judge, Threshold
from .store import SPLITS, EvalStore

logger = logging.getLogger(__name__)


def _by_item(scores: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Scores grouped by the item they score."""
    out: dict[str, list[dict[str, Any]]] = {}
    for s in scores:
        out.setdefault(s["item_id"], []).append(s)
    return out


def state(run: dict[str, Any], task: dict[str, Any] | None, judge: dict[str, Any] | None) -> dict[str, Any]:
    """The run as it is now, from its row, its newest run task and its newest judge task:

    - ``status``, ``started``, ``finished`` and ``error`` are its run task's. One with no task (the service stopped
      between making it and queueing it) is cancelled, so it can be resumed;
    - ``activity`` is what is happening to it while more will, and only then: queued or running, with how far it got;
      else being judged, with how far (every item it answered is judged);
    - ``judge_error`` is why its last judging failed, and ``judge_stopped`` how far its last judging got when a cancel
      stopped it short (one that failed says that in its error): the other items keep their earlier scores. Each
      until it is judged again."""
    times = {k: task[k] for k in ("status", "started", "finished", "error")} if task else \
        {"status": "cancelled", "started": None, "finished": None, "error": None}
    activity = None
    if times["status"] in (QUEUED, RUNNING):
        activity = {"kind": times["status"], "done": run["done"], "total": run["total"]}
    elif judge is not None and judge["status"] not in FINISHED:
        activity = {"kind": "judging", "done": round((judge["progress"] or 0) * run["done"]), "total": run["done"]}
    judge_error = judge_stopped = None
    if judge is not None and judge["status"] in (FAILED, CANCELLED):
        # What _judge keeps on its task; a state of another shape says nothing.
        judged = judge.get("state") if isinstance(judge.get("state"), dict) else {}
        n, of = judged.get("judged"), judged.get("of")
        if isinstance(n, int) and isinstance(of, int) and n < of:
            judge_stopped = f"judged {n} of {of} items; the others keep their earlier scores"
        if judge["status"] == FAILED:
            judge_error = f"{judge['error']} ({judge_stopped})" if judge_stopped else judge["error"]
            judge_stopped = None
    return {**run, **times, "activity": activity, "judge_error": judge_error, "judge_stopped": judge_stopped}

# Items a judging asks the judge about before it writes their scores, what a stop or a failure can lose: this many, or
# four times as many as it asks at once, so the judge is kept busy.
JUDGE_CHUNK = 32
# Examples a run sends in one go, at most: a full batch for a model that answers several in one pass (batch_size 32).
RUN_PAGE = 32
# Which of a dataset's examples a run answers, when the dataset has a split: one side's, or every one.
RUN_SPLITS = ("test", "train", "all")


class RunTemplate(NoExtra):
    """What a schedule's runs of a dataset are made from."""

    model_config = ConfigDict(protected_namespaces=())

    model_id: str = Field(..., min_length=1, max_length=256)
    task: str | None = Field(None, max_length=64, description="Unset: each example's own task, else text-generation")
    params: dict[str, Any] = Field(default_factory=dict, description="Added to every example's input")
    name: str = Field("", max_length=120, description="Each run's; unset: the model ID")
    threshold: Threshold | None = None
    split: Literal[RUN_SPLITS] = Field(  # type: ignore[valid-type]
        "test", description="Of a dataset that holds examples out for testing (test_share), the examples it answers: "
                            "the test side, the train side or all; a dataset without a split: every one")


class RunExecutor:
    def __init__(self, store: EvalStore, manager: ModelManager, tasks: TaskRunner, scheduler: Scheduler):
        self.store = store
        self.manager = manager
        self.tasks = tasks
        self.scheduler = scheduler
        scheduler.add(Schedulable("run", check=lambda name, params: (name, RunTemplate(**params).model_dump()),
                                  submit=self._scheduled, delete=self._let_go))
        # A cancel stops a page's requests, or the scoring, under way (their work goes through TaskRunner.stoppable).
        # The webhooks hear of a run that ended as it ended (run.finished), at its own webhook_url too.
        # A run's requests are the eval's, at its task's priority, and leave no traces (models/events.py).
        tasks.add(Kind("run", run=self._run, event="run.finished", about=self._as_ended, on_interrupt="resume",
                       source="eval"))
        # A judging the service stopped under goes on from the items it scored.
        tasks.add(Kind("judge", run=self._judge_task, concurrency=2, on_interrupt="resume"))
        # Held by whatever looks at a run's tasks and then queues one (making a run, a schedule's run, a resume, a
        # judge), and by a delete as it takes a run's row away, or a dataset's with its runs': so however many come at
        # once, a run has one task of each kind waiting or running, a new run's row is never seen without its task,
        # and none is queued, or made, for a run, or a dataset, being deleted.
        self._queueing = asyncio.Lock()
        # Makes the HTTP client that reaches this service's own /v1 in-process, which the judge is asked through
        # (api/app.py); given the judge's priority, which its requests carry (X-Priority).
        self.local_client: Callable[[str], httpx.AsyncClient] | None = None

    # ------------------------------------------------------------- the runs
    async def run(self, run_id: str) -> dict[str, Any]:
        """The run as it is now (``state``). Its tasks are read before its row: a task writes the row before it ends,
        so a run that shows as ended has what its end wrote (its counts, its verdict), which a row read first could
        lack as the task ended between the two."""
        tasks, judges = await self.tasks.latest_of("run", [run_id]), await self.tasks.latest_of("judge", [run_id])
        return state(await self.store.run(run_id), tasks.get(run_id), judges.get(run_id))

    async def create(self, dataset_id: str, template: RunTemplate, webhook_url: str | None = None,
                     priority: str = "normal") -> dict[str, Any]:
        """A new run of the dataset from ``template``, queued: it starts when the runs before it have finished. With a
        threshold, it is scored by its metric when it ends, and says whether it passed."""
        async with self._queueing:
            run = await self.store.create_run(dataset_id, template.model_dump(), webhook_url)
            await self.submit(run["id"], priority)
        return await self.run(run["id"])

    async def delete_dataset(self, dataset_id: str) -> None:
        """The dataset with its examples, runs, scores and schedules; a run of it under way, or being judged, is
        stopped first. A run made meanwhile goes with the dataset's rows, which go while nothing can make another,
        and then its tasks: nothing is left of a run that is gone."""
        for schedule in await self.schedules(dataset_id):
            await self.scheduler.delete(schedule["id"])
        for run in await self.store.runs(dataset_id):
            await self.delete(run["id"])
        async with self._queueing:
            made = [run["id"] for run in await self.store.runs(dataset_id)]
            await self.store.delete_dataset(dataset_id)
        for run_id in made:
            await self.cancel(run_id)
            for kind in ("judge", "run"):
                await self.tasks.delete_of(kind, run_id)

    # ------------------------------------------------------------ schedules
    async def schedules(self, dataset_id: str | None = None) -> list[dict[str, Any]]:
        """The schedules of runs (of one dataset), as tasks/schedule.py keeps them: ``job`` is the dataset's id,
        ``params`` the template."""
        return [s for s in await self.scheduler.list(kind="run") if dataset_id is None or s["job"] == dataset_id]

    async def schedule(self, dataset_id: str, template: RunTemplate, cron: str | None, interval_s: float | None,
                       webhook_url: str | None, priority: str, keep_last: int | None) -> dict[str, Any]:
        """Make a run of the dataset from ``template`` on ``cron`` or every ``interval_s`` seconds, keeping the newest
        ``keep_last`` of the runs it makes (None: every one); NotFound for no such dataset."""
        await self.store.dataset(dataset_id)
        spec = ScheduleSpec(job=dataset_id, name=(template.name or template.model_id)[:240], params=template.model_dump(),
                            cron=cron, interval_s=interval_s, webhook_url=webhook_url, priority=priority,
                            keep_last=keep_last)
        return await self.scheduler.create(spec, "run")

    async def unschedule(self, schedule_id: str) -> None:
        """Delete a schedule of runs; NotFound for none (or a schedule of something else)."""
        await self.scheduler.get(schedule_id, kind="run")
        await self.scheduler.delete(schedule_id)

    async def _scheduled(self, name: str, params: dict[str, Any], **fields: Any) -> dict[str, Any]:
        """A schedule's run (tasks/schedule.py): a new run of the dataset ``name`` from the template ``params``,
        queued; the new run's task. A dataset gone, or a model no longer allowed, raises before any run is made, and
        the scheduler logs it and skips this time."""
        template = RunTemplate(**params)
        self.manager.check_allowed(template.model_id)
        schedule_id = fields["schedule_id"]
        async with self._queueing:
            run = await self.store.create_run(name, template.model_dump(), fields.get("webhook_url"), schedule_id)
            return await self.submit(run["id"], fields.get("priority") or "normal", schedule_id)

    async def _let_go(self, task: dict[str, Any]) -> None:
        """A run its schedule keeps no longer (its ``keep_last``, counted by the runs' tasks that ended): deleted with
        its items, scores and tasks."""
        await self.delete(task["ref"])

    async def detail(self, run_id: str) -> dict[str, Any]:
        """The run as it is now, a summary per metric, and for a run whose outputs are labels the classification
        report, for one whose outputs are entities the entity report: each counted by the database, so no item is read
        into Python however many there are. Its items come a page at a time (``items``)."""
        return {**await self.run(run_id), **await self._report(run_id)}

    async def _report(self, run_id: str) -> dict[str, Any]:
        return {"summary": scoring.summarize(await self.store.score_counts(run_id)),
                "classification": scoring.classification_report(await self.store.label_pairs(run_id)),
                "entities": scoring.entity_report(*await self.store.entity_counts(run_id))}

    async def items(self, run_id: str, limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the run's items, in the examples' order, each with its example's input and reference and its
        scores; and the next page's cursor."""
        page, after = await self.store.item_page(run_id, limit, cursor)
        by_item = _by_item(await self.store.scores(run_id, [i["id"] for i in page]))
        return [{**i, "scores": by_item.get(i["id"], [])} for i in page], after

    async def compare(self, run_a: str, run_b: str, limit: int, cursor: str | None) -> dict[str, Any]:
        """Two runs of one dataset side by side, a page of ``run_a``'s items at a time (as ``items``), each beside
        ``run_b``'s of its example, with each run's summary and reports; Refused for runs of different datasets."""
        a, b = await self.run(run_a), await self.run(run_b)
        if a["dataset_id"] != b["dataset_id"]:
            raise Refused("The runs must be of the same dataset")
        items_a, after = await self.store.item_page(run_a, limit, cursor)
        items_b = await self.store.items(run_b, examples=[i["example_id"] for i in items_a]) if items_a else []
        sa = _by_item(await self.store.scores(run_a, [i["id"] for i in items_a]))
        sb = _by_item(await self.store.scores(run_b, [i["id"] for i in items_b]))

        def side(item: dict[str, Any], scores: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
            return {**{k: item.get(k) for k in ("id", "output", "status", "error", "duration_ms")},
                    "scores": scores.get(item["id"], [])}

        other = {i["example_id"]: i for i in items_b}
        rows = [{"example_id": ia["example_id"], "input": ia["input"], "reference": ia["reference"],
                 "a": side(ia, sa), "b": None if (ib := other.get(ia["example_id"])) is None else side(ib, sb)}
                for ia in items_a]
        return {"a": {**a, **await self._report(run_a)}, "b": {**b, **await self._report(run_b)}, "rows": rows,
                "next": after}

    async def score(self, run_id: str, metrics: list[str]) -> dict[str, dict[str, Any]]:
        """Score the run's items with ``metrics``, which need no model, replacing their earlier scores; the summary
        of all its scores. The items are read a page at a time, and scored off the event loop: a word error rate over
        long transcripts takes seconds."""
        rows: dict[str, list[dict[str, Any]]] = {metric: [] for metric in metrics}  # a metric named twice is one
        async for items in self.store.every_item(run_id):
            for metric in rows:
                rows[metric] += await asyncio.to_thread(scoring.score_metric, items, scoring.METRICS[metric][1])
        for metric in rows:
            await self.store.replace_scores(run_id, metric, rows[metric])
        return scoring.summarize(await self.store.score_counts(run_id))

    async def page(self, dataset_id: str | None, limit: int, cursor: str | None
                   ) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the runs (EvalStore.run_page), each as it is now (``state``)."""
        rows, after = await self.store.run_page(dataset_id, limit, cursor)
        return await self.with_status(rows), after

    async def with_status(self, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Each run as it is now (``state``), from its newest run task and its newest judge task."""
        ids = [run["id"] for run in runs]
        tasks, judges = await self.tasks.latest_of("run", ids), await self.tasks.latest_of("judge", ids)
        return [state(run, tasks.get(run["id"]), judges.get(run["id"])) for run in runs]

    async def submit(self, run_id: str, priority: str = "normal", schedule_id: str | None = None) -> dict[str, Any]:
        """Queue a run: a new task of it, which goes on from what it answered; the task's row."""
        run = await self.store.run(run_id)
        return await self.tasks.submit("run", ref=run_id, priority=priority, model_id=run.get("model_id"),
                                       webhook_url=run.get("webhook_url"), schedule_id=schedule_id, **ON_BUSY)

    async def resume(self, run_id: str) -> dict[str, Any]:
        """Queue a failed or cancelled run again, at its priority, or start one queued for a retry (a busy model
        stopped it: its task keeps that error) as soon as there is room, which one brought forward already is;
        Refused otherwise. One resume at a time looks at the run's task, so however many come at once, the run has
        one task waiting or running."""
        async with self._queueing:
            run = await self.run(run_id)
            task = await self.tasks.find("run", run_id) if run["status"] == QUEUED else None
            if task is not None and task["error"]:
                if task["not_before"] is not None:
                    await self.tasks.due_now(task["id"])
                return await self.run(run_id)
            if run["status"] not in ("failed", "cancelled"):
                raise Refused(f"Only a failed or cancelled run resumes; this one is {run['status']}")
            await self.submit(run_id, await self.priority(run_id))
        return await self.run(run_id)

    async def priority(self, run_id: str) -> str:
        """The priority the run was last queued with ("normal" if never)."""
        task = await self.tasks.find("run", run_id)
        return task["priority"] if task is not None else "normal"

    async def cancel(self, run_id: str) -> None:
        """Cancel the run's judging and the run itself, where queued or running (waiting for them to stop)."""
        for kind in ("judge", "run"):
            await self.tasks.cancel_of(kind, run_id)

    async def delete(self, run_id: str) -> None:
        """Delete the run with its items and scores, and its tasks; one queued or under way is cancelled first. Its row
        goes while nothing can queue a task of it, and what was queued since the first cancel is cancelled after:
        nothing is left of a run that is gone. A cancel waits for a running task to stop, so it is never made while
        others wait to queue theirs."""
        await self.cancel(run_id)
        async with self._queueing:
            await self.store.delete_run(run_id)
        await self.cancel(run_id)
        for kind in ("judge", "run"):
            await self.tasks.delete_of(kind, run_id)

    # --------------------------------------------------------- the run kind
    async def _run(self, task: dict[str, Any]) -> None:
        """A run's task: the run over its dataset, its requests at the task's priority (models/cache.py)."""
        run_id = task["ref"]
        try:
            await self._execute(task)
        except (asyncio.CancelledError, TaskCancelled):
            raise  # the service is stopping (the run resumes later), or a cancel stopped it
        except Exception as e:
            if isinstance(e, Unavailable):
                error = (f"The model could not take the run's requests ({e}); the run goes on from here when it is "
                         "tried again by itself, or now by a resume")
                logger.warning("Run %s stopped: %s", run_id, error)
            elif isinstance(e, Forbidden):
                error = f"The model is refused ({e}); allow it again and resume the run to go on from here"
                logger.warning("Run %s stopped: %s", run_id, error)
            elif isinstance(e, TaskFailed):
                error = str(e)
            else:
                error = str(e)
                logger.exception("Run %s failed", run_id)
            # Only a busy model is worth a retry (ON_BUSY): anything else would fail the same way again.
            raise TaskFailed(error[:500], retry=isinstance(e, Unavailable)) from e

    async def _as_ended(self, task: dict[str, Any]) -> dict[str, Any]:
        """The run a task of it ended as: what its run.finished tells (NotFound: deleted)."""
        return state(await self.store.run(task["ref"]), task, None)

    async def _execute(self, task: dict[str, Any]) -> None:
        """Run the task's run over its dataset; TaskCancelled when a cancel stopped it."""
        run_id = task["ref"]
        run = await self.store.run(run_id)
        # One side of the split by the share its dataset had when it was made, or every example.
        share = run.get("test_share")
        side = run.get("split") if run.get("split") in SPLITS and share else None
        if side:
            total = await self.store.side_count(run["dataset_id"], side, share)
            if not total:
                raise TaskFailed(f"The dataset's {side} side holds no examples")
        else:
            total = (await self.store.dataset(run["dataset_id"]))["examples"]
            if not total:
                raise TaskFailed("The dataset holds no examples")
        await self.store.start_run(run_id, total)
        # A resumed run keeps its items and goes on from there: the examples it has none for, RUN_PAGE at a time (the
        # last of one read going with the first of the next, so a batch stays full).
        page: list[dict[str, Any]] = []
        async for examples in self.store.every_example(run["dataset_id"], unanswered_by=run_id, split=side, share=share):
            page += examples
            while len(page) >= RUN_PAGE:
                await self._answer_page(task, run, page[:RUN_PAGE])
                page = page[RUN_PAGE:]
        if page:
            await self._answer_page(task, run, page)
        if run.get("threshold"):
            await self.tasks.stoppable(task, self._check(run_id, run["threshold"]))

    async def _check(self, run_id: str, threshold: dict[str, Any]) -> None:
        """Measure the run by its threshold's metric (scoring it first, for one of METRICS), and keep whether it
        passed: what its run.finished tells."""
        metric = threshold["metric"]
        if metric in scoring.METRICS:
            measured = (await self.score(run_id, [metric])).get(metric, {}).get("mean")
        else:
            which, figure = scoring.REPORT_METRICS[metric]
            report = (await self._report(run_id))[which]
            measured = report[figure] if report else None
        failed = (await self.store.run(run_id))["failed"]
        await self.store.set_verdict(run_id, measured, scoring.passes(threshold, measured, failed))

    async def _answer_page(self, task: dict[str, Any], run: dict[str, Any], page: list[dict[str, Any]]) -> None:
        """Send a page of examples at once and record their answers. Answers kept, of a page cut short too, are progress,
        which gives the run its retries back (tasks/runner.py): a rate limit that lets a few through each try does not
        end it.

        A cancel drops the requests still waiting (a resume asks them again), records the answers already in, and
        raises TaskCancelled; the service stopping records them too, then stops.
        """
        run_id = task["ref"]
        model_task = run.get("task") or page[0].get("task") or "text-generation"
        # Not loaded yet: one at a time until an answer has loaded it, then as many as the model takes at once.
        width = self.manager.width(run["model_id"], model_task)

        async def answer(example: dict[str, Any]) -> dict[str, Any]:
            async with width:
                return await self._answer(run, example)

        requests = [asyncio.create_task(answer(example)) for example in page]
        try:
            # Until every one is answered, or one is refused for want of room or a refused model (Unavailable, Forbidden).
            await self.tasks.stoppable(task, asyncio.wait(requests, return_when=asyncio.FIRST_EXCEPTION))
        finally:
            for request in requests:
                request.cancel()
            kept = await asyncio.shield(self._record(run_id, page, requests))
            if kept:
                task["state"] = {"answered": (task.get("state") or {}).get("answered", 0) + kept}
                await asyncio.shield(self.tasks.checkpoint(task["id"], task["state"], progressed=True))
        refused = next((r.exception() for r in requests if r.done() and not r.cancelled() and r.exception()), None)
        if refused is not None:
            raise refused

    async def _record(self, run_id: str, page: list[dict[str, Any]], requests: list[asyncio.Task]) -> int:
        """The page's answers stored as items, in one transaction; those dropped, refused or still waiting are left
        out, for a resume to ask again. How many it stored."""
        items = []
        for example, request in zip(page, requests):
            if not request.done() or request.cancelled() or request.exception() is not None:
                continue
            answer = request.result()
            items.append({"example_id": example["id"], "output": answer["output"], "status": answer["status"],
                          "duration_ms": answer["ms"], "cold": answer["cold"], "error": answer["error"]})
        await self.store.add_items(run_id, items)
        return len(items)

    async def _answer(self, run: dict[str, Any], example: dict[str, Any]) -> dict[str, Any]:
        """One example sent to the run's model: its output, or its error, and how long it took (its batch's time).

        Unavailable (no room for the model, more waiting for it than it gets through, or it did not load) and Forbidden
        (the model taken out of ALLOWED_MODELS since) are the run's, not the example's: they are raised, and stop the
        run (see _run), as they stop a workflow's.
        """
        # The run's task when it names one, else the example's (a copied trace knows its task), else text.
        task = run.get("task") or example.get("task") or "text-generation"
        request = {**example["input"], **(run.get("params") or {})}
        started = time.perf_counter()
        try:
            output = await self.manager.run_inference(run["model_id"], task, request)
        except (Unavailable, Forbidden):
            raise
        except Exception as e:
            return {"output": None, "status": "error", "ms": (time.perf_counter() - started) * 1000, "cold": False,
                    "error": f"{type(e).__name__}: {str(e)[:400]}"}
        return {"output": output["result"], "status": "ok", "ms": (time.perf_counter() - started) * 1000,
                "cold": output.get("cold_start", False), "error": None}

    # ----------------------------------------------------------------- judge
    async def judge(self, run_id: str, judge: Judge, against: str | None = None, concurrency: int = 4,
                    priority: str = "normal") -> None:
        """Queue judging ``run_id``, a finished run: by rubric, or against another finished run of its dataset when
        ``against`` is set. One judging at a time looks at the run's judge and queues another, so however many are
        asked for at once, one is queued."""
        params = {"model": judge.model, "rubric": judge.rubric, "against": against, "concurrency": concurrency}
        async with self._queueing:
            run = await self.run(run_id)
            if run["status"] != "succeeded":
                raise Refused("Only a finished run can be judged")
            if against:
                other = await self.run(against)
                if other["dataset_id"] != run["dataset_id"]:
                    raise Refused("The runs must be of the same dataset")
                if other["status"] != "succeeded":
                    raise Refused("The other run has not finished")
            task = await self.tasks.find("judge", run_id)
            if task is not None and task["status"] not in FINISHED:
                raise Refused("This run is being judged already")
            if self.local_client is None:
                raise Refused("The judge is asked through this service's own /v1, which this executor cannot reach")
            # The judge is a model the service loads: on one loaded already, it goes before other judges.
            await self.tasks.submit("judge", id=uuid.uuid4().hex[:16], ref=run_id, params=params, priority=priority,
                                    model_id=judge.model)

    async def _judge_task(self, task: dict[str, Any]) -> None:
        """A judge's task: the run's items scored; asking this service's own /v1 at the task's priority."""
        p = task["params"]
        judge = Judge(model=p["model"], rubric=p["rubric"])
        local = lambda: self.local_client(task["priority"])
        error = await self.tasks.stoppable(task, self._judge(task, judge, local))
        if error:
            raise TaskFailed(error)

    async def _judge(self, task: dict[str, Any], judge: Judge, local: Callable[[], httpx.AsyncClient]) -> str | None:
        """Score the task's run's items with the judge, JUDGE_CHUNK at a time, each chunk's scores stored in place of
        those items' earlier ones; how many it judged kept on the task (its state, which ``state`` reads if it stops
        short); the error, if it failed. One resumed after a restart skips the items it scored itself."""
        # Seconds of imports (pydantic-ai, Pydantic Evals): on a thread, the first time.
        judging = await asyncio.to_thread(importlib.import_module, "evals.judge")
        run_id, against = task["ref"], task["params"].get("against")
        try:
            model = judging.judge_model(judge, local)
            metric = f"judge_vs_{against}" if against else "judge"
            evaluator = judging.PairJudge(judge, model) if against else judging.RubricJudge(judge, model)
            concurrency = task["params"].get("concurrency") or 4
            size = max(JUDGE_CHUNK, 4 * concurrency)
            total, before = max((await self.store.run(run_id))["done"], 1), 0
            # A page of the run's items at a time, each beside the other run's of its example.
            async for items in self.store.every_item(run_id):
                scored = {s["item_id"] for s in await self.store.scores(run_id, [i["id"] for i in items])
                          if s["metric"] == metric and s.get("judging") == task["id"]}
                before += len(scored)  # before a restart
                items = [i for i in items if i["id"] not in scored]
                others = None
                if against and items:
                    examples = [i["example_id"] for i in items]
                    others = {i["example_id"]: i for i in await self.store.items(against, examples=examples)}
                for start in range(0, len(items), size):
                    chunk = items[start:start + size]

                    async def progress(done: int, before: int = before) -> None:
                        await self.tasks.progress(task["id"], min((before + done) / total, 1.0), "judging")

                    rows = await judging.score_items(chunk, evaluator, others=others, concurrency=concurrency,
                                                     retry=judging.JUDGE_RETRY, progress=progress)
                    for row in rows:
                        row.update(judge=judge.name, against=against, judging=task["id"])
                    await self.store.rescore(run_id, metric, [i["id"] for i in chunk], rows)
                    before += len(chunk)
                    await self.tasks.checkpoint(task["id"], {"judged": before, "of": total}, min(before / total, 1.0),
                                                "judging", progressed=True)
        except Exception as e:
            logger.exception("Judging run %s failed", run_id)
            return f"{type(e).__name__}: {str(e)[:300]}"
        return None
