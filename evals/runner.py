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
and timing, and they are recorded in the dataset's order, a page in one
transaction.

A request the service refuses for want of room (errors.Unavailable), or for a
model no longer allowed (errors.Forbidden), is no answer: the run stops there,
failed, and resumes like one.

A run's status, when it started and ended, and why it failed are those of its
newest task: the run's row keeps only what it is and its counts. A run resumes
where it stopped: the examples it has items for are skipped. One the service
stopped under resumes by itself, as far as tasks/runner.py allows
(MAX_RESUMES). After that, and for a failed or cancelled one, POST
/admin/runs/{id}/resume submits a new task.

A schedule (tasks/schedule.py) makes a new run of a dataset on a cron
expression or every so many seconds, from a template (``RunTemplate``): the
model, its task and params, and the threshold each run is checked against.

Judging a run is a task too, of the "judge" kind (two at a time); judge.py
does the work, imported only then. The judge is a model ID, asked through this service's own /v1.

``activity()`` says what is happening to runs, for the dashboard: queued,
running or being judged, and how far, or why the judging failed. It reads the
runs' tasks and their judges', so it holds across a restart.
"""

import asyncio
import importlib
import logging
import time
import uuid
from typing import Any
from collections.abc import AsyncIterator, Callable

import httpx
from pydantic import ConfigDict, Field

from core.bodies import NoExtra
from core.errors import Forbidden, Refused, Unavailable
from models import ModelManager
from models.events import RequestContext, request_context
from core.priorities import NORMAL, PRIORITIES
from tasks.runner import FAILED, FINISHED, QUEUED, RUNNING, Kind, TaskCancelled, TaskFailed, TaskRunner
from tasks.schedule import Schedulable, ScheduleSpec, Scheduler

from . import scoring
from .scoring import Judge, Threshold
from .store import EXAMPLE_PAGE, EvalStore

logger = logging.getLogger(__name__)


def _by_item(scores: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
    """Scores grouped by the item they score."""
    out: dict[str, list[dict[str, Any]]] = {}
    for s in scores:
        out.setdefault(s["item_id"], []).append(s)
    return out


def _as_of(run: dict[str, Any], task: dict[str, Any] | None) -> dict[str, Any]:
    """The run with ``task``'s status, times and error. One with no task (the service stopped between making it and
    queueing it) is cancelled: it can be resumed."""
    state = {k: task[k] for k in ("status", "started", "finished", "error")} if task else \
        {"status": "cancelled", "started": None, "finished": None, "error": None}
    return {**run, **state}

# Examples a run sends in one go, at most: a full batch for a model that answers several in one pass (batch_size 32).
RUN_PAGE = 32


class RunTemplate(NoExtra):
    """What a schedule's runs of a dataset are made from."""

    model_config = ConfigDict(protected_namespaces=())

    model_id: str = Field(..., min_length=1, max_length=256)
    task: str | None = Field(None, max_length=64, description="Unset: each example's own task, else text-generation")
    params: dict[str, Any] = Field(default_factory=dict, description="Added to every example's input")
    name: str = Field("", max_length=120, description="Each run's; unset: the model ID")
    threshold: Threshold | None = None


class RunExecutor:
    def __init__(self, store: EvalStore, manager: ModelManager, tasks: TaskRunner, scheduler: Scheduler):
        self.store = store
        self.manager = manager
        self.tasks = tasks
        self.scheduler = scheduler
        scheduler.add(Schedulable("run", check=lambda name, params: (name, RunTemplate(**params).model_dump()),
                                  submit=self._scheduled))
        # A cancel stops a page's requests, or the scoring, under way (their work goes through TaskRunner.stoppable).
        # The webhooks hear of a run that ended as it ended (run.finished), at its own webhook_url too.
        tasks.add(Kind("run", run=self._run, event="run.finished", about=self._as_ended, on_interrupt="resume"))
        tasks.add(Kind("judge", run=self._judge_task, concurrency=2))
        # Held while a resume looks at the run's task and queues another, so resumes at once queue one.
        self._resuming = asyncio.Lock()
        # Makes the HTTP client that reaches this service's own /v1 in-process, which the judge is asked through
        # (api/app.py); given the judge's priority, which its requests carry (X-Priority).
        self.local_client: Callable[[str], httpx.AsyncClient] | None = None

    # ------------------------------------------------------------- the runs
    async def run(self, run_id: str) -> dict[str, Any]:
        """The run, with its newest task's status, times and error."""
        return (await self.with_status([await self.store.run(run_id)]))[0]

    async def create(self, dataset_id: str, model_id: str, task: str | None, params: dict[str, Any], name: str,
                     webhook_url: str | None, priority: str = "normal",
                     threshold: dict[str, Any] | None = None) -> dict[str, Any]:
        """A new run of the dataset by the model, queued: it starts when the runs before it have finished. With a
        ``threshold``, it is scored by its metric when it ends, and says whether it passed."""
        run = await self.store.create_run(dataset_id, model_id, task, params, name, webhook_url, threshold)
        await self.submit(run["id"], priority)
        return await self.run(run["id"])

    async def delete_dataset(self, dataset_id: str) -> None:
        """The dataset with its examples, runs, scores and schedules; a run of it under way, or being judged, is
        stopped first."""
        for schedule in await self.schedules(dataset_id):
            await self.scheduler.delete(schedule["id"])
        for run in await self.store.runs(dataset_id):
            await self.delete(run["id"])
        await self.store.delete_dataset(dataset_id)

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
        queued, and the schedule's runs past its newest ``keep_last`` deleted; the new run's task. A dataset gone, or
        a model no longer allowed, raises before any run is made, and the scheduler logs it and skips this time."""
        template = RunTemplate(**params)
        self.manager.check_allowed(template.model_id)
        schedule_id = fields["schedule_id"]
        threshold = template.threshold.model_dump() if template.threshold else None
        run = await self.store.create_run(name, template.model_id, template.task, template.params, template.name,
                                          fields.get("webhook_url"), threshold, schedule_id)
        task = await self.submit(run["id"], fields.get("priority") or "normal", schedule_id)
        keep = (await self.scheduler.get(schedule_id))["keep_last"]
        for old in (await self.store.schedule_runs(schedule_id))[keep:] if keep else []:
            await self.delete(old)
        return task

    async def detail(self, run_id: str) -> dict[str, Any]:
        """The run, what it is doing now, a summary per metric, and for a run whose outputs are labels the
        classification report, for one whose outputs are entities the entity report: each counted by the database,
        so no item is read into Python however many there are. Its items come a page at a time (``items``)."""
        run = await self.run(run_id)
        return {**run, "activity": (await self.activity([run])).get(run_id), **await self._report(run_id)}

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
        rows: dict[str, list[dict[str, Any]]] = {metric: [] for metric in metrics}
        cursor = None
        while True:
            items, cursor = await self.store.item_page(run_id, EXAMPLE_PAGE, cursor)
            for metric in metrics:
                rows[metric] += await asyncio.to_thread(scoring.score_metric, items, scoring.METRICS[metric][1])
            if cursor is None:
                break
        for metric in metrics:
            await self.store.replace_scores(run_id, metric, rows[metric])
        return scoring.summarize(await self.store.score_counts(run_id))

    async def runs(self, dataset_id: str | None = None) -> list[dict[str, Any]]:
        """Every run (of one dataset), newest first, each with its newest task's status, times and error."""
        return await self.with_status(await self.store.runs(dataset_id))

    async def page(self, dataset_id: str | None, limit: int, cursor: str | None
                   ) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the runs (EvalStore.run_page), each with its newest task's status, times and error."""
        rows, after = await self.store.run_page(dataset_id, limit, cursor)
        return await self.with_status(rows), after

    async def with_status(self, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Each run with its newest task's ``status``, ``started``, ``finished`` and ``error``: what the run is now."""
        tasks = await self.tasks.latest_of("run", [run["id"] for run in runs])
        return [_as_of(run, tasks.get(run["id"])) for run in runs]

    async def submit(self, run_id: str, priority: str = "normal", schedule_id: str | None = None) -> dict[str, Any]:
        """Queue a run: a new task of it, which goes on from what it answered; the task's row."""
        run = await self.store.run(run_id)
        return await self.tasks.submit("run", ref=run_id, priority=priority, model_id=run.get("model_id"),
                                       webhook_url=run.get("webhook_url"), schedule_id=schedule_id)

    async def resume(self, run_id: str) -> dict[str, Any]:
        """Queue a failed or cancelled run again, at its priority; Refused otherwise. One resume at a time looks at
        the run's task, so however many come at once, the run has one task waiting or running."""
        async with self._resuming:
            run = await self.run(run_id)
            if run["status"] not in ("failed", "cancelled"):
                raise Refused(f"Only a failed or cancelled run resumes; this one is {run['status']}")
            await self.submit(run_id, await self.priority(run_id))
        return await self.run(run_id)

    async def activity(self, runs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
        """What is happening to each of ``runs`` (``with_status``), for the dashboard: queued or running, with how far it got; else
        being judged, with how far, or why its last judging failed. Runs with none of these are left out."""
        judges = await self.tasks.latest_of("judge", [run["id"] for run in runs])
        out = {}
        for run in runs:
            judge = judges.get(run["id"])
            if run["status"] in ("queued", "running"):
                out[run["id"]] = {"kind": run["status"], "done": run["done"], "total": run["total"]}
            elif judge is not None and judge["status"] not in FINISHED:
                # Every item of the run is judged; the judge's task says what share it has done.
                total = run["done"]
                out[run["id"]] = {"kind": "judging", "done": round((judge["progress"] or 0) * total), "total": total}
            elif judge is not None and judge["status"] == FAILED:
                out[run["id"]] = {"kind": "judging", "done": 0, "total": 0, "error": judge["error"]}
        return out

    async def priority(self, run_id: str) -> str:
        """The priority the run was last queued with ("normal" if never)."""
        task = await self.tasks.find("run", run_id)
        return task["priority"] if task is not None else "normal"

    async def cancel(self, run_id: str) -> None:
        """Cancel the run's judging and the run itself, where queued or running (waiting for them to stop)."""
        for kind in ("judge", "run"):
            for task in await self.tasks.list(100, kind=kind, ref=run_id, statuses=(QUEUED, RUNNING)):
                await self.tasks.cancel(task["id"])

    async def delete(self, run_id: str) -> None:
        """Delete the run with its items and scores, and its tasks; one queued or under way is cancelled first."""
        await self.cancel(run_id)
        await self.store.delete_run(run_id)
        for kind in ("judge", "run"):
            await self.tasks.delete_of(kind, run_id)

    # --------------------------------------------------------- the run kind
    async def _run(self, task: dict[str, Any]) -> None:
        """A run's task: the run over its dataset, its requests at the task's priority (models/cache.py)."""
        run_id = task["ref"]
        # The runner's own requests leave no traces; by default they give way to requests someone is waiting on.
        request_context.set(RequestContext(skip=True, priority=PRIORITIES.get(task["priority"], NORMAL), source="eval"))
        try:
            await self._execute(task)
        except (asyncio.CancelledError, TaskCancelled):
            raise  # the service is stopping (the run resumes later), or a cancel stopped it
        except Exception as e:
            if isinstance(e, Unavailable):
                error = f"The service was too busy for the model ({e}); resume the run to go on from here"
                logger.warning("Run %s stopped: %s", run_id, error)
            elif isinstance(e, Forbidden):
                error = f"The model is refused ({e}); allow it again and resume the run to go on from here"
                logger.warning("Run %s stopped: %s", run_id, error)
            else:
                error = str(e)
                logger.exception("Run %s failed", run_id)
            raise TaskFailed(error[:500]) from e

    async def _as_ended(self, task: dict[str, Any]) -> dict[str, Any]:
        """The run a task of it ended as: what its run.finished tells (NotFound: deleted)."""
        return _as_of(await self.store.run(task["ref"]), task)

    async def _execute(self, task: dict[str, Any]) -> None:
        """Run the task's run over its dataset; TaskCancelled when a cancel stopped it."""
        run_id = task["ref"]
        run = await self.store.run(run_id)
        total = (await self.store.dataset(run["dataset_id"]))["examples"]
        # A resumed run keeps its items and goes on from there.
        answered = await self.store.answered(run_id)
        done, failed = len(answered), (run.get("failed") or 0) if answered else 0
        await self.store.update_run(run_id, total=total, done=done, failed=failed, passed=None, measured=None)
        async for page in self._pages(run["dataset_id"], answered):
            done, failed = await self._answer_page(task, run, page, done, failed, total)
        if run.get("threshold"):
            await self.tasks.stoppable(task, self._check(run_id, run["threshold"], failed))

    async def _check(self, run_id: str, threshold: dict[str, Any], failed: int) -> None:
        """Measure the run by its threshold's metric (scoring it first, for one of METRICS), and keep whether it
        passed: what its run.finished tells."""
        metric = threshold["metric"]
        if metric in scoring.METRICS:
            measured = (await self.score(run_id, [metric])).get(metric, {}).get("mean")
        else:
            which, figure = scoring.REPORT_METRICS[metric]
            report = (await self._report(run_id))[which]
            measured = report[figure] if report else None
        await self.store.update_run(run_id, measured=measured, passed=scoring.passes(threshold, measured, failed))

    async def _answer_page(self, task: dict[str, Any], run: dict[str, Any], page: list[dict[str, Any]], done: int,
                           failed: int, total: int) -> tuple[int, int]:
        """Send a page of examples at once and record their answers; the run's counts after it.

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
            done, failed = await asyncio.shield(self._record(run_id, page, requests, done, failed, total))
        refused = next((r.exception() for r in requests if r.done() and not r.cancelled() and r.exception()), None)
        if refused is not None:
            raise refused
        return done, failed

    async def _record(self, run_id: str, page: list[dict[str, Any]], requests: list[asyncio.Task], done: int,
                      failed: int, total: int) -> tuple[int, int]:
        """The page's answers stored as items, in the dataset's order; those dropped, refused or still waiting are
        left out."""
        items = []
        for example, request in zip(page, requests):
            if not request.done() or request.cancelled() or request.exception() is not None:
                continue
            answer = request.result()
            items.append({"example_id": example["id"], "output": answer["output"], "status": answer["status"],
                          "duration_ms": answer["ms"], "cold": answer["cold"], "error": answer["error"]})
            failed += answer["status"] == "error"
        await self.store.add_items(run_id, items)
        done += len(items)
        await self.store.update_run(run_id, done=done, failed=failed)
        return done, failed

    async def _answer(self, run: dict[str, Any], example: dict[str, Any]) -> dict[str, Any]:
        """One example sent to the run's model: its output, or its error, and how long it took (its batch's time).

        Unavailable (no room for the model, or more waiting for it than it gets through) and Forbidden (the model
        taken out of ALLOWED_MODELS since) are the run's, not the example's: they are raised, and stop the run (see
        _run), as they stop a workflow's.
        """
        # The run's task when it names one, else the example's (a copied trace knows its task), else text.
        task = run.get("task") or example.get("task") or "text-generation"
        request = {**example["input"], **(run.get("params") or {})}
        started = time.perf_counter()
        try:
            output = await self.manager.run_inference(run["model_id"], task, request)
        except (asyncio.CancelledError, Unavailable, Forbidden):
            raise
        except Exception as e:
            return {"output": None, "status": "error", "ms": (time.perf_counter() - started) * 1000, "cold": False,
                    "error": f"{type(e).__name__}: {str(e)[:400]}"}
        return {"output": output["result"], "status": "ok", "ms": (time.perf_counter() - started) * 1000,
                "cold": output.get("cold_start", False), "error": None}

    async def _pages(self, dataset_id: str, answered: set) -> AsyncIterator[list[dict[str, Any]]]:
        """The dataset's examples not answered yet, RUN_PAGE at a time."""
        page: list[dict[str, Any]] = []
        async for example in self._examples_of(dataset_id):
            if example["id"] in answered:
                continue
            page.append(example)
            if len(page) == RUN_PAGE:
                yield page
                page = []
        if page:
            yield page

    async def _examples_of(self, dataset_id: str):
        """The dataset's examples, a page at a time, so a run holds one page in memory."""
        skip = 0
        while True:
            page = await self.store.examples(dataset_id, limit=EXAMPLE_PAGE, skip=skip)
            for example in page:
                yield example
            if len(page) < EXAMPLE_PAGE:
                return
            skip += EXAMPLE_PAGE

    # ----------------------------------------------------------------- judge
    async def judge(self, run_id: str, judge: Judge, against: str | None = None, concurrency: int = 4,
                    priority: str = "normal") -> None:
        """Queue judging ``run_id``, a finished run: by rubric, or against another finished run of its dataset when
        ``against`` is set."""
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
        params = {"model": judge.model, "rubric": judge.rubric, "against": against, "concurrency": concurrency}
        # The judge is a model the service loads: on one loaded already, it goes before other judges.
        await self.tasks.submit("judge", id=uuid.uuid4().hex[:16], ref=run_id, params=params, priority=priority,
                                model_id=judge.model)

    async def _judge_task(self, task: dict[str, Any]) -> None:
        """A judge's task: the run's items scored; asking this service's own /v1 at the task's priority."""
        p = task["params"]
        judge = Judge(model=p["model"], rubric=p["rubric"])
        local = lambda: self.local_client(task["priority"])  # noqa: E731
        error = await self.tasks.stoppable(task, self._judge(task, judge, local))
        if error:
            raise TaskFailed(error)

    async def _judge(self, task: dict[str, Any], judge: Judge, local: Callable[[], httpx.AsyncClient]) -> str | None:
        """Score the task's run's items with the judge and store the scores, the share done kept on the task; the
        error, if it failed."""
        # Seconds of imports (pydantic-ai, Pydantic Evals): on a thread, the first time.
        judging = await asyncio.to_thread(importlib.import_module, "evals.judge")
        run_id, against = task["ref"], task["params"].get("against")
        try:
            model = judging.judge_model(judge, local)
            metric = f"judge_vs_{against}" if against else "judge"
            evaluator = judging.PairJudge(judge, model) if against else judging.RubricJudge(judge, model)
            # A page of the run's items at a time, each beside the other run's of its example.
            total, before = max((await self.store.run(run_id))["done"], 1), 0
            rows: list[dict[str, Any]] = []
            cursor = None
            while True:
                items, cursor = await self.store.item_page(run_id, EXAMPLE_PAGE, cursor)
                others = None
                if against:
                    examples = [i["example_id"] for i in items]
                    others = {i["example_id"]: i for i in await self.store.items(against, examples=examples)} if items else {}

                async def progress(done: int) -> None:
                    await self.tasks.progress(task["id"], min((before + done) / total, 1.0), "judging")

                rows += await judging.score_items(items, evaluator, others=others,
                                                  concurrency=task["params"].get("concurrency") or 4,
                                                  retry=judging.JUDGE_RETRY, progress=progress)
                before += len(items)
                if cursor is None:
                    break
            for row in rows:
                row.update(judge=judge.name, against=against)
            await self.store.replace_scores(run_id, metric, rows)
        except Exception as e:
            logger.exception("Judging run %s failed", run_id)
            return f"{type(e).__name__}: {str(e)[:300]}"
        return None
