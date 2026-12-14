"""
What a view and a dashboard are, as the admin writes them: JSON specs, as
Pydantic models whose JSON Schema the API publishes, so the Data section's
pages are typed from it and its forms can use it. What a spec can be checked
for alone is checked here (a bad one is refused as a bad body, 422); what
needs the database (the SQL, the workspace, its views) is checked by the
store (store.py).

A view is a saved read over a workspace's data: its ``source``, one of the
reads /db already makes (``sql``: a read-only statement as ``_query`` takes
it, named as the API names tables; ``search``: a table's nearest rows, the
body ``_search`` takes; ``rows``: a table's rows, as its list gives them),
its ``params``, and a ``display`` saying how its rows are drawn.

``params`` is a JSON Schema of an object: the parameters a run may give,
with their types, defaults, enums and bounds. SQL takes them as DuckDB's
named parameters (``$name``), bound, never written into the text; ``search``
and ``rows`` take them where a value is ``{"$param": "<name>"}``, replaced
in the JSON as it is, never by formatting text (core/params.py). Every
``$param`` names a declared parameter. A run's values are checked against
the schema, with its defaults (``values``): a parameter it does not declare
is refused, whatever it says of additionalProperties.

A dashboard is a page of a workspace's views, in order, each as wide as its
``width`` of 12 columns, sharing one ``params`` schema (each view takes the
values of its own parameters' names from it), refreshed every ``refresh_s``
seconds (0: never; else at least MIN_REFRESH_S).
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from core.bodies import NoExtra
from core.params import EMPTY_PARAMS, PARAM, check_params_schema, declared, param_refs
from db.tables import FILTER, MAX_IN, MAX_K, MAX_NAME, MAX_SEARCH, NAME

MAX_SQL = 20000
# How long a view's answer is kept for runs with the same parameters, unless it says otherwise; and the least.
REFRESH_S = 30
MIN_REFRESH_S = 5
MAX_REFRESH_S = 86400
# A dashboard's views at most, and the columns of its grid.
MAX_ITEMS = 48
COLUMNS = 12
# The series a line or bar chart names at most, as y fields.
MAX_Y = 8
# A table's rows as a view's rows source asks for them at most (the list's own page).
MAX_ROWS_LIMIT = 1000

Name = Annotated[str, Field(min_length=1, max_length=MAX_NAME, pattern=NAME.pattern)]
ColumnName = Annotated[str, Field(min_length=1, max_length=200)]
Text = Annotated[str, Field(min_length=1, max_length=200)]
Description = Annotated[str, Field(min_length=1, max_length=2000)]
FilterValue = str | int | float | bool | None
# A search source's or a rows source's values written in the spec, bounded as a run takes them (SearchQuery,
# RowsQuery), so one no run could take is refused when saved; a $param's value is checked when it runs.
Nearest = Annotated[int, Field(ge=1, le=MAX_K)]
RowsLimit = Annotated[int, Field(ge=1, le=MAX_ROWS_LIMIT)]
Words = Annotated[str, Field(min_length=1, max_length=MAX_SEARCH)]
Sort = Annotated[str, Field(max_length=1000)]


class ParamRef(BaseModel):
    """A value given by a parameter of the view when it runs: ``{"$param": "region"}``."""
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    param: str = Field(..., alias="$param", pattern=PARAM.pattern, description="The name of one of the view's params")


# --------------------------------------------------------------- sources
class SqlSource(NoExtra):
    """A read-only SQL statement over the workspace, as POST /db/{ws}/_query takes it: tables named as the API
    names them, the view's params as $name. Held to a time limit and a number of rows."""
    kind: Literal["sql"]
    query: str = Field(..., min_length=1, max_length=MAX_SQL,
                       description="One SELECT in DuckDB's SQL; the params are $name, bound, never written in")
    time_limit_ms: int | None = Field(None, ge=1, description="Stopped past this many milliseconds: at most "
                                                                  "VIEW_TIME_LIMIT_MS, which it is when left out")


class SearchSource(NoExtra):
    """A table's nearest rows to a vector, or a text its vector field's model embeds, as POST
    /db/{ws}/{table}/_search takes them; each row gets its distance as ``_distance``, and with ``hybrid`` or a
    ``rerank`` model its score as ``_score``."""
    kind: Literal["search"]
    table: Name
    vector: Annotated[list[float], Field(min_length=1)] | ParamRef | None = Field(
        None, description="The vector to find the rows nearest to")
    text: Annotated[str, Field(min_length=1)] | ParamRef | None = Field(
        None, description="A text the field's model embeds, in place of a vector")
    k: Nearest | ParamRef = Field(10, description=f"How many rows, nearest first: 1 to {MAX_K}")
    filters: dict[str, FilterValue | list[FilterValue | ParamRef] | ParamRef] = Field(
        default_factory=dict, max_length=64,
        description="field: value, all of which hold; each value matched as the JSON it is (the text \"null\" is "
                    "that text, null a field with no value); field:gt (gte, lt, lte, ne) compares and field:in takes a "
                    "list of values, as the list's filters do; one whose $param has no value is left out")
    q: Words | ParamRef | None = Field(None, description="Words the full-text fields hold, as the list's "
                                                                  "_search")
    hybrid: bool = Field(False, description="Rank by the text's words too, as POST .../_search does; each row gets "
                                            "its fused score as _score")
    rerank: str | None = Field(None, min_length=1, max_length=256,
                                  description="A rerank model that reads the rows found, as POST .../_search does; "
                                              "each row gets its score as _score")


class RowsSource(NoExtra):
    """A table's rows, as GET /db/{ws}/{table} gives them: filtered, sorted, searched, the first ``limit``."""
    kind: Literal["rows"]
    table: Name
    filters: dict[str, FilterValue | list[FilterValue | ParamRef] | ParamRef] = Field(
        default_factory=dict, max_length=64,
        description="field: value, all of which hold; each value matched as the JSON it is (the text \"null\" is "
                    "that text, null a field with no value); field:gt (gte, lt, lte, ne) compares and field:in takes a "
                    "list of values, as the list's filters do; one whose $param has no value is left out")
    sort: Sort | ParamRef | None = Field(None, description="As the list's _sort: fields, comma-separated, "
                                                                    "-field descending")
    search: Words | ParamRef | None = Field(None, description="Words the full-text fields hold, as _search")
    limit: RowsLimit | ParamRef | None = Field(None, description=f"Rows at most, 1 to {MAX_ROWS_LIMIT}; "
                                                                          "the view's row cap when left out")


Source = Annotated[SqlSource | SearchSource | RowsSource, Field(discriminator="kind")]


# -------------------------------------------------------------- displays
class TableDisplay(NoExtra):
    """The rows as a table."""
    type: Literal["table"]
    columns: list[ColumnName] | None = Field(default=None, max_length=64, description="The fields shown, in this order; "
                                                                                 "all, as first seen, when left out")


class NumberDisplay(NoExtra):
    """One figure: a field of the first row, large, with what it is."""
    type: Literal["number"]
    field: ColumnName
    label: Text | None = None
    unit: Annotated[str, Field(min_length=1, max_length=32)] | None = None


class LineDisplay(NoExtra):
    """A line per y field over x, or with ``series``, a line per value of that field (one y field then)."""
    type: Literal["line"]
    x: ColumnName
    y: list[ColumnName] = Field(..., min_length=1, max_length=MAX_Y)
    series: ColumnName | None = None

    @model_validator(mode="after")
    def _one_y_with_series(self):
        if self.series is not None and len(self.y) != 1:
            raise ValueError("with a series field, give one y field: each value of the series field is a line of it")
        return self


class BarDisplay(LineDisplay):
    """Bars per x: one per y field, or with ``series`` one per value of that field; side by side, or stacked."""
    type: Literal["bar"]  # type: ignore[assignment]
    stacked: bool = False


class PieDisplay(NoExtra):
    """A slice per value of ``label``, as large as the sum of ``value``; past seven, the rest are one slice."""
    type: Literal["pie"]
    label: ColumnName
    value: ColumnName


class GraphDisplay(NoExtra):
    """The edges the SQL returns (rows with from_table, from_id, to_table and to_id, maybe type), drawn with the rows
    they join as the Data section's graph."""
    type: Literal["graph"]


class FilesDisplay(NoExtra):
    """A bucket's files (rows with id, name, size, content_type), each with its download; images as thumbnails."""
    type: Literal["files"]
    bucket: Name | None = Field(None, description="The bucket the rows are files of: a rows or search source's "
                                                     "table when left out")


Display = Annotated[TableDisplay | NumberDisplay | LineDisplay | BarDisplay | PieDisplay | GraphDisplay | FilesDisplay,
                    Field(discriminator="type")]


# ----------------------------------------------------------------- specs
class ViewSpec(NoExtra):
    """A view: a saved read over a workspace's data (``source``), its parameters (``params``, a JSON Schema) and
    how its rows are drawn (``display``). The admin writes it; a client key runs it."""
    name: Name = Field(..., description="Letters, digits and single underscores, starting with a letter")
    label: Text | None = Field(None, description="What it shows, in words")
    description: Description | None = None
    source: Source
    params: dict[str, Any] = Field(default_factory=lambda: dict(EMPTY_PARAMS),
                                   description="A JSON Schema of an object: the parameters a run gives, with their "
                                               "types, defaults, enums and bounds")
    display: Display = Field(default_factory=lambda: TableDisplay(type="table"))
    max_rows: int | None = Field(None, ge=1, description="Rows at most: VIEW_MAX_ROWS, or fewer")
    refresh_s: int | None = Field(None, ge=0, le=MAX_REFRESH_S,
                                  description=f"Seconds an answer, or a run past the time limit, is kept for runs "
                                              f"with the same parameters: 0 for never, else at least {MIN_REFRESH_S} "
                                              f"({REFRESH_S} when left out)")

    @field_validator("params")
    @classmethod
    def _params(cls, schema: dict[str, Any]) -> dict[str, Any]:
        return check_params_schema(schema)

    @field_validator("refresh_s")
    @classmethod
    def _refresh(cls, seconds: int | None) -> int | None:
        if seconds is not None and 0 < seconds < MIN_REFRESH_S:
            raise ValueError(f"refresh_s is 0 (never kept) or at least {MIN_REFRESH_S} seconds")
        return seconds

    @model_validator(mode="after")
    def _references(self):
        names = declared(self.params)
        missing = [p for p in param_refs(self.source.model_dump(by_alias=True)) if p not in names]
        if missing:
            raise ValueError(f"The source's $param {missing[0]!r} is not one of the params ({', '.join(names) or 'none'})")
        if isinstance(self.source, (SearchSource, RowsSource)):
            bad = [f for f in self.source.filters if not FILTER.fullmatch(f)]
            if bad:
                raise ValueError(f"Bad filter {bad[0]!r}: a field's name, then maybe :gt, :gte, :lt, :lte, :ne or :in")

            def takes(key: str, value: Any) -> bool:
                if isinstance(value, ParamRef):
                    return True
                if key.endswith(":in"):
                    return isinstance(value, list) and 0 < len(value) <= MAX_IN
                return not isinstance(value, list)

            bad = [f for f, v in self.source.filters.items() if not takes(f, v)]
            if bad:
                raise ValueError(f"Filter {bad[0]!r}: :in takes a list of 1 to {MAX_IN} values (or a $param), "
                                 "and only :in takes a list")
        if isinstance(self.display, GraphDisplay) and not isinstance(self.source, SqlSource):
            raise ValueError("A graph is drawn from SQL that returns edges (from_table, from_id, to_table, to_id), "
                             "as a workspace's _edges table holds them")
        return self

    @property
    def refresh(self) -> int:
        """Seconds its answer is kept: 0 for never."""
        return REFRESH_S if self.refresh_s is None else self.refresh_s


class DashboardItem(NoExtra):
    view: Name = Field(..., description="A view of the workspace")
    width: int = Field(6, ge=1, le=COLUMNS, description=f"Columns of the {COLUMNS}-column grid it takes")


class DashboardSpec(NoExtra):
    """A dashboard: a page of a workspace's views in order on a 12-column grid, sharing their parameters, refreshed
    every ``refresh_s`` seconds."""
    name: Name = Field(..., description="Letters, digits and single underscores, starting with a letter")
    title: Text
    description: Description | None = None
    params: dict[str, Any] = Field(default_factory=lambda: dict(EMPTY_PARAMS),
                                   description="A JSON Schema of an object, shared: each view takes the values of "
                                               "its own params' names")
    refresh_s: int = Field(0, ge=0, le=MAX_REFRESH_S,
                           description=f"Seconds between refreshes: 0 for none, else at least {MIN_REFRESH_S}")
    items: list[DashboardItem] = Field(default_factory=list, max_length=MAX_ITEMS,
                                       description="Its views, in order")

    @field_validator("params")
    @classmethod
    def _params(cls, schema: dict[str, Any]) -> dict[str, Any]:
        return check_params_schema(schema)

    @field_validator("refresh_s")
    @classmethod
    def _refresh(cls, seconds: int) -> int:
        if 0 < seconds < MIN_REFRESH_S:
            raise ValueError(f"refresh_s is 0 (no refresh) or at least {MIN_REFRESH_S} seconds")
        return seconds


# ---------------------------------------------------- resolved sources
class SearchQuery(NoExtra):
    """A search source with its params in: what TableStore.search takes."""
    vector: list[float] | None = Field(None, min_length=1)
    text: str | None = Field(None, min_length=1)
    k: int = Field(10, ge=1, le=MAX_K)
    filters: dict[str, FilterValue | list[FilterValue]] = Field(default_factory=dict)
    q: str | None = Field(None, min_length=1, max_length=MAX_SEARCH)
    hybrid: bool = False
    rerank: str | None = Field(None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def _one(self):
        if (self.vector is None) == (self.text is None):
            raise ValueError("give a vector or a text, one of them")
        return self


class RowsQuery(NoExtra):
    """A rows source with its params in: what TableStore.list takes."""
    filters: dict[str, FilterValue | list[FilterValue]] = Field(default_factory=dict)
    sort: str | None = Field(None, max_length=1000)
    search: str | None = Field(None, min_length=1, max_length=MAX_SEARCH)
    limit: int | None = Field(None, ge=1, le=MAX_ROWS_LIMIT)
