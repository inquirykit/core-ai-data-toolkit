"""
The task and schedule tables: what was asked for, where it got to, and how it
ended. Every piece of background work is a row of the ``tasks`` table, a task
of some kind (tasks/runner.py): a job (a script in its own process), an eval
run, a webhook delivery. They are /db tables in the ``tasks`` workspace (db/tables.py),
which the admin's Data section shows read-only; the store writes them with
its own SQL, since a task is claimed with a conditional UPDATE so only one
runner runs it, and cancelled with one: flagged, and ended there and then
when it is queued. What a run's end makes of its task (succeeded, queued again
for a retry or to resume, failed, cancelled) is decided here, by one pure rule
(``after``), which ``settle`` applies in one transaction under the store's
write lock: the runner says how the run ended, and acts on the answer.

Every method is async: it runs on the database's thread pool
(db/engine.py), never on the event loop. A write that clashes with a
concurrent one is run again.
"""

import json
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Literal, get_args
from collections.abc import Sequence

from core.priorities import PRIORITIES
from db import Database, DocumentStore, Where, on_pool
from db.tables import TableSchema, TableStore, schema_of, table_type
import builtins

WORKSPACE = "tasks"
TABLES: dict[str, TableSchema] = {
    "tasks": schema_of(
        "kind:string+",          # the name of a Kind declared on tasks/runner.py (job, run, copy...), each with its limit
        "priority:string",       # high | normal | low (core/priorities.py)
        "ref:string",            # what it works on: a run's id, a bucket (workspace/bucket), a webhook's URL
        "model_id:string",       # the model it needs, when it needs one: tasks on loaded models go first
        "job:string",            # a job's name (GET /jobs/types), for the kind job
        "status:string+",        # queued | running | succeeded | failed | cancelled
        "params:object",
        "progress:number",       # 0..1, null if unknown
        "message:string",
        "result:any",            # what the task gave, as JSON
        "error:string",
        "created:number+", "started:number", "finished:number",
        "attempts:integer",      # times it was resumed after the service died while it ran
        "cancel:boolean",
        "schedule_id:string+",   # the schedule that submitted it, if any
        "webhook_url:string",    # POSTed to when it finishes, besides WEBHOOK_URLS
        "retries:integer",       # times in a row it is retried after failing (tasks/runner.py), and the wait before the first
        "retry_delay_s:number",
        "timeout_s:number",      # longest it may run, null for no limit
        "retried:integer",       # times it has been retried in a row: a checkpoint of work done starts it again
        "not_before:number",     # a retry waits in the queue until then
        "state:object",          # how far a run got, as its kind keeps it (checkpoint): it goes on from there
    ),
    "schedules": schema_of(
        "name:string",
        "kind:string",           # the kind of task it submits (tasks/schedule.py)
        "job:string",            # what that kind runs: a job's name for "job"
        "params:object",
        "cron:string",           # five fields, or null when interval_s is set
        "interval_s:number", "enabled:boolean", "webhook_url:string", "priority:string",
        "created:number", "updated:number", "next_run:number+", "last_run:number",
        "last_task_id:string",
        "retries:integer", "retry_delay_s:number", "timeout_s:number",  # given to the tasks it submits
        "keep_last:integer",     # the latest of its ended tasks kept (its kind deletes the older ones); null: every one
    ),
}
TASK = table_type(WORKSPACE, "tasks")
SCHEDULE = table_type(WORKSPACE, "schedules")

# A task's status, as the API declares it too (api/responses/tasks.py).
Status = Literal["queued", "running", "succeeded", "failed", "cancelled"]
QUEUED, RUNNING, SUCCEEDED, FAILED, CANCELLED = get_args(Status)
# The wait before a task's first retry when it was not given one, and the longest wait before one (it doubles at each).
RETRY_DELAY_S = 30.0
MAX_RETRY_DELAY_S = 3600.0
FINISHED = (SUCCEEDED, FAILED, CANCELLED)
# Times a resumable task is resumed after the service died while it ran.
MAX_RESUMES = 2
INTERRUPTED = "Interrupted: the service stopped while it ran"
# What a resumable task the service stopped under says when it is not queued again, a newer one of its ref waiting.
REPLACED = "the service stopped under it, and a newer task of its ref does its work"
# The longest error a task keeps.
MAX_ERROR = 2000
# What the API shows of a row (api/responses/tasks.py, Task).
PUBLIC = ("id", "kind", "ref", "job", "model_id", "status", "priority", "params", "progress", "message", "result",
          "error", "created", "started", "finished", "schedule_id", "webhook_url", "retries", "retry_delay_s",
          "timeout_s", "retried", "not_before")
# With _seq, the write number a task was made with (db/rows.py), which no change of it moves: the order of a list.
TASK_COLUMNS = ("id", "_seq", *TABLES["tasks"].fields)
SCHEDULE_COLUMNS = ("id", *TABLES["schedules"].fields)


def _new(id: str, job: str | None, params: dict[str, Any], schedule_id: str | None = None,
         webhook_url: str | None = None, *, kind: str = "job", priority: str = "normal", ref: str | None = None,
         model_id: str | None = None, retries: int = 0, retry_delay_s: float = RETRY_DELAY_S,
         timeout_s: float | None = None) -> dict[str, Any]:
    """A new task's row, queued."""
    return {"id": id, "kind": kind, "priority": priority, "ref": ref, "model_id": model_id, "job": job,
            "status": QUEUED, "params": params, "created": time.time(), "cancel": False, "schedule_id": schedule_id,
            "webhook_url": webhook_url, "retries": retries, "retry_delay_s": retry_delay_s, "timeout_s": timeout_s,
            "retried": 0}


def _task(row: dict[str, Any]) -> dict[str, Any]:
    """A stored row with every column (null ones too) and its flag as a boolean."""
    out = {key: row.get(key) for key in TASK_COLUMNS}
    out["cancel"] = bool(out["cancel"])
    out["attempts"] = out["attempts"] or 0  # set on a resume, not when it is queued
    return out


def _schedule(row: dict[str, Any]) -> dict[str, Any]:
    out = {key: row.get(key) for key in SCHEDULE_COLUMNS}
    out["enabled"] = bool(out["enabled"])
    return out


def public(row: dict[str, Any]) -> dict[str, Any]:
    return {key: row.get(key) for key in PUBLIC}


def retry_delay(row: dict[str, Any]) -> float:
    """Seconds before a task's next retry: its retry_delay_s, doubled for each retry it has had."""
    return min(row["retry_delay_s"] * 2 ** row["retried"], MAX_RETRY_DELAY_S)


@dataclass(frozen=True)
class Ended:
    """How a task's run ended, as the runner saw it; ``after`` says what that makes the task."""

    # succeeded: it returned; failed: it raised, or ran past its timeout; cancelled: it stopped for a cancel;
    # interrupted: the service stopped under it, or (``died``) died while it ran.
    how: Literal["succeeded", "failed", "cancelled", "interrupted"]
    result: Any = None
    error: str | None = None
    # A failure a retry may fix: False for TaskFailed(retry=False), for a refusal but Unavailable or Conflict, and for
    # an error unforeseen.
    retry: bool = True
    # Interrupted, of a kind that resumes (on_interrupt="resume"); and by a death, which counts against MAX_RESUMES.
    resume: bool = False
    died: bool = False
    # Another task of its ref waits, which will do its work (a one_per_ref kind's): it is not queued again, for a
    # retry or to resume.
    superseded: bool = False


def after(row: dict[str, Any], ended: Ended, now: float) -> dict[str, Any]:
    """What a running task becomes as its run ends so: the columns that change, its status among them. The one rule
    of how a task ends:

    - a run that succeeded succeeds, flagged for a cancel or not: its work is done;
    - otherwise one flagged for a cancel, or stopped for one, ends cancelled: never queued again;
    - an interrupted run of a kind that resumes goes back in the queue, a death counted, until it has died more than
      MAX_RESUMES times; else, or of a kind that does not resume, it fails. One whose ref has another task waiting
      to do its work ends cancelled: nothing went wrong with it;
    - a failure goes back in the queue for a retry, after ``retry_delay``, while it has retries left, a retry may fix
      it and no other task of its ref waits to do its work; else it fails."""
    if ended.how == "succeeded":
        return {"status": SUCCEEDED, "result": ended.result, "error": None, "finished": now, "progress": 1.0,
                "message": "done"}
    if row["cancel"] or ended.how == "cancelled":
        return {"status": CANCELLED, "result": None, "error": None, "finished": now}
    back = {"status": QUEUED, "started": None, "progress": None}
    if ended.how == "interrupted":
        attempts = row["attempts"] + (1 if ended.died else 0)
        if ended.resume and ended.superseded:
            return {"status": CANCELLED, "result": None, "error": None, "finished": now, "message": REPLACED}
        if ended.resume and attempts <= MAX_RESUMES:
            return {**back, "attempts": attempts, "message": "resumed after a restart"}
        error = f"{INTERRUPTED}, and it was resumed {MAX_RESUMES} times already" if ended.resume else INTERRUPTED
        return {"status": FAILED, "result": None, "error": error, "finished": now}
    error = (ended.error or "")[:MAX_ERROR]
    if ended.retry and not ended.superseded and row["retried"] < row["retries"]:
        retried = row["retried"] + 1
        return {**back, "error": error, "retried": retried, "not_before": now + retry_delay(row),
                "message": f"failed; retry {retried} of {row['retries']} is queued"}
    return {"status": FAILED, "result": None, "error": error, "finished": now}


class TaskStore(DocumentStore):
    WORKSPACE = WORKSPACE
    OWNER = ("the task queue (jobs, eval runs, workflow runs, imports, backups, copies...): changed through their "
             "own routes")
    TABLES = TABLES

    def __init__(self, database: Database, tables: TableStore):
        super().__init__(database, tables)
        self._writes = threading.Lock()

    def _command(self, sql: str, params: dict[str, Any] | None = None) -> int:
        # One write at a time. Two at once on a task's row can lose one: DuckDB makes an update of an indexed column
        # (status) a delete and an insert of the whole row as that write saw it, so a cancel written while a claim was
        # under way came back false, and the job ran on. The service is one process, so a lock keeps them apart.
        with self._writes:
            return super()._command(sql, params)

    @on_pool
    def insert(self, id: str, job: str | None, params: dict[str, Any], schedule_id: str | None = None,
               webhook_url: str | None = None, *, kind: str = "job", priority: str = "normal",
               ref: str | None = None, model_id: str | None = None, retries: int = 0,
               retry_delay_s: float = RETRY_DELAY_S, timeout_s: float | None = None,
               one_per_ref: bool = False) -> dict[str, Any]:
        """Queue a task; the task as stored. Of a ``one_per_ref`` kind, the task of ``ref`` queued already, if there is
        one, is the task instead, and it does the work as asked now: what an earlier run of it kept (``state``) is
        dropped, since that run read an older input, and it goes at the more urgent of the two priorities. Its wait
        for a retry and the retries it spent stay, so asks that keep coming (a bucket's changes) do not undo the
        backoff. A schedule's ask makes the task its own, so the schedule's next tick sees it still going and leaves it
        alone: a task whose state each tick dropped would redo the same pages, each a
        checkpoint of work done (``progressed``), and never run out of retries. Looked for and written in one transaction under the write lock, as ``settle`` decides a retry: no two
        of a ref ever wait."""
        doc = _new(id, job, params, schedule_id, webhook_url, kind=kind, priority=priority, ref=ref, model_id=model_id,
                   retries=retries, retry_delay_s=retry_delay_s, timeout_s=timeout_s)
        db = self._db()

        def put() -> dict[str, Any]:
            if one_per_ref and ref is not None:
                queued = self._one(f"SELECT id, priority FROM {TASK} WHERE kind = $kind AND ref = $ref "
                                   "AND status = $queued", {"kind": kind, "ref": ref, "queued": QUEUED})
                if queued is not None:
                    urgent = max(priority, queued["priority"], key=PRIORITIES.__getitem__)
                    db.execute(f"UPDATE {TASK} SET state = NULL, priority = $priority, "
                               "schedule_id = coalesce($schedule, schedule_id) WHERE id = $id",
                               {"priority": urgent, "schedule": schedule_id, "id": queued["id"]})
                    return self._get(queued["id"])
            return _task(self._t.add_rows(db, WORKSPACE, "tasks", [doc])[0])

        with self._writes:
            return self._commit(db, put)

    @on_pool
    def insert_many(self, asks: Sequence[dict[str, Any]]) -> builtins.list[dict[str, Any]]:
        """Queue tasks, each ``insert``'s arguments, of kinds that are not ``one_per_ref``, in one statement: a third of
        the time of one each, and less the more there are. The tasks as stored, in the order asked."""
        docs = [_new(**ask) for ask in asks]
        db = self._db()
        with self._writes:
            stored = {row["id"]: row for row in self._commit(db, lambda: self._t.add_rows(db, WORKSPACE, "tasks", docs))}
        return [_task(stored[doc["id"]]) for doc in docs]

    @on_pool
    def active_for_schedule(self, schedule_id: str) -> list[dict[str, Any]]:
        """The schedule's tasks still queued or running."""
        rows = self._select(f"SELECT * FROM {TASK} WHERE schedule_id = $s AND status = ANY($active)",
                            {"s": schedule_id, "active": [QUEUED, RUNNING]})
        return [_task(r) for r in rows]

    @on_pool
    def ended_for_schedule(self, schedule_id: str, keep: int) -> list[dict[str, Any]]:
        """The schedule's tasks that ended but its ``keep`` latest, newest first."""
        rows = self._select(f"SELECT * FROM {TASK} WHERE schedule_id = $s AND status = ANY($ended) "
                            f"ORDER BY _seq DESC OFFSET {int(keep)}", {"s": schedule_id, "ended": list(FINISHED)})
        return [_task(r) for r in rows]

    # ------------------------------------------------------------ schedules
    @on_pool
    def schedules(self) -> list[dict[str, Any]]:
        return [_schedule(r) for r in self._select(f"SELECT * FROM {SCHEDULE} ORDER BY name, created")]

    def _get_schedule(self, id: str) -> dict[str, Any] | None:
        row = self._one(f"SELECT * FROM {SCHEDULE} WHERE id = $id", {"id": id})
        return _schedule(row) if row else None

    schedule = on_pool(_get_schedule)

    @on_pool
    def due_schedules(self, now: float) -> list[dict[str, Any]]:
        rows = self._select(f"SELECT * FROM {SCHEDULE} WHERE enabled = true AND next_run IS NOT NULL AND next_run <= $now "
                            f"ORDER BY next_run", {"now": now})
        return [_schedule(r) for r in rows]

    @on_pool
    def put_schedule(self, row: dict[str, Any]) -> dict[str, Any]:
        """Insert a schedule (every column of SCHEDULE_COLUMNS given)."""
        doc = {k: row.get(k) for k in SCHEDULE_COLUMNS}
        doc["params"] = doc["params"] or {}
        doc["enabled"] = bool(doc["enabled"])
        db = self._db()
        self._commit(db, lambda: self._t.write_row(db, WORKSPACE, "schedules", doc))
        return self._get_schedule(row["id"])

    @on_pool
    def change_schedule(self, id: str, changes: dict[str, Any]) -> dict[str, Any] | None:
        """Change only the given columns of a schedule, in one write: a tick's mark of its run (``mark_schedule_run``)
        is never written over. None when it is not there."""
        columns = ", ".join(f"{c} = ${c}::JSON" if c == "params" else f"{c} = ${c}" for c in changes)
        params = {**changes, "id": id}
        if "params" in changes:
            params["params"] = json.dumps(changes["params"] or {})
        if not self._command(f"UPDATE {SCHEDULE} SET {columns} WHERE id = $id", params):
            return None
        return self._get_schedule(id)

    @on_pool
    def mark_schedule_run(self, id: str, now: float, task_id: str | None, next_run: float | None) -> None:
        if task_id is None:  # skipped: the previous task is still going
            self._command(f"UPDATE {SCHEDULE} SET next_run = $next WHERE id = $id", {"next": next_run, "id": id})
        else:
            self._command(f"UPDATE {SCHEDULE} SET last_run = $now, last_task_id = $task, next_run = $next "
                          "WHERE id = $id", {"now": now, "task": task_id, "next": next_run, "id": id})

    @on_pool
    def delete_schedule(self, id: str) -> None:
        self._command(f"DELETE FROM {SCHEDULE} WHERE id = $id", {"id": id})

    # ---------------------------------------------------------------- tasks
    def _get(self, id: str) -> dict[str, Any] | None:
        row = self._one(f"SELECT * FROM {TASK} WHERE id = $id", {"id": id})
        return _task(row) if row else None

    get = on_pool(_get)

    @on_pool
    def list(self, limit: int = 50, statuses: Sequence[str] = (), kind: str | None = None,
             ref: str | None = None, before: int | None = None, jobs: Sequence[str] = ()) -> list[dict[str, Any]]:
        """Newest first, every kind or one, of any of ``statuses`` (any status when none) and of ``jobs`` (any when
        none); with ``ref``, only those working on it; with ``before``, those made before that write number (the last
        ``_seq`` of a page), so a page goes on where the last one stopped however many tasks came since."""
        where = (Where().add("kind", "=", kind).among("status", statuses).among("job", jobs).add("ref", "=", ref)
                 .add("_seq", "<", before))
        rows = self._select(f"SELECT * FROM {TASK}{where} ORDER BY _seq DESC LIMIT {int(limit)}", where.params)
        return [_task(r) for r in rows]

    @on_pool
    def tally(self, statuses: Sequence[str] = (), kind: str | None = None,
              finished_since: float | None = None) -> dict[tuple[str, str], int]:
        """How many tasks there are by (kind, status), of any of ``statuses`` (any when none), of ``kind`` (any when
        none), and, with ``finished_since``, only those that ended since then."""
        where = Where().among("status", statuses).add("kind", "=", kind).add("finished", ">=", finished_since)
        rows = self._select(f"SELECT kind, status, count(*) AS n FROM {TASK}{where} GROUP BY kind, status",
                            where.params)
        return {(row["kind"], row["status"]): row["n"] for row in rows}

    @on_pool
    def last_finished(self, kind: str, status: str) -> float | None:
        """When the latest task of ``kind`` that ended ``status`` ended; None when none did."""
        return self._select(f"SELECT max(finished) AS at FROM {TASK} WHERE kind = $kind AND status = $status",
                            {"kind": kind, "status": status})[0]["at"]

    @on_pool
    def due(self, kind: str, now: float, limit: int, busy: Sequence[str] = ()
            ) -> tuple[builtins.list[dict[str, Any]], float | None]:
        """The first ``limit`` of the kind's queued tasks that may start by ``now`` (not those of a ``busy`` ref), the
        most urgent first, then the oldest, with only what picking one reads; and when the first one waiting for its
        retry comes due. Their params can be large, and a queue long: the dispatcher reads this on each task's start
        and end. A cancel ends a queued task as it flags it (``cancel``), so none of them is being cancelled."""
        queued = f"FROM {TASK} WHERE status = $queued AND kind = $kind"
        params: dict[str, Any] = {"queued": QUEUED, "kind": kind, "now": now}
        later = self._select(f"SELECT min(not_before) AS at {queued} AND not_before > $now", params)[0]["at"]
        params.update(busy=list(busy), limit=limit, names=list(PRIORITIES), ranks=list(PRIORITIES.values()))
        urgency = "list_extract($ranks, list_position($names, priority))"
        rows = self._select(f"SELECT id, kind, ref, priority, model_id, created {queued} "
                            "AND (not_before IS NULL OR not_before <= $now) "
                            "AND (ref IS NULL OR NOT list_contains($busy, ref)) "
                            f"ORDER BY {urgency} DESC, created LIMIT $limit", params)
        return rows, later

    @on_pool
    def latest(self, kind: str, ref: str) -> dict[str, Any] | None:
        """The newest task of ``kind`` working on ``ref`` (an eval run is queued again when it resumes)."""
        row = self._one(f"SELECT * FROM {TASK} WHERE kind = $kind AND ref = $ref ORDER BY created DESC LIMIT 1",
                        {"kind": kind, "ref": ref})
        return _task(row) if row else None

    @on_pool
    def latest_of(self, kind: str, refs: builtins.list[str]) -> dict[str, dict[str, Any]]:
        """The newest task of ``kind`` working on each of ``refs`` that has one: ref -> task."""
        if not refs:
            return {}
        rows = self._select(f"SELECT * FROM {TASK} WHERE kind = $kind AND ref = ANY($refs) ORDER BY created",
                            {"kind": kind, "refs": list(refs)})
        return {row["ref"]: _task(row) for row in rows}

    @on_pool
    def with_status(self, status: str) -> builtins.list[dict[str, Any]]:
        rows = self._select(f"SELECT * FROM {TASK} WHERE status = $status ORDER BY created", {"status": status})
        return [_task(r) for r in rows]

    @on_pool
    def claim(self, id: str) -> bool:
        """Mark a queued task running; False if it is no longer queued (cancelled, or claimed)."""
        return self._command(
            f"UPDATE {TASK} SET status = $running, started = $now, progress = null, message = 'starting' "
            f"WHERE id = $id AND status = $queued",
            {"running": RUNNING, "now": time.time(), "id": id, "queued": QUEUED},
        ) == 1

    @on_pool
    def due_now(self, id: str) -> bool:
        """Make a queued task that waits for its retry due now; False if it is not queued."""
        return self._command(f"UPDATE {TASK} SET not_before = null WHERE id = $id AND status = $queued",
                             {"id": id, "queued": QUEUED}) == 1

    @on_pool
    def progress(self, id: str, fraction: float | None, message: str) -> None:
        self._command(f"UPDATE {TASK} SET progress = $fraction, message = $message WHERE id = $id AND status = $running",
                      {"fraction": fraction, "message": message, "id": id, "running": RUNNING})

    @on_pool
    def checkpoint(self, id: str, state: Any, fraction: float | None = None, message: str | None = None,
                   progressed: bool = False) -> None:
        params = {"state": json.dumps(state), "id": id}
        noted = ", retried = 0" if progressed else ""
        if message is not None:
            noted, params = noted + ", progress = $fraction, message = $message", {**params, "fraction": fraction,
                                                                                  "message": message}
        self._command(f"UPDATE {TASK} SET state = $state::JSON{noted} WHERE id = $id", params)

    @on_pool
    def cancel(self, id: str) -> dict[str, Any] | None:
        """Ask a task to stop, in one statement: flag it, and end it cancelled there and then when it is queued (a
        running one ends as its run does, ``settle``). The task as it now is; None when it had ended already, or is
        not there. One write, so nothing cut between two leaves a queued task flagged, which nothing would start or
        end."""
        db = self._db()

        def flag() -> dict[str, Any] | None:
            ends = "CASE WHEN status = $queued THEN {} ELSE {} END"
            changed = db.execute(
                f"UPDATE {TASK} SET cancel = true, status = {ends.format('$cancelled', 'status')}, "
                f"finished = {ends.format('$now', 'finished')}, result = {ends.format('NULL', 'result')}, "
                f"error = {ends.format('NULL', 'error')} WHERE id = $id AND status = ANY($active)",
                {"queued": QUEUED, "cancelled": CANCELLED, "now": time.time(), "id": id,
                 "active": [QUEUED, RUNNING]})
            return self._get(id) if changed else None

        with self._writes:
            return self._commit(db, flag)

    @on_pool
    def settle(self, id: str, ended: Ended, one_per_ref: bool = False) -> dict[str, Any] | None:
        """Store how a running task's run ended and what that makes it (``after``): read, decided and written in one
        transaction under the write lock, so no cancel lands between the read and the write. Of a ``one_per_ref`` kind,
        a run that failed or was interrupted is not queued again while another task of its ref waits: that one does
        the work, and this one after it would do it again, as it was asked for before (and two would wait). The task
        as it now is; None when it is not running (it ended already, or is not there)."""
        db = self._db()

        def end() -> dict[str, Any] | None:
            row = self._get(id)
            if row is None or row["status"] != RUNNING:
                return None
            now, how = time.time(), ended
            if one_per_ref and ended.how in ("failed", "interrupted") and row["ref"] is not None:
                waiting = self._one(f"SELECT id FROM {TASK} WHERE kind = $kind AND ref = $ref AND status = $queued "
                                    "AND id <> $id LIMIT 1", {"kind": row["kind"], "ref": row["ref"], "queued": QUEUED,
                                                              "id": id})
                how = replace(ended, superseded=waiting is not None)
            changes = after(row, how, now)
            try:
                result = None if changes.get("result") is None else json.dumps(changes["result"], allow_nan=False)
            except (TypeError, ValueError) as e:
                # Not storable as JSON (an object, NaN): the run fails, rather than stay running for ever.
                changes = after(row, Ended("failed", error=f"Its result could not be stored as JSON: {e}",
                                           retry=False), now)
                result = None
            columns = ", ".join(f"{c} = ${c}::JSON" if c == "result" else f"{c} = ${c}" for c in changes)
            params = {**changes, "id": id, "running": RUNNING}
            if "result" in changes:
                params["result"] = result
            changed = db.rows(f"UPDATE {TASK} SET {columns} WHERE id = $id AND status = $running RETURNING *", params)
            return _task(changed[0]) if changed else self._get(id)

        with self._writes:
            return self._commit(db, end)

    @on_pool
    def delete(self, id: str) -> None:
        self._command(f"DELETE FROM {TASK} WHERE id = $id", {"id": id})

    @on_pool
    def delete_of(self, kind: str, ref: str) -> int:
        """Delete the kind's tasks of ``ref`` that have ended (a workflow's runs, as it is deleted); how many."""
        return self._command(f"DELETE FROM {TASK} WHERE kind = $kind AND ref = $ref AND status = ANY($finished)",
                             {"kind": kind, "ref": ref, "finished": list(FINISHED)})

    @on_pool
    def prune(self, kind: str, before: float) -> int:
        """Delete the kind's tasks that ended before ``before``; how many."""
        return self._command(f"DELETE FROM {TASK} WHERE kind = $kind AND status = ANY($finished) AND finished < $cutoff",
                             {"kind": kind, "finished": list(FINISHED), "cutoff": before})
