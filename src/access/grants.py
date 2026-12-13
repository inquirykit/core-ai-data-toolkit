"""
What a client key may reach: its grants, set by the admin when the key is made or later. The client guard
(api/deps.py) checks them once a request, from the route it matched alone: no body is read, no route does anything
of its own, and nothing is read from the database (the grants are kept with the key, in memory).

``tables`` maps ``workspace.table``, ``workspace.*`` or ``*.*`` to the actions a key may take there: read, write,
delete, and act (run the table's actions, db/actions.py, which change or make a row only as the admin declared;
``act:<name>`` runs only the action of that name, whose name the route's path holds). Entries add
up: a key may do what any entry naming the table, its workspace or every workspace allows, and a table no entry names
is shut. A request on one table (its rows, a bucket's files) needs its action there. One that
reaches every table of a workspace (a listing, a transaction, edges, the graph, a row's walks, ``_expand``)
needs it on ``workspace.*`` or ``*.*``. Evidence is ``workspace._evidence``. A workspace's views are
``workspace._views``: read runs every one, and ``view:<name>`` only that one, with the admin's rights, as a view is the
admin's choice of what a client may read, so the key needs no read of the tables it reads. Deleting a row that other rows cascade
from is the schema's: the admin chose that, as PostgreSQL runs a foreign key's actions with the owner's rights.

``models`` narrows ALLOWED_MODELS for the key (api/deps.py's model_allowed), for its own requests: a workflow it
invokes runs the admin's. ``manage_models`` opens the admin's routes that load, unload and pin models to the key, for
its models only; a model one of them is another name for (a model server entry's ``same``) goes with it. ``limits`` say how much it may send (access/limits.py).

Each field left out (null) leaves that alone: a key without grants reaches every table and model a client key does,
and manages none.
"""

import re
from typing import Annotated, Literal
from collections.abc import Mapping

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, StringConstraints, model_validator

from core.errors import Forbidden
from db.tables import DEFAULT, MAX_NAME, NAME

# Named, so the schema holds it apart from act:<name> and the pages key their labels by it.
type GrantAction = Literal["read", "write", "delete", "act"]
# The pseudo-tables of a workspace's evidence and its views (names never start with _, so they are no table's).
EVIDENCE = "_evidence"
VIEWS = "_views"
_NAME = NAME.pattern.strip("^$")
_ENTRY = re.compile(rf"^(?:\*\.\*|{_NAME}\.(?:\*|{_NAME}|{EVIDENCE}|{VIEWS}))$")
# Leave to run one of a table's actions only, act:<its name>, or one of a workspace's views, view:<its name>.
ONE = re.compile(rf"^(act|view):{_NAME}$")
OneAction = Annotated[str, StringConstraints(max_length=MAX_NAME + 5, pattern=ONE.pattern)]


def _entry(value: str) -> str:
    if not _ENTRY.match(value):
        raise ValueError(f"{value!r} is not workspace.table, workspace.* or *.* (workspace._evidence for its evidence, "
                         "workspace._views for its views)")
    return value


Entry = Annotated[str, StringConstraints(max_length=2 * MAX_NAME + 1), AfterValidator(_entry)]


class KeyLimits(BaseModel):
    """How much a client key may send (access/limits.py); past a limit its requests get 429 with Retry-After."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    requests_per_minute: int | None = Field(None, ge=1, le=1_000_000, description="Requests a minute, a minute's "
                                                                                  "worth at once. Null: no limit")
    inputs_per_minute: int | None = Field(None, ge=1, le=100_000_000, description="What its requests have models work "
                                          "through a minute: an embedding's texts, a reranker's documents and a "
                                          "batch's inputs each, taken once a request was answered. Null: no limit")
    in_flight: int | None = Field(None, ge=1, le=10_000, description="Its requests under way at once. Null: no limit")


class Grants(BaseModel):
    """What a client key may reach, as it is made or changed with and as the list shows it."""
    model_config = ConfigDict(extra="forbid", frozen=True)

    tables: dict[Entry, list[GrantAction | OneAction]] | None = Field(
        None, max_length=200, description="workspace.table, workspace.* or *.* (workspace._evidence for its evidence, "
                                          "workspace._views for its views) to the actions the key may take there "
                                          "(act:<name> runs only that one of the table's actions, view:<name> only "
                                          "that view); entries add up, and a table no entry names is shut. "
                                          "Null: every table")
    models: list[Annotated[str, StringConstraints(min_length=1, max_length=256)]] | None = Field(
        None, max_length=500, description="The only models the key may use, within ALLOWED_MODELS. Null: any it allows")
    manage_models: bool = Field(False, description="The key may load, unload and pin models (its own, with models)")
    limits: KeyLimits = Field(default_factory=KeyLimits, description="How much the key may send. Unset: no limit")

    @model_validator(mode="after")
    def _views(self) -> Grants:
        # A workspace's views are only run: read, or view:<name>, which nothing else takes.
        for entry, actions in (self.tables or {}).items():
            if entry.endswith(f".{VIEWS}"):
                bad = [a for a in actions if a != "read" and not a.startswith("view:")]
            else:
                bad = [a for a in actions if a.startswith("view:")]
            if bad:
                raise ValueError(f"{entry}: {bad[0]} is not for it. A workspace's views (workspace.{VIEWS}) take read "
                                 "or view:<name>, and only they take view:<name>")
        return self


# Where a client route reaches, besides nowhere (None): the table in its path ({table}, a bucket's {bucket}), every
# table of its workspace (a listing, a transaction, edges, the graph, a row's walks: every workspace's for a route of
# none), the workspace's evidence (?workspace=, the default's without), or its view in the path.
Where = Literal["table", "workspace", "evidence", "view"]
R, W, D = ("read",), ("write",), ("delete",)

# Every route a client key opens, and what it needs of a key's tables: the actions it takes and where; None for one
# that reaches no table. Any of them given _expand reaches the whole workspace. A key held to tables is refused a
# client route missing here, and tests/test_access.py fails on a client route the app has that is not here (or one
# here the app no longer has); what a route reaches past its path (a body, a query parameter) is written here by hand.
ROUTES: dict[str, tuple[tuple[GrantAction, ...], Where] | None] = {
    # The models
    "POST /inference": None, "POST /inference/batch": None, "GET /tasks": None,
    "GET /models/catalog": None, "GET /models/list": None, "GET /models/types": None, "GET /metrics": None,
    "POST /v1/audio/transcriptions": None, "POST /v1/chat/completions": None, "POST /v1/completions": None,
    "POST /v1/decisions": None, "POST /v1/embeddings": None, "GET /v1/models": None, "POST /v1/rerank": None,
    # Feedback on an answer, by its trace (only the key's own: api/trace_routes.py)
    "POST /traces/{trace_id}/feedback": None,
    # Enrichment, and a workflow invoked on rows (it runs as the admin's, if its spec lets keys invoke it)
    "POST /enrich": None, "GET /enrichers": None, "GET /enrichers/{name}": None, "POST /workflows/{id}/invoke": None,
    # The data: workspaces' tables, edges and files (a kept one needs the admin key: admin_for_kept), views run
    "GET /db": (R, "workspace"),
    "GET /db/{workspace}": (R, "workspace"),
    "GET /db/{workspace}/_edges": (R, "workspace"),
    "PUT /db/{workspace}/_edges": (W, "workspace"),
    "POST /db/{workspace}/_edges/_delete": (D, "workspace"),
    "GET /db/{workspace}/_graph": (R, "workspace"),
    "POST /db/{workspace}/_transaction": (("write", "delete"), "workspace"),
    "POST /db/{workspace}/_views/{name}": (R, "view"),
    "POST /db/{workspace}/{bucket}/_files": (W, "table"),
    "DELETE /db/{workspace}/{bucket}/_files/{file_id}": (D, "table"),
    "GET /db/{workspace}/{bucket}/_files/{file_id}": (R, "table"),
    "GET /db/{workspace}/{table}": (R, "table"),
    "POST /db/{workspace}/{table}": (W, "table"),
    "PUT /db/{workspace}/{table}/_bulk": (W, "table"),
    "POST /db/{workspace}/{table}/_bulk-delete": (D, "table"),
    "POST /db/{workspace}/{table}/_bulk-get": (R, "table"),
    "GET /db/{workspace}/{table}/_count": (R, "table"),
    "GET /db/{workspace}/{table}/_export": (R, "table"),
    "GET /db/{workspace}/{table}/_actions": (R, "table"),
    "GET /db/{workspace}/{table}/_schema": (R, "table"),
    "POST /db/{workspace}/{table}/_search": (R, "table"),
    "DELETE /db/{workspace}/{table}/{row_id}": (D, "table"),
    "GET /db/{workspace}/{table}/{row_id}": (R, "table"),
    "PATCH /db/{workspace}/{table}/{row_id}": (("read", "write"), "table"),  # it answers the whole row
    "PUT /db/{workspace}/{table}/{row_id}": (W, "table"),
    "POST /db/{workspace}/{table}/{row_id}/_actions/{name}": (("read", "act"), "table"),  # it answers the row
    # It answers the row it made: what the action set, no more.
    "POST /db/{workspace}/{table}/_actions/{name}": (("act",), "table"),
    "GET /db/{workspace}/{table}/{row_id}/_edges": (R, "workspace"),
    "GET /db/{workspace}/{table}/{row_id}/_neighbors": (R, "workspace"),
    "GET /db/{workspace}/{table}/{row_id}/_traverse": (R, "workspace"),
    # Evidence capture (the browser extension)
    "POST /evidence/captures": (W, "evidence"),
    "GET /evidence/captures/{capture_id}": (R, "evidence"),
    "PUT /evidence/captures/{capture_id}/annotations": (W, "evidence"),
    "GET /evidence/captures/{capture_id}/artifacts/{name}": (R, "evidence"),
    "GET /evidence/cases": (R, "evidence"),
    "POST /evidence/cases": (W, "evidence"),
    "GET /evidence/cases/{case_id}/annotations": (R, "evidence"),
    "GET /evidence/cases/{case_id}/captures": (R, "evidence"),
    "GET /evidence/cases/{case_id}/export": (R, "evidence"),
    "GET /evidence/cases/{case_id}/todos": (R, "evidence"),
    "PUT /evidence/cases/{case_id}/todos": (W, "evidence"),
    "GET /evidence/public-key": None,  # the signing key's public half, of no workspace
    "GET /evidence/search": (R, "evidence"),
    "GET /evidence/verify": (R, "evidence"),
}
# The admin's routes manage_models opens.
MANAGE_MODELS = frozenset({"/models/load", "/models/{model_id:path}/{task}", "/models/{model_id:path}/{task}/pin"})


def reach(where: Where, params: Mapping[str, str], query: Mapping[str, str]) -> tuple[str, str]:
    """(workspace, table) a client request reaches, by its route's ``where``; "*" for every one."""
    if where == "evidence":
        return query.get("workspace", DEFAULT), EVIDENCE
    if where == "view":
        return params["workspace"], VIEWS
    table = params.get("table") or params.get("bucket") if where == "table" and "_expand" not in query else None
    return params.get("workspace", "*"), table or "*"


def check(grants: Grants, method: str, route: str, params: Mapping[str, str], query: Mapping[str, str]) -> None:
    """Forbidden unless ``grants`` let a client request through: ``route`` is the template it matched."""
    tables = grants.tables
    if tables is None:
        return
    name = f"{method} {route}"
    if name not in ROUTES:  # a client route nobody said the reach of: shut to a key held to tables
        raise Forbidden(f"A key held to tables may not use {name}")
    needs = ROUTES[name]
    if needs is None:
        return
    actions, where = needs
    workspace, table = reach(where, params, query)
    for action in actions:
        # A route running one action or view names it in its path: act:<name> or view:<name> lets that one through.
        one = "view" if where == "view" else action
        if one in ("act", "view") and "name" in params and allows(tables, workspace, table, f"{one}:{params['name']}"):
            continue
        if not allows(tables, workspace, table, action):
            raise Forbidden(f"This key may not {action} {workspace}.{table}")


def allows(tables: Mapping[str, list[str]], workspace: str, table: str, action: str) -> bool:
    """Whether any entry naming ``workspace.table``, its workspace or every one allows ``action``. A table of "*" is
    the whole workspace, which only ``workspace.*`` or ``*.*`` grants (a workspace of "*", every one: ``*.*``)."""
    return any(action in tables.get(n, ()) for n in (f"{workspace}.{table}", f"{workspace}.*", "*.*"))


def manages_models(grants: Grants, route: str) -> bool:
    """Whether ``grants`` open the admin's ``route``: one that loads, unloads or pins a model, to a key granted it."""
    return grants.manage_models and route in MANAGE_MODELS
