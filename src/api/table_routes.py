"""
/db: workspaces of tables of JSON rows, in the embedded DuckDB database.
db/tables.py tells the model: workspaces, tables and their schemas, kept tables
and buckets. Its parts tell the fields and tables that do more (refs.py,
vectors.py, graph.py).

Workspaces, tables and their schemas are made and changed with the admin key
(the /admin dashboard's Data section does it), and so are raw queries
(``_query``), which are not confined to their workspace. Rows need a client
key. What the Data section shows beside a page of rows is read with the admin
key too: the names of the rows a ref names (``_names``), how many rows of other
tables name each (``_referrers``), and an edge type's edges, a page at a time.

The service's own workspaces are left out: GET /db lists them only with
``?all=true``, which needs the admin key. A kept table, one a part of the
service keeps (the evidence ledger's ``evidence_`` tables), is named with its
keeper in GET /db's ``kept``. Both are read with the admin key only, and are
read-only here: the table store refuses their writes (403) to all but their
keeper, so the check here is only the key's.

A bucket's rows are read here as any table's, and written only by its file
routes (api/file_routes.py).

A vector field's model embeds a probe text when the field is made, to find its
dimensions, so a model outside ALLOWED_MODELS is refused then (403).

Path segments and query parameters starting with ``_`` belong to the API
(``_count``, ``_bulk``, ``_limit``...), which is why names and ids never start
with one.
"""

import os
import time
import uuid
from typing import Annotated, Any, Literal
from collections.abc import Iterable

from fastapi import APIRouter, Body, Depends, Query, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from core.bodies import NoExtra
from db.tables import (
    BACK_LIMIT, DIRECTIONS, EXPAND_DEPTH, GRAPH_MAX_EDGES, GRAPH_MAX_NODES, MAX_DEPTH, MAX_DIMENSIONS,
    MAX_K, MAX_PROMPT, MAX_SEARCH, ON_DELETE, SIMILARITIES, TYPES, ActionName, ActionSpec,
    Field as SchemaField, TableSchema,
    Filters, QueryText, check_id, decode_cursor, make_schema, sort_keys,
)
from core.config import Config
from core.errors import Refused
from ingest import FORMATS, PARQUET, format_of
from ingest.exports import exported
from tasks.runner import public
from . import audit, deps
from . import responses
from .uploads import said_length, streamed_body


async def admin_for_kept(request: Request) -> None:
    """The service's own workspaces (evals, the playground...) and kept tables (evidence's) hold its data: reading
    them here needs the admin key (so does one the database marks as a store's that this run does not have). The
    table store refuses their writes, which change through their own APIs, so a write with the admin key gets 403
    there. The file routes (api/file_routes.py) take it too, so a bucket's files are under the same rules as its
    rows."""
    workspace = request.path_params.get("workspace")
    tables = request.app.state.tables
    if workspace is None:
        return
    # The table a route reads: its path's (a bucket's, for the file routes), or the graph view's _table.
    named = [request.path_params.get("table"), request.path_params.get("bucket"),
             *request.query_params.getlist("_table")]
    if await tables.owner(workspace) or any(table and tables.keeper(table) for table in named):
        deps.check_admin(request)


# The client key first, so a caller without one never reaches the database. Any key the kept check takes also
# passes CLIENT, so either order gives the same answers: 401 without the admin key, then the store's 403 for a write.
router = APIRouter(prefix="/db", tags=["tables"], dependencies=[*deps.CLIENT, Depends(admin_for_kept)])
# This module's routes that only the admin's key opens.
admin_router = APIRouter(prefix="/db", tags=["tables"], dependencies=deps.ADMIN)

# Rows or ids in one bulk request or transaction.
MAX_BATCH = 1000
MAX_LIMIT = 1000
LIST_PARAMS = {"_limit", "_cursor", "_sort", "_search", "_expand"}
EDGE_LIST_PARAMS = {"_limit", "_cursor", "_sort"}
# The rows a picker of a ref's rows (GET .../_names) offers at most.
PICK_MAX = 100
EDGE_PARAMS = {"_type", "_direction", "_limit", "_cursor"}
TRAVERSE_PARAMS = {"_type", "_direction", "_depth", "_limit"}
GRAPH_PARAMS = {"_table", "_type", "_limit", "_edge_limit"}

Row = dict[str, Any]
RowBody = Body(..., description="A JSON object; ``id`` is a string")
Edge = dict[str, Any]
EDGE_DOC = "``{type, from: 'table/id', to: 'table/id', ...properties}``"


# A workspace's label: free text, trimmed.
Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class CreateWorkspace(NoExtra):
    name: str = Field(..., min_length=1, max_length=48, description="Letters, digits and single underscores")
    label: Label | None = Field(None, description="What it holds, in words: free text, 1 to 200 characters")


class SetLabel(NoExtra):
    label: Label | None = Field(..., description="Free text, 1 to 200 characters; null clears it")


class FieldSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True, protected_namespaces=())

    name: str = Field(..., pattern=r"^[A-Za-z][A-Za-z0-9_]{0,127}$", description="A top-level field")
    type: Literal[TYPES] = Field("any", description="What it holds; object is a JSON object, any is anything, ref the "
                                                    "id of a row of the table ``to``, vector a list of numbers "
                                                    "searched by nearness (one field a table)")
    list: bool = Field(False, description="A list of that type; field=value matches rows whose list holds it")
    required: bool = Field(False, description="Every row has it, not null")
    indexed: bool = Field(False, description="Filters and sorts on it use an index (string, integer, number, boolean)")
    unique: bool = Field(False, description="No two rows with the same value (rows without one are fine); indexed")
    fulltext: bool = Field(False, description="Its words are searchable with _search (a string field, not a list, "
                                              "and not also indexed)")
    # A ref field's: the table whose rows it names, and what deleting one of them does here.
    to: str | None = Field(None, min_length=1, max_length=48,
                              description="A ref field's table, another of the same workspace: every id "
                                          "written must be one of its rows")
    on_delete: Literal[ON_DELETE] | None = Field(
        None, description="A ref field's: what deleting a row it names does to the rows naming it. restrict (the "
                          "default) refuses the delete, unset takes the id out, cascade deletes them too (not for a "
                          "list)")
    # A vector field's options, set when it is made: changing one means removing the field and adding it again.
    dimensions: int | None = Field(None, ge=1, le=MAX_DIMENSIONS,
                                      description="A vector field's numbers; with a model, left out to take the model's")
    similarity: Literal[SIMILARITIES] | None = Field(None, description="A vector field's comparison (COSINE when unset)")
    model: str | None = Field(None, min_length=1, max_length=256,
                                 description="A vector field's embedding model, which embeds ``from`` on every write")
    from_: str | None = Field(None, alias="from", pattern=r"^[A-Za-z][A-Za-z0-9_]{0,127}$",
                                 description="The string field of the table a vector field with a model embeds")
    query_prompt: str | None = Field(
        None, max_length=MAX_PROMPT, description="With a model: the text put before a search's text (\"\" for none); "
                                                 "left out, the model's own prompt named query, and may change")
    document_prompt: str | None = Field(
        None, max_length=MAX_PROMPT, description="With a model: the text put before each row's text (\"\" for none); "
                                                 "left out, the model's own prompt named document")

    def field(self) -> SchemaField:
        return SchemaField(**self.model_dump(by_alias=False))


class SchemaBody(NoExtra):
    fields: list[FieldSpec] = Field(default_factory=list, max_length=256)
    strict: bool = Field(False, description="Refuse fields not declared")

    def schema(self) -> TableSchema:
        return make_schema([f.field() for f in self.fields], self.strict, getattr(self, "graph", False))


class CreateTable(SchemaBody):
    name: str = Field(..., min_length=1, max_length=48, description="Letters, digits and single underscores")
    graph: bool = Field(True, description="A graph table, as tables are unless made with false: its rows can be "
                                          "joined by edges. Set for good when the table is made; a plain table cannot "
                                          "become one")
    bucket: bool = Field(False, description="A bucket of files: a plain table whose fields are fixed (name, size, "
                                            "sha256, content_type, created), a row per file, written only by its "
                                            "file routes (.../_files). Give no fields, and graph unset or false")

    def schema(self) -> TableSchema:
        # A bucket is a plain table: graph counts only when it was given.
        graph = self.graph if not self.bucket or "graph" in self.model_fields_set else False
        return make_schema([f.field() for f in self.fields], self.strict, graph, self.bucket)


class CreateEdgeType(NoExtra):
    name: str = Field(..., min_length=1, max_length=48, description="Letters, digits and single underscores")


class Edges(NoExtra):
    edges: list[Edge] = Field(..., max_length=MAX_BATCH, description=f"Each {EDGE_DOC}")


class GraphQuery(NoExtra):
    query: str = Field(..., min_length=1, max_length=20000,
                       description="One SELECT in DuckDB's SQL, naming the workspace's tables as the API does")
    params: dict[str, Any] = Field(default_factory=dict, description="Values for the query's $name placeholders")
    limit: int = Field(100, ge=1, le=MAX_LIMIT, description="Rows returned at most")


class Ids(NoExtra):
    ids: list[str] = Field(..., max_length=MAX_BATCH)


class Rows(NoExtra):
    rows: list[Row] = Field(..., max_length=MAX_BATCH, description="Each with its id")


class Actions(NoExtra):
    actions: dict[ActionName, ActionSpec] = Field(..., description="Each action by name: letters, digits and single _")


class RunAction(NoExtra):
    params: dict[str, Any] = Field(default_factory=dict, description="The action's parameters by name; one it does "
                                                                     "not declare is refused, defaults fill the rest")


class Transaction(NoExtra):
    puts: dict[str, list[Row]] = Field(default_factory=dict, description="table -> rows to upsert")
    deletes: dict[str, list[str]] = Field(default_factory=dict, description="table -> ids to delete")
    edges: list[Edge] = Field(default_factory=list, description=f"Edges to store, after the puts: each {EDGE_DOC}")
    delete_edges: list[Edge] = Field(default_factory=list,
                                     description="Edges to delete, before the deletes: each ``{type, from, to}``")


# A filter's value in a body, matched as the JSON value it is: a text is that text, though it reads "30" or "null".
FilterValue = str | int | float | bool | None


class VectorQuery(NoExtra):
    vector: list[float] | None = Field(None, min_length=1, max_length=MAX_DIMENSIONS,
                                          description="The vector to find the nearest rows to: as many numbers as the "
                                                      "table's vector field holds")
    text: str | None = Field(None, min_length=1, max_length=Config.MAX_INPUT_CHARS,
                                description="A text to embed with the vector field's model, in place of a vector")
    k: int = Field(10, ge=1, le=MAX_K, description="How many rows, nearest first")
    filters: dict[str, FilterValue] = Field(
        default_factory=dict, max_length=64,
        description="field: value, all of which must hold, each matched as the JSON value it is (the text \"30\" "
                    "is no number, null is a field with no value), of a declared field's type; a list field matches "
                    "when it holds the value")
    q: str | None = Field(None, min_length=1, max_length=MAX_SEARCH,
                             description="Words the full-text fields must hold, as the list's _search")
    hybrid: bool = Field(False, description="Rank by the text's words too: the nearest rows and those the full-text "
                                            "fields hold the text's words best, fused by rank, each with a score")
    rerank: str | None = Field(None, min_length=1, max_length=256,
                                  description="A rerank model that reads the text against four times k rows found, "
                                              "each row's embedded text, and keeps the k it scores best")

    @model_validator(mode="after")
    def _one(self) -> VectorQuery:
        if (self.vector is None) == (self.text is None):
            raise ValueError("give a vector or a text, one of them")
        return self


def _refuse_unknown(keys: Iterable[str], allowed: set) -> None:
    for key in keys:
        if key not in allowed:
            raise Refused(f"Unknown parameter {key!r}; "
                                                        f"this route takes {', '.join(sorted(allowed)) or 'none'}")


def _filters(request: Request, allowed: set) -> Filters:
    """The query's field=value filters, each value the text it is written in (QueryText, which the store reads as the
    field's type); refuses API parameters (``_``) this route does not take."""
    items = request.query_params.multi_items()
    _refuse_unknown([key for key, _ in items if key.startswith("_")], allowed)
    return [(key, QueryText(raw)) for key, raw in items if not key.startswith("_")]


def _offset(cursor: str | None) -> int:
    return 0 if cursor is None else decode_cursor(cursor)


def _uuid7() -> str:
    """A UUIDv7 as 32 hex digits: Python 3.14's, or one made the same way on an older Python (RFC 9562: the time
    in milliseconds, then random bits), where rows made within the same millisecond may sort either way."""
    if hasattr(uuid, "uuid7"):
        return uuid.uuid7().hex
    raw = bytearray((time.time_ns() // 1_000_000).to_bytes(6, "big") + os.urandom(10))
    raw[6] = 0x70 | (raw[6] & 0x0F)  # the version, 7
    raw[8] = 0x80 | (raw[8] & 0x3F)  # the RFC's variant
    return raw.hex()


def _with_id(row: Row, row_id: str) -> Row:
    if "id" in row and row["id"] != row_id:
        raise Refused(f"The row's id {row['id']!r} is not the path's {row_id!r}")
    return {**row, "id": row_id}


# ------------------------------------------------------------- workspaces
@router.get("", **responses.answering(responses.Workspaces))
async def list_workspaces(
    store: deps.Tables, request: Request,
    everything: bool = Query(False, alias="all", description="Add the service's own data (evals, tasks, enrichers, "
                                                              "the playground): needs the admin key"),
    limit: int = Query(MAX_LIMIT, alias="_limit", ge=1, le=MAX_LIMIT, description="Workspaces per page"),
    cursor: str | None = Query(None, alias="_cursor", description="The previous page's 'next'"),
):
    """A page of the workspaces, by name, each with its label and its tables and edge types by name: a table's
    kind (``graph``, ``bucket``, its ``vector`` field), and ``kept`` naming what keeps a kept table (null for the
    others: one kept is read-only here, and needs the admin key). Their row counts,
    sizes and schemas are GET /db/{workspace}'s, so this list costs the same however many tables there are.
    With ``all``, the service's own come too, each with ``managed`` naming what keeps it (null for a workspace).
    ``next`` is the next page's cursor, absent on the last page."""
    _refuse_unknown(request.query_params, {"all", "_limit", "_cursor"})
    if everything:
        deps.check_admin(request)
    listed, after = await store.listing(managed=everything, offset=_offset(cursor), limit=limit)
    return responses.page("workspaces", listed, after)


@admin_router.post("", **responses.answering(responses.Workspace), status_code=201)
async def create_workspace(store: deps.Tables, body: CreateWorkspace):
    """Create an empty workspace, maybe with a label; its tables appear as clients write to them."""
    await store.create_workspace(body.name, body.label)
    return await store.workspace(body.name)


@router.get("/{workspace}", **responses.answering(responses.Workspace))
async def get_workspace(store: deps.Tables, workspace: str):
    """The workspace's label, its tables and edge types, their row counts and their size on disk
    (``size_bytes``); a kept table names what keeps it as ``kept``."""
    return await store.workspace(workspace)


@admin_router.patch("/{workspace}", **responses.answering(responses.Workspace))
async def set_label(store: deps.Tables, workspace: str, body: SetLabel):
    """Change the workspace's label; null clears it."""
    await store.set_label(workspace, body.label)
    return await store.workspace(workspace)


@admin_router.post("/{workspace}", **responses.answering(responses.TableInfo), status_code=201)
async def create_table(store: deps.Tables, workspace: str, body: CreateTable):
    """Create an empty table with this schema; 409 if it exists. A vector field with a model embeds a probe text
    with it now, which takes its dimensions when they are left out (403 for a model outside ALLOWED_MODELS).
    With ``bucket``, a bucket of files, whose fields are fixed (400 for fields given, or graph true); 409 when the
    folder its files would go to holds files already or is another bucket's on a disk that ignores case."""
    return await store.create_table(workspace, body.name, body.schema())


@admin_router.delete("/{workspace}", status_code=204)
async def drop_workspace(store: deps.Tables, workspace: str):
    """Delete the workspace with all its tables and rows, and its buckets' files. ``default`` always exists: 403
    (drop its tables one by one instead), and 403 too for one that holds kept tables (or edge types named like
    them), naming them and what keeps them; nothing is dropped then."""
    await store.drop_workspace(workspace)
    return Response(status_code=204)


@router.post("/{workspace}/_transaction", status_code=204)
async def transaction(store: deps.Tables, workspace: str, body: Transaction):
    """Upsert ``puts`` and delete ``deletes`` across the workspace's tables: all of it, or none. Vector fields with
    a model are embedded from the rows' texts first, every row's in one batch per model."""
    size = sum(map(len, body.puts.values())) + sum(map(len, body.deletes.values())) + len(body.edges) + len(body.delete_edges)
    if size > MAX_BATCH:
        raise Refused(f"At most {MAX_BATCH} rows, ids and edges in one transaction")
    await store.transaction(workspace, body.puts, body.deletes, body.edges, body.delete_edges)
    return Response(status_code=204)


@admin_router.post("/{workspace}/_query", **responses.answering(responses.RowList))
@audit.reads
async def graph_query(store: deps.Tables, workspace: str, body: GraphQuery):
    """Run one read-only SELECT (DuckDB's SQL) over the workspace's tables and return up to ``limit`` rows.

    Tables are named as the API names them: the workspace is the schema a bare name is read in. Its edges, of every
    type, are rows of its ``_edges`` table (type, from_table, from_id, to_table, to_id, props); a table's rows hold
    their declared fields as columns, the others in ``_rest`` (JSON). Pass values through ``params`` as ``$name``.
    Anything but one SELECT (a WITH ... SELECT among them) is refused, and DuckDB here reads no files.

    Needs the admin key: the workspace is where names resolve, not a boundary. A query can name another schema
    (``evals.datasets``, ``main.tk_audit``), so it can read everything the service stores.
    """
    return {"rows": await store.sql_query(workspace, body.query, body.params, body.limit)}


@router.get("/{workspace}/_graph", **responses.answering(responses.GraphView))
async def graph_view(
    store: deps.Tables, request: Request, workspace: str,
    limit: int = Query(500, alias="_limit", ge=1, le=GRAPH_MAX_NODES, description="Rows at most, shared evenly among the tables"),
    edge_limit: int = Query(5000, alias="_edge_limit", ge=1, le=GRAPH_MAX_EDGES, description="Edges at most"),
):
    """Rows of the workspace's graph tables (the ``_table``s named, repeatable; all of them when none, but kept
    tables, which are drawn when named, with the admin key) and the edges of the ``_type``s named (all when none)
    that join two of them: what a view of the graph draws. Each table
    contributes its first rows by id, the node budget shared evenly. ``nodes`` are ``{table, row}``, ``edges``
    ``{type, from, to, ...properties}``; ``outside`` counts edges that lead from a loaded row to one not loaded,
    and ``more`` says whether either limit cut the result. 404 for an unknown table or edge type, 400 for a table
    that is not a graph table.
    """
    _refuse_unknown(request.query_params, GRAPH_PARAMS)
    tables = request.query_params.getlist("_table")
    types = request.query_params.getlist("_type")
    return await store.graph(workspace, tables, types, limit, edge_limit)


# ------------------------------------------------------------------ edges
@router.get("/{workspace}/_edges", **responses.answering(responses.EdgeTypes))
async def list_edge_types(store: deps.Tables, workspace: str):
    """The workspace's edge types, each with how many edges it holds, its size on disk and the tables it joins
    (``joins``: each pair of the table its edges leave and the one they arrive at, with how many edges, most
    first). The joins are counted by reading every edge, which GET /db/{ws} does not do."""
    return {"edges": await store.edge_types(workspace)}


@admin_router.post("/{workspace}/_edges", **responses.answering(responses.EdgeTypeInfo), status_code=201)
async def create_edge_type(store: deps.Tables, workspace: str, body: CreateEdgeType):
    """Create an empty edge type; 409 if it exists or a table has its name. Its first edge (PUT) makes one too."""
    return await store.create_edge_type(workspace, body.name)


@router.put("/{workspace}/_edges", status_code=204)
async def put_edges(store: deps.Tables, workspace: str, body: Edges):
    """Store the edges, all or none. Each joins two rows of graph tables (``from`` and ``to``, as ``table/id``),
    with the rest of the object as its properties. One edge of a type joins a pair of rows: storing it again
    replaces its properties. An edge type appears on its first edge. 400 if an end is not a row of a graph table."""
    await store.put_edges(workspace, body.edges)
    return Response(status_code=204)


@router.post("/{workspace}/_edges/_delete", status_code=204)
async def delete_edges(store: deps.Tables, workspace: str, body: Edges):
    """Delete the edges each ``{type, from, to}`` names, all or none; ones that are not there are ignored."""
    await store.delete_edges(workspace, body.edges)
    return Response(status_code=204)


@admin_router.delete("/{workspace}/_edges/{edge_type}", status_code=204)
async def drop_edge_type(store: deps.Tables, workspace: str, edge_type: str):
    """Delete the edge type with every edge of it."""
    await store.drop_edge_type(workspace, edge_type)
    return Response(status_code=204)


@admin_router.get("/{workspace}/_edges/{edge_type}", **responses.answering(responses.EdgesPage))
async def list_edges(
    store: deps.Tables, request: Request, workspace: str, edge_type: str,
    limit: int = Query(100, alias="_limit", ge=1, le=MAX_LIMIT, description="Edges per page"),
    cursor: str | None = Query(None, alias="_cursor", description="The previous page's 'next'"),
    sort: str | None = Query(None, alias="_sort",
                             description="from, to or properties, comma-separated; -field sorts descending. Default: "
                                         "as the edges were first written"),
):
    """A page of the edge type's edges, each ``{type, from, to, ...properties}``, filtered by ``field=value``
    query parameters (all must hold). ``from`` and ``to`` take a table (``from=people``) or a row of one
    (``to=companies/acme``), equal or not (``:ne``). A property is filtered as a table's undeclared field is in its
    list (``role=CTO``, ``since:gte=2020``, ``code="30"`` for the text). Sorted by an end, its table then its id.
    ``next`` is the next page's cursor, absent on the last page. 404 for an edge type the workspace lacks."""
    filters = _filters(request, EDGE_LIST_PARAMS)
    edges, after = await store.edge_page(workspace, edge_type, filters, sort_keys(sort), limit, _offset(cursor))
    return responses.page("edges", edges, after)


@admin_router.get("/{workspace}/_edges/{edge_type}/_count", **responses.answering(responses.RowCount))
async def count_edges(store: deps.Tables, request: Request, workspace: str, edge_type: str):
    """How many of the edge type's edges the filters (``from=people``, ``role=CTO``...), as in its list, select."""
    return {"count": await store.edge_count(workspace, edge_type, _filters(request, set()))}


# ----------------------------------------------------------------- tables
SEARCH = Query(None, alias="_search", max_length=MAX_SEARCH,
               description='Words the full-text fields must hold: every word, a "quoted phrase", -word must not, word* '
                           'for words starting so')
EXPAND = Query(None, alias="_expand", max_length=1000,
               description="Refs to follow, comma-separated: a ref field (the row it names), or table:field (the rows "
                           f"of table whose ref field names this one, {BACK_LIMIT} at most); a dot goes on from there, "
                           f"{EXPAND_DEPTH} steps at most. Found under each row's _expand")


@router.get("/{workspace}/{table}/_count", **responses.answering(responses.RowCount))
async def count_rows(store: deps.Tables, request: Request, workspace: str, table: str, search: str | None = SEARCH):
    """How many rows the filters (``field=value``, ``field:gte=value``...) and the search (``_search``), as in the
    list, select."""
    filters = _filters(request, {"_search"})
    return {"count": await store.count(workspace, table, filters, search)}


@router.get("/{workspace}/{table}/_schema", **responses.answering(responses.SchemaInfo))
async def get_schema(
    store: deps.Tables, workspace: str, table: str,
    sample: int = Query(500, alias="_sample", ge=0, le=5000, description="Newest rows to observe"),
):
    """The declared fields, ``strict``, and ``observed``: which fields the newest rows hold, how often, with
    which types. ``id`` is built in: a string, indexed and unique."""
    return await store.schema(workspace, table, sample)


@admin_router.put("/{workspace}/{table}/_schema", **responses.answering(responses.TableSchemaOut))
async def put_schema(store: deps.Tables, workspace: str, table: str, body: SchemaBody):
    """Replace the schema (making the table if needed). 400, naming a few rows, if rows there now break
    what it adds (a type, required, strict), or a unique field finds two alike; nothing changes then.
    Fields left out lose their rules and indexes, never their values, but for a vector field, whose vectors go
    with it. A vector field's options never change (400): remove it and add it again. A vector field with a model
    added to a table with rows queues the fill of their vectors (GET .../_vectors says how it stands). Adding one
    to a table past VECTOR_MAX_ROWS rows is refused (413). A bucket's fields are fixed (400)."""
    return (await store.set_schema(workspace, table, body.schema())).to_dict()


@router.get("/{workspace}/{table}/_actions", **responses.answering(responses.TableActions))
async def get_actions(store: deps.Tables, workspace: str, table: str):
    """The table's actions by name (POST .../{row_id}/_actions/{name} runs one, POST .../_actions/{name} a create
    action), as saved: the ``if`` a row must meet, the fields each sets and those it adds to (``inc``); and in
    ``params`` the parameters a run of each takes, a JSON Schema of an object."""
    return await store.actions(workspace, table)


@admin_router.put("/{workspace}/{table}/_actions", **responses.answering(responses.TableActions))
async def put_actions(store: deps.Tables, workspace: str, table: str, body: Actions):
    """Replace the table's actions (making the table if needed). Each sets fields (``set``, merged into the row as a
    PATCH is) or adds to them (``inc``: declared integer or number fields only), on a row that meets its ``if``
    (filters as the list takes them); or with ``create``, makes the row ``set`` says. ``{"$param": name}`` is a value a
    run gives, required and of its field's type unless ``params`` (a JSON Schema of an object, as a view's) says more;
    ``{"$now": true}`` is the time of the run in seconds. 400, naming the action, for one that could not run against
    the table: a value that does not fit its field, a field a strict table lacks, a create that leaves out a required
    field. A schema put keeps them, and is refused (400) when a field an action adds to (``inc``) would no longer be a
    number; an action it otherwise leaves behind is refused as it runs. A bucket has none (400)."""
    return await store.set_actions(workspace, table, body.actions)


@admin_router.get("/{workspace}/{table}/_vectors", **responses.answering(responses.VectorFillState))
async def vector_fill_state(fill: deps.VectorFill, workspace: str, table: str):
    """How many rows have the text the vector field is embedded from but no vector (written before the field was
    made, say), and the table's fill running now, else its latest. 400 for a table without a vector field with a
    model, 403 for one the service keeps."""
    return await fill.state(workspace, table)


@admin_router.post("/{workspace}/{table}/_vectors/fill", status_code=202,
                   **responses.answering(responses.VectorFillState))
async def fill_vectors(fill: deps.VectorFill, workspace: str, table: str):
    """Queue a task that embeds the vectors those rows lack, a batch at a time, at low priority (one queued already
    is answered instead). Adding a vector field with a model to a table with rows queues one too. A row whose text
    is too long for the model is left without, and counted in the task's result."""
    return await fill.fill(workspace, table)


@admin_router.post("/{workspace}/{table}/_names", **responses.answering(responses.RowNames))
@audit.reads
async def row_names(store: deps.Tables, workspace: str, table: str, body: Ids):
    """The name of each of these rows that is there, as ``{id, name}``, by id: what a ref naming it is shown by, in
    place of the whole row. A row's name is the text of the first of its name, title and label fields that it holds as
    a text, declared or not, else of the table's first declared text field, cut to 200 characters; null when it has
    none of them, or only spaces."""
    return {"names": await store.row_names(workspace, table, body.ids)}


@admin_router.get("/{workspace}/{table}/_names", **responses.answering(responses.RowNames))
async def pick_rows(
    store: deps.Tables, workspace: str, table: str,
    text: str | None = Query(None, alias="_q", max_length=MAX_SEARCH,
                             description="What the row's id or name holds, ignoring case; every row when left out"),
    limit: int = Query(20, alias="_limit", ge=1, le=PICK_MAX, description="Rows at most"),
):
    """The rows whose id or name (as ``POST .../_names`` gives it) holds ``_q``, as ``{id, name}``, by name, case
    aside (those without one last), then id: what a picker of a ref's rows offers. Every row is scanned."""
    return {"names": await store.pick_rows(workspace, table, text, limit)}


@admin_router.post("/{workspace}/{table}/_referrers", **responses.answering(responses.Referrers))
@audit.reads
async def referrer_counts(store: deps.Tables, workspace: str, table: str, body: Ids):
    """For each ref field of the workspace naming this table's rows (``field`` of ``table``, by table, then field),
    how many of its rows name each of these ids, by id; an id none name is left out, and a list that names an id
    twice counts once. Each referring table is scanned."""
    return {"referrers": await store.referrer_counts(workspace, table, body.ids)}


@router.post("/{workspace}/{table}/_bulk-get", **responses.answering(responses.RowList))
async def bulk_get(store: deps.Tables, workspace: str, table: str, body: Ids):
    """The rows with these ids, in the order asked; ids with no row are left out."""
    return {"rows": await store.bulk_get(workspace, table, body.ids)}


@router.post("/{workspace}/{table}/_search", **responses.answering(responses.VectorSearch))
@audit.reads
async def vector_search(store: deps.Tables, workspace: str, table: str, body: VectorQuery):
    """The ``k`` rows nearest ``vector``, or ``text`` embedded with the table's vector field's model, nearest first:
    each ``{row, distance}``, the row without its vector, the distance by the field's similarity, lower nearer:
    for COSINE 1 minus the cosine, for EUCLIDEAN the squared distance (0 for both is the same vector), for
    DOT_PRODUCT -(1 + the dot product) / 2 (-1 to 0 for unit vectors). Only rows ``filters`` (field: value, each
    matched as the JSON value it is: the text "30" is no number) and ``q`` (words of the full-text fields, as the
    list's _search) select are searched, so ``k`` of them come back when there are. ``tokens`` says what the text
    took to embed.

    With ``hybrid``, the text's words rank the rows as well as its meaning: the nearest rows and the rows whose
    full-text fields hold the most and rarest of the text's words (any of them, its first 64) are fused by
    reciprocal rank, best first, each with its ``score``; a row only the words found has no ``distance``. A text of
    common words over a table near VECTOR_MAX_ROWS takes about half a second, as every row holding one is scored.

    With a ``rerank`` model (the rerank task's: a cross-encoder), four times ``k`` rows found so (at most 100) are
    read by it, the text against each row's embedded text, and the ``k`` it scores best come back, best first, each
    with its ``score`` (0 to 1, comparable across searches); ``tokens`` counts its tokens too.

    400 for a table without a vector field, a text for one without a model, a vector of the wrong size, hybrid
    with a vector or on a table without full-text fields, or a reranker with a vector; 403 for a model outside
    ALLOWED_MODELS."""
    return await store.search(workspace, table, vector=body.vector, text=body.text, k=body.k,
                              filters=list(body.filters.items()), words=body.q, hybrid=body.hybrid, rerank=body.rerank)


@router.put("/{workspace}/{table}/_bulk", status_code=204)
async def bulk_put(store: deps.Tables, workspace: str, table: str, body: Rows):
    """Upsert every row (each replaces the row with its id), all or none. A vector field with a model is embedded
    from the rows' texts first, in one batch; 413 if the table would pass VECTOR_MAX_ROWS."""
    await store.bulk_put(workspace, table, body.rows)
    return Response(status_code=204)


@router.post("/{workspace}/{table}/_bulk-delete", status_code=204)
async def bulk_delete(store: deps.Tables, workspace: str, table: str, body: Ids):
    """Delete the rows with these ids, all or none; ids with no row are ignored."""
    await store.delete(workspace, table, body.ids)
    return Response(status_code=204)


@admin_router.post(
    "/{workspace}/{table}/_import", status_code=202, **responses.answering(responses.Task),
    openapi_extra={"requestBody": {"required": True, "description": "The file's bytes, as they are",
                                   "content": {t: {"schema": {"type": "string", "format": "binary"}}
                                               for t in ("text/csv", "application/jsonl", "application/json",
                                                         PARQUET)}}},
)
async def import_rows(
    imports: deps.Imports, request: Request, workspace: str, table: str,
    format: Literal[FORMATS] | None = Query(None, alias="_format",
                                            description="csv, tsv, jsonl, json (an array of objects) or parquet; "
                                                        "without it, the Content-Type's: text/csv, "
                                                        "text/tab-separated-values, application/jsonl, "
                                                        f"application/json or {PARQUET}"),
):
    """Queue the import of the request's body, a file of rows (CSV, TSV, JSON Lines, a JSON array or Parquet), into the
    table (made by its first rows if it is not there): the task (GET /queue?kind=import&ref=<workspace>/<table>
    follows it). The file is streamed to disk, then written a batch of rows at a time as PUT .../_bulk writes them,
    each row checked against the table's schema. A CSV's first line names its columns (``id``, so named, the row's
    id), each cell read as its declared field's type, else as a filter reads it (a JSON list or object as one); a JSON
    row is an object (an ``id`` that is a number is its text); a Parquet row's values are its columns' types (a list or a struct as JSON, a date as its ISO text, a
    null no value). A row with an id replaces the row of that id; one without gets a new one. A row that does not
    fit is skipped: the task's result counts the rows ``written`` and ``skipped``, with the first ``errors`` and
    their lines. An import the service stopped under goes on after its last batch, writing no row twice. 413 past
    MAX_FILE_BYTES (at once when the Content-Length says so); 404 for a workspace that is not there; 403 for a kept
    table, the service's own or a bucket, as a write of its rows is; 400 for a bad name, or no format."""
    format = format or format_of(request.headers.get("content-type"))
    if format is None:
        raise Refused("Say the file's format: _format=csv, tsv, jsonl, json or parquet, or its Content-Type")
    return public(await imports.submit(workspace, table, format, streamed_body(request), said_length(request)))


@router.get(
    "/{workspace}/{table}/_export", response_class=StreamingResponse,
    responses={200: {"description": "The rows, as CSV, JSON Lines or Parquet",
                     "content": {"text/csv": {"schema": {"type": "string"}},
                                 "application/jsonl": {"schema": {"type": "string"}},
                                 PARQUET: {"schema": {"type": "string", "format": "binary"}}}}},
)
async def export_rows(
    store: deps.Tables, request: Request, workspace: str, table: str,
    format: Literal["csv", "jsonl", "parquet"] = Query("csv", alias="_format",
                                                       description="csv, jsonl (a row a line) or parquet"),
    search: str | None = SEARCH,
):
    """Every row the filters (``field=value``, ``field:gte=value``..., as in the list) and the search select, by id, as
    a file to save: CSV (a header of id, the declared fields, then the others by name; a list or an object as its
    JSON, a field with no value empty, an undeclared text that would read back as something else as its JSON),
    JSON Lines (each row as the list gives it), or Parquet (the CSV's columns, each of one type: a declared field's
    by the schema, another's by the values it holds, JSON when they differ; made whole before it is sent). POST
    .../_import reads each back as the same rows, but that a CSV brings back an empty text as no value, and a field
    name the import changes (First Name as First_Name), and Parquet an undeclared field's whole number as 2.0 when
    the field holds fractions too. Rows come without their vector field, and an import replaces rows whole, so
    importing an export again drops the vectors that were given rather than made by the field's model (those are
    made again). Read a page at a time as it is sent, so any number of rows takes little memory; rows written
    meanwhile may or may not be in it. 404 for a table that is not there."""
    # Its first page read (a Parquet file made) before the answer starts, so a bad filter is a 400, not a cut file.
    lines = await exported(store, workspace, table, format, _filters(request, {"_format", "_search"}), search)
    media = {"csv": "text/csv; charset=utf-8", "jsonl": "application/jsonl", "parquet": PARQUET}[format]
    return StreamingResponse(lines, media_type=media,
                             headers={"Content-Disposition": f'attachment; filename="{table}.{format}"'})


@router.get("/{workspace}/{table}", **responses.answering(responses.RowsPage))
async def list_rows(
    store: deps.Tables,
    request: Request,
    workspace: str,
    table: str,
    limit: int = Query(100, alias="_limit", ge=1, le=MAX_LIMIT, description="Rows per page"),
    cursor: str | None = Query(None, alias="_cursor", description="The previous page's 'next'"),
    sort: str | None = Query(None, alias="_sort",
                                description="Fields, comma-separated; -field sorts descending. Default: id, "
                                            "or the best match first with _search"),
    search: str | None = SEARCH,
    expand: str | None = EXPAND,
):
    """A page of rows, filtered by ``field=value`` query parameters (all must hold).

    On a declared field (and ``id``) the value is read as its type (an index, if
    it has one, finds the rows). On other fields values are JSON when they parse as a number,
    true, false or null (quote a string that looks like one: ``code="30"``),
    else text, and every row is scanned. A list field matches when it holds
    the value. An operator after the field compares instead: ``price:gte=10``,
    ``price:lt=20``, ``created:gt=2026-01-01`` (gt, gte, lt, lte: a number or a
    text, as the field's type on a declared one, else with the rows' values of
    the same kind), ``status:ne=done`` (not equal, rows without it too). ``_search`` finds the rows whose full-text fields hold its words
    (400 for a table without one): words as the index splits them, case aside,
    a domain such as site.example.com being one word. ``next`` is the next
    page's cursor, absent on the last page. Rows come without their vector
    field (GET one row for it), and so do the rows they expand to.

    ``_expand`` follows refs (fields of type ref): ``customer`` puts the row
    the ref field customer names under each row's ``_expand.customer``;
    ``order_items:order`` puts there the rows of order_items whose ref field
    order names the row (the lowest ids, up to the limit the parameter
    says: ``_expand_more`` names a step that held more, which a filter on
    that field pages); ``order_items:order.product`` goes on to each item's
    product. 400 for a step that is not a ref; 413 when it would read too
    many rows, saying how many it reads at most.
    """
    filters = _filters(request, LIST_PARAMS)
    rows, after = await store.list(workspace, table, filters, sort_keys(sort), limit, _offset(cursor), search,
                                   expand)
    return responses.page("rows", rows, after)


@router.post("/{workspace}/{table}", status_code=201, **responses.answering(responses.Row))
async def insert_row(store: deps.Tables, request: Request, response: Response, workspace: str, table: str,
                     row: Row = RowBody):
    """Add a row; 409 if its id is taken. Without an id it gets a UUIDv7 (32 hex digits): unique, and
    in creation order, so the default sort by id lists rows oldest first and the id index grows at its end.
    A vector field with a model is embedded from the row's text (a row does not send it: 400)."""
    row = {"id": _uuid7(), **row} if "id" not in row else row
    created = await store.insert(workspace, table, row)
    response.headers["Location"] = str(request.url_for("get_row", workspace=workspace, table=table, row_id=created["id"]))
    return created


@admin_router.delete("/{workspace}/{table}", status_code=204)
async def drop_table(store: deps.Tables, workspace: str, table: str):
    """Delete the table and its rows (a bucket's files too). Writing to it again makes it anew."""
    await store.drop_table(workspace, table)
    return Response(status_code=204)


# ------------------------------------------------------------ graph reads
def _edge_types(request: Request, allowed: set) -> list[str]:
    """The ``_type`` parameters (repeatable); parameters the route does not take are refused."""
    _refuse_unknown(request.query_params, allowed)
    return request.query_params.getlist("_type")


@router.get("/{workspace}/{table}/{row_id}/_edges", **responses.answering(responses.EdgesPage))
async def row_edges(
    store: deps.Tables, request: Request, workspace: str, table: str, row_id: str,
    direction: Literal[DIRECTIONS] = Query("both", alias="_direction", description="Edges leaving the row, arriving, or both"),
    limit: int = Query(100, alias="_limit", ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, alias="_cursor", description="The previous page's 'next'"),
):
    """A page of the row's edges, of the ``_type``s named (repeatable; all when none), each
    ``{type, from, to, ...properties}``. 404 unless the row is in a graph table."""
    types = _edge_types(request, EDGE_PARAMS)
    check_id(row_id)
    edges, after = await store.edges(workspace, table, row_id, types, direction, limit, _offset(cursor))
    return responses.page("edges", edges, after)


@router.get("/{workspace}/{table}/{row_id}/_neighbors", **responses.answering(responses.NeighborsPage))
async def row_neighbors(
    store: deps.Tables, request: Request, workspace: str, table: str, row_id: str,
    direction: Literal[DIRECTIONS] = Query("both", alias="_direction", description="Along edges leaving the row, arriving, or both"),
    limit: int = Query(100, alias="_limit", ge=1, le=MAX_LIMIT),
    cursor: str | None = Query(None, alias="_cursor", description="The previous page's 'next'"),
):
    """A page of the rows one edge away, along edges of the ``_type``s named (repeatable; all when none): each
    ``{table, row, edge}``, the edge being the one it is reached by. A row joined by several edges appears once
    per edge."""
    types = _edge_types(request, EDGE_PARAMS)
    check_id(row_id)
    found, after = await store.neighbors(workspace, table, row_id, types, direction, limit, _offset(cursor))
    return responses.page("neighbors", found, after)


@router.get("/{workspace}/{table}/{row_id}/_traverse", **responses.answering(responses.RowList))
async def row_traverse(
    store: deps.Tables, request: Request, workspace: str, table: str, row_id: str,
    direction: Literal[DIRECTIONS] = Query("out", alias="_direction", description="Follow edges leaving each row, arriving, or both"),
    depth: int = Query(2, alias="_depth", ge=1, le=MAX_DEPTH, description="How many edges away at most"),
    limit: int = Query(100, alias="_limit", ge=1, le=MAX_LIMIT),
):
    """The rows reachable within ``_depth`` edges of the ``_type``s named (repeatable; all when none), nearest
    first and each once: ``{table, depth, row}``, the depth being the fewest edges to it."""
    types = _edge_types(request, TRAVERSE_PARAMS)
    check_id(row_id)
    return {"rows": await store.traverse(workspace, table, row_id, types, direction, depth, limit)}


# ------------------------------------------------------------------- rows
@router.get("/{workspace}/{table}/{row_id}", **responses.answering(responses.Row))
async def get_row(store: deps.Tables, workspace: str, table: str, row_id: str, expand: str | None = EXPAND):
    """One row, whole: its vector field too, which lists and searches leave out (and the rows it expands to).
    ``_expand`` follows its refs, as the list's does."""
    check_id(row_id)
    return await store.get(workspace, table, row_id, expand)


@router.put("/{workspace}/{table}/{row_id}", **responses.answering(responses.Row),
            responses={201: {"description": "Created", "model": responses.Row}})
async def put_row(store: deps.Tables, response: Response, workspace: str, table: str, row_id: str, row: Row = RowBody):
    """Store the row under this id: 201 when new, 200 when it replaced one. A vector field with a model is
    embedded from the row's text."""
    row = _with_id(row, row_id)
    if await store.upsert(workspace, table, row):
        response.status_code = 201
    return {"id": row_id, **row}


@router.patch("/{workspace}/{table}/{row_id}", **responses.answering(responses.Row))
async def patch_row(store: deps.Tables, workspace: str, table: str, row_id: str, patch: Row = RowBody):
    """Merge into the row by JSON Merge Patch (RFC 7396): null removes a field, objects merge. 404 if no row. A
    patch that sets the text a vector field is embedded from gets that text's vector."""
    check_id(row_id)
    return await store.patch(workspace, table, row_id, patch)


@router.post("/{workspace}/{table}/{row_id}/_actions/{name}", **responses.answering(responses.Row))
async def run_action(store: deps.Tables, workspace: str, table: str, row_id: str, name: str,
                     body: RunAction | None = None):
    """Run the table's action ``name`` on the row and answer the row as it left it. 404 for no row or no such action,
    409 when the row does not meet the action's ``if``, 400 for a parameter it does not declare, a required one
    missing or one of the wrong type, naming it. An action that only adds (``inc``) keeps the row's write number, so
    a workflow reading new rows does not take a counted row again. A table's actions run one at a time. A create
    action is run by POST .../_actions/{name} (400 here)."""
    check_id(row_id)
    return await store.act(workspace, table, row_id, name, body.params if body else {})


@router.post("/{workspace}/{table}/_actions/{name}", status_code=201, **responses.answering(responses.Row))
async def run_create_action(store: deps.Tables, request: Request, response: Response, workspace: str, table: str,
                            name: str, body: RunAction | None = None):
    """Run the table's create action ``name``: add the row its ``set`` says, with the parameters given, and answer
    it. Without an id in ``set`` it gets a UUIDv7, as an insert does; 409 if its id is taken (an id from a parameter
    makes a row once: a vote of one voter). 404 for no such action, 400 for a bad parameter, naming it, and for an
    action that changes a row (POST .../{row_id}/_actions/{name})."""
    created = await store.create_by(workspace, table, name, body.params if body else {}, _uuid7())
    response.headers["Location"] = str(request.url_for("get_row", workspace=workspace, table=table, row_id=created["id"]))
    return created


@router.delete("/{workspace}/{table}/{row_id}", status_code=204)
async def delete_row(store: deps.Tables, workspace: str, table: str, row_id: str):
    """Delete the row; deleting one that is not there is not an error."""
    check_id(row_id)
    await store.delete(workspace, table, [row_id])
    return Response(status_code=204)
