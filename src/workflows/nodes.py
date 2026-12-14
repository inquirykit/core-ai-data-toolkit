"""
The node types a workflow is made of, each one entry of ``NODE_TYPES``.

A node type is data and two functions: its label, its settings (a Pydantic
model, so a JSON Schema the editor draws a form from), its outputs, the
JMESPaths its settings hold (compiled when a spec is checked), what it checks
against the service before a spec is saved or run (``check``), and what it
makes of a page's rows (``run``). Both functions get a ``Step``: the node's
id and settings, the graph, the runner (its manager, enrichers and tables),
whether the run writes, and the node's counts to add to. So a new node type
is one entry here, and spec.py and runner.py stay as they are.

A row is a JSON object: the source table's row, its key in ``_row``, and
each node's result under the node's id (``B.label``), read by a JMESPath on
the row (``B.score > `0.8```); a row an Explode or a Split made holds its
own id and its parent's key in the node's result, by which a Gather puts
them back together. ``run`` answers the rows by output name: ``out``,
``true``/``false``, a case's number or ``default``, and ``error`` for the
rows it could not do, each with ``_error`` saying why.
"""

import ast
import asyncio
import base64
import functools
import hashlib
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Annotated, Any, Literal
from collections.abc import Awaitable, Callable, Sequence

import jmespath
from pydantic import Field, field_validator, model_validator

from core.bodies import NoExtra
from core.errors import Forbidden, NotFound, Refused, ServiceError, Unavailable, describe
from core.text import file_text
from db.tables import FILTER, MAX_K, TableError, check_filters
from models import contracts, registry


logger = logging.getLogger(__name__)

Row = dict[str, Any]
Outputs = dict[str, list[Row]]
ERROR_CHARS = 500
# What a SQL node's query may give for a page, and take.
SQL_ROWS = 10_000
SQL_TIME_MS = 30_000
# A File node's files: the largest it reads unless told, and the largest it may be told (MAX_AUDIO_BYTES' default).
FILE_BYTES = 10 * 1024 ** 2
MAX_FILE_BYTES = 25 * 1024 ** 2
# The files of a page a File node reads at once: a PDF is read in a process of its own (core/text.py).
FILE_READS = 4
# A JMESPath, as a setting's schema says it.
Path = Field(..., min_length=1, max_length=2000, description="A JMESPath on the row")
# An enricher's result status (enrichers/runner.py, Status, which this cannot import; tests/test_vocabularies.py ties
# the two): it answered, it could not be asked, or it is switched off.
ANSWERED = {"ok", "not_found"}
UNASKED = {"error", "rate_limited", "no_key"}
OFF = {"disabled", "not_allowed"}


class RowFailed(Refused):
    """A row a node could not do, saying why in words for whoever reads the rows, an invoke's client among them."""


class NodeFailed(Refused):
    """A node that cannot go on: a row it could not do with no edge from its error output, a write refused, a SQL that
    failed. A run fails with it; a dry run or an invoke answers 400 with it."""

    def __init__(self, node: str, message: str):
        super().__init__(f"Node {node!r}: {message}")
        self.node = node


# ------------------------------------------------------------- rows
def truthy(value: Any) -> bool:
    """JMESPath's truth: false, null, and an empty string, list or object are false; every number is true."""
    return not (value is None or value is False or value in ("", [], {}))


@functools.lru_cache(maxsize=1024)
def _compiled(expression: str) -> Any:
    return jmespath.compile(expression)


# The functions search() calls, JMESPath's own: one instance, so a search does not build its own, and check_calls()
# knows the same ones.
_FUNCTIONS = jmespath.functions.Functions()
_OPTIONS = jmespath.Options(custom_functions=_FUNCTIONS)


def search(expression: str, row: Row) -> Any:
    """``expression`` (a JMESPath) on ``row``, compiled once."""
    return _compiled(expression).search(row, options=_OPTIONS)


def check_calls(expression: str) -> None:
    """Refused for a call search() could not make: a function it does not have (``lower(x)``), or one given a number
    of arguments it does not take. JMESPath finds these only as it runs, so the first row to reach the call would
    fail; a call in a branch no row takes yet (``a || lower(b)``) is refused too."""
    def walk(node: Any) -> None:
        if not isinstance(node, dict):
            return  # a slice's numbers
        if node["type"] == "function_expression":
            name, given = node["value"], len(node["children"])
            if name not in _FUNCTIONS.FUNCTION_TABLE:
                raise Refused(f"{name!r} is not a JMESPath function (in {expression!r})")
            signature = _FUNCTIONS.FUNCTION_TABLE[name]["signature"]
            takes, variadic = len(signature), bool(signature) and signature[-1].get("variadic", False)
            if given < takes or (given > takes and not variadic):
                raise Refused(f"{name}() takes {'at least ' * variadic}{takes} argument{'s' * (takes != 1)}, not "
                              f"{given} (in {expression!r})")
        for child in node.get("children", []):
            walk(child)

    walk(_compiled(expression).parsed)


# Where an expression's names are read from the element at hand, not the row: the right of these.
_ELEMENTWISE = {"subexpression", "index_expression", "projection", "filter_projection", "value_projection", "flatten",
                "pipe"}


def reads(expression: str) -> list[tuple[str, str | None]]:
    """The names ``expression`` reads off the row itself, each with the name it reads under that one when it does
    (``B.label > `1` || body``: B and label, and body and None). Names in a filter, a projection's right or a
    function's ``&expression`` are read off each element, not the row, and are left out."""
    def walk(node: dict[str, Any]) -> list[tuple[str, str | None]]:
        kind, children = node["type"], node.get("children", [])
        if kind == "field":
            return [(node["value"], None)]
        if kind == "subexpression" and children[0]["type"] == "field":
            under = children[1]["value"] if children[1]["type"] == "field" else None
            return [(children[0]["value"], under)]
        if kind in _ELEMENTWISE:
            return walk(children[0])
        if kind == "expref":
            return []
        return [name for child in children for name in walk(child)]

    return walk(_compiled(expression).parsed)


def fields_of(row: Row) -> dict[str, Any]:
    """The row's fields that are not the workflow's own (``_row``, ``_error``)."""
    return {k: v for k, v in row.items() if not k.startswith("_")}


def described(e: BaseException) -> str:
    return f"{type(e).__name__}: {e}"[:ERROR_CHARS]


def _plain(value: Any) -> Any:
    """A task's result as JSON: its output model dumped."""
    return value.model_dump(mode="json") if hasattr(value, "model_dump") else value


# --------------------------------------------------------- node types
class Settings(NoExtra):
    """A node type's settings: unknown fields are an error."""


@dataclass
class Scope:
    """What nodes keep from one page to the next of a run, a dry run or an invoke (the Script nodes' processes, by
    environment; a Dataset add's dataset), ended with it: the runner closes what it holds that closes, however the run
    ends. ``workflow``: the id of the workflow a run is of (a Notify's message ids, a Dataset add's examples are its
    own)."""

    kept: dict[str, Any] = field(default_factory=dict)
    workflow: str | None = None

    async def keep(self, key: str, start: Callable[[], Awaitable[Any]]) -> Any:
        """What is kept under ``key``, started by ``start`` the first time."""
        if key not in self.kept:
            self.kept[key] = await start()
        return self.kept[key]

    async def close(self) -> None:
        kept, self.kept = list(self.kept.values()), {}
        # Shielded: a cancel while the run ends (its task stopped) leaves no process unclosed.
        await asyncio.shield(asyncio.gather(*(thing.close() for thing in kept if hasattr(thing, "close")),
                                            return_exceptions=True))


@dataclass
class Step:
    """A node at work: its id and checked settings, the graph it is in, the runner whose services it uses (``manager``,
    ``enrich``, ``check_enrichers``, ``read_file``, ``tables``, ``store``, ``webhooks``, ``find_dataset``,
    ``add_examples``), whether the run writes (a dry run does not), the run's id, whether its rows go back to a client
    (an invoke), and its counts, which ``run`` may add to (a Table write's ``written``, a Task's or a
    Script's ``revisions`` of each model)."""

    id: str
    settings: Any
    graph: Any
    runner: Any
    write: bool = False
    # The run the rows are of; None for a dry run or an invoke.
    run: str | None = None
    client: bool = False
    stats: dict[str, Any] = field(default_factory=dict)
    # What its run keeps from page to page.
    scope: Scope = field(default_factory=Scope)
    # The node's counts from the run's pages before this one (a Notify's messages sent).
    before: dict[str, Any] = field(default_factory=dict)
    # What the page sends once it is done (a Notify's messages, ``send_held``), so a page that fails sends nothing.
    outbox: list[Held] = field(default_factory=list)

    def told(self, e: BaseException) -> str:
        """What a row says of ``e``, the error it met here: its type and text, but to a client the type alone of one
        nobody expected (not a refusal, made to be read), unless DEBUG: what the service answers any request with
        (core.errors.describe), so a path or a key in it stays in the log."""
        if not self.client or isinstance(e, ServiceError) or getattr(self.runner, "debug", False):
            return described(e)
        logger.warning("Workflow node %s could not do a row of an invoke: %s", self.id, described(e))
        return describe(e, "The node could not do this row", False)


async def _nothing(step: Step) -> None:
    return None


@dataclass(frozen=True)
class NodeType:
    """What a node type is: the editor's palette is made of these (GET /workflows/nodes)."""

    type: str
    label: str
    description: str
    settings: type
    run: Callable[[Step, list[Row]], Awaitable[Outputs]]
    # The outputs of a node of this type, from its settings; None to the palette when they depend on them.
    outputs: Callable[[Any], list[str]] = lambda s: ["out"]
    fixed_outputs: bool = True
    expressions: Callable[[Any], list[str]] = lambda s: []
    check: Callable[[Step], Awaitable[None]] = _nothing
    # A node of this type puts its result on the row under its id; ``gives`` names the result's fields, None when
    # they are not known before it runs, and from its settings unless ``fixed_gives`` (the palette shows those).
    result: bool = False
    gives: Callable[[Any], list[str] | None] = lambda s: None
    fixed_gives: bool = True
    # The source takes no edge in.
    source: bool = False


def on_thread(work: Callable[[Step, list[Row]], Outputs]) -> Callable[[Step, list[Row]], Awaitable[Outputs]]:
    """A node's run that is Python over a page's rows (JMESPath: a page of a thousand takes a tenth of a second), on
    a thread, so the service's requests do not wait for it."""
    async def run(step: Step, items: list[Row]) -> Outputs:
        return await asyncio.to_thread(work, step, items)
    return run


async def each(step: Step, items: list[Row], work: Callable[[Row], Awaitable[Any]]) -> Outputs:
    """``work`` on every row at once, its result under the node's id; a row it fails goes to ``error``.
    Unavailable (no room for the model, or it did not load) and a refused model are the run's, not a row's: they stop
    the rest."""
    failed: list[bool] = [False] * len(items)

    async def one(i: int, row: Row) -> None:
        try:
            row[step.id] = await work(row)
        except (Unavailable, Forbidden):
            raise
        except Exception as e:
            row["_error"] = {"node": step.id, "message": step.told(e)}
            failed[i] = True

    try:
        async with asyncio.TaskGroup() as group:
            for i, row in enumerate(items):
                group.create_task(one(i, row))
    except BaseExceptionGroup as stopped:
        raise stopped.exceptions[0] from None
    return {"out": [r for r, f in zip(items, failed) if not f], "error": [r for r, f in zip(items, failed) if f]}


async def _workspace_there(step: Step) -> None:
    if not await step.runner.tables.workspace_there(step.settings.workspace):
        raise NotFound(f"Node {step.id!r}: no workspace named {step.settings.workspace!r}")


# Table read ----------------------------------------------------------
# A filter's value, matched as the JSON value it is, as a /db search's body takes it.
_FilterValue = str | int | float | bool | None


class TableRead(Settings):
    workspace: str = Field(..., min_length=1, description="The workspace the table is in")
    table: str = Field(..., min_length=1, description="The table whose rows go through the workflow")
    only_new: bool = Field(False, description="Each run reads only the rows written since the last run finished")
    filters: dict[Annotated[str, Field(pattern=FILTER.pattern)], _FilterValue | list[_FilterValue]] = Field(
        default_factory=dict, max_length=64,
        description="Only the rows these select, as GET /db's filters: field: value, all of which must hold, each "
                    "matched as the JSON value it is (null: no value); field:gt (gte, lt, lte, ne) compares and "
                    "field:in takes a list of values. Read in the table's own query, so a run labelling its table "
                    "reads only the rows with no label yet (label: null). With only_new, a changed filter takes the rows "
                    "written after; a reset of the workflow reads every row again")

    @field_validator("filters")
    @classmethod
    def _filters_read(cls, filters: dict[str, Any]) -> dict[str, Any]:
        # As every read would take them: a NaN, an :in of no list, refused here rather than by each run.
        try:
            check_filters(list(filters.items()))
        except TableError as e:
            raise ValueError(str(e)) from None
        return filters


async def _check_read(step: Step) -> None:
    """The workspace there, and the filters as a read of the table, as it is now, takes them (its fields' types)."""
    await _workspace_there(step)
    s = step.settings
    try:
        await step.runner.tables.filters_fit(s.workspace, s.table, list(s.filters.items()))
    except TableError as e:
        raise TableError(f"Node {step.id!r}: {e}") from None


async def _read(step: Step, items: list[Row]) -> Outputs:
    # The runner reads the page, the filters in its query (runner.py); the source hands it on.
    return {"out": items}


# Task ----------------------------------------------------------------
class TaskNode(Settings):
    task: str = Field(..., min_length=1, description="The task, as GET /tasks lists it")
    model: str = Field(..., min_length=1, description="The model that does it")
    inputs: dict[str, str] = Field(..., min_length=1, description="Each of the task's inputs, from a JMESPath on the row")
    params: dict[str, Any] = Field(default_factory=dict, description="Other inputs of the task, the same for every row")


async def _check_task(step: Step) -> None:
    s = step.settings
    known = set(await asyncio.to_thread(registry.known_tasks)) | set(contracts.defined())
    if s.task not in known:
        raise Refused(f"Node {step.id!r}: no task {s.task!r} (GET /tasks lists them)")
    step.runner.manager.check_allowed(s.model)
    contract = contracts.get(s.task)
    if contract is not None:
        fields = contract.input.model_fields
        unknown = sorted((set(s.inputs) | set(s.params)) - set(fields))
        if unknown:
            raise Refused(f"Node {step.id!r}: {s.task} takes no {', '.join(unknown)}")
        # What the model's input defaults give (a model server entry's), the node need not.
        given = {*s.inputs, *s.params, *(await asyncio.to_thread(registry.lookup, s.model, s.task))[1]}
        missing = [name for name, f in fields.items() if f.is_required() and name not in given]
        if missing:
            raise Refused(f"Node {step.id!r}: {s.task} needs {', '.join(missing)}: give each in inputs or params")


def _task_gives(settings: TaskNode) -> list[str] | None:
    contract = contracts.get(settings.task)
    return list(contract.output.model_fields) if contract is not None else None


async def _task(step: Step, items: list[Row]) -> Outputs:
    s = step.settings
    # One gate for the page's rows: one at a time until the model is loaded, then as wide as it takes.
    width = step.runner.manager.width(s.model, s.task)

    async def one(row: Row) -> Any:
        request = {**s.params, **{name: search(path, row) for name, path in s.inputs.items()}}
        return await _inferred(step, s.model, s.task, request, width)

    return await each(step, items, one)


async def _inferred(step: Step, model: str, task: str, request: Any, width: Any) -> Any:
    """``model``'s result for ``request`` as JSON, asked through ``width``; the Hub commit of the weights that gave it
    goes on the node's ``revisions`` of ``model``: which model did the rows, for good (usually one commit)."""
    async with width:
        answer = await step.runner.manager.run_inference(model, task, request)
    revisions: list[str] = step.stats.setdefault("revisions", {}).setdefault(model, [])
    if answer.get("revision") and answer["revision"] not in revisions:
        revisions.append(answer["revision"])
    return _plain(answer["result"])


# Enrich --------------------------------------------------------------
class EnrichNode(Settings):
    value: str = Path
    enrichers: list[str] = Field(default_factory=list, description="The enrichers to ask; none: every one that takes "
                                                                   "the value's type")


async def _check_enrich(step: Step) -> None:
    try:
        await step.runner.check_enrichers(step.settings.enrichers)
    except NotFound as e:
        raise NotFound(f"Node {step.id!r}: {e}") from None


async def _enrich(step: Step, items: list[Row]) -> Outputs:
    s = step.settings
    # A lookup that could not be made (an error, a rate limit, no key; or, for one named, switched off) is the
    # row's error, even when another enricher found something: else the row would go on half done, for good.
    unasked = UNASKED | (OFF if s.enrichers else set())

    async def one(row: Row) -> dict[str, Any]:
        value = search(s.value, row)
        if value is None or value == "":
            raise RowFailed(f"{s.value} is empty on this row")
        found = await step.runner.enrich(str(value), names=s.enrichers or None)
        failed = [r for r in found["results"] if r.get("status") in unasked]
        if failed:
            raise RowFailed(f"{failed[0].get('enricher')}: {failed[0].get('error') or failed[0].get('status')}")
        if not any(r.get("status") in ANSWERED for r in found["results"]):
            raise RowFailed(f"No enricher looked {value!r} up")
        return found["merged"]

    return await each(step, items, one)


# File ----------------------------------------------------------------
class FileNode(Settings):
    workspace: str = Field(..., min_length=1, description="The workspace the bucket is in")
    bucket: str = Field(..., min_length=1, description="The bucket the files are in")
    file: str = Field("id", min_length=1, max_length=2000, description="The file's id, from a JMESPath on the row: id "
                                                                       "when the rows are the bucket's own")
    encoding: Literal["text", "base64", "data_url"] = Field(
        "text", description="How the content goes on the row: text (an HTML or MHTML page's visible text, a PDF's or "
                            "a Word document's text, else the file as UTF-8), base64 (speech-to-text's audio), or a "
                            "data URL (an image for a vision-language chat's image_url)")
    max_bytes: int = Field(FILE_BYTES, ge=1, le=MAX_FILE_BYTES,
                           description="Larger files go to the error output: every row of a page holds its file at once")


async def _check_file(step: Step) -> None:
    await _workspace_there(step)
    try:
        await step.runner.tables.check_bucket(step.settings.workspace, step.settings.bucket)
    except (Refused, NotFound) as e:
        raise type(e)(f"Node {step.id!r}: {e}") from None


async def _file(step: Step, items: list[Row]) -> Outputs:
    s = step.settings
    reading = asyncio.Semaphore(FILE_READS)

    async def one(row: Row) -> dict[str, Any]:
        file_id = search(s.file, row)
        if not isinstance(file_id, str) or not file_id:
            raise RowFailed(f"{s.file} is not a file's id on this row")
        async with reading:
            return await read(file_id)

    async def read(file_id: str) -> dict[str, Any]:
        found, data = await step.runner.read_file(s.workspace, s.bucket, file_id, s.max_bytes)
        name, media_type = found["name"], found["content_type"]
        if s.encoding == "text":
            try:
                content = await asyncio.to_thread(file_text, name, media_type, data)
            except UnicodeDecodeError:
                raise RowFailed(f"{name} is not text ({media_type}): read it as base64 or a data URL") from None
        else:
            content = base64.b64encode(data).decode("ascii")
            if s.encoding == "data_url":
                content = f"data:{media_type};base64,{content}"
        return {"content": content, "name": name, "content_type": media_type, "size": len(data)}

    return await each(step, items, one)


# Split, Explode and Gather -------------------------------------------
# The rows a Split or an Explode node makes of one page at most: past them, the page's rows are too long for one page.
SPLIT_ROWS = 10_000
# Where a chunk may end, best first, by the node's boundary: a paragraph's end (a blank line, then a line's end), a
# sentence's, a space.
_SENTENCE = re.compile(r"[.!?\u3002\uff01\uff1f\u2026][\"'\u201d\u2019)\]]*\s")
_SPACE = re.compile(r"\s")
# A blank line, as Unix or Windows ends lines (a text from a Word document or a form: \r\n).
_PARAGRAPH = re.compile(r"\r?\n[ \t]*\r?\n")
BREAKS: dict[str, tuple[str | re.Pattern[str], ...]] = {
    "paragraph": (_PARAGRAPH, "\n", _SENTENCE, _SPACE), "sentence": (_SENTENCE, "\n", _SPACE), "word": (_SPACE,)}


# A field of a row, or a field within one (F.text): what a Split node cuts (an Explode, its list), and leaves out of
# the rows it makes.
FIELD_PATH = r"[A-Za-z_][A-Za-z0-9_]*(\.[A-Za-z_][A-Za-z0-9_]*)*"


class SplitNode(Settings):
    text: str = Field(..., min_length=1, max_length=2000,
                      description="The field holding the text, or a field within one (F.text); a Set node before it "
                                  "makes one of anything else")

    @field_validator("text")
    @classmethod
    def _a_field(cls, value: str) -> str:
        if not re.fullmatch(FIELD_PATH, value):
            raise ValueError(f"{value!r} is no field: name the field holding the text (body, or F.text within the "
                             "File node's result); a Set node before the Split makes one of anything else")
        return value
    size: int = Field(1000, ge=50, le=100_000, description="The most characters a chunk holds")
    overlap: int = Field(100, ge=0, description="Characters a chunk repeats of the one before it, from a word's "
                                                "start: less than half the size")
    boundary: Literal["paragraph", "sentence", "word"] = Field(
        "paragraph", description="Where a chunk ends, in its second half: at the last paragraph's end there, else a "
                                 "sentence's, else a space (paragraph); a sentence's, else a space (sentence); a "
                                 "space (word). A text with none there is cut at the size")
    max_chunks: int = Field(1000, ge=1, le=SPLIT_ROWS, description="A row whose text gives more goes to the error "
                                                                   "output")

    @model_validator(mode="after")
    def _overlap(self) -> SplitNode:
        if self.overlap * 2 >= self.size:
            raise ValueError("overlap is less than half the size")
        return self


def _break(text: str, low: int, high: int, breaks: tuple[str | re.Pattern[str], ...]) -> int | None:
    """Where in ``text[low:high]`` a chunk ends: after the last of the first of ``breaks`` found there."""
    for mark in breaks:
        if isinstance(mark, str):
            at = text.rfind(mark, low, high)
            if at >= 0:
                return at + len(mark)
        else:
            last = None
            for last in mark.finditer(text, low, high):
                pass
            if last is not None:
                return last.end()
    return None


def chunks(text: str, size: int, overlap: int, boundary: str, most: int) -> list[tuple[int, str]]:
    """``text`` in chunks of at most ``size`` characters, each where it starts and its text, stripped, the empty
    ones left out: at most ``most`` + 1, so the caller sees there are more. A chunk ends in its second half where
    ``boundary`` says (``BREAKS``) and the next starts ``overlap`` before that, at a word; since the overlap is less
    than half the size, each starts past the last."""
    found: list[tuple[int, str]] = []
    start, length = 0, len(text)
    while start < length and len(found) <= most:
        end = min(start + size, length)
        if end < length:
            end = _break(text, start + size // 2, end, BREAKS[boundary]) or end
        piece = text[start:end]
        if piece.strip():
            found.append((start + len(piece) - len(piece.lstrip()), piece.strip()))
        if end >= length:
            break
        start = end - overlap
        if overlap and not text[start - 1].isspace():  # the overlap starts at its first word's start
            space = _SPACE.search(text, start, end)
            start = space.end() if space else start
    return found


def _without(row: Row, path: list[str]) -> Row:
    """``row`` without the field ``path`` names, the objects on the way to it copied; ``row`` itself unchanged."""
    head, *rest = path
    if head not in row:
        return row
    if not rest:
        return {k: v for k, v in row.items() if k != head}
    inner = row[head]
    return {**row, head: _without(inner, rest)} if isinstance(inner, dict) else row


def _made(step: Step, items: list[Row], path: str, make: Callable[[Row], list[dict[str, Any]]]) -> Outputs:
    """A Split's or an Explode's rows: each of what ``make`` makes of a row (RowFailed for one it cannot) a row of its
    own, its parent's fields but ``path``, which it holds a part of (a text's chunks each carrying it whole would make
    an invoke's answer, or a Table write, its length times theirs), and under the node's id its ``id`` (its key too:
    the parent's key, the node's id and its index, so a Table write by it writes a row split again in place, and no
    other node's items share it), its ``parent``'s key (which a Gather puts it back by, and an invoke's answer ties it
    to its row with), what it was made of, its ``index`` and how many its parent gave (``of``)."""
    out: list[Row] = []
    failed: list[Row] = []
    for row in items:
        try:
            made = make(row)
        except RowFailed as e:
            row["_error"] = {"node": step.id, "message": step.told(e)}
            failed.append(row)
            continue
        parent = _without(row, path.split("."))
        for index, result in enumerate(made):
            key = f"{row['_row']}#{step.id}#{index}"
            out.append({**parent, step.id: {"id": key, "parent": row["_row"], **result, "index": index,
                                            "of": len(made)}, "_row": key})
        if len(out) > SPLIT_ROWS:
            raise NodeFailed(step.id, f"The page gives more than {SPLIT_ROWS:,} rows: lower the workflow's page_size")
    return {"out": out, "error": failed}


def _split_page(step: Step, items: list[Row]) -> Outputs:
    s = step.settings

    def cut(row: Row) -> list[dict[str, Any]]:
        text = search(s.text, row)
        if not isinstance(text, str):
            raise RowFailed(f"{s.text} is not a text on this row")
        if not text.strip():
            raise RowFailed(f"{s.text} is empty on this row: there is nothing to split")
        found = chunks(text, s.size, s.overlap, s.boundary, s.max_chunks)
        if len(found) > s.max_chunks:
            raise RowFailed(f"{s.text} gives more than {s.max_chunks} chunks of {s.size} characters: raise "
                            "max_chunks or the size")
        return [{"start": at, "text": piece} for at, piece in found]

    return _made(step, items, s.text, cut)


# A page of long texts is seconds of work: off the event loop.
_split = on_thread(_split_page)


class ExplodeNode(Settings):
    list: str = Field(..., min_length=1, max_length=2000,
                      description="The field holding the list, or a field within one (F.lines); a Set node before it "
                                  "makes one of anything else")

    @field_validator("list")
    @classmethod
    def _a_field(cls, value: str) -> str:
        if not re.fullmatch(FIELD_PATH, value):
            raise ValueError(f"{value!r} is no field: name the field holding the list; a Set node before the Explode "
                             "makes one of anything else")
        return value
    max_items: int = Field(1000, ge=1, le=SPLIT_ROWS, description="A row whose list holds more goes to the error "
                                                                  "output")


@on_thread
def _explode(step: Step, items: list[Row]) -> Outputs:
    s = step.settings

    def items_of(row: Row) -> list[dict[str, Any]]:
        values = search(s.list, row)
        if not isinstance(values, list):
            raise RowFailed(f"{s.list} is not a list on this row")
        if not values:
            raise RowFailed(f"{s.list} is empty on this row: there is nothing to explode")
        if len(values) > s.max_items:
            raise RowFailed(f"{s.list} holds more than {s.max_items} items: raise max_items")
        return [{"item": value} for value in values]

    return _made(step, items, s.list, items_of)


class GatherNode(Settings):
    explode: str = Field(..., min_length=1, max_length=40, description="The Explode (or Split) node whose items it "
                                                                       "puts back together")
    fields: dict[str, str] = Field(..., min_length=1, description="What it keeps of each item, each from a JMESPath on "
                                                                  "the item's row")


async def _check_gather(step: Step) -> None:
    named, graph = step.settings.explode, step.graph
    if named not in graph.before(step.id) or graph.nodes[named].type not in ("explode", "split"):
        raise Refused(f"Node {step.id!r}: {named!r} is no Explode or Split on a way to it")


def _makers(step: Step) -> list[str]:
    """The Split and Explode nodes of the graph: the nodes whose results say which item a row is."""
    return [id for id, node in step.graph.nodes.items() if node.type in ("split", "explode")]


def _item(row: Row, node: str) -> dict[str, Any] | None:
    """What ``node`` (a Split or an Explode) made of the row, if it places an item: a ``parent`` and an ``id`` that
    are no list or object, and a whole ``index`` (a Set or a Script may have put anything there)."""
    made = row.get(node)
    if (isinstance(made, dict) and "parent" in made and not isinstance(made["parent"], (list, dict))
            and not isinstance(made.get("id"), (list, dict)) and isinstance(made.get("index", 0), int)):
        return made
    return None


@on_thread
def _gather(step: Step, items: list[Row]) -> Outputs:
    """One row of each parent the page's items are of, by the explode's result (which a SQL node or a Script keeps
    where it may drop ``_row``): its first item's fields but that result and an error, and under the node's id each
    item's ``fields`` in its order, how many it ``got`` and how many its parent gave (``of``). A parent none of whose
    items came gives none. Rows of one item that are items of another Split or Explode too are that node's items, not
    gathered yet: NodeFailed, rather than keep one of them."""
    s = step.settings
    inner = [id for id in _makers(step) if id != s.explode]
    failed: list[Row] = []
    parents: dict[Any, dict[Any, Row]] = {}
    for row in items:
        made = _item(row, s.explode)
        if made is None:
            row["_error"] = {"node": step.id, "message": f"this row is no item of {s.explode!r}"}
            failed.append(row)
            continue
        kept = parents.setdefault(made["parent"], {}).setdefault(made.get("id"), {})
        other = next((id for id in inner if isinstance(kept.get(id), dict) and isinstance(row.get(id), dict)
                      and kept[id].get("id") != row[id].get("id")), None)
        if other is not None:
            raise NodeFailed(step.id, f"several items of {other!r} are one item of {s.explode!r} here: gather "
                                      f"{other!r} first")
        kept.update(row)  # an item that came two ways is merged, as a Merge would
    out: list[Row] = []
    for key, by_id in parents.items():
        got = sorted(by_id.values(), key=lambda item: item[s.explode].get("index", 0))
        first = {k: v for k, v in got[0].items() if k not in (s.explode, "_error")}
        out.append({**first, "_row": key, step.id: {
            "items": [{name: search(path, item) for name, path in s.fields.items()} for item in got],
            "got": len(got), "of": got[0][s.explode].get("of")}})
    return {"out": out, "error": failed}


# Search --------------------------------------------------------------
class SearchNode(Settings):
    workspace: str = Field(..., min_length=1, description="The workspace the table is in")
    table: str = Field(..., min_length=1, description="The table searched: one with a vector field whose model embeds "
                                                      "the text")
    text: str = Field(..., min_length=1, max_length=2000, description="The text to find the nearest rows to, from a "
                                                                      "JMESPath on the row")
    k: int = Field(5, ge=1, le=MAX_K, description="How many rows, nearest first")
    filters: dict[str, str] = Field(default_factory=dict, max_length=64,
                                    description="field: a JMESPath on the row whose value the rows found hold, "
                                                "matched as the row holds it ('en', in quotes, for the same on every "
                                                "row)")
    hybrid: bool = Field(False, description="Rank by the text's words too, as a search's hybrid: the table needs a "
                                            "full-text field")
    rerank: str | None = Field(None, min_length=1, max_length=256,
                               description="A rerank model that reads the text against four times k rows found, each "
                                           "row's embedded text, and keeps the k it scores best")
    fields: list[str] = Field(default_factory=list, max_length=64,
                              description="The fields of each row found to give, and its id; none: every one but its "
                                          "vector")


async def _searched_model(step: Step) -> str:
    """The model the table's vector field embeds the text with, the table checked as a search checks it."""
    s = step.settings
    try:
        return await step.runner.tables.check_search(s.workspace, s.table, s.hybrid)
    except (Refused, NotFound) as e:
        raise type(e)(f"Node {step.id!r}: {e}") from None


async def _check_search(step: Step) -> None:
    await _workspace_there(step)
    step.runner.manager.check_allowed(await _searched_model(step))
    if step.settings.rerank:
        step.runner.manager.check_allowed(step.settings.rerank)


async def _nearest(step: Step, items: list[Row]) -> Outputs:
    s, tables = step.settings, step.runner.tables
    model = await _searched_model(step)  # the table may have changed since the run started
    # As many texts at once as the model takes, so the batcher embeds them in full batches.
    width = step.runner.manager.width(model, "embedding")

    async def one(row: Row) -> dict[str, Any]:
        text = search(s.text, row)
        if not isinstance(text, str) or not text.strip():
            raise RowFailed(f"{s.text} is not a text on this row")
        # Each value as the row holds it: a row's "123" or "null" is that text, not the number or nothing.
        filters = [(name, search(path, row)) for name, path in s.filters.items()]
        async with width:
            found = await tables.search(s.workspace, s.table, text=text, k=s.k, filters=filters, hybrid=s.hybrid,
                                        rerank=s.rerank)
        if s.fields:
            for hit in found["results"]:
                hit["row"] = {name: value for name, value in hit["row"].items() if name == "id" or name in s.fields}
        return {"results": found["results"]}

    return await each(step, items, one)


# IF and Switch -------------------------------------------------------
def _routed(step: Step, items: list[Row], way: Callable[[Row], str]) -> Outputs:
    """Each row to the output ``way`` names for it, or to ``error``, with ``_error`` saying why, when its expressions
    fail on it (``length(x)`` of a null), or ``way`` refuses it (RowFailed): one bad row would else fail the run, and
    with ``only_new`` every later one. Its JMESPath's error is made to be read, so an invoke's client gets its text too. Any other error (a slice step
    of 0) is the expression's, whatever the row: it fails the node."""
    outputs: Outputs = {"error": []}
    for row in items:
        try:
            name = way(row)
        except (jmespath.exceptions.JMESPathError, RowFailed) as e:
            row["_error"] = {"node": step.id, "message": described(e)}
            name = "error"
        outputs.setdefault(name, []).append(row)
    return outputs


class IfNode(Settings):
    condition: str = Path


@on_thread
def _if(step: Step, items: list[Row]) -> Outputs:
    return _routed(step, items, lambda row: "true" if truthy(search(step.settings.condition, row)) else "false")


class SwitchNode(Settings):
    cases: list[str] = Field(..., min_length=1, max_length=10, description="JMESPaths tried in order; a row takes the "
                                                                           "first that is true, else default")


def _switch_outputs(settings: SwitchNode) -> list[str]:
    return [str(i) for i in range(len(settings.cases))] + ["default", "error"]


@on_thread
def _switch(step: Step, items: list[Row]) -> Outputs:
    cases = step.settings.cases
    return _routed(step, items, lambda row: next((str(i) for i, c in enumerate(cases) if truthy(search(c, row))),
                                                "default"))


# Set and Merge -------------------------------------------------------
class SetNode(Settings):
    fields: dict[str, str] = Field(..., min_length=1, description="Fields of the row to set, each from a JMESPath")

    @field_validator("fields")
    @classmethod
    def _not_the_workflows(cls, value: dict[str, str]) -> dict[str, str]:
        own = [name for name in value if name in ("_row", "_error")]
        if own:
            raise ValueError(f"{', '.join(own)}: the workflow's own, which keeps a row's place and its error")
        return value


@on_thread
def _set(step: Step, items: list[Row]) -> Outputs:
    def way(row: Row) -> str:
        # On a copy, each field reading those set before it, so a row that fails goes to error as it came.
        changed = dict(row)
        for name, expression in step.settings.fields.items():
            changed[name] = search(expression, changed)
        row.update(changed)
        return "out"
    return _routed(step, items, way)


class MergeNode(Settings):
    pass


async def _merge(step: Step, items: list[Row]) -> Outputs:
    merged: dict[Any, Row] = {}
    for row in items:
        merged.setdefault(row["_row"], {}).update(row)
    return {"out": list(merged.values())}


# SQL -----------------------------------------------------------------
class SqlNode(Settings):
    workspace: str = Field(..., min_length=1, description="The workspace whose tables the SQL reads, by their names")
    query: str = Field(..., min_length=1, max_length=20_000, json_schema_extra={"contentMediaType": "application/sql"},
                       description="One SELECT over rows (the rows that reach this node, each field a column, a nested "
                                   "one JSON) and the workspace's tables. The rows it gives go on, in place of those; a "
                                   "row keeps its place (for a Merge, an invoke) by keeping _row")


async def _check_sql(step: Step) -> None:
    await _workspace_there(step)
    try:
        step.runner.tables.check_sql(step.settings.query)
    except Refused as e:
        raise Refused(f"Node {step.id!r}: {e}") from None


async def _sql(step: Step, items: list[Row]) -> Outputs:
    if not items:
        return {"out": []}
    s = step.settings
    try:
        rows, more = await step.runner.tables.timed_read_over(s.workspace, items, s.query, SQL_ROWS, SQL_TIME_MS)
    except (Refused, NotFound, Unavailable) as e:
        raise NodeFailed(step.id, str(e)) from None
    if more:
        raise NodeFailed(step.id, f"The SQL gave more than {SQL_ROWS} rows for {len(items)}")
    for i, row in enumerate(rows):
        if row.get("_row") is None:  # a row it made: one of its own
            row["_row"] = f"{step.id}#{i}"
    return {"out": rows}


# Script --------------------------------------------------------------
# How a Script's results go on: map, one per row; page, rows in place of the page's.
ScriptMode = Literal["map", "page"]


class ScriptNode(Settings):
    code: str = Field(..., min_length=1, max_length=100_000, json_schema_extra={"contentMediaType": "text/x-python"},
                      description="Python that defines run(rows), a plain def, or run(rows, params) to get the node's "
                                  "params too (only a parameter named params gets them): it gets the page's rows, a "
                                  "list of objects, and gives a list (or a polars DataFrame). It runs sandboxed: no "
                                  "network, no files but its process's folder, which the run's other Script nodes of "
                                  "its environment share; it imports what its environment holds. It may call "
                                  "ask(task, model, inputs) for one of the node's models")
    mode: ScriptMode = Field("map", description="map: run gives one result per row, in order, put under "
                                                            "the node's id, or {\"_error\": why} (that key alone) for a "
                                                            "row it could not do; page: the rows it gives go on in place "
                                                            "of those (a row keeps its place, for a Merge or an invoke, "
                                                            "by keeping _row), and one with _error saying why goes to "
                                                            "the error output. An _error null or empty is no error")
    params: dict[str, Any] = Field(default_factory=dict, description="A JSON object run gets as params with each page")
    fields: list[str] = Field(default_factory=list, description="The fields of the row the code gets; none: every "
                                                                "field not starting with _")
    env: str = Field("scripts", pattern=r"^[a-z0-9-]{1,64}$",
                     description="The job environment it runs in, whose packages it may import: requirements-<env>.txt, "
                                 "installed by the setup-env job")
    timeout_s: float = Field(60, gt=0, le=3600, description="Seconds loading its code (and starting its process, "
                                                            "for the node whose first page does) and each page may "
                                                            "take, but for the time its asks wait for the models; "
                                                            "past them its process is stopped and the run fails")
    models: list[str] = Field(default_factory=list, description="The models ask() may name; none: the code asks no "
                                                                 "model")


class Ask(NoExtra):
    """An ask() of a Script's code (workflows/script_harness.py): each of ``inputs`` to ``model`` for ``task``."""

    task: str
    model: str
    inputs: list[Any]


# The inputs a Script's asks may send for each row of a page (an ask counts one at least), and the bytes of a page's
# asks in all: parsing JSON holds the GIL, even on a thread, about half a second for 16 MB of small values.
ASK_PER_ROW = 4
ASK_BYTES = 16 * 1024 * 1024


def _ask_of(line: bytes) -> Ask:
    """An ask() line of a Script's code as its Ask; Refused when it is not one."""
    try:
        message = json.loads(line)["ask"]
    except RecursionError:
        raise Refused("it is nested too deep to read") from None
    # Before pydantic, which would name each unknown key, at length.
    if not isinstance(message, dict) or not message.keys() <= Ask.model_fields.keys():
        raise Refused(f"an ask has {', '.join(Ask.model_fields)} only")
    return Ask.model_validate(message)


def _said(result: dict[str, Any]) -> bool:
    """A Script's result or row says it could not be done: its _error is there, and neither null nor empty (a
    DataFrame's column of them, a field passed through)."""
    return result.get("_error") not in (None, "")


def check_code(code: str, whose: str) -> None:
    """Refused, saying ``whose`` code it is, for a Script's code that does not parse or defines no plain def run."""
    try:
        tree = ast.parse(code)
    except SyntaxError as e:
        raise Refused(f"{whose}: line {e.lineno}: {e.msg}") from None
    runs = [n for n in tree.body if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef) and n.name == "run"]
    if not runs:
        raise Refused(f"{whose}: the code defines no run(rows)")
    if isinstance(runs[-1], ast.AsyncFunctionDef):
        raise Refused(f"{whose}: run is an async def: it must be a plain def, called with each page")


async def _check_script(step: Step) -> None:
    s, host = step.settings, step.runner.scripts
    host.allowed()
    # Each environment holds a process for the whole run: past those that may run at once, the run could never start.
    envs = len({step.graph.settings[id].env for id, node in step.graph.nodes.items() if node.type == "script"})
    if envs > host.processes:
        raise Refused(f"The workflow's Script nodes run in {envs} environments, but {host.processes} scripts run at "
                      "once (SCRIPT_PROCESSES), and each environment holds one for the whole run")
    check_code(s.code, f"Node {step.id!r}")
    for model in s.models:
        step.runner.manager.check_allowed(model)
    host.check(s.env)


async def _script(step: Step, items: list[Row]) -> Outputs:
    if not items:
        return {"out": []}
    s, host = step.settings, step.runner.scripts
    keep = s.mode == "page"
    sent = [{**({f: row.get(f) for f in s.fields} if s.fields else fields_of(row)),
             **({"_row": row["_row"]} if keep else {})} for row in items]
    harness = await step.scope.keep(s.env, lambda: host.start(s.env, s.timeout_s))
    await harness.load(step.id, s.code, s.timeout_s)
    asked, read = 0, 0
    most = ASK_PER_ROW * len(items)
    full = f"a page's asks send at most {ASK_PER_ROW} inputs a row ({most} here), an ask one at least"

    async def answer(line: bytes) -> list[Any]:
        """Each input's result, or {"error": why}; Refused, which the code raises, for an ask the node does not
        allow. Every ask counts, a refused or empty one too, so a page's asks end."""
        nonlocal asked, read
        asked += 1
        if asked > most:
            raise Refused(full)
        if read + len(line) > ASK_BYTES:
            raise Refused(f"a page's asks may be {ASK_BYTES} bytes in all, and this one is {len(line)} bytes")
        read += len(line)
        ask = await asyncio.to_thread(_ask_of, line)
        if ask.model not in s.models:
            raise Refused(f"{ask.model!r} is not one of the node's models ({', '.join(s.models) or 'none'})")
        asked += max(len(ask.inputs), 1) - 1
        if asked > most:
            raise Refused(full)
        width = step.runner.manager.width(ask.model, ask.task)
        asking = [{"input": input} for input in ask.inputs]
        await each(step, asking, lambda row: _inferred(step, ask.model, ask.task, row["input"], width))
        # A failed row keeps its input, under a key the node's id may be.
        return [{"error": row["_error"]["message"]} if "_error" in row else row[step.id] for row in asking]

    out = await harness.page(step.id, sent, s.params, s.timeout_s, answer)
    if s.mode == "map":
        if not isinstance(out, list) or len(out) != len(items):
            given = f"{len(out)} results" if isinstance(out, list) else type(out).__name__
            raise NodeFailed(step.id, f"run gave {given} for {len(items)} rows: in map mode it gives one result per "
                                      "row, in order")
        errors = [isinstance(result, dict) and result.keys() == {"_error"} and _said(result) for result in out]
        for row, result, error in zip(items, out, errors):
            if error:
                row["_error"] = result["_error"]
            else:
                row[step.id] = result
        rows = items
    else:
        if not isinstance(out, list) or not all(isinstance(row, dict) for row in out):
            raise NodeFailed(step.id, "run gave something other than a list of rows (objects): in page mode its rows "
                                      "go on")
        errors = [_said(row) for row in out]
        for i, row in enumerate(out):
            if row.get("_row") is None:  # a row it made: one of its own
                row["_row"] = f"{step.id}#{i}"
        rows = out
    for row in (row for row, error in zip(rows, errors) if error):
        row["_error"] = {"node": step.id, "message": str(row["_error"])[:ERROR_CHARS]}
    return {"out": [r for r, e in zip(rows, errors) if not e], "error": [r for r, e in zip(rows, errors) if e]}


# Custom --------------------------------------------------------------
# A custom node's name (workflows/custom.py): lower case letters, digits and _.
CUSTOM_NAME = r"^[a-z][a-z0-9_]{0,63}$"


class CustomNodeSettings(Settings):
    node: str = Field(..., pattern=CUSTOM_NAME, description="The custom node's name")
    params: dict[str, Any] = Field(default_factory=dict, description="As the custom node's params schema says")


async def _unresolved(step: Step, items: list[Row]) -> Outputs:
    # The runner makes each custom node the Script it stands for before it builds the graph (workflows/custom.py).
    raise NodeFailed(step.id, "a custom node runs as the Script node it stands for")


# Table write ---------------------------------------------------------
class TableWrite(Settings):
    workspace: str = Field(..., min_length=1, description="The workspace the table is in")
    table: str = Field(..., min_length=1, description="The table the rows are written to, each merged into the row of "
                                                      "its id (the fields written set, its others kept) or added")
    id: str = Field("id", min_length=1, max_length=2000, description="The row's id, from a JMESPath on the row")
    fields: dict[str, str] = Field(default_factory=dict, description="The fields to write, each from a JMESPath; none: "
                                                                     "every field of the row not starting with _, "
                                                                     "refused where a File node's rows reach it still "
                                                                     "holding the file's content")
    stamp: bool = Field(True, description="Each row a run writes says which run wrote it, in _run: the run keeps the "
                                          "spec it ran and its models' revisions (GET /workflows/runs/{run}). Off for "
                                          "a strict table that does not declare _run")


async def _write(step: Step, items: list[Row]) -> Outputs:
    """The page's rows written, on to the out output, but those the table refuses (a unique value taken, a field of
    another type), which go to the error output as a row a node could not do does. What is not a row's (the table
    dropped, a workspace the service keeps) fails the node."""
    s = step.settings
    docs, failed = await asyncio.to_thread(_docs, step, items)
    refused: list[tuple[int, str]] = []
    if docs and (step.write or not step.client):
        try:
            # Merged, not replaced: a run has the rows without their vectors, and writes only the fields it says. A dry
            # run only checks them against the table's schema; an invoke writes nothing and checks nothing.
            refused = await step.runner.tables.put_fitting(s.workspace, s.table, [doc for _, doc in docs], merge=True,
                                                           dry=not step.write)
        except (ValueError, NotFound, Forbidden) as e:
            raise NodeFailed(step.id, described(e)) from e
    for i, why in refused:
        row = docs[i][0]
        row["_error"] = {"node": step.id, "message": why[:ERROR_CHARS]}
        failed.append(row)
    # Rows, not writes: a row that came two ways is merged into one.
    gone = {i for i, _ in refused}
    step.stats["written"] = len({doc["id"] for i, (_, doc) in enumerate(docs) if i not in gone})
    return {"out": [row for i, (row, _) in enumerate(docs) if i not in gone], "error": failed}


async def _check_write(step: Step) -> None:
    """Refused for a write the table store would refuse whole, or fields a strict table does not declare (a run's
    stamp, _run, among them)."""
    s = step.settings
    await _check_table(step, [*s.fields, *(["_run"] if s.stamp else [])])


async def _check_table(step: Step, fields: Sequence[str] = ()) -> None:
    """Refused for a write (or a delete) of rows the table store would refuse whole: a bad name, a workspace the
    service keeps, a kept table or a bucket, or ``fields`` a strict table does not declare. A table not there yet
    passes: the first write makes it, and a delete from it deletes nothing."""
    s = step.settings
    await _workspace_there(step)
    try:
        await step.runner.tables.check_writable(s.workspace, s.table, fields=fields)
    except (Refused, Forbidden) as e:
        raise Refused(f"Node {step.id!r}: {e}") from None


def _id_of(step: Step, row: Row) -> str | None:
    """The row's id by the node's ``id`` JMESPath; None, with ``_error`` saying so, for a row that has none."""
    row_id = search(step.settings.id, row)
    if row_id is None or row_id == "":
        row["_error"] = {"node": step.id, "message": f"{step.settings.id} is empty on this row: it is the row's id"}
        return None
    return str(row_id)


def _docs(step: Step, items: list[Row]) -> tuple[list[tuple[Row, Row]], list[Row]]:
    """The rows a Table write writes, each with what it writes of it, and those it cannot: with no id, or another
    item of a Split or an Explode by the id of one before it in the page, which it would be written over (items
    written by their row's id, or another they share, not their own). Rows of one id otherwise are merged, as two ways
    of one row, or many rows kept as one, are meant to be."""
    s = step.settings
    makers = _makers(step)
    docs: list[tuple[Row, Row]] = []
    failed: list[Row] = []
    # The first item of each Split or Explode written under each id.
    first: dict[tuple[str, str], Any] = {}
    for row in items:
        row_id = _id_of(step, row)
        if row_id is None:
            failed.append(row)
            continue
        made = {id: row[id].get("id") for id in makers if isinstance(row.get(id), dict)}
        maker = next((id for id, item in made.items() if first.get((row_id, id), item) != item), None)
        if maker is not None:
            row["_error"] = {"node": step.id, "message": f"another item of {maker!r} has the id {row_id!r}: write the "
                                                         f"items by their own ({maker}.id)"}
            failed.append(row)
            continue
        for id, item in made.items():
            first.setdefault((row_id, id), item)
        doc = {name: search(path, row) for name, path in s.fields.items()} if s.fields else fields_of(row)
        if s.stamp and step.run:
            doc["_run"] = step.run
        docs.append((row, {**doc, "id": row_id}))
    return docs, failed


# Table delete --------------------------------------------------------
class TableDelete(Settings):
    workspace: str = Field(..., min_length=1, description="The workspace the table is in")
    table: str = Field(..., min_length=1, description="The table the rows are deleted from")
    id: str = Field("id", min_length=1, max_length=2000, description="The id of the row to delete, from a JMESPath "
                                                                     "on the row")


async def _delete(step: Step, items: list[Row]) -> Outputs:
    """The rows of the page's ids deleted from the table, in one call. Each row goes on to the out output, whether its
    row was deleted or was not there (the table holds none of its id either way), but one with no id, which goes to
    the error output; ``deleted`` counts the rows there were. A dry run and an invoke delete nothing. A delete the
    table refuses (rows of another table that refer to one, a ref's restrict) fails the node, deleting none of the
    page's."""
    s = step.settings
    ids = await asyncio.to_thread(lambda: [_id_of(step, row) for row in items])
    if step.write and any(ids):
        try:
            step.stats["deleted"] = await step.runner.tables.delete(s.workspace, s.table,
                                                                    list(dict.fromkeys(i for i in ids if i)))
        except (ValueError, NotFound, Forbidden) as e:
            raise NodeFailed(step.id, described(e)) from e
    return {"out": [row for row, i in zip(items, ids) if i], "error": [row for row, i in zip(items, ids) if not i]}


async def _check_delete(step: Step) -> None:
    """Refused for a delete the table store would refuse whole, or one that reaches the table read by the refs of the
    workspace: rows of it that refer to a row deleted are unset (a new write number, so read again or passed) or
    deleted in turn (gone from a page cut short). A delete from the table read itself goes last in its page (spec.py),
    so only an unset of its own rows is refused there."""
    s, read = step.settings, step.graph.settings[step.graph.source]
    await _check_table(step)
    if s.workspace != read.workspace:
        return
    deleted, changed = await step.runner.tables.reached_by_delete(s.workspace, s.table)
    how = "unset" if read.table in changed else "cascade" if read.table in deleted - {s.table} else None
    if how is not None:
        does = "changes" if how == "unset" else "deletes"
        raise Refused(f"Node {step.id!r}: a delete from {s.table} {does} rows of {read.table}, the table read, by a "
                      f"ref that is on_delete {how}, while the run reads them: delete from it in a workflow that "
                      f"reads another table")


# Notify --------------------------------------------------------------
# The event each row through a Notify node is, which the runner declares to the webhooks (tasks/webhooks.py); the most
# messages a node sends in a run, since more is a graph letting through rows it was not meant to, not an alert; and the
# most characters a message's fields may have as JSON (a delivery keeps its body in the task table until it goes).
NOTIFY_EVENT = "workflow.row"
NOTIFY_ROWS = 1000
NOTIFY_BYTES = 64 * 1024
# A field's name as a body template's placeholder reads it ({data.fields.<name>}, tasks/webhooks.py's PLACEHOLDER).
_FIELD_NAME = r"^[A-Za-z0-9_-]{1,64}$"


class NotifyNode(Settings):
    fields: dict[Annotated[str, Field(pattern=_FIELD_NAME)], str] = Field(
        ..., min_length=1, description="What each message tells of its row, each field from a JMESPath: an endpoint's "
                                       "body template reads them as {data.fields.<name>}")
    endpoints: list[str] = Field(default_factory=list, max_length=16,
                                 description="The saved webhook endpoints told, each of which must hear workflow.row; "
                                             "none: every one that does, and WEBHOOK_URLS")
    key: str | None = Field(None, min_length=1, max_length=2000,
                            description="What makes a message one, from a JMESPath: a key told once is not told "
                                        "again. None: the row as the table read holds it, its id and its write "
                                        "number, so an edited row is told again; needed after a SQL or a page-mode "
                                        "Script node, whose rows that keep no _row have only their place in the page")


def check_row_key(step: Step, key: str | None) -> None:
    """Refused for a node that tells a row apart by its key (``_row``: ``key`` None) when a SQL or a page-mode Script
    node is on a way to it: the rows such a node makes, unless they keep a row's _row, are keyed by their place in
    the page, the same on every page."""
    graph = step.graph
    makers = [id for id in graph.before(step.id) if graph.nodes[id].type == "sql"
              or getattr(graph.settings[id], "mode", None) == "page"]
    if key is None and makers:
        raise Refused(f"Node {step.id!r}: {makers[0]!r} is on a way to it and may make rows, whose _row is only their "
                      f"place in the page, the same on every page: give key, a JMESPath on what makes a row one "
                      f"(_row, when its rows keep it)")


@dataclass
class Held:
    """A Notify node's messages for a page, sent once the page is done: the data of each and its id."""

    node: str
    endpoints: list[str]
    data: list[dict[str, Any]] = field(default_factory=list)
    ids: list[str] = field(default_factory=list)


async def _check_notify(step: Step) -> None:
    """Refused for an endpoint that is not saved, or does not hear the node's event, or no key after a node that
    makes rows (``check_row_key``)."""
    check_row_key(step, step.settings.key)
    for name in step.settings.endpoints:
        try:
            endpoint = await step.runner.webhooks.get_endpoint(name)
        except NotFound:
            raise NotFound(f"Node {step.id!r}: no webhook endpoint named {name!r}") from None
        if endpoint["events"] and NOTIFY_EVENT not in endpoint["events"]:
            raise Refused(f"Node {step.id!r}: the endpoint {name!r} does not hear {NOTIFY_EVENT}: add it to its events")


def _messages(step: Step, items: list[Row]) -> tuple[Outputs, Held]:
    """Each row's message, and the rows by output: a row its JMESPaths fail on, with no key, or whose fields are
    more than NOTIFY_BYTES as JSON, goes to error. One message per version of a row: its id is made from the
    workflow, the node and the row's key with its write number (``_seq``, which the run reads with it), or the
    ``key`` alone, so a page done again, a retry, or a later run that reads the row unchanged sends the same id,
    which a receiver drops; an edited row is a new message."""
    s = step.settings
    held = Held(step.id, s.endpoints)

    def way(row: Row) -> str:
        key = [search(s.key, row)] if s.key else [row.get("_row"), row.get("_seq")]
        if key[0] is None or key[0] == "":
            raise RowFailed(f"{s.key or '_row'} is empty on this row: it is what makes its message one")
        fields = {name: search(path, row) for name, path in s.fields.items()}
        size = len(json.dumps(fields, default=str))
        if size > NOTIFY_BYTES:
            raise RowFailed(f"Its fields are {size} characters as JSON, more than {NOTIFY_BYTES}")
        made = json.dumps([step.scope.workflow, step.id, *key], default=str)
        held.data.append({"workflow": step.graph.spec.name, "run": step.run, "node": step.id, "fields": fields})
        held.ids.append(f"msg_{hashlib.sha256(made.encode()).hexdigest()[:32]}")
        return "out"

    return _routed(step, items, way), held


async def _notify(step: Step, items: list[Row]) -> Outputs:
    """Each row a workflow.row event to the webhook endpoints, held until the page is done (``send_held``), then
    queued: the endpoints sign and retry their deliveries by their own rules, and the rows go on to out meanwhile.
    Only a run sends: a dry run and an invoke tell no one. A page that would take the run past NOTIFY_ROWS messages
    queued fails the node, sending none of its own."""
    outputs, held = await asyncio.to_thread(_messages, step, items)
    sent = step.before.get("sent", 0)
    if step.write and sent + len(held.data) > NOTIFY_ROWS:
        raise NodeFailed(step.id, f"it sent {sent} messages and this page brings {len(held.data)}, and it sends at "
                                  f"most {NOTIFY_ROWS} a run: let fewer rows through")
    if step.write and held.data:
        step.outbox.append(held)
    return outputs


async def send_held(webhooks: Any, outbox: list[Held]) -> dict[str, int]:
    """A page's messages queued, at low priority, so an alert does not wait behind them; by node, the messages queued
    (none when nobody hears the event). NodeFailed, before any goes, for a node none of whose endpoints hears its
    event any more (deleted, or changed since the run began)."""
    for held in outbox:
        if held.endpoints and not await webhooks.hears(NOTIFY_EVENT, only=held.endpoints):
            raise NodeFailed(held.node, f"none of its endpoints ({', '.join(held.endpoints)}) hears {NOTIFY_EVENT} "
                                        f"any more")
    sent: dict[str, int] = {}
    for held in outbox:
        queued = await webhooks.send_each(NOTIFY_EVENT, held.data, only=held.endpoints or None, ids=held.ids,
                                          priority="low")
        sent[held.node] = sent.get(held.node, 0) + (len(held.data) if queued else 0)
    return sent


# Dataset add ---------------------------------------------------------
# The most an example's input and suggestion may take, as JSON: a dataset holds texts to label, not files.
EXAMPLE_BYTES = 64 * 1024

class DatasetAdd(Settings):
    dataset: str = Field(..., min_length=1, description="The eval dataset the rows are added to, by its name")
    input: dict[str, str] = Field(..., min_length=1, description="The example's input, each of the task's inputs from "
                                                                 "a JMESPath on the row (text: body)")
    reference: str | None = Field(None, min_length=1, max_length=2000,
                                  description="Its expected answer (a label), from a JMESPath; none, or null on the "
                                              "row: an example to label")
    suggestion: str | None = Field(None, min_length=1, description="A Task node on a way to it, by its id: what it "
                                                                   "answered for the row is the example's suggestion, "
                                                                   "which the Label tab offers, the least confident "
                                                                   "first")
    task: str | None = Field(None, min_length=1, description="The example's task, as GET /tasks lists it (a "
                                                             "token-classification one is labeled by marking its text)")
    key: str | None = Field(None, min_length=1, max_length=2000,
                            description="The row's key, from a JMESPath: a key added once is not added again (by a "
                                        "page done again, a later run). None: _row, the row's id in the table read, "
                                        "an item's own; needed after a SQL or a page-mode Script node, whose rows "
                                        "that keep no _row have only their place in the page")


async def _check_dataset(step: Step) -> None:
    """Refused for a dataset that is not there, a task the service does not know, or inputs the task does not take
    or lacks."""
    s = step.settings
    try:
        await step.runner.find_dataset(s.dataset)
    except NotFound as e:
        raise NotFound(f"Node {step.id!r}: {e}") from None
    graph = step.graph
    if s.suggestion is not None and (s.suggestion not in graph.before(step.id)
                                     or graph.nodes[s.suggestion].type != "task"):
        raise Refused(f"Node {step.id!r}: {s.suggestion!r} is no Task node on a way to it, whose answers it suggests")
    makers = [id for id in graph.before(step.id) if graph.nodes[id].type == "sql"
              or (graph.nodes[id].type == "script" and graph.settings[id].mode == "page")]
    if s.key is None and makers:
        raise Refused(f"Node {step.id!r}: {makers[0]!r} is on a way to it and may make rows, whose _row is only their "
                      f"place in the page, the same on every page: give key, a JMESPath on what makes a row one "
                      f"(_row, when its rows keep it)")
    if s.task is None:
        return
    if s.task not in set(await asyncio.to_thread(registry.known_tasks)) | set(contracts.defined()):
        raise Refused(f"Node {step.id!r}: no task {s.task!r} (GET /tasks lists them)")
    contract = contracts.get(s.task)
    if contract is not None:
        fields = contract.input.model_fields
        unknown = sorted(set(s.input) - set(fields))
        missing = [name for name, f in fields.items() if f.is_required() and name not in s.input]
        if unknown or missing:
            raise Refused(f"Node {step.id!r}: {s.task} " + (f"takes no {', '.join(unknown)}" if unknown else
                                                            f"needs {', '.join(missing)} in input"))


async def _add(step: Step, items: list[Row]) -> Outputs:
    """Each row an example of the dataset, in one call for the page; the rows go on to out, one its expressions fail
    on to error, and one with no key, a required input null, or more than EXAMPLE_BYTES of input and suggestion. An example's id is made from the workflow (its id, not its name), the table read,
    the node, the dataset and the row's key, and an example already there is not added again: so a page done again
    after a restart adds none twice, and neither does a later run that reads the row again. Only a run adds: a dry
    run and an invoke add nothing."""
    s = step.settings
    examples: list[dict[str, Any]] = []
    # The inputs a row must have: the task's required ones, or with no task (or one without a contract) every one.
    contract = contracts.get(s.task) if s.task else None
    required = [name for name, f in contract.input.model_fields.items() if f.is_required()] if contract else list(s.input)

    def way(row: Row) -> str:
        key = search(s.key, row) if s.key else row["_row"]
        example = {"key": key, "input": {name: search(path, row) for name, path in s.input.items()},
                   "reference": search(s.reference, row) if s.reference else None,
                   "source_output": row.get(s.suggestion) if s.suggestion else None, "task": s.task}
        if example["source_output"] is not None:
            example["source_model_id"] = step.graph.settings[s.suggestion].model
        size = len(json.dumps([example["input"], example["source_output"]], default=str).encode())
        missing = [name for name in required if example["input"].get(name) is None]
        if key is None or key == "":
            why = f"{s.key or '_row'} is empty on this row: it is what makes its example one"
        elif missing:
            why = f"{', '.join(missing)} is null on this row: its example needs it"
        elif size > EXAMPLE_BYTES:
            why = f"its input and suggestion take {size // 1024} KiB, more than {EXAMPLE_BYTES // 1024} KiB"
        else:
            examples.append(example)
            return "out"
        row["_error"] = {"node": step.id, "message": why}
        return "error"

    outputs = await asyncio.to_thread(_routed, step, items, way)
    if step.write and examples:
        try:
            # Looked up once a run: a dataset deleted meanwhile fails the add.
            dataset = (await step.scope.keep(f"dataset:{step.id}", lambda: step.runner.find_dataset(s.dataset)))["id"]
            source = step.graph.settings[step.graph.source]
            for example in examples:
                key = json.dumps([step.scope.workflow, source.workspace, source.table, step.id, dataset,
                                  example.pop("key")], default=str)
                example["id"] = hashlib.sha256(key.encode()).hexdigest()[:32]
            step.stats["written"] = await step.runner.add_examples(dataset, examples)
        except NotFound as e:
            raise NodeFailed(step.id, described(e)) from e
    return outputs


NODE_TYPES: dict[str, NodeType] = {t.type: t for t in (
    NodeType(type="table.read", label="Table read", settings=TableRead, run=_read, check=_check_read, source=True,
             description="The rows of a table, a page at a time"),
    NodeType(type="task", label="Task", settings=TaskNode, run=_task, check=_check_task, result=True, gives=_task_gives,
             fixed_gives=False, outputs=lambda s: ["out", "error"], expressions=lambda s: list(s.inputs.values()),
             description="A model task on each row; its result goes under the node's id"),
    NodeType(type="enrich", label="Enrich", settings=EnrichNode, run=_enrich, check=_check_enrich, result=True,
             outputs=lambda s: ["out", "error"], expressions=lambda s: [s.value],
             description="Look a value of the row up with the enrichers; what they found goes under the node's id"),
    NodeType(type="file", label="File", settings=FileNode, run=_file, check=_check_file, result=True,
             gives=lambda s: ["content", "name", "content_type", "size"], outputs=lambda s: ["out", "error"],
             expressions=lambda s: [s.file],
             description="Read the bucket file the row names; its content goes under the node's id"),
    NodeType(type="split", label="Split", settings=SplitNode, run=_split, result=True,
             gives=lambda s: ["id", "parent", "index", "of", "start", "text"], outputs=lambda s: ["out", "error"],
             expressions=lambda s: [s.text],
             description="Cut a text into chunks, each a row of its own: the row's fields but that text, and under "
                         "the node's id the chunk's id, its row's key (parent), index, how many chunks the text gave "
                         "(of), start and text; a Table write by its id writes a text split again in place"),
    NodeType(type="explode", label="Explode", settings=ExplodeNode, run=_explode, result=True,
             gives=lambda s: ["id", "parent", "item", "index", "of"], outputs=lambda s: ["out", "error"],
             expressions=lambda s: [s.list],
             description="Make each item of a list a row of its own: the row's fields but that list, and under the "
                         "node's id the item's id, its row's key (parent), the item, its index and how many the list "
                         "held (of); a Gather puts them back"),
    NodeType(type="gather", label="Gather", settings=GatherNode, run=_gather, check=_check_gather, result=True,
             gives=lambda s: ["items", "got", "of"], outputs=lambda s: ["out", "error"],
             expressions=lambda s: list(s.fields.values()),
             description="Put an Explode's items back into one row each list was of: its first item's fields but "
                         "the Explode's result, and under the node's id each item's fields in order, how many came "
                         "(got) and how many the list held (of); a list none of whose items came gives no row"),
    NodeType(type="search", label="Search", settings=SearchNode, run=_nearest, check=_check_search, result=True,
             gives=lambda s: ["results"], outputs=lambda s: ["out", "error"],
             expressions=lambda s: [s.text, *s.filters.values()],
             description="Find the rows of a table nearest the row's text, by the table's vector field: under the "
                         "node's id its results, each the row found and its distance (and score), nearest first"),
    NodeType(type="if", label="IF", settings=IfNode, run=_if, outputs=lambda s: ["true", "false", "error"],
             expressions=lambda s: [s.condition],
             description="Rows the condition holds for go one way, the rest the other; a row it fails on (length() of "
                         "a null) goes to its error output"),
    NodeType(type="switch", label="Switch", settings=SwitchNode, run=_switch, outputs=_switch_outputs,
             fixed_outputs=False, expressions=lambda s: list(s.cases),
             description="Each row takes the first case that holds, else default; a row a case fails on goes to its "
                         "error output"),
    NodeType(type="set", label="Set", settings=SetNode, run=_set, outputs=lambda s: ["out", "error"],
             expressions=lambda s: list(s.fields.values()),
             description="Set fields of the row; a row a field's JMESPath fails on goes to its error output"),
    NodeType(type="merge", label="Merge", settings=MergeNode, run=_merge,
             description="Put back together the rows of one source row that took different ways"),
    NodeType(type="sql", label="SQL", settings=SqlNode, run=_sql, check=_check_sql,
             description="A SELECT over the rows and the workspace's tables: filter, join, reshape, count"),
    NodeType(type="script", label="Script", settings=ScriptNode, run=_script, check=_check_script, result=True,
             outputs=lambda s: ["out", "error"],
             description="Python on each page of rows, sandboxed: a result per row under the node's id, or rows in "
                         "place of the page's; a row it could not do goes to its error output. The Script nodes of a "
                         "run that share an environment share its process"),
    NodeType(type="custom", label="Custom", settings=CustomNodeSettings, run=_unresolved, result=True,
             outputs=lambda s: ["out", "error"],
             description="A custom node saved from /admin: the Script node it stands for, given its params"),
    NodeType(type="table.write", label="Table write", settings=TableWrite, run=_write, check=_check_write,
             outputs=lambda s: ["out", "error"], expressions=lambda s: [s.id, *s.fields.values()],
             description="Write the rows to a table; the rows written go on, a row it cannot (no id, a value the "
                         "table refuses) to its error output"),
    NodeType(type="table.delete", label="Table delete", settings=TableDelete, run=_delete, check=_check_delete,
             outputs=lambda s: ["out", "error"], expressions=lambda s: [s.id],
             description="Delete from a table the row of each row's id; the rows go on, a row with no id to its error "
                         "output. After a Table write's out, it moves the rows written out of the table read"),
    NodeType(type="notify", label="Notify", settings=NotifyNode, run=_notify, check=_check_notify,
             outputs=lambda s: ["out", "error"], expressions=lambda s: [*s.fields.values(), *([s.key] if s.key else [])],
             description="Send the fields of each new or changed row, once, to the saved webhook endpoints that hear "
                         "workflow.row (Slack, a SOC) when the page is done, on a run only; the rows go on. At most "
                         f"{NOTIFY_ROWS} a run"),
    NodeType(type="dataset.add", label="Dataset add", settings=DatasetAdd, run=_add, check=_check_dataset,
             outputs=lambda s: ["out", "error"],
             expressions=lambda s: [*s.input.values(), *(e for e in (s.reference, s.key) if e)],
             description="Add each row to an eval dataset as an example (its input, maybe its reference and a "
                         "model's answer to suggest), to label and train on; on a run only, once a row; the rows go on"),
)}


def node_types(custom: Sequence[dict[str, Any]] = ()) -> list[dict[str, Any]]:
    """The palette: each node type with its settings' JSON Schema and, where they are fixed, its outputs and its
    result's fields, keyed by its type; then each of the ``custom`` nodes saved, keyed ``custom:<name>``, whose
    settings name it and take the params its schema says (its $defs at the settings' root, where its refs point)."""
    built_in = [{"key": t.type, "type": t.type, "label": t.label, "description": t.description, "source": t.source,
                 "result": t.result, "outputs": t.outputs(None) if t.fixed_outputs else None,
                 "gives": t.gives(None) if t.result and t.fixed_gives else None,
                 "settings": t.settings.model_json_schema()} for t in NODE_TYPES.values() if t.type != "custom"]
    t, roots = NODE_TYPES["custom"], ("$defs", "definitions")
    return built_in + [{
        "key": f"custom:{node['name']}", "type": t.type, "label": node["label"] or node["name"],
        "description": node["description"], "source": False, "result": True, "outputs": t.outputs(None), "gives": None,
        "settings": {"type": "object", "required": ["node"], "additionalProperties": False, "properties": {
            "node": {"const": node["name"], "default": node["name"]},
            "params": {k: v for k, v in node["params"].items() if k not in roots}},
            **{k: v for k, v in node["params"].items() if k in roots}},
    } for node in custom]


__all__ = ["CUSTOM_NAME", "NODE_TYPES", "NodeFailed", "NodeType", "RowFailed", "Scope", "ScriptMode", "ScriptNode", "Settings", "Step",
           "send_held", "check_calls", "check_row_key", "check_code", "chunks", "each", "fields_of", "node_types", "reads", "search", "truthy"]
