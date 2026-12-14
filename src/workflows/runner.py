"""
Runs workflows: a kind of task (tasks/runner.py), one page of rows at a time.

A run reads its source table a page (``page_size`` rows) at a time, the rows
its filters select (in the read's own query), oldest write first, up to the
table's newest write when it started, so the rows it writes to that table
itself are not read again in the same run. So a row
written while it runs, an edit of one it has not read yet too, is left for the
next run. Each page goes through the graph in memory, the nodes in order
(spec.py), each doing what its type does (nodes.py).

A Task node sends each row as its own request through the model manager, as
many at once as the model takes (``ModelManager.width``). So the batcher forms
full batches, a row that fails fails alone, and requests someone waits on
(HIGH) go first. A run's requests have its task's priority, low unless said,
and leave no traces; a dry run's and an invoke's have their caller's
(``on_behalf``, models/events.py).

After each page the run keeps how far it read, and its counts, on its task
(``checkpoint``), so a run the service stopped under goes on from its last page
(``on_interrupt="resume"``), unless a newer run of the workflow waits, which
does the work instead (tasks/store.py). A page cut short is done again: it writes the same
rows again (a Table write merges by id, a Dataset add skips the examples it
added), asks the enrichers' cache again, and
sends a Notify's messages again with their webhook-ids, which a receiver may
drop as seen. A Notify's messages go once every node did the page, so a page
that fails sends none; but before a write into or a delete from the table
read, which would take its rows out of the page done again. A
Table write into the table read, and a Table delete from it, go last in the
page (spec.py), since a row written would be past what the run reads again,
and one deleted gone.
With ``only_new``, a run that fails or is cancelled still keeps how far its
finished pages read, so the next one does not do them again. Runs of a
workflow never overlap (``one_per_ref``).

A row a node could not do (a Task's, an Enrich's, a Script's, one an IF's, a
Switch's or a Set's JMESPath fails on, one a Table write's table refuses, one
a Table write or a Table delete finds no id on) goes
to the node's ``error`` output, with ``_error`` saying why; with
no edge from there, the run fails at its last page. A refusal for want of room for the model or a model that did not load
(Unavailable), or a model no longer allowed (Forbidden), is no row's fault: the
run fails, saying so. Of these only the first two are worth a retry: the run is
tried again later (tasks/runner.py's ON_BUSY), from its last page.

A trigger is a schedule of the "workflow" kind (tasks/schedule.py), which this
runner keeps as the workflow is saved. A finished run, a task, is kept
``keep_days`` (WORKFLOW_RUN_DAYS), then pruned.

Two more take rows through a workflow and write nothing: a dry run
(``dry_run``), the editor's preview, and an invoke (``invoke``), composite
inference (classify, branch, rerank) as one call. Since it writes nothing, a
client key may invoke a workflow the admin made ``invokable``; a run writes as
the admin, into tables a client may only read.

This module never reads the settings: api/app.py passes what it needs.
"""

import copy
import logging
from typing import Any
from collections.abc import Awaitable, Callable

from core.errors import Conflict, Forbidden, NotFound, Refused, ServiceError, Unavailable
from db.graph import GraphStore
from models import ModelManager
from models.events import on_behalf
from tasks.runner import ON_BUSY, QUEUED, Kind, TaskFailed, TaskRunner, retryable
from tasks.schedule import ScheduleSpec, Schedulable, Scheduler
from tasks.webhooks import Webhooks

from .custom import CustomNode, CustomNodeStore, fits, with_scripts
from .nodes import NODE_TYPES, NOTIFY_EVENT, NodeFailed, Scope, Step, check_code, described, node_types, send_held
from .scripts import ScriptHost
from .spec import Graph, WorkflowSpec
from .store import WorkflowStore
import builtins

logger = logging.getLogger(__name__)

# A bucket file's row and bytes: (workspace, bucket, file id, the most bytes it may have) -> (row, bytes).
ReadFile = Callable[[str, str, str, int], Awaitable[tuple[dict[str, Any], bytes]]]

KIND = "workflow"
# Runs of different workflows at once.
CONCURRENCY = 2
# Rows a dry run takes through, at most, and the rows it shows of each node.
DRY_RUN_ROWS = 50
SAMPLES = 3
# Rows an invoke takes, at most.
INVOKE_ROWS = 100


class WorkflowRunner:
    """The workflows in ``store``, their runs on ``tasks`` and schedules on ``scheduler``. Rows are read from and
    written to ``tables`` (the TableStore, as an admin writes through /db: never a table the service keeps), models
    run through ``manager``, ``enrich`` is the enrichers' ``EnrichService.enrich`` (``check_enrichers`` its
    ``check_names``), ``read_file`` the buckets'
    ``BucketFiles.read`` (a File node's), ``scripts`` runs Script nodes' code (off unless the
    operator turned them on), ``custom`` keeps the custom nodes, each a Script node saved by name, ``webhooks``
    tells the endpoints of a Notify node's rows, and ``find_dataset`` and ``add_examples`` are the eval datasets'
    ``EvalStore.dataset_named`` and ``add_examples`` (a Dataset add node's)."""

    def __init__(self, store: WorkflowStore, tables: GraphStore, manager: ModelManager, tasks: TaskRunner,
                 scheduler: Scheduler, enrich: Callable[..., Awaitable[dict[str, Any]]],
                 check_enrichers: Callable[[list[str]], Awaitable[None]], debug: bool = False,
                 keep_days: float = 0, *, read_file: ReadFile, scripts: ScriptHost, custom: CustomNodeStore,
                 webhooks: Webhooks, find_dataset: Callable[[str], Awaitable[dict[str, Any]]],
                 add_examples: Callable[[str, list[dict[str, Any]]], Awaitable[int]]):
        self.store = store
        self.find_dataset = find_dataset
        self.add_examples = add_examples
        # A Notify node's rows go out as workflow.row events, which the endpoints may name.
        self.webhooks = webhooks
        webhooks.declare(NOTIFY_EVENT)
        self.custom = custom
        self.read_file = read_file
        self.scripts = scripts
        # DEBUG: an invoke's rows say the text of an error nobody expected, as the service's answers do.
        self.debug = debug
        self.tables = tables
        self.manager = manager
        self.tasks = tasks
        self.scheduler = scheduler
        self.enrich = enrich
        self.check_enrichers = check_enrichers
        # A finished run is kept WORKFLOW_RUN_DAYS, then goes in the task runner's prune; 0: until its workflow is
        # deleted.
        # A cancel stops the page under way (its work goes through TaskRunner.stoppable). WEBHOOK_URLS hear of a run
        # that ended (workflow.finished).
        tasks.add(Kind(KIND, run=self._run, concurrency=CONCURRENCY, on_interrupt="resume", event="workflow.finished",
                       about=self._as_ended, one_per_ref=True, keep_s=keep_days * 86400 if keep_days > 0 else None,
                       source="workflow"))
        scheduler.add(Schedulable(KIND, check=lambda name, params: (name, {}), submit=self._scheduled))

    # ------------------------------------------------------------- checks
    async def check(self, spec: WorkflowSpec, scripts: dict[str, dict[str, Any]] | None = None) -> Graph:
        """The spec as a graph, checked against the service too, by each node's type (nodes.py): a task is known and
        its model allowed (Forbidden otherwise, as for any request), the enrichers named are there, the workspaces
        are, a table written is one the admin may write; then what each expression reads of a node's result
        (``Graph.check_wiring``). Refused or NotFound, saying what. The table read need not be there yet (another
        workflow may make it, an invoke never reads it): a run and a dry run ask for it (``_source_there``). Its custom
        nodes are checked as the Script nodes they stand for, which the graph holds: ``scripts`` (a run's, kept), or
        as they are saved now (``CustomNodeStore.scripts_of``)."""
        if scripts is None:
            scripts = await self.custom.scripts_of(spec)
        graph = Graph(with_scripts(spec, scripts))
        for id, node in graph.nodes.items():
            await NODE_TYPES[node.type].check(Step(id, graph.settings[id], graph, self))
        graph.check_wiring()
        return graph

    # ----------------------------------------------------------- workflows
    async def list(self, limit: int = 100, cursor: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        return await self.store.list(limit, cursor)

    async def get(self, id: str) -> dict[str, Any]:
        return await self.store.get(id)

    async def create(self, spec: WorkflowSpec) -> dict[str, Any]:
        await self.check(spec)
        row = await self.store.create(spec.model_dump(mode="json"))
        await self._schedule(row["id"], spec)
        return await self.store.get(row["id"])

    async def update(self, id: str, spec: WorkflowSpec) -> dict[str, Any]:
        """Replace the spec, checked. One that reads another table forgets how far runs read (``last_read``): a write
        number of the table read before, which says nothing of another's rows."""
        current = await self.store.get(id)
        await self.check(spec)
        saved = spec.model_dump(mode="json")
        await self.store.update(id, saved)
        if _source_of(saved) != _source_of(current):
            await self.store.reset(id)
        await self._schedule(id, spec)
        return await self.store.get(id)

    async def delete(self, id: str) -> None:
        """Delete the workflow, its schedule and its runs. Its runs under way are cancelled first: the
        schedule first, so it queues none meanwhile, then the run waiting, which would start as the one running
        ends, then that one, which a cancel waits for."""
        await self.store.get(id)
        await self.scheduler.keep(KIND, id, None)
        await self.tasks.cancel_of(KIND, id)
        await self.tasks.delete_of(KIND, id)
        await self.store.delete(id)

    async def reset(self, id: str) -> dict[str, Any]:
        """Forget what runs with ``only_new`` read: the next one reads the whole table again."""
        await self.store.get(id)
        await self.store.reset(id)
        return await self.store.get(id)

    async def _schedule(self, id: str, spec: WorkflowSpec) -> None:
        """Keep the workflow's schedule as its trigger says: made, changed or deleted."""
        if spec.trigger is None:
            await self.scheduler.keep(KIND, id, None)
            return
        # Its runs go by WORKFLOW_RUN_DAYS (keep_s): the kind deletes none of them for a keep_last (no delete).
        await self.scheduler.keep(KIND, id, ScheduleSpec(job=id, name=f"Workflow: {spec.name}", cron=spec.trigger.cron,
                                                         interval_s=spec.trigger.interval_s, priority="low"))
        try:
            await self.store.get(id)
        except NotFound:
            # The workflow was deleted meanwhile: its schedule goes too, rather than run for nothing.
            await self.scheduler.keep(KIND, id, None)

    # -------------------------------------------------------- custom nodes
    async def palette(self) -> builtins.list[dict[str, Any]]:
        """The node types, then each custom node (nodes.node_types)."""
        return node_types(await self.custom.all())

    async def save_node(self, node: CustomNode) -> dict[str, Any]:
        """Create or replace a custom node, checked as a Script node is when it is saved: Forbidden while scripts are
        off or for a model outside ALLOWED_MODELS, Refused for code that cannot run. Workflows that use it run it as
        it is now from their next run on; its environment is checked when a workflow that uses it is. Conflict, naming
        them, for a params schema that the params a workflow gives it no longer fit."""
        self.scripts.allowed()
        check_code(node.code, f"Custom node {node.name!r}")
        for model in node.models:
            self.manager.check_allowed(model)
        unfit = sorted({name for name, given in await self.store.uses(node.name) if not fits(node.params, given)})
        if unfit:
            raise Conflict(f"The params the workflows {', '.join(map(repr, unfit))} give {node.name!r} do not fit this "
                           "params schema: change them first, or keep the schema taking them")
        return await self.custom.save(node.model_dump(mode="json"))

    async def delete_node(self, name: str) -> None:
        """Delete a custom node; Conflict, naming them, while workflows use it."""
        await self.custom.get(name)
        using = sorted({workflow for workflow, _ in await self.store.uses(name)})
        if using:
            raise Conflict(f"Custom node {name!r} is used by the workflows {', '.join(map(repr, using))}: take it out "
                           "of them first")
        await self.custom.delete(name)

    # ---------------------------------------------------------------- runs
    async def start(self, id: str, priority: str = "low", schedule_id: str | None = None,
                    webhook_url: str | None = None, now: bool = False) -> dict[str, Any]:
        """Queue a run of the workflow; the one queued already, if one is. A run takes the workflow as it is saved
        when it starts, and keeps that copy; a run queued already that started before (it waits for its retry) forgets
        its copy and its progress, and with ``now`` (someone asked for the run, not a trigger) starts as soon as there
        is room, not at its retry's time. Checked again first: a model may have left ALLOWED_MODELS since it was
        saved. ``webhook_url`` hears of the run as it ends (workflow.finished); Conflict when the run queued already
        was asked for with another, rather than lose it, and before the ask touches it."""
        await self.check(await self._saved(id))

        def refuse_another_webhook(task: dict[str, Any]) -> None:
            if webhook_url and task["webhook_url"] != webhook_url:
                raise Conflict(f"A run of this workflow is queued already (run {task['id']}), with another "
                               "webhook_url: ask again once it has started")

        queued = await self.tasks.find(KIND, id) if webhook_url else None
        if queued is not None and queued["status"] == QUEUED:
            refuse_another_webhook(queued)
        task = await self.tasks.submit(KIND, ref=id, params={}, priority=priority, schedule_id=schedule_id,
                                       webhook_url=webhook_url, **ON_BUSY)
        refuse_another_webhook(task)  # one queued since it was looked for
        if now and task["not_before"] is not None:
            await self.tasks.due_now(task["id"])
        return await self.run(task["id"])

    async def _saved(self, id: str) -> WorkflowSpec:
        return _spec_of(await self.store.get(id))

    async def _scheduled(self, name: str, params: dict[str, Any], **fields: Any) -> dict[str, Any] | None:
        """A schedule's run (tasks/schedule.py): its task's row, or None for one that reads only new rows when none
        came since the last run. A workflow gone, or one a check now refuses, raises, and the scheduler logs it and
        skips this time."""
        saved = await self.store.get(name)
        graph = await self.check(_spec_of(saved))  # a workspace gone is logged each time, not taken for no new rows
        read = graph.settings[graph.source]
        if read.only_new and await self.tables.last_write(read.workspace, read.table) <= saved["last_read"]:
            return None
        run = await self.start(name, priority=fields.get("priority") or "low", schedule_id=fields.get("schedule_id"))
        return await self.tasks.get(run["id"])

    async def _source_there(self, graph: Graph) -> None:
        """NotFound, naming the node, unless the table read is there."""
        read = graph.settings[graph.source]
        if not await self.tables.table_there(read.workspace, read.table):
            raise NotFound(f"Node {graph.source!r}: no table {read.table!r} in {read.workspace!r}")

    async def run(self, run_id: str) -> dict[str, Any]:
        """A run: its task (status, when, error) with how far it got, and the spec it ran (none before it starts) with
        the Script each custom node ran as: what a row it wrote (its ``_run``) was made by, with the revisions of each
        model a node asked in its counts."""
        task = await self.tasks.lookup(run_id)
        if task is None or task["kind"] != KIND:
            raise NotFound(f"No run {run_id!r}")
        state = task["state"] or {}
        return {**self._run_of(task), "spec": state.get("spec"), "resolved": state.get("resolved")}

    async def runs(self, id: str, limit: int = 20, cursor: str | None = None
                   ) -> tuple[builtins.list[dict[str, Any]], str | None]:
        """A page of the workflow's runs, newest first, after the page whose ``next`` is ``cursor``; and its next."""
        await self.store.get(id)
        tasks, after = await self.tasks.page(limit, cursor, kind=KIND, ref=id)
        return [self._run_of(t) for t in tasks], after

    async def cancel(self, run_id: str) -> dict[str, Any]:
        await self.run(run_id)
        await self.tasks.cancel(run_id)
        return await self.run(run_id)

    async def _as_ended(self, task: dict[str, Any]) -> dict[str, Any]:
        """What a run's workflow.finished tells: the run, as GET /workflows/runs/{id} shows it."""
        return self._run_of(task)

    @staticmethod
    def _run_of(task: dict[str, Any]) -> dict[str, Any]:
        progress = task["state"] or {}
        return {"id": task["id"], "workflow_id": task["ref"], "status": task["status"], "priority": task["priority"],
                "created": task["created"], "started": task["started"], "finished": task["finished"],
                "error": task["error"], "schedule_id": task["schedule_id"], "rows": progress.get("rows", 0),
                "pages": progress.get("pages", 0), "edges": progress.get("edges", []),
                "nodes": progress.get("nodes", {})}

    async def _run(self, task: dict[str, Any]) -> dict[str, Any]:
        """A run's task: the source read a page at a time, each through the graph, the progress stored after each."""
        run_id, workflow_id = task["id"], task["ref"]
        state = task["state"]
        if state is None:  # not a run resumed: it starts, with the workflow as saved now (NotFound: deleted)
            saved = await self.store.get(workflow_id)
            spec = _spec_of(saved)
            # Its custom nodes as their Scripts are now, kept beside the spec, so a resume runs the code it started.
            scripts = await self.custom.scripts_of(spec)
            try:
                graph = Graph(with_scripts(spec, scripts))
            except Refused as e:  # saved before a check it fails now: it fails as the checks below fail it
                await self.tasks.checkpoint(run_id, {"spec": spec.model_dump(mode="json"), "resolved": scripts})
                raise TaskFailed(str(e), retry=False) from e
            source = graph.settings[graph.source]
            state = {"spec": spec.model_dump(mode="json"), "resolved": scripts,
                     "cursor": saved["last_read"] if source.only_new else 0,
                     "rows": 0, "pages": 0, "edges": [], "nodes": {},
                     "upto": await self.tables.last_write(source.workspace, source.table),
                     "found": [saved["last_read"], saved["resets"] or 0]}
            await self.tasks.checkpoint(run_id, state)
            # Checked again, as it is now (a custom node may have changed since the run was asked for); and the table
            # read must be there: a failed run says so (keeping the spec it would have run), where none there would
            # succeed on no rows.
            try:
                await self.check(spec, scripts)
            except ServiceError as e:
                why = f"The model is refused ({e})" if isinstance(e, Forbidden) else str(e)
                raise TaskFailed(why, retry=retryable(e)) from e
            try:
                await self._source_there(graph)
            except NotFound as e:
                raise TaskFailed(str(e), retry=False) from e
        else:
            graph = Graph(with_scripts(WorkflowSpec.model_validate(state["spec"]), state.get("resolved") or {}))
            source = graph.settings[graph.source]
        # What its nodes keep from page to page (the Script nodes' processes), ended with the run however it ends.
        scope = Scope(workflow=workflow_id)
        try:
            while True:
                rows, last = await self.tables.written_after(source.workspace, source.table, state["cursor"],
                                                             state["upto"], graph.spec.page_size,
                                                             list(source.filters.items()))
                if not rows:
                    break
                try:
                    counts = await self.tasks.stoppable(task, self._page(graph, _keyed(rows), write=True, run=run_id,
                                                                         scope=scope, totals=state["nodes"]))
                except ServiceError as e:  # a node's, a refused model's, or a busy service's (NodeFailed is one)
                    why = f"The model is refused ({e})" if isinstance(e, Forbidden) else str(e)
                    raise TaskFailed(f"{why}; the run stopped after {state['rows']} rows", retry=retryable(e)) from e
                _add_counts(state, counts)
                state.update(cursor=last, rows=state["rows"] + len(rows), pages=state["pages"] + 1)
                await self.tasks.checkpoint(run_id, state, None, f"{state['rows']} rows", progressed=True)
        except Exception:
            # Failed or cancelled: the pages it did are written, so the next run (or a retry) goes on after them.
            if source.only_new and await self.store.advance(workflow_id, state["cursor"], state["found"]):
                state["found"][0] = state["cursor"]
                await self.tasks.checkpoint(run_id, state)
            raise
        finally:
            await scope.close()
        if source.only_new:
            await self.store.advance(workflow_id, state["upto"], state["found"])
        return {"rows": state["rows"], "pages": state["pages"]}

    # ------------------------------------------------------------ dry run
    async def dry_run(self, spec: WorkflowSpec, limit: int = 20) -> dict[str, Any]:
        """The first ``limit`` rows of the source through the spec, writing nothing: for each edge the rows along
        it, for each node its rows in and out, the rows it failed (with the first error) and a few rows as they
        left it. A row a node fails is shown, not a failure of the dry run. Its requests are the workflow's, at its
        caller's priority (high unless it says), and leave no traces."""
        with on_behalf("workflow"):
            graph = await self.check(spec)
            await self._source_there(graph)
            source = graph.settings[graph.source]
            rows, _ = await self.tables.written_after(source.workspace, source.table, 0, None, min(limit, DRY_RUN_ROWS),
                                                      list(source.filters.items()))
            scope = Scope()
            try:
                counts = await self._page(graph, _keyed(rows), write=False, samples=SAMPLES, scope=scope)
            finally:
                await scope.close()
        return {"rows": len(rows), **counts}

    async def invoke(self, id: str, rows: builtins.list[dict[str, Any]]) -> dict[str, Any]:
        """``rows`` through the saved workflow at once, in place of its table's, writing nothing. It answers each row as
        it came out, in the order given (then any a node made: a SQL node's, a Split's chunks, an Explode's items, each
        item tied to its row by its ``parent``, the row's place in ``rows``), with the result of every node it went
        through under the node's id (and ``_error`` where one failed it), and the counts along each edge and through
        each node.
        Only a workflow the admin made ``invokable`` (Forbidden otherwise), since its SQL nodes read tables a client key
        may not, the service's own among them. Checked as a run is (400, 403, 404); its requests are the workflow's,
        at its caller's priority (high unless it says), and leave no traces."""
        spec = await self._saved(id)
        if not spec.invokable:
            raise Forbidden(f"Workflow {id!r} is not invokable: an admin turns that on in its spec")
        # Its own context before its check: its models are the admin's, not held to the calling key's. Its requests
        # still name the key, as they run for it.
        with on_behalf("workflow"):
            graph = await self.check(spec)
            ended: dict[Any, dict[str, Any]] = {i: {} for i in range(len(rows))}
            scope = Scope()
            try:
                counts = await self._page(graph, [{**row, "_row": i} for i, row in enumerate(rows)], write=False,
                                          ended=ended, client=True, scope=scope)
            finally:
                await scope.close()
        out = [{k: v for k, v in row.items() if k != "_row"} for row in ended.values()]
        return {"rows": out, **counts}

    # --------------------------------------------------------------- a page
    async def _page(self, graph: Graph, rows: builtins.list[dict[str, Any]], *, write: bool, scope: Scope,
                    samples: int = 0, ended: dict[Any, dict[str, Any]] | None = None, run: str | None = None,
                    client: bool = False, totals: dict[str, Any] | None = None) -> dict[str, Any]:
        """``rows`` (each with its key in ``_row``) through the graph: the rows along each edge, and each node's
        counts (and ``samples`` rows as they left it). Without ``write`` (a dry run, an invoke) nothing is written and
        the rows a node failed are shown instead of raising NodeFailed. ``ended`` gets each row by its key, every
        node's result it got gathered from all the ways it took. ``run`` is the run the page is of, which a Table write
        stamps on the rows it writes. ``client``: the rows go back to a client (``Step.told``). ``scope`` keeps what
        nodes keep across the run's pages; the caller closes it. ``totals``: a run's counts of each node from its pages before
        (a Notify's messages sent). What the nodes held for the page to send (a Notify's messages) goes once every node
        did its rows, so a page that fails sends nothing; but before a write into or a delete from the table read
        (last in the page), since a row it wrote or deleted would not be read again by the page done again."""
        inbox: dict[str, list[dict[str, Any]]] = {id: [] for id in graph.nodes}
        inbox[graph.source] = rows
        outbox: builtins.list[Any] = []
        nodes: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        for id in graph.order:
            items = inbox[id]
            if outbox and graph.into_read(id):
                # Before a write into the table read, whose rows a page cut short after it would not read again.
                _count_sent(nodes, await send_held(self.webhooks, outbox))
                outbox.clear()
            step = Step(id, graph.settings[id], graph, self, write, run=run, client=client, scope=scope,
                        before=(totals or {}).get(id, {}), outbox=outbox)
            try:
                outputs = await NODE_TYPES[graph.nodes[id].type].run(step, items)
            except (NodeFailed, Unavailable, Forbidden, Conflict):
                raise
            except (ServiceError, ValueError) as e:
                # Whose an error is, in one place: a row's the node catches (nodes.each); a busy service, a refused
                # model and a "not now" are the run's; any other refusal, or a value an expression could not use, is
                # the node's.
                said = str(e) if isinstance(e, ServiceError) else described(e)
                raise NodeFailed(id, said.removeprefix(f"Node {id!r}: ")) from e
            failed = outputs.get("error", [])
            stats = {"rows_in": len(items), "rows_out": sum(len(v) for k, v in outputs.items() if k != "error"),
                     "failed": len(failed), "error": failed[0]["_error"]["message"] if failed else None}
            stats.update(step.stats)  # a Table write's rows written, a Table delete's deleted, the revisions of the models it asked
            if failed and write and not any(e.output == "error" for e in graph.out_of[id]):
                raise NodeFailed(id, stats["error"])
            if ended is not None:
                for row in (row for rows_out in outputs.values() for row in rows_out):
                    ended.setdefault(row["_row"], {}).update(row)
            if samples:
                stats["samples"] = copy.deepcopy([row for rows_out in outputs.values() for row in rows_out][:samples])
            nodes[id] = stats
            taken: dict[str, int] = {}
            for edge in graph.out_of[id]:
                along = outputs.get(edge.output, [])
                # The first edge of an output takes its rows; each further one a copy, so the ways do not share rows.
                taken[edge.output] = taken.get(edge.output, 0) + 1
                if taken[edge.output] > 1:
                    along = copy.deepcopy(along)
                inbox[edge.target].extend(along)
                edges.append({"source": edge.source, "output": edge.output, "target": edge.target, "rows": len(along)})
        if outbox:
            _count_sent(nodes, await send_held(self.webhooks, outbox))
        return {"edges": edges, "nodes": nodes}


def _spec_of(workflow: dict[str, Any]) -> WorkflowSpec:
    """A stored workflow's spec, without what the store adds (its id, when it was made...)."""
    return WorkflowSpec.model_validate({k: workflow[k] for k in WorkflowSpec.model_fields if k in workflow})


def _source_of(spec: dict[str, Any]) -> tuple[Any, Any]:
    """The workspace and table a spec (as saved) reads."""
    for node in spec.get("nodes", []):
        if NODE_TYPES[node["type"]].source:
            return node["settings"].get("workspace"), node["settings"].get("table")
    return None, None


def _keyed(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A table's rows, each with its key (its id) in ``_row``, as ``_page`` takes them."""
    return [{**row, "_row": row["id"]} for row in rows]


def _count_sent(nodes: dict[str, dict[str, Any]], sent: dict[str, int]) -> None:
    """A page's Notify counts: the messages each node's ``send_held`` queued."""
    for id, n in sent.items():
        nodes[id]["sent"] = nodes[id].get("sent", 0) + n


def _add_counts(state: dict[str, Any], page: dict[str, Any]) -> None:
    """Fold a page's counts into the run's."""
    along = {(e["source"], e["output"], e["target"]): e for e in state["edges"]}
    for edge in page["edges"]:
        key = (edge["source"], edge["output"], edge["target"])
        if key in along:
            along[key]["rows"] += edge["rows"]
        else:
            along[key] = dict(edge)
    state["edges"] = list(along.values())
    for id, stats in page["nodes"].items():
        total = state["nodes"].setdefault(id, {"rows_in": 0, "rows_out": 0, "failed": 0, "error": None})
        for key in ("rows_in", "rows_out", "failed", "written", "deleted", "sent"):
            if key in stats:
                total[key] = total.get(key, 0) + stats[key]
        for model, revisions in stats.get("revisions", {}).items():
            seen = total.setdefault("revisions", {}).setdefault(model, [])
            seen.extend(r for r in revisions if r not in seen)
        total["error"] = stats["error"] or total["error"]
