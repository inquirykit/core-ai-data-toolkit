"""
The request log and model events for the /admin dashboard, in the DuckDB
database.

A request is a row of tk_request: its model, task, outcome, duration, tokens,
and the tags, session and backend that served it. Each of its inputs (one,
or a batch's) is a trace in tk_trace while traces are kept: the input and
output, cut down to keep (models/capture.py), and their words, split once
as they are written (as the /db tables' index splits them: db/schema.py),
which a search scans. A request's row is kept MONITORING_RETENTION_DAYS, its
traces TRACE_RETENTION_DAYS (never longer than their request); requests whose
context skips traces (an eval run's, a workflow's) have none. A trace can
take feedback (tk_feedback: a score, the output it should have had, a
comment) from whoever sent its request; it goes with its trace. Recording
never blocks: rows go onto a queue that one background thread writes in
batches (db.BatchWriter), where the inputs are cut down too.

Each batch also adds its requests to an hourly summary (tk_request_hour: per
hour, model and task, the counts, tokens and a latency histogram), in the same
transaction, so it is always current. A range of at most RAW_SPAN_S within the
request history is summarized from its requests, at any resolution; a longer
or older one from the hourly summary, in whole hours, which is kept for
HOURS_KEPT_DAYS. A day's requests are thousands of rows, its hours a few dozen.
"""

import json
import logging
import math
import os
import time
from collections import Counter
from typing import Any, Literal, get_args
from collections.abc import Iterable

from core.errors import NotFound
from db import Database, QueuedStore, Where, on_long_pool, on_pool
from db.tables import split_words, words_held
from models.capture import GOOD_FEEDBACK, as_map, compact, input_text, output_text, storable, text_of
from models.events import RequestStatus


logger = logging.getLogger(__name__)

REQUEST = "tk_request"
TRACE = "tk_trace"
HOUR = "tk_request_hour"
EVENT = "tk_event"
FEEDBACK = "tk_feedback"
# What the request log's feedback filter takes: any feedback, a good or bad score, or a correction.
FeedbackFilter = Literal["any", "good", "bad", "corrected"]
FEEDBACK_WHERE: dict[str, str] = {"any": "f.trace_id IS NOT NULL", "good": f"f.score >= {GOOD_FEEDBACK}",
                                  "bad": f"f.score < {GOOD_FEEDBACK}", "corrected": "f.correction IS NOT NULL"}
# The first characters of a request's input and output a list shows.
PREVIEW_CHARS = 240
# How long feedback on a trace not yet in the table waits for the writer: a trace just recorded is written well
# within it, and a made-up id is a 404 after it.
FEEDBACK_WAIT_S = 5.0
SCHEMA: dict[str, dict[str, Any]] = {
    REQUEST: {
        "props": {
            "id": "BIGINT", "ts": "DOUBLE", "model_id": "VARCHAR", "task": "VARCHAR",
            "status": "VARCHAR",            # ok | client_error | error
            "duration_ms": "DOUBLE",
            "cold": "BOOLEAN",             # the model was loaded for this request
            "error": "VARCHAR",             # exception class name
            "trace_id": "VARCHAR",          # its first input's trace, when it has one
            "prompt_tokens": "INTEGER",    # token counts of generation requests, when the model reports them
            "completion_tokens": "INTEGER",
            "tags": "VARCHAR[]",           # X-Trace-Tag, X-Session-Id (models/events.py)
            "session": "VARCHAR",
            "backend": "VARCHAR",          # what served a model server entry
            "source": "VARCHAR",           # where it came from: api, admin, data, workflow, eval (models/events.py)
            "key_id": "VARCHAR",           # the client key that sent it (access/keys.py), when one did
            "inputs": "INTEGER",           # what its model worked through: an embedding's texts, a batch's inputs
        },
        "indexes": [("id", True), ("ts", False)],
    },
    TRACE: {
        "props": {
            "id": "VARCHAR", "request_id": "BIGINT", "ts": "DOUBLE",
            "input": "JSON", "output": "JSON",
            "preview": "VARCHAR",           # the first PREVIEW_CHARS of its input's and output's text
            "words": "VARCHAR",             # their words, as a search splits them (db.tables.split_words)
            "input_chars": "INTEGER", "output_chars": "INTEGER",
            "error": "VARCHAR",             # the request's error, with its text
        },
        "indexes": [("id", True), ("request_id", False), ("ts", False)],
    },
    HOUR: {
        "props": {
            "hour": "BIGINT",                # Unix time the hour starts at
            "model_id": "VARCHAR", "task": "VARCHAR",
            "ok": "INTEGER", "client_error": "INTEGER", "error": "INTEGER",  # its requests, by status
            "cold_starts": "INTEGER", "prompt_tokens": "BIGINT", "completion_tokens": "BIGINT",
            "last_request": "DOUBLE",
            "latency": "VARCHAR",           # the durations' histogram, JSON {bucket: count} (see latency_bucket)
            "sources": "VARCHAR",           # where its requests came from, JSON {source: count} (REQUEST's source)
        },
        "indexes": [("hour, model_id, task", True), ("hour", False)],
    },
    EVENT: {
        "props": {
            "id": "BIGINT", "ts": "DOUBLE",
            "kind": "VARCHAR",              # models/events.py's ModelEventKind
            "model_key": "VARCHAR", "duration_ms": "DOUBLE", "detail": "VARCHAR", "pid": "INTEGER",
        },
        "indexes": [("id", True), ("ts", False)],
    },
    # One per trace, the latest given: who gave it is the client key that sent the request (or the admin).
    FEEDBACK: {
        "props": {
            "trace_id": "VARCHAR", "ts": "DOUBLE",
            "score": "DOUBLE",              # 1 right, 0 wrong, or between
            "correction": "JSON",           # the output it should have had
            "comment": "VARCHAR", "key_id": "VARCHAR",
        },
        "indexes": [("trace_id", True)],
    },
}
# Ranges up to this long are summarized from their requests (when the request history still has them).
RAW_SPAN_S = 6 * 3600
# The hourly summary is kept this long, or as long as the requests when that is longer.
HOURS_KEPT_DAYS = 90

# Latency as a histogram: a duration of ``ms`` falls in bucket ceil(log(ms, GAMMA)), and a bucket reads as a value
# within ACCURACY of every duration in it (as DDSketch does). Histograms add up, so percentiles over many hours are
# as close as over the requests themselves.
ACCURACY = 0.01
GAMMA = (1 + ACCURACY) / (1 - ACCURACY)
FASTEST_MS = 0.001  # shorter durations count as this

STATUSES = get_args(RequestStatus)

# What a tally adds up, besides its latency histogram and last request.
SUMS = (*STATUSES, "cold_starts", "prompt_tokens", "completion_tokens")


def latency_bucket(ms: float) -> int:
    return math.ceil(math.log(max(ms, FASTEST_MS), GAMMA))


def percentile(histogram: dict[int, int], q: float) -> float | None:
    """Nearest-rank percentile of a latency histogram, within ACCURACY (None when empty)."""
    total = sum(histogram.values())
    if not total:
        return None
    rank, seen = max(1, math.ceil(total * q / 100)), 0
    for bucket in sorted(histogram):
        seen += histogram[bucket]
        if seen >= rank:
            return 2 * GAMMA ** bucket / (GAMMA + 1)
    return None



def tally() -> dict[str, Any]:
    """Nothing counted yet."""
    return {**dict.fromkeys(SUMS, 0), "last_request": None, "latency": Counter(), "sources": Counter()}


def add(into: dict[str, Any], part: dict[str, Any]) -> None:
    """Count ``part`` (a request, an hour or another tally) into ``into``."""
    for name in SUMS:
        into[name] += part[name] or 0
    if part["last_request"] is not None:
        into["last_request"] = max(into["last_request"] or 0, part["last_request"])
    into["latency"].update(part["latency"])
    into["sources"].update(part["sources"])


def of_request(row: Any) -> dict[str, Any]:
    """A request row as a tally of one, at its time."""
    return {
        "at": row["ts"], "model_id": row["model_id"], "task": row["task"],
        **{status: int(row["status"] == status) for status in STATUSES},
        "cold_starts": int(bool(row["cold"])),
        "prompt_tokens": row["prompt_tokens"], "completion_tokens": row["completion_tokens"],
        "last_request": row["ts"], "latency": {latency_bucket(row["duration_ms"]): 1},
        # A request from before the log kept where it came from is "other".
        "sources": {row.get("source") or "other": 1},
    }


def of_tallied(row: dict[str, Any]) -> dict[str, Any]:
    """A tally the database made of a point's requests to one model and task (``summary``), at its last request."""
    return {**row, "last_request": row["at"], "latency": row["latency"] or {}, "sources": row["sources"] or {}}


def of_hour(row: dict[str, Any]) -> dict[str, Any]:
    """An hourly summary row as a tally, at its hour's start."""
    return {**row, "at": row["hour"], "latency": {int(b): n for b, n in json.loads(row["latency"] or "{}").items()},
            "sources": json.loads(row.get("sources") or "{}")}


def hours_of(rows: Iterable[Any]) -> dict[tuple[int, str, str], dict[str, Any]]:
    """Request rows tallied by (hour, model_id, task)."""
    hours: dict[tuple[int, str, str], dict[str, Any]] = {}
    for row in rows:
        key = (int(row["ts"] // 3600 * 3600), row["model_id"], row["task"])
        add(hours.setdefault(key, tally()), of_request(row))
    return hours


def hourly_buckets(since: float, until: float, buckets: int) -> tuple[float, float, int]:
    """A timeline of at most ``buckets`` points of whole hours, from the hour ``since`` falls in: where it starts,
    how long each point is and how many there are."""
    start = since // 3600 * 3600
    bucket_s = max(1, math.ceil((until - start) / buckets / 3600)) * 3600
    return start, bucket_s, math.ceil((until - start) / bucket_s)


def summarize(parts: Iterable[dict[str, Any]], since: float, until: float, buckets: int = 60,
              bucket_s: float | None = None) -> dict[str, Any]:
    """Totals, per-model stats and a timeline of ``buckets`` points from tallies (of_request, of_tallied, of_hour).

    The points start at ``since``, each ``bucket_s`` long (an even share of the range when left out); a part
    counts in the point its ``at`` falls in.
    """
    bucket_s = bucket_s or max((until - since) / buckets, 1.0)
    timeline = [tally() for _ in range(buckets)]
    per_model: dict[str, dict[str, Any]] = {}
    total = tally()
    for part in parts:
        add(total, part)
        key = f"{part['model_id']}:{part['task']}"
        if key not in per_model:
            per_model[key] = {"model_key": key, "model_id": part["model_id"], "task": part["task"], **tally()}
        add(per_model[key], part)
        index = min(int((part["at"] - since) // bucket_s), buckets - 1)
        if index >= 0:
            add(timeline[index], part)

    def latency(t: dict[str, Any]) -> dict[str, float | None]:
        return {"p50_ms": percentile(t["latency"], 50), "p95_ms": percentile(t["latency"], 95)}

    def counts(t: dict[str, Any]) -> dict[str, Any]:
        return {"requests": sum(t[s] for s in STATUSES), "client_errors": t["client_error"], "errors": t["error"],
                "prompt_tokens": t["prompt_tokens"], "completion_tokens": t["completion_tokens"], **latency(t)}

    totals = counts(total)
    return {
        "since": since,
        "until": until,
        "bucket_s": bucket_s,
        "totals": {
            **totals,
            "ok": total["ok"],
            "error_rate": total["error"] / totals["requests"] if totals["requests"] else 0.0,
            "requests_per_min": totals["requests"] / ((until - since) / 60),
            "sources": dict(total["sources"]),
        },
        "models": sorted(({"model_key": m["model_key"], "model_id": m["model_id"], "task": m["task"], **counts(m),
                           "cold_starts": m["cold_starts"], "last_request": m["last_request"]}
                          for m in per_model.values()), key=lambda m: (-m["requests"], m["model_key"])),
        "timeline": [{"start": since + i * bucket_s, **{s: p[s] for s in STATUSES}, **latency(p)}
                     for i, p in enumerate(timeline)],
    }


def _hour_row(key: tuple[int, str, str], counted: dict[str, Any]) -> dict[str, Any]:
    hour, model_id, task = key
    return {"hour": hour, "model_id": model_id, "task": task, **{name: counted[name] for name in SUMS},
            "last_request": counted["last_request"], "latency": json.dumps(counted["latency"], separators=(",", ":")),
            "sources": json.dumps(counted["sources"], separators=(",", ":"))}


class MonitoringStore(QueuedStore):
    """The request log and model events; see the module docstring. The dashboard pages events by id."""

    SCHEMA = SCHEMA
    RETAINED = ((REQUEST, "ts"), (EVENT, "ts"))

    def __init__(self, database: Database, retention_days: float = 7.0, trace_days: float = 3.0,
                 trace_max_chars: int = 8000, max_queue: int = 10_000):
        super().__init__(database, "monitoring-writer", retention_days, max_queue, batch_size=500)
        self.trace_days = trace_days
        self.trace_max_chars = trace_max_chars

    @property
    def tracing(self) -> bool:
        """Whether requests' inputs and outputs are kept (TRACE_RETENTION_DAYS > 0)."""
        return self.trace_days > 0

    @property
    def traces_kept_days(self) -> float:
        """How long a trace is kept: TRACE_RETENTION_DAYS, never longer than its request."""
        return min(self.trace_days, self.retention_days)

    # --------------------------------------------------------------- writing
    def record_request(
        self, model_id: str, task: str, status: str, duration_ms: float, cold: bool, error: str | None = None,
        prompt_tokens: int | None = None, completion_tokens: int | None = None, *, tags: Iterable[str] = (),
        session: str | None = None, backend: str | None = None, source: str | None = None,
        key_id: str | None = None, inputs: int | None = None, calls: Iterable[tuple] = (), message: str | None = None,
    ) -> None:
        """Queue the request's row, and a trace of each of ``calls`` (its trace id, input and output) while traces are
        kept; ``message`` is its error with its text. Never blocks: the inputs and outputs go on the queue as they
        are, and are cut down to keep by the writer."""
        calls = list(calls) if self.tracing else []
        text = lambda value: None if value is None else storable(value)  # what a client named
        self.writer.put((REQUEST, {
            "id": self._next_id(), "ts": time.time(), "model_id": text(model_id), "task": text(task), "status": status,
            "duration_ms": float(duration_ms), "cold": bool(cold), "error": error,
            "trace_id": calls[0][0] if calls else None, "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens, "tags": [storable(t) for t in tags], "session": text(session),
            "backend": text(backend), "source": source, "key_id": key_id, "inputs": inputs,
        }, calls, text(message)))

    def _traces_of(self, request: dict[str, Any], calls: list[tuple], error: str | None) -> list[dict[str, Any]]:
        """A request's inputs and outputs as the rows of TRACE, cut down to keep."""
        docs = []
        for trace_id, given, answered in calls:
            inp = compact(given, self.trace_max_chars)
            out = compact(answered, self.trace_max_chars) if answered is not None else None
            text = text_of([input_text(inp), output_text(out) if out is not None else ""])
            docs.append({
                "id": trace_id, "request_id": request["id"], "ts": request["ts"], "input": as_map(inp),
                "output": None if out is None else as_map(out),
                "preview": text[:PREVIEW_CHARS], "words": text,  # split as it goes in (_write)
                "input_chars": len(json.dumps(inp, ensure_ascii=False)),
                "output_chars": 0 if out is None else len(json.dumps(out, ensure_ascii=False)), "error": error,
            })
        return docs

    def record_event(
        self, kind: str, model_key: str, duration_ms: float | None = None, detail: str | None = None
    ) -> None:
        self.writer.put((EVENT, {
            "id": self._next_id(), "ts": time.time(), "kind": kind, "model_key": model_key,
            "duration_ms": None if duration_ms is None else float(duration_ms), "detail": detail, "pid": os.getpid(),
        }))

    def _write(self, items: list[Any]) -> None:
        requests = [item for item in items if item[0] == REQUEST]
        hours = hours_of(doc for _, doc, *_ in requests)
        traces = [t for _, doc, calls, error in requests for t in self._traces_of(doc, calls, error)]
        db = self._db()

        def work() -> None:
            self._insert_many(db, REQUEST, [doc for _, doc, *_ in requests])
            self._insert_many(db, TRACE, traces, made={"words": split_words})
            self._insert_many(db, EVENT, [item[1] for item in items if item[0] == EVENT])
            self._add_hours(db, hours)

        self._commit(db, work)

    def _add_hours(self, db, hours: dict[tuple[int, str, str], dict[str, Any]]) -> None:
        """Count ``hours`` (hours_of) into the hourly summary, in the caller's transaction."""
        if not hours:
            return
        rows = self._rows(db, f"SELECT * FROM {HOUR} WHERE hour = ANY($hours)", {"hours": sorted({k[0] for k in hours})})
        kept = {(r["hour"], r["model_id"], r["task"]): r for r in rows}
        for key, counted in hours.items():
            if key not in kept:
                self._insert(db, HOUR, _hour_row(key, counted))
                continue
            merged = tally()
            add(merged, counted)
            add(merged, of_hour(kept[key]))
            row = self._values(HOUR, _hour_row(key, merged))
            db.execute(f"UPDATE {HOUR} SET {', '.join(f'{k} = ${k}' for k in row)} WHERE hour = $hour AND "
                       "model_id = $model_id AND task = $task", row)

    def _prune(self) -> int:
        """Requests and events past the retention, traces past theirs (never kept longer than their request: all of
        them while traces are off), and hours past theirs."""
        now = time.time()
        kept_days = max(self.retention_days, HOURS_KEPT_DAYS)
        traces = self._delete_older(TRACE, "ts", now - self.traces_kept_days * 86400)
        # Feedback goes with its trace.
        feedback = self._command(f"DELETE FROM {FEEDBACK} f WHERE NOT EXISTS (SELECT 1 FROM {TRACE} t "
                                 "WHERE t.id = f.trace_id)")
        return super()._prune() + traces + feedback + self._delete_older(HOUR, "hour", now - kept_days * 86400)

    # --------------------------------------------------------------- reading
    # A long window over a busy request log can take a second (60M rows, 7 days): not on the short calls' pool.
    @on_long_pool
    def window(self, since: float, until: float, model_id: str | None = None,
               task: str | None = None) -> dict[str, Any]:
        """The requests between ``since`` and ``until``, of one model and task when given: how many, how many failed
        on the service's side (status error), and their 95th percentile duration (None without any). What an alert
        reads (alerts/measures.py); requests older than the request log keeps are gone."""
        where = Where("ts >= $since", "ts <= $until").add("model_id", "=", model_id).add("task", "=", task)
        row = self._select(f"SELECT count(*) AS requests, count(*) FILTER (WHERE status = 'error') AS errors, "
                           f"quantile_cont(duration_ms, 0.95) AS p95_ms FROM {REQUEST}{where}",
                           {**where.params, "since": since, "until": until})[0]
        return {"requests": row["requests"], "errors": row["errors"], "p95_ms": row["p95_ms"]}

    @on_pool
    def summary(self, since: float, until: float, buckets: int = 60) -> dict[str, Any]:
        """summarize() over the range: from its requests when it is at most RAW_SPAN_S long and the request
        history still has them, else from the hourly summary, starting at the hour ``since`` falls in."""
        if until - since <= RAW_SPAN_S and since >= time.time() - self.retention_days * 86400:
            # Tallied by the database, a row per model, task and point of the timeline: the dashboard asks every few
            # seconds, and a busy hour's requests read into Python one by one would cost seconds each time.
            bucket_s = max((until - since) / buckets, 1.0)
            statuses = ", ".join(f"count(*) FILTER (WHERE status = '{s}') AS {s}" for s in STATUSES)
            rows = self._select(
                f"SELECT model_id, task, max(ts) AS at, {statuses}, count(*) FILTER (WHERE cold) AS cold_starts, "
                "sum(prompt_tokens) AS prompt_tokens, sum(completion_tokens) AS completion_tokens, "
                # latency_bucket(), as the hourly summary counts it
                "histogram(ceil(ln(greatest(duration_ms, $fastest)) / ln($gamma))::INTEGER) AS latency, "
                f"histogram(coalesce(source, 'other')) AS sources FROM {REQUEST} WHERE ts >= $since AND ts <= $until "
                "GROUP BY model_id, task, floor((ts - $since) / $bucket_s)",
                {"since": since, "until": until, "bucket_s": bucket_s, "fastest": FASTEST_MS, "gamma": GAMMA})
            return summarize(map(of_tallied, rows), since, until, buckets, bucket_s)
        start, bucket_s, points = hourly_buckets(since, until, buckets)
        rows = self._select(f"SELECT * FROM {HOUR} WHERE hour >= $start AND hour < $until",
                            {"start": start, "until": until})
        return summarize(map(of_hour, rows), start, until, points, bucket_s)

    @on_pool
    def events(
        self,
        after_id: int = 0,
        limit: int = 100,
        since: float | None = None,
        until: float | None = None,
    ) -> list[dict[str, Any]]:
        """Newest first; with ``after_id``, only events newer than that one; ``since``/``until`` bound ``ts``."""
        where = Where().add("id", ">", after_id).add("ts", ">=", since).add("ts", "<=", until)
        return self._select(f"SELECT * FROM {EVENT}{where} ORDER BY id DESC LIMIT {int(limit)}", where.params)

    async def recent_requests(
        self,
        limit: int = 50,
        since: float | None = None,
        until: float | None = None,
        status: str | None = None,
        model: str | None = None,
        tag: str | None = None,
        session: str | None = None,
        q: str | None = None,
        key_id: str | None = None,
        feedback: FeedbackFilter | None = None,
    ) -> list[dict[str, Any]]:
        """Newest first, each with the first words of its first trace (``preview``), or of the trace that holds the
        words of ``q`` (and ``trace_id`` that one's), and that trace's feedback (``feedback_score``, ``corrected``).
        ``status``, ``tag``, ``session`` and ``key_id`` match exactly; ``model`` is a case-insensitive substring of the
        model ID or task; ``q`` holds words one of its traces holds, which only a request with traces can;
        ``feedback`` (FEEDBACK_WHERE) is that trace's. A search reads every kept trace's words: a long call
        (db/engine.py, Database)."""
        return await self._run(self._requests, limit, since, until, status, model, tag, session, q, key_id, feedback,
                               long=bool(q))

    def _requests(self, limit, since, until, status, model, tag, session, q, key_id, feedback) -> list[dict[str, Any]]:
        given = f"SELECT r.*, f.score AS feedback_score, f.correction IS NOT NULL AS corrected FROM {REQUEST} r"
        where = (Where("r.id IS NOT NULL", *([FEEDBACK_WHERE[feedback]] if feedback else []))
                 .add("r.ts", ">=", since).add("r.ts", "<=", until)
                 .add("r.status", "=", status).add("r.session", "=", session).add("r.key_id", "=", key_id)
                 .contains("r.tags", tag)
                 .like(["r.model_id", "r.task"], model))
        if not q:
            # The newest first, then their previews: a join of those alone.
            return self._select(f"SELECT r.*, t.preview FROM ({given} LEFT JOIN {FEEDBACK} f ON f.trace_id = r.trace_id"
                                f"{where} ORDER BY r.id DESC LIMIT {int(limit)}) r LEFT JOIN {TRACE} t ON t.id = r.trace_id "
                                f"ORDER BY r.id DESC", where.params)
        # The traces that hold the words, within the range (a trace is its request's time), one per request (any one
        # of a batch's that match: nothing keeps their order); the newest of those requests, then their previews.
        held, params = words_held("x.words", q)
        bounds = [f"x.ts {op} ${name}" for op, name, value in ((">=", "m_since", since), ("<=", "m_until", until))
                  if value is not None]
        return self._select(f"WITH m AS (SELECT request_id, min(id) AS trace_id FROM {TRACE} x WHERE "
                            f"{' AND '.join([held, *bounds])} GROUP BY request_id) SELECT r.*, t.preview FROM ("
                            f"SELECT r.* EXCLUDE (trace_id), m.trace_id, f.score AS feedback_score, "
                            f"f.correction IS NOT NULL AS corrected FROM {REQUEST} r JOIN m ON m.request_id = r.id "
                            f"LEFT JOIN {FEEDBACK} f ON f.trace_id = m.trace_id{where} ORDER BY r.id DESC "
                            f"LIMIT {int(limit)}) r JOIN {TRACE} t ON t.id = r.trace_id ORDER BY r.id DESC",
                            {**where.params, **params, "m_since": since, "m_until": until})

    @on_pool
    def trace(self, trace_id: str) -> dict[str, Any]:
        """One input of a request with its output, and the request's model, outcome and timing; NotFound once it is
        gone (TRACE_RETENTION_DAYS)."""
        return self._traces([trace_id])[0]

    def _traces(self, trace_ids: list[str]) -> list[dict[str, Any]]:
        """Those traces, as ``trace`` gives each, in the order given: NotFound for the first one gone."""
        rows = self._select(f"SELECT t.id, t.ts, t.input, t.output, t.input_chars, t.output_chars, t.error, "
                            f"t.preview, r.model_id, r.task, r.status, r.duration_ms, "
                            f"r.cold, r.tags, r.session, r.backend, f.trace_id AS f_trace_id, f.ts AS f_ts, "
                            f"f.score AS f_score, f.correction AS f_correction, f.comment AS f_comment, "
                            f"f.key_id AS f_key_id FROM {TRACE} t JOIN {REQUEST} r ON r.id = t.request_id "
                            f"LEFT JOIN {FEEDBACK} f ON f.trace_id = t.id WHERE t.id = ANY($ids)", {"ids": list(trace_ids)})
        found = {}
        for row in rows:
            given = {k.removeprefix("f_"): row.pop(k) for k in list(row) if k.startswith("f_")}
            row["feedback"] = given if given["trace_id"] is not None else None
            found[row["id"]] = row
        gone = next((id for id in trace_ids if id not in found), None)
        if gone is not None:
            raise NotFound(f"No trace {gone!r}")
        return [found[id] for id in trace_ids]

    traces = on_pool(_traces)

    async def give_feedback(self, trace_id: str, feedback: dict[str, Any], key_id: str | None = None,
                            own: bool = False) -> dict[str, Any]:
        """Keep ``feedback`` (its score, correction and comment) on a trace, in place of any it had, as given by
        ``key_id`` (None: the admin, or no key); NotFound when the trace is not kept, or, with ``own``, when no
        request of ``key_id``'s made it. A trace still on the writer's queue is written first, so a client may give
        feedback as soon as it has the reply; that wait is at most FEEDBACK_WAIT_S, on the event loop, so a made-up
        trace id holds no thread."""
        found = await self._run(self._sender, trace_id)
        if found is None and await self.written(FEEDBACK_WAIT_S):
            found = await self._run(self._sender, trace_id)
        if found is None or (own and found["key_id"] != key_id):
            raise NotFound(f"No trace {trace_id!r}")
        row = {"trace_id": trace_id, "ts": time.time(), **feedback, "key_id": key_id}
        await self._run(self._keep_feedback, row)
        return row

    def _sender(self, trace_id: str) -> dict[str, Any] | None:
        return self._one(f"SELECT r.key_id FROM {TRACE} t JOIN {REQUEST} r ON r.id = t.request_id WHERE t.id = $id",
                         {"id": trace_id})

    def _keep_feedback(self, row: dict[str, Any]) -> None:
        values = self._values(FEEDBACK, row)
        # One statement, so two first feedbacks at once are one row (the later), not a duplicate key.
        self._command(f"INSERT INTO {FEEDBACK} ({', '.join(values)}) VALUES ({', '.join(f'${k}' for k in values)}) "
                      f"ON CONFLICT (trace_id) DO UPDATE SET "
                      f"{', '.join(f'{k} = excluded.{k}' for k in values if k != 'trace_id')}", values)
