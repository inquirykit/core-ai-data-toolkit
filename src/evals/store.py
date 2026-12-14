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
in the task's own output shape, or ``accept_suggestions`` sets many from
their suggestions at once. A dataset with a ``test_share`` holds that share of
its examples out for testing: each example's ``split`` (train or test) comes
from a hash of its id, kept with it (``split_hash``, read by ``SPLIT``), so an
example keeps its side, one added later takes its own, and a share changed
moves examples between the sides without writing a row. The labeled examples are what the text-classifier and
token-classifier jobs train on (``training_rows``, the train side only). A run
is one model over a dataset, its items the outputs; scores belong to items
(see scoring.py). These are /db tables in the ``evals``
workspace (db/tables.py): browsable in /admin's Data section,
read-only there, written only here.
"""

import functools
import hashlib
import json
import logging
import threading
import time
import uuid
from typing import Any
from collections.abc import AsyncIterator, Sequence

from pydantic import Field

from core.bodies import NoExtra
from core.errors import NotFound, Refused
from db import Database, DocumentStore, Where, on_long_pool, on_pool
from db.tables import (TableSchema, TableStore, decode_cursor, decode_place, decoded, encode_cursor, encode_place,
                       schema_of, table_type)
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
    # test_share: the share of its examples held out for testing (SPLIT); none or 0: no split
    "datasets": schema_of("name:string!", "description:string", "created:number", "labels:string[]",
                          "test_share:number"),
    # split_hash: its id's hash, 0 to 9999, which its side is read from (SPLIT)
    "examples": schema_of("dataset_id:string+", "created:number", "task:string", "input:object", "reference:string",
                        "text:string", "tags:string[]", "source_trace_id:string", "source_model_id:string",
                        "source_output:object", "split_hash:integer"),
    # A run's status, times and error are its newest task's (evals/runner.py), and how many it answered and of
    # those failed are counted from its items (EvalStore.run): neither is kept here, so neither can disagree.
    # total: the examples it answers (of its split) its dataset held when it last started.
    # threshold: {metric, value}, checked when the run ends: passed, and the metric's value it measured.
    # schedule_id: the schedule that made it, if one did.
    # split: which of the dataset's examples it answers (evals/runner.py's RUN_SPLITS); none: every one.
    # test_share: its dataset's when it was made, which its side is by, so a share changed later moves none of them.
    "runs": schema_of("dataset_id:string+", "name:string", "model_id:string", "task:string", "params:object",
                    "created:number", "total:integer", "webhook_url:string", "threshold:object", "passed:boolean",
                    "measured:number", "schedule_id:string+", "split:string", "test_share:number"),
    "items": schema_of("run_id:string+", "example_id:string+", "created:number", "output:object", "text:string",
                     "status:string", "error:string", "duration_ms:number", "cold:boolean"),
    # judging: the judge task that wrote it, so a judging resumed skips the items it scored itself.
    "scores": schema_of("run_id:string+", "item_id:string+", "example_id:string+", "metric:string", "value:number",
                      "label:string", "rationale:string", "judge:string", "against:string", "created:number",
                      "judging:string"),
}
# Examples are read this many at a time (runs, exports, training files).
EXAMPLE_PAGE = 500
# What an export keeps of each example.
EXPORTED = ("id", "task", "input", "reference", "tags", "source_model_id", "source_output")
# The order of a dataset's examples, oldest first, which its pages and its runs go in, and its items' pages too (by
# their example's). A page goes on after the last one's place in it (Where.after), never from an offset, so an
# example deleted meanwhile does not make it skip another. Not by _seq: an example rewritten (labeled) gets a new one,
# where its created never changes.
EXAMPLE_ORDER = ("e.created", "e.id")
# The sides of a dataset's split.
SPLITS = ("train", "test")


def split_hash(example_id: str) -> int:
    """The example's place, 0 to 9999, among the sides of a split: its id's md5 (as DuckDB's md5_number reads it), so
    it never changes with a version."""
    return int.from_bytes(hashlib.md5(example_id.encode()).digest(), "little") % 10000


def _split(share: str) -> str:
    """An example's (``e``) side when ``share`` (SQL: its dataset's, or the one a run kept) is above 0, else NULL: test
    for those whose split_hash falls under the share (in steps of 0.01%), train for the others."""
    return f"CASE WHEN {share} > 0 THEN CASE WHEN e.split_hash < {share} * 10000 THEN 'test' ELSE 'train' END END"


# An example's side by its dataset's (``d``) share now.
SPLIT = _split("d.test_share")
# The examples (``e``) with their dataset (``d``): what SPLIT reads.
EXAMPLES = f"{EXAMPLE} AS e JOIN {DATASET} AS d ON d.id = e.dataset_id"
# An example's suggestion, joined with a run's items (``i``): what the run answered for it, else what the traced model did.
SUGGESTION = "coalesce(i.output, e.source_output)"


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


def _spans(entities: Any, text: str) -> list[dict[str, Any]]:
    """The entities (each a label, start and end) that fit ``text``: a label that is not blank, and a start and end
    within the text, in order."""
    return [s for s in entities if isinstance(s, dict) and isinstance(s.get("label"), str) and s["label"].strip()
            and type(s.get("start")) is int and type(s.get("end")) is int and 0 <= s["start"] < s["end"] <= len(text)]


def _referenced(example: dict[str, Any], reference: Any) -> dict[str, Any]:
    """The example's row as written with ``reference``: its declared fields, the reference, and the text searched."""
    doc = {k: v for k, v in example.items() if k in TABLES["examples"].fields or k == "id"}
    return {**doc, "reference": _json(reference), "text": text_of([doc.get("input"), reference])}


def _suggested(output: Any, text: Any, choices: dict[str, str]) -> tuple[Any, float | None]:
    """The reference a suggestion (a model's output for an example) labels it with, as the labeler saves one, and how
    sure the model was: a classifier's label (the dataset's choice it is, ignoring case, when it has ``choices``,
    keyed by their casefold) and its confidence; or a text's entities (those that fit it) and the least sure one's
    score. (None, None) for an output of another shape, cut when it was kept, or a label that is none of the choices."""
    if not isinstance(output, dict) or compacted(output):
        return None, None
    label, entities = output.get("label"), output.get("entities")
    if isinstance(label, str) and label.strip():
        picked = choices.get(label.strip().casefold()) if choices else label.strip()
        confidence = output.get("confidence")
        return (picked, confidence if isinstance(confidence, (int, float)) else None) if picked else (None, None)
    if isinstance(entities, list) and isinstance(text, str):
        spans = _spans(entities, text)
        scores = [s["score"] for s in spans if isinstance(s.get("score"), (int, float))]
        return ({"entities": [{"label": s["label"], "start": s["start"], "end": s["end"], "text": text[s["start"]:s["end"]]}
                              for s in spans]}, min(scores) if scores else None)
    return None, None


def _loads(raw: Any) -> Any:
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except (TypeError, ValueError):
        return raw


# An example to add: what POST .../examples takes, and each line of an export (parse_jsonl). A comment, not a
# docstring, which the API's schema would show.
class Example(NoExtra):
    input: dict[str, Any] = Field(..., description="The request input, as POST /inference takes it")
    reference: Any | None = Field(None, description="The expected answer: text, or the expected result")
    task: str | None = Field(None, max_length=64)
    tags: list[str] = Field(default_factory=list, max_length=16)


def parse_jsonl(text: str) -> list[dict[str, Any]]:
    """The examples of JSON Lines as ``EvalStore.export`` writes them (its other keys are dropped); Refused naming the
    first line that is not one."""
    examples = []
    # At newlines only: a JSON string carries the other line breaks (U+2028, U+0085...) raw, which splitlines() takes.
    for n, line in enumerate(text.split("\n"), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except ValueError as e:
            raise Refused(f"Line {n} is not JSON: {e}") from None
        if not isinstance(row, dict) or not isinstance(row.get("input"), dict):
            raise Refused(f"Line {n} needs an object with an \"input\" object")
        examples.append(Example(input=row["input"], reference=row.get("reference"), task=row.get("task"),
                                tags=list(row.get("tags") or [])[:16]).model_dump())
    return examples


class EvalStore(DocumentStore):
    """Datasets, runs and scores; see the module docstring. ``max_chars`` cuts a run's outputs as traces are."""

    WORKSPACE = WORKSPACE
    OWNER = "evals: change them in /admin's Evals section"
    TABLES = TABLES

    def __init__(self, database: Database, tables: TableStore, max_chars: int = 8000):
        super().__init__(database, tables)
        self.max_chars = max_chars
        # Held by an add of examples from its look for the traces copied already to its write, so adds of one trace
        # at once copy it once (DuckDB lets two transactions insert side by side).
        self._adding = threading.Lock()

    # -------------------------------------------------------------- datasets
    def _dataset_rows(self, db, where: str = "", params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        rows = [decoded(r) for r in self._rows(db, f"SELECT * FROM {DATASET} {where} ORDER BY created DESC", params)]
        # Only these datasets' examples and runs are counted: one dataset's lookup comes before every write to it.
        ids = {"ids": [r["id"] for r in rows]}
        counts = {r["dataset_id"]: r for r in self._rows(
            db, f"SELECT e.dataset_id, count(*) AS n, count(*) FILTER (WHERE {SPLIT} = 'test') AS test FROM {EXAMPLES} "
                f"WHERE e.dataset_id = ANY($ids) GROUP BY e.dataset_id", ids)}
        runs = {r["dataset_id"]: r["n"] for r in self._rows(
            db, f"SELECT dataset_id, count(*) AS n FROM {RUN} WHERE dataset_id = ANY($ids) GROUP BY dataset_id", ids)}
        tasks = {r["dataset_id"]: r["tasks"] for r in self._rows(
            db, f"SELECT dataset_id, list(DISTINCT task ORDER BY task) AS tasks FROM {EXAMPLE} "
                f"WHERE dataset_id = ANY($ids) AND task IS NOT NULL GROUP BY dataset_id", ids)}
        for r in rows:
            count = counts.get(r["id"], {"n": 0, "test": 0})
            r["examples"], r["test_examples"] = count["n"], count["test"]
            r["test_share"] = r.get("test_share") or 0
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
    def dataset_named(self, name: str) -> dict[str, Any]:
        """The dataset of this name (names are unique, and never change): a workflow's Dataset add node names one."""
        rows = self._dataset_rows(self._db(), "WHERE name = $n", {"n": name})
        if not rows:
            raise NotFound(f"No dataset named {name!r}")
        return rows[0]

    @on_pool
    def create_dataset(self, name: str, description: str = "", labels: list[str] | None = None) -> dict[str, Any]:
        db = self._db()
        if self._rows(db, f"SELECT id FROM {DATASET} WHERE name = $n", {"n": name}):
            raise Refused(f"A dataset named {name!r} already exists")
        doc = {"id": new_id(), "name": name, "description": description, "created": time.time(), "labels": labels or []}
        self._commit(db, lambda: self._t.write_row(db, WORKSPACE, "datasets", doc))
        return {**doc, "examples": 0, "test_examples": 0, "test_share": 0, "runs": 0, "tasks": []}

    @on_pool
    def update_dataset(self, dataset_id: str, labels: list[str] | None = None,
                       test_share: float | None = None) -> dict[str, Any]:
        """Set the choices the dataset's references are picked from when labeling, the share of its examples held out
        for testing, or both; what is not given stays."""
        db = self._db()

        def update() -> None:
            # Read in the transaction: a save of the labels and one of the share at once keep each other's.
            dataset = self._dataset(dataset_id)
            doc = {k: dataset[k] for k in ("id", "name", "description", "created", "labels", "test_share")}
            doc.update({k: v for k, v in (("labels", labels), ("test_share", test_share)) if v is not None})
            self._t.write_row(db, WORKSPACE, "datasets", doc)

        self._commit(db, update)
        return self._dataset(dataset_id)

    @on_long_pool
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
        example_id = example.get("id") or new_id()
        return {
            "id": example_id, "split_hash": split_hash(example_id), "dataset_id": dataset_id, "created": time.time(),
            "task": example.get("task"),
            "input": as_map(inp), "reference": _json(reference), "text": text_of([inp, reference]),
            "tags": list(example.get("tags") or []), "source_trace_id": example.get("source_trace_id"),
            "source_model_id": example.get("source_model_id"),
            "source_output": as_map(example["source_output"]) if example.get("source_output") is not None else None,
        }

    def _add_examples(self, dataset_id: str, examples: list[dict[str, Any]],
                      traces: Sequence[dict[str, Any]] = ()) -> int:
        """Each example: input (required), reference, task, tags, source_output (a model's answer, the suggestion to
        label it by), and its own id if it has one (a workflow's): one of an id already there is skipped, so an add
        done again adds nothing; and one copied from each of ``traces`` (the request log's: monitoring/store.py) the
        dataset has no example of yet: its input, and the output it got when it went well. Refused for a trace whose
        input was cut when it was kept, before anything is added. A trace's feedback labels its example: its
        correction is the reference, or, with a good score (GOOD_FEEDBACK), the output it got. How many were added."""
        db = self._db()
        # Only whether it is there: an add of a page at a time (a workflow's) need not count its examples each time.
        if not self._rows(db, f"SELECT id FROM {DATASET} WHERE id = $d", {"d": dataset_id}):
            raise NotFound(f"No dataset {dataset_id!r}")
        with self._adding:
            copied = {r["source_trace_id"] for r in self._rows(
                db, f"SELECT source_trace_id FROM {EXAMPLE} WHERE dataset_id = $d AND source_trace_id = ANY($ids)",
                {"d": dataset_id, "ids": [t["id"] for t in traces]})} if traces else set()
            examples = list(examples)
            for t in traces:
                trace_id = t["id"]
                if compacted(t["input"]):
                    raise Refused(f"Trace {trace_id!r}'s input was cut when it was recorded (longer than "
                                  f"TRACE_MAX_CHARS, or media): add the example with its whole input instead")
                if trace_id in copied:
                    continue
                copied.add(trace_id)
                output = t.get("output") if t.get("status") == "ok" else None
                examples.append({
                    "input": t["input"], "task": t["task"], "tags": t.get("tags") or [], "source_trace_id": trace_id,
                    "source_model_id": t["model_id"], "source_output": output,
                    "reference": _labelled(t.get("feedback"), output),
                })
            given = [e["id"] for e in examples if e.get("id")]
            there = {r["id"] for r in self._rows(db, f"SELECT id FROM {EXAMPLE} WHERE id = ANY($ids)",
                                                 {"ids": given})} if given else set()
            docs = []
            for e in examples:
                if e.get("id"):
                    if e["id"] in there:
                        continue
                    there.add(e["id"])
                docs.append(self._example_doc(dataset_id, e))
            if docs:
                self._commit(db, lambda: self._t.write_rows(db, WORKSPACE, "examples", docs))
            return len(docs)

    add_examples = on_pool(_add_examples)

    def _example_rows(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        for r in rows:
            r["reference"] = _loads(r.get("reference"))
            r["preview"] = (r.pop("text", "") or "")[:PREVIEW_CHARS]
            r.pop("split_hash", None)
        return rows

    def _example_page(self, dataset_id: str, limit: int, after: tuple | None = None,
                      unanswered_by: str | None = None, split: str | None = None, share: float | None = None
                      ) -> tuple[list[dict[str, Any]], tuple | None]:
        """``limit`` of the dataset's examples in their order (EXAMPLE_ORDER), each with its ``split`` (when the
        dataset has one), after the place ``after``, and the place of the last of them when more follow; with
        ``unanswered_by``, only those that run has no item for; with ``split``, only that side's (every example of a
        dataset without a split), by ``share`` when given (a run's), else the dataset's. Blocking."""
        side = _split("$share") if share is not None else SPLIT
        unanswered = f"NOT EXISTS (SELECT 1 FROM {ITEM} AS i WHERE i.run_id = $run AND i.example_id = e.id)"
        where = Where(*([unanswered] if unanswered_by else []), *([f"coalesce({side}, $split) = $split"] if split else []))
        where.add("e.dataset_id", "=", dataset_id).after(EXAMPLE_ORDER, after)
        rows = self._select(f"SELECT e.*, {side} AS split FROM {EXAMPLES}{where} ORDER BY {', '.join(EXAMPLE_ORDER)} "
                            f"LIMIT {int(limit) + 1}", {**where.params, "run": unanswered_by, "split": split,
                                                         **({"share": share} if share is not None else {})})
        last = (rows[limit - 1]["created"], rows[limit - 1]["id"]) if len(rows) > limit else None
        return self._example_rows([decoded(r) for r in rows[:limit]]), last

    @on_pool
    def example_page(self, dataset_id: str, limit: int, cursor: str | None
                     ) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the dataset's examples, oldest first, after the page whose ``next`` is ``cursor``, and this
        page's next."""
        examples, last = self._example_page(dataset_id, limit, decode_place(cursor, float, str) if cursor else None)
        return examples, encode_place(*last) if last else None

    async def every_example(self, dataset_id: str, unanswered_by: str | None = None, split: str | None = None,
                            share: float | None = None) -> AsyncIterator[list[dict[str, Any]]]:
        """The dataset's examples, EXAMPLE_PAGE at a time, oldest first (with ``unanswered_by``, those that run has
        no item for; with ``split``, that side's, by ``share`` when given): for work over all of them (a run, an
        export, a training file), which holds one page at a time."""
        after = None
        while True:
            page, after = await self._run(self._example_page, dataset_id, EXAMPLE_PAGE, after, unanswered_by, split,
                                          share)
            if page:
                yield page
            if after is None:
                return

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
        doc = _referenced(decoded(row), reference)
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
        rows = self._select(
            f"SELECT e.*, {SUGGESTION} AS suggestion, {SPLIT} AS split FROM {EXAMPLES} LEFT JOIN {ITEM} i "
            f"ON i.example_id = e.id AND i.run_id = $r WHERE e.dataset_id = $d AND e.reference IS NULL "
            f"ORDER BY TRY_CAST(json_extract({SUGGESTION}, '$.confidence') AS DOUBLE) ASC NULLS LAST, e.created, e.id "
            f"LIMIT {int(limit)} OFFSET {int(skip)}", {"d": dataset_id, "r": run_id})
        left = self._one(f"SELECT count(*) AS n FROM {EXAMPLE} WHERE dataset_id = $d AND reference IS NULL",
                         {"d": dataset_id})["n"]
        examples = []
        for r in rows:
            suggestion = r.pop("suggestion")
            examples.append({**self._example_rows([decoded(r)])[0], "suggestion": suggestion})
        return examples, left

    @on_long_pool
    def accept_suggestions(self, dataset_id: str, run_id: str | None, min_confidence: float | None = None,
                           split: str | None = None) -> int:
        """Label every example without a reference by its suggestion (``to_label``'s): a classifier's label (one of
        the dataset's choices, spelled as it, when it has some) or a text's entities; with ``split``, only that side's
        examples. A suggestion of another shape, a label that is none of the choices, or one less sure than
        ``min_confidence`` (a label's confidence, the least sure entity's score; no entities is no confidence) is
        left to label by hand. How many were labeled, written in one statement."""
        db = self._db()
        dataset = self._dataset(dataset_id)
        choices = {label.casefold(): label for label in dataset["labels"]}
        where = Where("e.reference IS NULL", *([f"coalesce({SPLIT}, $split) = $split"] if split else []))
        where.add("e.dataset_id", "=", dataset_id)

        def work() -> int:
            # Read in the transaction, so an example labeled by hand meanwhile keeps its label.
            docs = []
            for row in self._rows(db, f"SELECT e.*, {SUGGESTION} AS suggestion FROM {EXAMPLES} LEFT JOIN {ITEM} i "
                                      f"ON i.example_id = e.id AND i.run_id = $r{where}",
                                  {**where.params, "r": run_id, "split": split}):
                suggestion, doc = row.pop("suggestion"), decoded(row)
                reference, sure = _suggested(suggestion, (doc.get("input") or {}).get("text"), choices)
                if reference is None or (min_confidence is not None and (sure is None or sure < min_confidence)):
                    continue
                docs.append(_referenced(doc, reference))
            self._t.write_rows(db, WORKSPACE, "examples", docs)
            return len(docs)

        return self._commit(db, work)

    async def training_rows(self, dataset_id: str, task: str = "text-classification") -> list[dict[str, Any]]:
        """The labeled examples a model learns from, each one's text (its input's ``text``) and, for
        text-classification, its label (its reference, as text), or for token-classification its entities (the
        reference's ``entities``, each a label, start and end within the text). Only examples with both, and of
        those with entities, only the entities that fit their text; of a dataset with a split, only the train side's.
        Labels that differ only in case are one, spelled as first seen, as the reports count them."""
        await self.dataset(dataset_id)
        rows: list[dict[str, Any]] = []
        spelled: dict[str, str] = {}

        def label(text: str) -> str:
            return spelled.setdefault(text.strip().casefold(), text.strip())

        async for page in self.every_example(dataset_id, split="train"):
            for e in page:
                text, reference = (e.get("input") or {}).get("text"), e.get("reference")
                if not isinstance(text, str) or not text.strip() or reference is None:
                    continue
                entities = reference.get("entities") if isinstance(reference, dict) else None
                if task == "token-classification":
                    if isinstance(entities, list):
                        rows.append({"text": text, "entities": [
                            {"label": label(s["label"]), "start": s["start"], "end": s["end"]}
                            for s in _spans(entities, text)]})
                elif not isinstance(entities, list) and (as_text := (reference_text(reference) or "").strip()):
                    rows.append({"text": text, "label": label(as_text)})
        return rows

    async def export(self, dataset_id: str) -> AsyncIterator[str]:
        """The examples as JSON Lines, one object per line, as parse_jsonl reads them back: a page of lines at a time,
        to be sent as they come, so a dataset of any size takes one page of memory. NotFound before any is read."""
        await self.dataset(dataset_id)

        async def lines() -> AsyncIterator[str]:
            async for page in self.every_example(dataset_id):
                yield "".join(json.dumps({k: e.get(k) for k in EXPORTED}, ensure_ascii=False, default=str) + "\n"
                              for e in page)

        return lines()

    # ------------------------------------------------------------------ runs
    @on_pool
    def create_run(self, dataset_id: str, template: dict[str, Any], webhook_url: str | None = None,
                   schedule_id: str | None = None) -> dict[str, Any]:
        """A run of the dataset made from ``template`` (evals/runner.py's RunTemplate, as a dict: ``model_id``, and
        ``task``, ``params``, ``name``, ``threshold`` and ``split`` if set), to be queued (RunExecutor.submit);
        ``webhook_url`` is POSTed to when it finishes, besides WEBHOOK_URLS."""
        db = self._db()
        dataset = self._dataset(dataset_id)
        model_id = template["model_id"]
        split = template.get("split")
        doc = {
            "id": new_id(), "dataset_id": dataset_id, "name": template.get("name") or model_id, "model_id": model_id,
            "task": template.get("task"), "params": template.get("params") or {}, "created": time.time(), "total": 0,
            "webhook_url": webhook_url, "threshold": template.get("threshold"), "passed": None, "measured": None,
            "schedule_id": schedule_id, "split": split,
            "test_share": (dataset["test_share"] or None) if split in SPLITS else None,
        }
        self._commit(db, lambda: self._t.write_row(db, WORKSPACE, "runs", doc))
        return {**doc, "done": 0, "failed": 0}

    @on_pool
    def side_count(self, dataset_id: str, split: str, share: float) -> int:
        """How many of the dataset's examples are on ``split``'s side of a split by ``share``."""
        rows = self._select(f"SELECT count(*) AS n FROM {EXAMPLE} AS e WHERE e.dataset_id = $d AND {_split('$share')} = $s",
                            {"d": dataset_id, "share": share, "s": split})
        return rows[0]["n"]

    @on_pool
    def runs(self, dataset_id: str | None = None) -> list[dict[str, Any]]:
        """Every run (of one dataset), newest first."""
        where = Where().add("dataset_id", "=", dataset_id)
        return self._counted([decoded(r) for r in self._select(f"SELECT * FROM {RUN}{where} ORDER BY _seq DESC",
                                                               where.params)])

    @on_pool
    def run_page(self, dataset_id: str | None, limit: int, cursor: str | None
                 ) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the runs (of one dataset), newest first, after the page whose ``next`` is ``cursor``, and this
        page's next: by write number (``_seq``), so a page goes on where the last stopped however many came since."""
        where = Where().add("dataset_id", "=", dataset_id).add("_seq", "<", decode_cursor(cursor, "s") if cursor else None)
        rows = self._select(f"SELECT * FROM {RUN}{where} ORDER BY _seq DESC LIMIT {int(limit) + 1}", where.params)
        after = encode_cursor(rows[limit - 1]["_seq"], "s") if len(rows) > limit else None
        return self._counted([decoded(r) for r in rows[:limit]]), after

    def _run_row(self, run_id: str) -> dict[str, Any]:
        """The run's row, without its counts; NotFound for none. Blocking."""
        run = self._one(f"SELECT * FROM {RUN} WHERE id = $id", {"id": run_id})
        if run is None:
            raise NotFound(f"No run {run_id!r}")
        return decoded(run)

    @on_pool
    def run(self, run_id: str) -> dict[str, Any]:
        """The run, with its counts (``_counted``); NotFound for none."""
        return self._counted([self._run_row(run_id)])[0]

    def _counted(self, runs: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The runs, each with how many examples it answered (``done``) and how many of those failed (``failed``),
        counted from its items: so a stop between storing a page and counting it, or an example deleted (which takes
        its items), cannot leave them wrong. Blocking."""
        if not runs:
            return runs
        counts = {r["run_id"]: r for r in self._select(
            f"SELECT run_id, count(*) AS done, count(*) FILTER (WHERE status = 'error') AS failed FROM {ITEM} "
            f"WHERE run_id = ANY($ids) GROUP BY run_id", {"ids": [r["id"] for r in runs]})}
        none = {"done": 0, "failed": 0}
        return [{**r, **{k: counts.get(r["id"], none)[k] for k in none}} for r in runs]

    def _set(self, run_id: str, **fields: Any) -> None:
        db = self._db()
        sets = ", ".join(f"{k} = ${k}" for k in fields)
        self._commit(db, lambda: db.execute(f"UPDATE {RUN} SET {sets} WHERE id = $id", {**fields, "id": run_id}))

    @on_pool
    def start_run(self, run_id: str, total: int) -> None:
        """A run's task starting, or going on after a stop: ``total``, the examples it answers that its dataset holds
        now, and no verdict until it ends."""
        self._set(run_id, total=total, passed=None, measured=None)

    @on_pool
    def set_verdict(self, run_id: str, measured: float | None, passed: bool | None) -> None:
        """Keep what the run's threshold measured as it ended, and whether it passed."""
        self._set(run_id, measured=measured, passed=passed)

    @on_long_pool
    def delete_run(self, run_id: str) -> None:
        db = self._db()
        self._run_row(run_id)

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

    async def add_items(self, run_id: str, items: list[dict[str, Any]]) -> int:
        """Store a page of the run's answers in one transaction (about 25 times faster than one each), which is all
        a page's recording takes: the run's counts are its items' (``_counted``). Not those of examples deleted
        meanwhile: an example's items go with it (``delete_example``). Each item is ``example_id``, ``output``,
        ``status``, ``duration_ms``, ``cold`` and ``error``. How many it stored."""
        return await self._run(self._add_items, run_id, items) if items else 0

    def _add_items(self, run_id: str, items: list[dict[str, Any]]) -> int:
        db = self._db()
        docs = [self._item(run_id, **item) for item in items]

        def work() -> int:
            kept = {r["id"] for r in db.rows(f"SELECT id FROM {EXAMPLE} WHERE id = ANY($ids)",
                                             {"ids": [d["example_id"] for d in docs]})}
            stored = [d for d in docs if d["example_id"] in kept]
            self._t.write_rows(db, WORKSPACE, "items", stored)
            return len(stored)

        return self._commit(db, work)

    def _items(self, run_id: str, examples: list[str] | None = None, limit: int | None = None,
               after: tuple | None = None) -> tuple[list[dict[str, Any]], tuple | None]:
        """The run's items with their example's input and reference, in their examples' order (EXAMPLE_ORDER): of
        these ``examples`` only, or ``limit`` of them after the place ``after``; and the place of the last of them
        when more follow. One join, which reads the run's examples only. NotFound for no such run. Blocking."""
        self._run_row(run_id)
        where = Where().add("i.run_id", "=", run_id).among("i.example_id", examples).after(EXAMPLE_ORDER, after)
        page = "" if limit is None else f" LIMIT {int(limit) + 1}"
        rows = self._select(
            f"SELECT i.* EXCLUDE (text), e.created AS _example_created, e.input, e.reference, e.task, "
            f"e.source_output, e.source_model_id FROM {ITEM} AS i JOIN {EXAMPLE} AS e ON e.id = i.example_id{where} "
            f"ORDER BY {', '.join(EXAMPLE_ORDER)}{page}", where.params)
        last = None
        if limit is not None and len(rows) > limit:
            rows, last = rows[:limit], (rows[limit - 1]["_example_created"], rows[limit - 1]["example_id"])
        return [{**decoded(r), "input": r["input"], "reference": _loads(r["reference"]), "task": r["task"],
                 "source_output": r["source_output"], "source_model_id": r["source_model_id"]} for r in rows], last

    @on_pool
    def items(self, run_id: str, examples: list[str] | None = None) -> list[dict[str, Any]]:
        """The run's items (``_items``), or of these ``examples`` only, in one read: for a page's worth (a
        comparison's other run, a judge's)."""
        return self._items(run_id, examples)[0]

    @on_pool
    def item_page(self, run_id: str, limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the run's items (``_items``) after the page whose ``next`` is ``cursor``, and this page's next."""
        items, last = self._items(run_id, limit=limit, after=decode_place(cursor, float, str) if cursor else None)
        return items, encode_place(*last) if last else None

    async def every_item(self, run_id: str) -> AsyncIterator[list[dict[str, Any]]]:
        """The run's items, EXAMPLE_PAGE at a time (``_items``): for work over all of them (scoring, judging)."""
        after = None
        while True:
            items, after = await self._run(functools.partial(self._items, run_id, limit=EXAMPLE_PAGE, after=after))
            if items:
                yield items
            if after is None:
                return

    # ---------------------------------------------------------------- scores
    @staticmethod
    def _score_docs(run_id: str, metric: str, scores: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [{
            "id": new_id(), "run_id": run_id, "item_id": s["item_id"], "example_id": s["example_id"], "metric": metric,
            "value": None if s.get("value") is None else float(s["value"]), "label": s.get("label"),
            "rationale": s.get("rationale"), "judge": s.get("judge"), "against": s.get("against"), "created": time.time(),
            "judging": s.get("judging"),
        } for s in scores]

    @on_long_pool
    def replace_scores(self, run_id: str, metric: str, scores: list[dict[str, Any]]) -> None:
        """Store ``scores`` for ``metric`` on the run, in place of any it had; not those of items gone meanwhile (their
        example deleted while they were scored). A long call: a run's scores may be tens of thousands (a second at
        50,000)."""
        db = self._db()
        docs = self._score_docs(run_id, metric, scores)

        def work():
            db.execute(f"DELETE FROM {SCORE} WHERE run_id = $r AND metric = $m", {"r": run_id, "m": metric})
            self._t.write_rows(db, WORKSPACE, "scores", docs)
            db.execute(f"DELETE FROM {SCORE} WHERE run_id = $r AND metric = $m AND item_id NOT IN "
                       f"(SELECT id FROM {ITEM} WHERE run_id = $r)", {"r": run_id, "m": metric})

        self._commit(db, work)

    @on_pool
    def rescore(self, run_id: str, metric: str, item_ids: list[str], scores: list[dict[str, Any]]) -> None:
        """In one transaction, ``scores`` for ``metric`` in place of those of the items ``item_ids`` (``scores`` are of
        some of them: an item scored no longer loses its old score too): a judging's, written a chunk at a time, so a
        stop or a failure later loses none of them, and an item it did not get to keeps its earlier score. Not those
        of items gone meanwhile."""
        if not item_ids:
            return
        db = self._db()
        docs = self._score_docs(run_id, metric, scores)

        def work():
            db.execute(f"DELETE FROM {SCORE} WHERE run_id = $r AND metric = $m AND item_id = ANY($ids)",
                       {"r": run_id, "m": metric, "ids": item_ids})
            kept = {r["id"] for r in db.rows(f"SELECT id FROM {ITEM} WHERE run_id = $r AND id = ANY($ids)",
                                             {"r": run_id, "ids": [d["item_id"] for d in docs]})}
            self._t.write_rows(db, WORKSPACE, "scores", [d for d in docs if d["item_id"] in kept])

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
