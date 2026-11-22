"""
Datasets, runs and scores in the embedded DuckDB database.

Shares the database and its thread pool with every store (db/engine.py),
so every call here blocks and runs there, never on the event loop.

Datasets hold examples (an input, maybe a reference answer), copied from
traces or added directly, kept as given (a trace whose input was cut is
refused, since a run would then measure something else); they are never
expired. An example without a reference is one to label: ``to_label`` is
the queue of them, each with a suggestion (a run's output for it, else what
the traced model answered), the least confident first, and the reference
a labeler picks (from the dataset's ``labels``) or types is set with
``set_reference``: a label, a text, or for token classification the entities,
in the task's own output shape. The labeled examples are what the
text-classifier and token-classifier jobs train on (``training_rows``). A run
is one model over a dataset, its items the outputs; scores belong to items
(see scoring.py). These are /db tables in the ``evals``
workspace (db/tables.py): browsable in /admin's Data section,
read-only there, written only here.
"""

import json
import logging
import time
import uuid
from typing import Any
from collections.abc import AsyncIterator, Iterator

from core.errors import NotFound, Refused
from db import Database, DocumentStore, Where, on_pool
from db.tables import TableSchema, TableStore, decode_cursor, decoded, encode_cursor, schema_of, table_type
from models.capture import GOOD_FEEDBACK, as_map, compact, compacted, output_text, text_of

logger = logging.getLogger(__name__)

WORKSPACE = "evals"
DATASET, EXAMPLE, RUN, ITEM, SCORE = (table_type(WORKSPACE, t) for t in ("datasets", "examples", "runs", "items", "scores"))
PREVIEW_CHARS = 240
# What a dataset's training file is for (training_rows): the task the model learns, the job that trains on it and the
# file's name after the dataset's id.
TRAINING: dict[str, tuple[str, str]] = {"text-classification": ("text-classifier", ".jsonl"),
                                        "token-classification": ("token-classifier", ".entities.jsonl")}

# The evals workspace's tables (each has a unique string id besides).
TABLES: dict[str, TableSchema] = {
    # labels: the choices an example's reference is picked from when labeling (none: typed)
    "datasets": schema_of("name:string!", "description:string", "created:number", "labels:string[]"),
    "examples": schema_of("dataset_id:string+", "created:number", "task:string", "input:object", "reference:string",
                        "text:string", "tags:string[]", "source_trace_id:string", "source_model_id:string",
                        "source_output:object"),
    # A run's status, times and error are its newest task's (evals/runner.py).
    # threshold: {metric, value}, checked when the run ends: passed, and the metric's value it measured.
    # schedule_id: the schedule that made it, if one did.
    "runs": schema_of("dataset_id:string+", "name:string", "model_id:string", "task:string", "params:object",
                    "created:number", "total:integer", "done:integer", "failed:integer", "webhook_url:string",
                    "threshold:object", "passed:boolean", "measured:number", "schedule_id:string+"),
    "items": schema_of("run_id:string+", "example_id:string+", "created:number", "output:object", "text:string",
                     "status:string", "error:string", "duration_ms:number", "cold:boolean"),
    "scores": schema_of("run_id:string+", "item_id:string+", "example_id:string+", "metric:string", "value:number",
                      "label:string", "rationale:string", "judge:string", "against:string", "created:number"),
}
# Examples are read this many at a time (runs, exports).
EXAMPLE_PAGE = 500


def new_id() -> str:
    return uuid.uuid4().hex


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False)


def reference_text(reference: Any) -> str | None:
    """A reference as text: itself, its text, answer, label or output field, else its JSON."""
    if reference is None:
        return None
    if isinstance(reference, str):
        return reference
    if isinstance(reference, dict):
        for key in ("text", "answer", "label", "output"):
            if isinstance(reference.get(key), str):
                return reference[key]
    return json.dumps(reference, ensure_ascii=False, default=str)


def _labelled(feedback: dict[str, Any] | None, output: Any) -> Any:
    """The reference a trace's feedback gives: its correction, else the output it got when it scored at least
    GOOD_FEEDBACK and was kept whole; None without feedback, or with a bad score and no correction (an example still
    to label)."""
    if not feedback:
        return None
    if feedback.get("correction") is not None:
        return feedback["correction"]
    score = feedback.get("score")
    # An output cut when it was kept (TRACE_MAX_CHARS) is not the answer it was, so not a reference.
    if score is not None and score >= GOOD_FEEDBACK and output is not None and not compacted(output):
        return output
    return None


def _loads(raw: Any) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


class EvalStore(DocumentStore):
    """Datasets, runs and scores; see the module docstring. ``max_chars`` cuts a run's outputs as traces are."""

    WORKSPACE = WORKSPACE
    OWNER = "evals: change them in /admin's Evals section"
    TABLES = TABLES

    def __init__(self, database: Database, tables: TableStore, max_chars: int = 8000):
        super().__init__(database, tables)
        self.max_chars = max_chars

    # -------------------------------------------------------------- datasets
    def _dataset_rows(self, db, where: str = "", params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        rows = [decoded(r) for r in self._rows(db, f"SELECT * FROM {DATASET} {where} ORDER BY created DESC", params)]
        # Only these datasets' examples and runs are counted: one dataset's lookup comes before every write to it.
        ids = {"ids": [r["id"] for r in rows]}
        counts, runs = ({r["dataset_id"]: r["n"] for r in self._rows(
            db, f"SELECT dataset_id, count(*) AS n FROM {t} WHERE dataset_id = ANY($ids) GROUP BY dataset_id", ids)}
            for t in (EXAMPLE, RUN))
        tasks = {r["dataset_id"]: r["tasks"] for r in self._rows(
            db, f"SELECT dataset_id, list(DISTINCT task ORDER BY task) AS tasks FROM {EXAMPLE} "
                f"WHERE dataset_id = ANY($ids) AND task IS NOT NULL GROUP BY dataset_id", ids)}
        for r in rows:
            r["examples"] = counts.get(r["id"], 0)
            r["runs"] = runs.get(r["id"], 0)
            r["labels"] = r.get("labels") or []
            r["tasks"] = tasks.get(r["id"], [])
        return rows

    @on_pool
    def datasets(self) -> list[dict[str, Any]]:
        return self._dataset_rows(self._db())

    def _dataset(self, dataset_id: str) -> dict[str, Any]:
        rows = self._dataset_rows(self._db(), "WHERE id = $id", {"id": dataset_id})
        if not rows:
            raise NotFound(f"No dataset {dataset_id!r}")
        return rows[0]

    dataset = on_pool(_dataset)

    @on_pool
    def create_dataset(self, name: str, description: str = "", labels: list[str] | None = None) -> dict[str, Any]:
        db = self._db()
        if self._rows(db, f"SELECT id FROM {DATASET} WHERE name = $n", {"n": name}):
            raise Refused(f"A dataset named {name!r} already exists")
        doc = {"id": new_id(), "name": name, "description": description, "created": time.time(), "labels": labels or []}
        self._commit(db, lambda: self._t.write_row(db, WORKSPACE, "datasets", doc))
        return {**doc, "examples": 0, "runs": 0, "tasks": []}

    @on_pool
    def set_labels(self, dataset_id: str, labels: list[str]) -> dict[str, Any]:
        """Set the choices the dataset's references are picked from when labeling."""
        db = self._db()
        dataset = self._dataset(dataset_id)
        doc = {**{k: dataset[k] for k in ("id", "name", "description", "created")}, "labels": labels}
        self._commit(db, lambda: self._t.write_row(db, WORKSPACE, "datasets", doc))
        return self._dataset(dataset_id)

    @on_pool
    def delete_dataset(self, dataset_id: str) -> None:
        db = self._db()
        self._dataset(dataset_id)
        run_ids = [r["id"] for r in self._rows(db, f"SELECT id FROM {RUN} WHERE dataset_id = $d", {"d": dataset_id})]

        def delete() -> None:
            for run_id in run_ids:
                db.execute(f"DELETE FROM {SCORE} WHERE run_id = $r", {"r": run_id})
                db.execute(f"DELETE FROM {ITEM} WHERE run_id = $r", {"r": run_id})
            db.execute(f"DELETE FROM {RUN} WHERE dataset_id = $d", {"d": dataset_id})
            db.execute(f"DELETE FROM {EXAMPLE} WHERE dataset_id = $d", {"d": dataset_id})
            db.execute(f"DELETE FROM {DATASET} WHERE id = $d", {"d": dataset_id})

        self._commit(db, delete)

    # -------------------------------------------------------------- examples
    def _example_doc(self, dataset_id: str, example: dict[str, Any]) -> dict[str, Any]:
        """The example as given: a run sends its input to the model as it is, so nothing is cut here."""
        inp = example.get("input")
        reference = example.get("reference")
        return {
            "id": new_id(), "dataset_id": dataset_id, "created": time.time(), "task": example.get("task"),
            "input": as_map(inp), "reference": _json(reference), "text": text_of([inp, reference]),
            "tags": list(example.get("tags") or []), "source_trace_id": example.get("source_trace_id"),
            "source_model_id": example.get("source_model_id"),
            "source_output": as_map(example["source_output"]) if example.get("source_output") is not None else None,
        }

    def _add_examples(self, dataset_id: str, examples: list[dict[str, Any]]) -> int:
        """Each example: input (required), reference, task, tags."""
        db = self._db()
        self._dataset(dataset_id)
        docs = [self._example_doc(dataset_id, e) for e in examples]
        self._commit(db, lambda: self._t.write_rows(db, WORKSPACE, "examples", docs))
        return len(docs)

    add_examples = on_pool(_add_examples)

    @on_pool
    def add_from_traces(self, dataset_id: str, traces: list[dict[str, Any]]) -> int:
        """Examples copied from ``traces`` (the request log's: monitoring/store.py): each its input, and the output it
        got when it went well; Refused for one whose input was cut when it was kept. A trace's feedback labels its
        example: its correction is the reference, or, with a good score (GOOD_FEEDBACK), the output it got."""
        self._dataset(dataset_id)
        examples = []
        for t in traces:
            trace_id = t["id"]
            if compacted(t["input"]):
                raise Refused(f"Trace {trace_id!r}'s input was cut when it was recorded (longer than TRACE_MAX_CHARS, "
                                f"or media): add the example with its whole input instead")
            output = t.get("output") if t.get("status") == "ok" else None
            examples.append({
                "input": t["input"], "task": t["task"], "tags": t.get("tags") or [], "source_trace_id": trace_id,
                "source_model_id": t["model_id"], "source_output": output,
                "reference": _labelled(t.get("feedback"), output),
            })
        return self._add_examples(dataset_id, examples)

    def _example_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for r in rows:
            r["reference"] = _loads(r.get("reference"))
            r["preview"] = (r.pop("text", "") or "")[:PREVIEW_CHARS]
        return rows

    def _examples(self, dataset_id: str, limit: int = 100, skip: int = 0) -> list[dict[str, Any]]:
        rows = [decoded(r) for r in self._select(f"SELECT * FROM {EXAMPLE} WHERE dataset_id = $d ORDER BY created ASC, "
                                                 f"id ASC LIMIT {int(limit)} OFFSET {int(skip)}", {"d": dataset_id})]
        return self._example_rows(rows)

    examples = on_pool(_examples)

    def _all_examples(self, dataset_id: str) -> Iterator[dict[str, Any]]:
        """Every example of the dataset, a page at a time. Blocking."""
        skip = 0
        while True:
            page = self._examples(dataset_id, EXAMPLE_PAGE, skip)
            yield from page
            if len(page) < EXAMPLE_PAGE:
                return
            skip += EXAMPLE_PAGE

    @on_pool
    def delete_example(self, dataset_id: str, example_id: str) -> None:
        db = self._db()
        if not self._rows(db, f"SELECT id FROM {EXAMPLE} WHERE id = $id AND dataset_id = $d", {"id": example_id, "d": dataset_id}):
            raise NotFound(f"No example {example_id!r}")

        def delete() -> None:
            db.execute(f"DELETE FROM {SCORE} WHERE example_id = $e", {"e": example_id})
            db.execute(f"DELETE FROM {ITEM} WHERE example_id = $e", {"e": example_id})
            db.execute(f"DELETE FROM {EXAMPLE} WHERE id = $e", {"e": example_id})

        self._commit(db, delete)

    @on_pool
    def set_reference(self, dataset_id: str, example_id: str, reference: Any) -> dict[str, Any]:
        """Set the example's reference; None takes it away, so it is one to label again. The runs' scores of it stay
        as they were scored: score the runs again."""
        db = self._db()
        row = self._one(f"SELECT * FROM {EXAMPLE} WHERE id = $id AND dataset_id = $d", {"id": example_id, "d": dataset_id})
        if row is None:
            raise NotFound(f"No example {example_id!r}")
        doc = {k: v for k, v in decoded(row).items() if k in TABLES["examples"].fields or k == "id"}
        doc.update(reference=_json(reference), text=text_of([doc.get("input"), reference]))
        self._commit(db, lambda: self._t.write_row(db, WORKSPACE, "examples", doc))
        return self._example_rows([decoded(self._one(f"SELECT * FROM {EXAMPLE} WHERE id = $id", {"id": example_id}))])[0]

    @on_pool
    def to_label(self, dataset_id: str, run_id: str | None, limit: int, skip: int = 0
                 ) -> tuple[list[dict[str, Any]], int]:
        """The examples without a reference, ``limit`` of them after the first ``skip``, and how many there are.
        Each has its ``suggestion``: what run ``run_id`` answered for it, else what the traced model did, else None.
        The least confident suggestion comes first (its ``confidence``), then those without one, oldest first.

        A labeled example leaves the queue, so the examples a labeler passed over stay at its front: the next page
        is after those (``skip``), whatever was labeled since."""
        self._dataset(dataset_id)
        suggestion = "coalesce(i.output, e.source_output)"
        rows = self._select(
            f"SELECT e.*, {suggestion} AS suggestion FROM {EXAMPLE} e LEFT JOIN {ITEM} i "
            f"ON i.example_id = e.id AND i.run_id = $r WHERE e.dataset_id = $d AND e.reference IS NULL "
            f"ORDER BY TRY_CAST(json_extract({suggestion}, '$.confidence') AS DOUBLE) ASC NULLS LAST, e.created, e.id "
            f"LIMIT {int(limit)} OFFSET {int(skip)}", {"d": dataset_id, "r": run_id})
        left = self._one(f"SELECT count(*) AS n FROM {EXAMPLE} WHERE dataset_id = $d AND reference IS NULL",
                         {"d": dataset_id})["n"]
        examples = []
        for r in rows:
            suggestion = r.pop("suggestion")
            examples.append({**self._example_rows([decoded(r)])[0], "suggestion": suggestion})
        return examples, left

    @on_pool
    def training_rows(self, dataset_id: str, task: str = "text-classification") -> list[dict[str, Any]]:
        """The labeled examples a model learns from, each one's text (its input's ``text``) and, for
        text-classification, its label (its reference, as text), or for token-classification its entities (the
        reference's ``entities``, each a label, start and end within the text). Only examples with both, and of
        those with entities, only the entities that fit their text. Labels that differ only in case are one, spelled
        as first seen, as the reports count them."""
        self._dataset(dataset_id)
        rows: list[dict[str, Any]] = []
        spelled: dict[str, str] = {}

        def label(text: str) -> str:
            return spelled.setdefault(text.strip().casefold(), text.strip())

        for e in self._all_examples(dataset_id):
            text, reference = (e.get("input") or {}).get("text"), e.get("reference")
            if not isinstance(text, str) or not text.strip() or reference is None:
                continue
            entities = reference.get("entities") if isinstance(reference, dict) else None
            if task == "token-classification":
                if isinstance(entities, list):
                    rows.append({"text": text, "entities": [
                        {"label": label(s["label"]), "start": s["start"], "end": s["end"]} for s in entities
                        if isinstance(s, dict) and isinstance(s.get("label"), str) and s["label"].strip()
                        and type(s.get("start")) is int and type(s.get("end")) is int
                        and 0 <= s["start"] < s["end"] <= len(text)]})
            elif not isinstance(entities, list) and (as_text := (reference_text(reference) or "").strip()):
                rows.append({"text": text, "label": label(as_text)})
        return rows

    @on_pool
    def export(self, dataset_id: str) -> str:
        """The examples as JSON Lines, one object per line, as POST .../examples takes them back."""
        self._dataset(dataset_id)
        lines = []
        for e in self._all_examples(dataset_id):
            lines.append(json.dumps({k: e.get(k) for k in ("id", "task", "input", "reference", "tags", "source_model_id", "source_output")},
                                    ensure_ascii=False, default=str))
        return "\n".join(lines) + ("\n" if lines else "")

    # ------------------------------------------------------------------ runs
    @on_pool
    def create_run(self, dataset_id: str, model_id: str, task: str | None, params: dict[str, Any], name: str = "",
                   webhook_url: str | None = None, threshold: dict[str, Any] | None = None,
                   schedule_id: str | None = None) -> dict[str, Any]:
        """A run, to be queued (RunExecutor.submit); ``webhook_url`` is POSTed to when it finishes, besides
        WEBHOOK_URLS."""
        db = self._db()
        self._dataset(dataset_id)
        doc = {
            "id": new_id(), "dataset_id": dataset_id, "name": name or model_id, "model_id": model_id, "task": task,
            "params": params or {}, "created": time.time(), "total": 0, "done": 0, "failed": 0,
            "webhook_url": webhook_url, "threshold": threshold, "passed": None, "measured": None,
            "schedule_id": schedule_id,
        }
        self._commit(db, lambda: self._t.write_row(db, WORKSPACE, "runs", doc))
        return doc

    @on_pool
    def runs(self, dataset_id: str | None = None) -> list[dict[str, Any]]:
        """Every run (of one dataset), newest first."""
        where = Where().add("dataset_id", "=", dataset_id)
        return [decoded(r) for r in self._select(f"SELECT * FROM {RUN}{where} ORDER BY _seq DESC", where.params)]

    @on_pool
    def run_page(self, dataset_id: str | None, limit: int, cursor: str | None
                 ) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the runs (of one dataset), newest first, after the page whose ``next`` is ``cursor``, and this
        page's next: by write number (``_seq``), so a page goes on where the last stopped however many came since."""
        where = Where().add("dataset_id", "=", dataset_id).add("_seq", "<", decode_cursor(cursor, "s") if cursor else None)
        rows = self._select(f"SELECT * FROM {RUN}{where} ORDER BY _seq DESC LIMIT {int(limit) + 1}", where.params)
        after = encode_cursor(rows[limit - 1]["_seq"], "s") if len(rows) > limit else None
        return [decoded(r) for r in rows[:limit]], after

    @on_pool
    def schedule_runs(self, schedule_id: str) -> list[str]:
        """The ids of the runs a schedule made, newest first."""
        rows = self._select(f"SELECT id FROM {RUN} WHERE schedule_id = $s ORDER BY _seq DESC", {"s": schedule_id})
        return [r["id"] for r in rows]

    def _get_run(self, run_id: str) -> dict[str, Any]:
        run = self._one(f"SELECT * FROM {RUN} WHERE id = $id", {"id": run_id})
        if run is None:
            raise NotFound(f"No run {run_id!r}")
        return decoded(run)

    run = on_pool(_get_run)

    @on_pool
    def update_run(self, run_id: str, **fields: Any) -> None:
        db = self._db()
        allowed = {k: v for k, v in fields.items() if k in TABLES["runs"].fields}
        if not allowed:
            return
        fields = TABLES["runs"].fields
        # An object field's value goes in as its JSON text.
        objects = {k for k in allowed if fields[k].type in ("object", "any")}
        values = {k: (json.dumps(v) if k in objects and v is not None else v) for k, v in allowed.items()}
        sets = ", ".join(f"{k} = ${k}{'::JSON' if k in objects else ''}" for k in allowed)
        self._commit(db, lambda: db.execute(f"UPDATE {RUN} SET {sets} WHERE id = $id", {**values, "id": run_id}))

    @on_pool
    def delete_run(self, run_id: str) -> None:
        db = self._db()
        self._get_run(run_id)

        def delete() -> None:
            db.execute(f"DELETE FROM {SCORE} WHERE run_id = $r", {"r": run_id})
            db.execute(f"DELETE FROM {ITEM} WHERE run_id = $r", {"r": run_id})
            db.execute(f"DELETE FROM {RUN} WHERE id = $r", {"r": run_id})

        self._commit(db, delete)

    def _item(self, run_id: str, example_id: str, output: Any, status: str, duration_ms: float, cold: bool,
              error: str | None = None) -> dict[str, Any]:
        out = compact(output, self.max_chars) if output is not None else None
        return {
            "id": new_id(), "run_id": run_id, "example_id": example_id, "created": time.time(),
            "output": as_map(out) if out is not None else None, "text": output_text(out) if out is not None else "",
            "status": status, "error": error, "duration_ms": float(duration_ms), "cold": bool(cold),
        }

    async def add_items(self, run_id: str, items: list[dict[str, Any]]) -> None:
        """Store a page of the run's answers in one transaction (about 25 times faster than one each); each item is
        ``example_id``, ``output``, ``status``, ``duration_ms``, ``cold`` and ``error``."""
        if items:
            await self._run(self._add_items, run_id, items)

    def _add_items(self, run_id: str, items: list[dict[str, Any]]) -> None:
        db = self._db()
        docs = [self._item(run_id, **item) for item in items]
        self._commit(db, lambda: self._t.write_rows(db, WORKSPACE, "items", docs))

    @on_pool
    def answered(self, run_id: str) -> set:
        """The examples the run has an item for (a resumed run skips them)."""
        return {r["example_id"] for r in self._select(f"SELECT example_id FROM {ITEM} WHERE run_id = $r", {"r": run_id})}

    def _items(self, run_id: str, limit: int | None = None, offset: int = 0,
               examples: list[str] | None = None, after: int | None = None) -> list[dict[str, Any]]:
        """The run's items with their example's input and reference, in the examples' order (``limit`` of them from
        ``offset``; of these ``examples`` only), or with ``after`` in the order they were written, from the first
        after the one whose ``_seq`` it is (each with its ``_seq``): one join, which reads the run's examples only.
        NotFound for no such run. Blocking."""
        self._get_run(run_id)
        page = "" if limit is None else f" LIMIT {int(limit)} OFFSET {int(offset)}"
        where = Where().add("i.run_id", "=", run_id).among("i.example_id", examples).add("i._seq", ">", after)
        order = "e.created, e.id" if after is None else "i._seq"
        rows = self._select(
            f"SELECT i.* EXCLUDE (text), e.input, e.reference, e.task, e.source_output, e.source_model_id "
            f"FROM {ITEM} AS i JOIN {EXAMPLE} AS e ON e.id = i.example_id{where} "
            f"ORDER BY {order}{page}", where.params)
        return [{**decoded(r), "input": r["input"], "reference": _loads(r["reference"]), "task": r["task"],
                 "source_output": r["source_output"], "source_model_id": r["source_model_id"],
                 **({"_seq": r["_seq"]} if after is not None else {})} for r in rows]

    items = on_pool(_items)

    async def every_item(self, run_id: str, batch: int) -> AsyncIterator[list[dict[str, Any]]]:
        """The run's items, ``batch`` at a time, in the order they were written: for work over all of them (scoring,
        judging), which an example deleted meanwhile does not make skip another, as an offset would."""
        after = -1
        while items := await self.items(run_id, batch, after=after):
            yield items
            after = items[-1]["_seq"]
            if len(items) < batch:
                break

    @on_pool
    def item_page(self, run_id: str, limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the run's items (``_items``) after the page whose ``next`` is ``cursor``, and this page's next."""
        offset = decode_cursor(cursor) if cursor else 0
        rows = self._items(run_id, limit + 1, offset)
        return rows[:limit], encode_cursor(offset + limit) if len(rows) > limit else None

    # ---------------------------------------------------------------- scores
    @on_pool
    def replace_scores(self, run_id: str, metric: str, scores: list[dict[str, Any]]) -> None:
        """Store ``scores`` for ``metric`` on the run, in place of any it had; not those of items gone meanwhile (their
        example deleted while they were scored)."""
        db = self._db()
        docs = [{
            "id": new_id(), "run_id": run_id, "item_id": s["item_id"], "example_id": s["example_id"], "metric": metric,
            "value": None if s.get("value") is None else float(s["value"]), "label": s.get("label"),
            "rationale": s.get("rationale"), "judge": s.get("judge"), "against": s.get("against"), "created": time.time(),
        } for s in scores]
        def work():
            db.execute(f"DELETE FROM {SCORE} WHERE run_id = $r AND metric = $m", {"r": run_id, "m": metric})
            self._t.write_rows(db, WORKSPACE, "scores", docs)
            db.execute(f"DELETE FROM {SCORE} WHERE run_id = $r AND metric = $m AND item_id NOT IN "
                       f"(SELECT id FROM {ITEM} WHERE run_id = $r)", {"r": run_id, "m": metric})

        self._commit(db, work)

    @on_pool
    def scores(self, run_id: str, item_ids: list[str] | None = None) -> list[dict[str, Any]]:
        """The run's scores (of these items only, with ``item_ids``)."""
        if item_ids is not None and not item_ids:
            return []
        where = Where().add("run_id", "=", run_id).among("item_id", item_ids)
        return [decoded(r) for r in self._select(f"SELECT * FROM {SCORE}{where}", where.params)]

    @on_pool
    def score_counts(self, run_id: str) -> list[dict[str, Any]]:
        """Per metric, the first scored first: its scores (``count``), those with a value (``scored``) and their
        ``total``, and of the pairwise ones the wins, ties and losses (scoring.summarize)."""
        pairwise = "against IS NOT NULL AND against <> '' AND label ="
        return self._select(
            f"SELECT metric, count(*) AS count, count(value) AS scored, coalesce(sum(value), 0) AS total, "
            f"count(*) FILTER ({pairwise} 'win') AS wins, count(*) FILTER ({pairwise} 'tie') AS ties, "
            f"count(*) FILTER ({pairwise} 'loss') AS losses "
            f"FROM {SCORE} WHERE run_id = $r GROUP BY metric ORDER BY min(_seq)", {"r": run_id})

    @on_pool
    def label_pairs(self, run_id: str) -> list[tuple[str, str, int]]:
        """The labels the run answered against its examples' references, as (reference, label, how many), the first
        seen first: what scoring.classification_report counts. Only items that answered a label, of examples with a
        reference."""
        rows = self._select(
            f"SELECT e.reference AS reference, json_extract_string(i.output, '$.label') AS label, count(*) AS n "
            f"FROM {ITEM} AS i JOIN {EXAMPLE} AS e ON e.id = i.example_id "
            f"WHERE i.run_id = $r AND i.status = 'ok' AND e.reference IS NOT NULL "
            f"AND json_type(i.output, '$.label') = 'VARCHAR' "
            f"GROUP BY e.reference, label ORDER BY min(e.created), min(e.id)", {"r": run_id})
        return [(reference_text(_loads(r["reference"])), r["label"], r["n"]) for r in rows]

    @on_pool
    def entity_counts(self, run_id: str) -> tuple[int, list[tuple[str, int, int, int]]]:
        """For a run whose outputs are entities: how many items have entities in both their output and their
        example's reference, and over those, each label's (spelling, hits, predicted, support), in the labels' order:
        what scoring.entity_report counts. Labels match ignoring case and spacing, each spelled as the references
        spell it (the first in sort order, where they differ), else as predicted; an entity said twice in one text
        counts once."""
        answered = (f"SELECT i.example_id AS id, i.output AS output, e.reference AS reference "
                f"FROM {ITEM} AS i JOIN {EXAMPLE} AS e ON e.id = i.example_id "
                f"WHERE i.run_id = $r AND i.status = 'ok' AND json_type(i.output, '$.entities') = 'ARRAY' "
                f"AND CASE WHEN json_valid(e.reference) THEN json_type(e.reference, '$.entities') END = 'ARRAY'")

        def spans(column: str) -> str:
            entity = (f"SELECT id, json_extract_string(s, '$.label') AS label, "
                      f"TRY_CAST(json_extract(s, '$.start') AS BIGINT) AS b, TRY_CAST(json_extract(s, '$.end') AS BIGINT) AS f "
                      f"FROM (SELECT id, unnest(json_extract({column}, '$.entities[*]')) AS s FROM answered)")
            return (f"SELECT id, lower(trim(label)) AS key, b, f, min(label) AS label FROM ({entity}) "
                    f"WHERE label IS NOT NULL AND b IS NOT NULL AND f IS NOT NULL GROUP BY id, key, b, f")

        rows = self._select(
            f"WITH answered AS ({answered}), found AS ({spans('output')}), wanted AS ({spans('reference')}) "
            f"SELECT key, coalesce(min(label) FILTER (WHERE side = 'w'), min(label)) AS label, "
            f"count(*) FILTER (WHERE side = 'h') AS hits, count(*) FILTER (WHERE side = 'f') AS predicted, "
            f"count(*) FILTER (WHERE side = 'w') AS support FROM ("
            f"SELECT 'f' AS side, key, label FROM found UNION ALL SELECT 'w', key, label FROM wanted "
            f"UNION ALL SELECT 'h', key, NULL FROM found JOIN wanted USING (id, key, b, f)) GROUP BY key ORDER BY label",
            {"r": run_id})
        count = self._one(f"SELECT count(*) AS n FROM ({answered})", {"r": run_id})["n"]
        return count, [(r["label"], r["hits"], r["predicted"], r["support"]) for r in rows]
