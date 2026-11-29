"""
What a /db table is, apart from the database: names, ids, schemas (fields with
a type, maybe required, indexed, unique or full-text), rows checked against
them, edge references, filters, searches, cursors and the observed shape of
rows. Every check raises TableError (or NotFound, Conflict), which the routes
answer with its status. tables.py keeps the tables in DuckDB; graph.py adds
edges.

A *ref* field holds the id of a row of a table of the same workspace (``to``),
or with ``list`` a list of ids: a string column, indexed unless a list. refs.py
checks the ids and follows them.

A table may have one *vector* field: a list of ``dimensions`` numbers per row
(or null), compared by ``similarity``. A search finds the rows nearest to a
vector exactly, computing every row's distance. With a ``model``, the field is
embedded from the string field ``from`` on every write that sets that text
(vectors.py), so rows never send it. Such a model may want a text put before
what it embeds: ``document_prompt`` before a row's text, ``query_prompt``
before a search's (vectors.py fills them from the model when the field is made
without them). The field's options are set when it is made and never change,
but for the query prompt, which only searches use: to change them, remove the
field and add it again (its vectors go with it). It is never a list, indexed,
unique, full-text or a filter.

A *bucket* is a table of files (``bucket`` in its schema, chosen when it is
made and never changed): a plain table whose fields are fixed (``BUCKET``), a
row per file, its bytes on disk (buckets/, which writes its rows). It may name
a *remote*, a place outside the service its files are copied to
(buckets/naming.py); ``copied`` says when each file's were.
"""

import base64
import binascii
import json
import math
import re
import unicodedata
import zlib
from collections import Counter
from dataclasses import asdict, dataclass, field, replace
from typing import TYPE_CHECKING, Any
from collections.abc import Callable, Sequence

from core.errors import Conflict, NotFound, Refused  # noqa: F401 (the tables' NotFound and Conflict, raised by tables.py)

from .engine import Key, quote

if TYPE_CHECKING:
    from .actions import ActionSpec

WORKSPACES = "main.tk_workspace"
TABLES = "main.tk_table"
# The table of a workspace's edges, every edge type's (graph.py): a name no table can take, as theirs start with a
# letter.
EDGES = "_edges"
NAME = re.compile(r"^[A-Za-z][A-Za-z0-9]*(?:_[A-Za-z0-9]+)*$")
# Workspace names DuckDB holds already (its own schemas; the database itself, named after its file in DATA_DIR,
# toolkit.duckdb) or keeps for the full-text indexes' schemas (fts_<workspace>_<table>), compared ignoring case as
# DuckDB compares names.
RESERVED = ("main", "temp", "system", "memory", "information_schema", "pg_catalog", "toolkit")
RESERVED_PREFIX = "fts_"
MAX_NAME = 48
FIELD = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
# What a filter compares beyond equality, written after its field with a colon (``price:gte=10``): a colon is in no
# field's name, so a filter's name never takes one for the other. ne is not equal; a row without the field is not
# equal to any value. in is equal to one of a list's values (``status:in=["paid","sent"]``), at most MAX_IN.
OPERATORS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<=", "ne": "<>", "in": "IN"}
MAX_IN = 100
FILTER = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}(:(" + "|".join(OPERATORS) + "))?$")
# Declared fields: also filterable, so not starting with _ (the API's parameters do).
DECLARED_FIELD = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,127}$")
MAX_ID = 256
MAX_FIELDS = 256
LONG = 2 ** 63

VECTOR = "vector"
# A field holding the id of a row of another table of the workspace (``to``), or a list of them: refs.py.
REF = "ref"
TYPES = ("string", "integer", "number", "boolean", "object", "any", REF, VECTOR)
# What deleting a row does to the rows whose ref field holds its id: refuse the delete while there are any, take the
# id out of the field (null; out of a list), or delete them too.
ON_DELETE = ("restrict", "unset", "cascade")
# The Field attributes only a ref field has.
REF_OPTIONS = ("to", "on_delete")
# How a vector field's search compares two vectors (each number a 4-byte float).
SIMILARITIES = ("COSINE", "DOT_PRODUCT", "EUCLIDEAN")
MAX_DIMENSIONS = 4096
# The Field attributes only a vector field has.
VECTOR_OPTIONS = ("dimensions", "similarity", "model", "from_", "query_prompt", "document_prompt")
# The longest prompt a vector field puts before a text, in characters.
MAX_PROMPT = 1000
# The nearest rows a vector search returns at most.
MAX_K = 100
# The DuckDB column type of each field type; an object or any value is JSON, a vector FLOAT[dimensions].
COLUMN: dict[str, str] = {"string": "VARCHAR", "integer": "BIGINT", "number": "DOUBLE", "boolean": "BOOLEAN",
                          "object": "JSON", "any": "JSON", REF: "VARCHAR"}
# The types that can be indexed (not as a list: DuckDB indexes no list column).
INDEXABLE = ("string", "integer", "number", "boolean", REF)

DIRECTIONS = ("out", "in", "both")
MAX_DEPTH = 10
# A graph view (``graph()``): rows and the edges among them, at most.
GRAPH_MAX_NODES = 5000
GRAPH_MAX_EDGES = 20000
# The longest _search text.
MAX_SEARCH = 500
SEARCH_TERM = re.compile(r'(-?)(?:"([^"]*)"?|(\S+))')
# What the full-text index leaves out between words, lowercased and without accents (DuckDB's fts ``ignore``):
# anything but letters, digits and dots, and a dot that ends a word (today.), so a domain, version or address
# (site.example.com, v1.2, 10.0.0.1) is one word. Searches split their own text so, and rows not yet in the index
# are split so in SQL (rows.py), so both find the same words.
IGNORE = r"(\.$|\.[^a-z0-9]|[^a-z0-9.])+"
# The words of a text that ranks rows (any_words) used at most.
MAX_ANY_WORDS = 64


class TableError(Refused):
    """A request the /db store refuses: a bad name, row or schema."""


def kind_of(value: Any) -> str:
    """A value's JSON type, as schemas and the observed fields name it."""
    if value is None:
        return "null"
    return {bool: "boolean", int: "integer", float: "number", str: "string",
            dict: "object", list: "list"}.get(type(value), "object")


def _fits(kind: str, value: Any) -> bool:
    if kind == "any":
        return True
    if isinstance(value, bool):
        return kind == "boolean"
    if kind in ("string", REF):
        return isinstance(value, str)
    if kind == "integer":
        return isinstance(value, int) and -LONG <= value < LONG
    if kind == "number":
        return isinstance(value, (int, float)) and math.isfinite(value)
    if kind == "object":
        return isinstance(value, dict)
    return False


def _json(raw: str) -> Any:
    try:
        return json.loads(raw)
    except ValueError:
        return None


@dataclass(frozen=True)
class Field:
    name: str
    type: str = "any"
    list: bool = False
    required: bool = False
    indexed: bool = False
    unique: bool = False
    # Its words are searchable (_search): a string field in the table's full-text index.
    fulltext: bool = False
    # A vector field's options (only its): how many numbers, how a search compares them, and the embedding model
    # that makes them from the string field ``from_`` (the API's "from") on every write.
    dimensions: int | None = None
    similarity: str | None = None
    model: str | None = None
    from_: str | None = None
    # With a model, the texts put before a search's text and a row's ("" for none); None until the table store has
    # taken them from the model (vectors.py's ``_probed``).
    query_prompt: str | None = None
    document_prompt: str | None = None
    # A ref field's (only its): the table of the workspace whose row ids it holds, and what deleting one of those rows
    # does here (ON_DELETE; restrict unless said).
    to: str | None = None
    on_delete: str | None = None

    @property
    def vector_options(self) -> tuple[Any, ...]:
        """What a vector field's values depend on, so none of it changes once the field is made (the
        query prompt is not among them: only searches use it)."""
        return (self.type, self.dimensions, self.similarity, self.model, self.from_, self.document_prompt)

    def to_dict(self) -> dict[str, Any]:
        """As the API shows it and the table's schema record keeps it: a vector field's options only on a vector
        field (model, from and the prompts only when it has a model, and the prompts not for a field made before
        them), ``from_`` as "from"; a ref field's options only on a ref field."""
        out = {k: v for k, v in asdict(self).items() if k not in VECTOR_OPTIONS and k not in REF_OPTIONS}
        if self.type == REF:
            out.update(to=self.to, on_delete=self.on_delete)
        if self.type == VECTOR:
            out.update(dimensions=self.dimensions, similarity=self.similarity)
            if self.model is not None:
                out.update({"model": self.model, "from": self.from_})
                out.update({k: v for k, v in (("query_prompt", self.query_prompt),
                                              ("document_prompt", self.document_prompt)) if v is not None})
        return out

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> Field:
        """What ``to_dict`` gave (a record saved before vector fields lacks their options)."""
        return cls(**{("from_" if k == "from" else k): v for k, v in d.items()})

    def check(self, row: dict[str, Any]) -> None:
        """TableError unless the row's value fits: the type (or a list of it), or absent/null unless required."""
        value = row.get(self.name)
        if value is None:
            if self.required:
                raise TableError(f"{self.name!r} is required")
            return
        if self.type == VECTOR:
            self._check_vector(value)
            return
        what = f"a list of {self.type}" if self.list else self.type
        if self.type == REF:
            what = f"a list of ids of {self.to}" if self.list else f"an id of {self.to}"
        if self.list:
            if not isinstance(value, list):
                raise TableError(f"{self.name!r} is {what}, not {kind_of(value)}")
            for item in value:
                if (item is None and self.type != "any") or not _fits(self.type, item):
                    raise TableError(f"{self.name!r} is {what}: {item!r} is {kind_of(item)}")
        elif not _fits(self.type, value):
            raise TableError(f"{self.name!r} is {what}: {value!r} is {kind_of(value)}")

    def _check_vector(self, value: Any) -> None:
        what = f"a vector of {self.dimensions} numbers"
        if not isinstance(value, list):
            raise TableError(f"{self.name!r} is {what}, not {kind_of(value)}")
        if len(value) != self.dimensions:
            raise TableError(f"{self.name!r} is {what}, not {len(value)}")
        for item in value:
            if not _fits("number", item):
                raise TableError(f"{self.name!r} is {what}: {item!r} is not a finite number")

    def parse(self, raw: str) -> Any:
        """A filter's text, as a query string writes it, as this field's type (an item's, for a list). The rule for a
        query string's text only: a file's cell is read by ingest/cells.py's, which takes what a spreadsheet writes
        (yes, 1, TRUE)."""
        if raw == "null":
            return None
        if self.type in ("string", REF):
            quoted = _json(raw)
            return quoted if isinstance(quoted, str) else raw
        if self.type in ("integer", "number", "boolean"):
            value = _json(raw)
            if value is None or isinstance(value, str) or not _fits(self.type, value):
                raise TableError(f"Filter {self.name}={raw}: the field is {self.type}")
            return value
        return filter_value(raw)


@dataclass(frozen=True)
class TableSchema:
    fields: dict[str, Field] = field(default_factory=dict)
    strict: bool = False
    # A graph table, whose rows edges can join; set when the table is made.
    graph: bool = False
    # A bucket: a table of files, its fields BUCKET's; set when the table is made.
    bucket: bool = False
    # The table's actions by name (actions.py); changed on their own (ddl.py's set_actions), never by a schema put,
    # and not in ``to_dict``.
    actions: dict[str, ActionSpec] = field(default_factory=dict)

    def check(self, row: dict[str, Any]) -> None:
        for f in self.fields.values():
            f.check(row)
        if self.strict:
            extra = [k for k in row if k != "id" and k not in self.fields]
            if extra:
                raise TableError(f"Not fields of this table (its schema is strict): {', '.join(extra)}")

    @property
    def fulltext(self) -> tuple[str, ...]:
        """The full-text fields, by name: one index covers them all, so a search finds its words across them."""
        return tuple(sorted(n for n, f in self.fields.items() if f.fulltext))

    @property
    def vector(self) -> Field | None:
        """The vector field, if the table has one (it has one at most)."""
        return next((f for f in self.fields.values() if f.type == VECTOR), None)

    def to_dict(self) -> dict[str, Any]:
        return {"strict": self.strict, "graph": self.graph, "bucket": self.bucket,
                "fields": [f.to_dict() for _, f in sorted(self.fields.items())]}


EMPTY = TableSchema()

# The longest name a file in a bucket may have, in characters (most file systems' own limit, in bytes).
MAX_FILE_NAME = 255
# A bucket's fields, the same for every bucket: the file's name as uploaded, its size in bytes, the SHA-256 of its
# bytes (hex), its media type as uploaded, when it was uploaded (seconds since the epoch, as a workspace's created),
# and when its bytes reached the bucket's remote (absent until then, and in a bucket without one; buckets/copies.py).
# A file its client made smaller before sending it (the /admin uploader does) also has the SHA-256 and size of the
# file it was made from, as the client said them. Its id is the file's, made by the service. Indexed: the name and
# hashes, to find a file (the original's, to find the same original sent again), the time, to list the newest first,
# and copied, to find the files waiting to be copied. A file may also have fields of its own, as its upload gave them
# (a label, a source: buckets/files.py's check_file_fields), undeclared, so the schema is not strict; only the file
# routes write a bucket's rows all the same.
BUCKET = TableSchema({f.name: f for f in (
    Field("name", "string", required=True, indexed=True),
    Field("size", "integer", required=True),
    Field("sha256", "string", required=True, indexed=True),
    Field("content_type", "string", required=True),
    Field("created", "number", required=True, indexed=True),
    Field("copied", "number", indexed=True),
    Field("original_sha256", "string", indexed=True),
    Field("original_size", "integer"),
)}, strict=False, graph=False, bucket=True)


def column_type(f: Field) -> str:
    """The DuckDB type of the field's column: its type's (``COLUMN``), a list of it (a list of JSON values is one JSON
    array), or a vector's FLOAT[dimensions]."""
    if f.type == VECTOR:
        return f"FLOAT[{int(f.dimensions)}]"
    kind = COLUMN[f.type]
    return kind if not f.list or kind == "JSON" else f"{kind}[]"


def check_field_spec(f: Field) -> Field:
    if f.name == "id":
        raise TableError("id is built in: a string, always indexed and unique")
    if not DECLARED_FIELD.fullmatch(f.name):
        raise TableError(f"Bad field name {f.name!r}: letters, digits and underscores, starting with a letter")
    if f.type not in TYPES:
        raise TableError(f"{f.name}: type is one of {', '.join(TYPES)}")
    if f.type != REF and (f.to is not None or f.on_delete is not None):
        raise TableError(f"{f.name}: to and on_delete are a ref field's")
    if f.type == VECTOR:
        return _check_vector_spec(f)
    if any(getattr(f, option) is not None for option in VECTOR_OPTIONS):
        raise TableError(f"{f.name}: dimensions, similarity, model, from and the prompts are a vector field's")
    if f.type == REF:
        f = _check_ref_spec(f)
    if f.unique:
        f = replace(f, indexed=True)
    if f.indexed and f.type not in INDEXABLE:
        raise TableError(f"{f.name}: only {', '.join(INDEXABLE)} fields can be indexed")
    if f.list and f.unique:
        raise TableError(f"{f.name}: a list field cannot be unique")
    if f.fulltext and (f.type != "string" or f.list):
        raise TableError(f"{f.name}: only a string field (not a list) can be full-text")
    if f.fulltext and f.indexed:
        raise TableError(f"{f.name}: a field is indexed or full-text, not both")
    return f


def _check_ref_spec(f: Field) -> Field:
    """A ref field's spec, with its on_delete filled in (restrict), indexed unless it is a list (DuckDB indexes no
    list). Whether ``to`` is a table it may name is the table store's to say (refs.py)."""
    if not isinstance(f.to, str) or len(f.to) > MAX_NAME or not NAME.fullmatch(f.to):
        raise TableError(f"{f.name}: to names the table of the workspace whose row ids the field holds")
    f = replace(f, on_delete=f.on_delete or "restrict", indexed=not f.list)
    if f.on_delete not in ON_DELETE:
        raise TableError(f"{f.name}: on_delete is one of {', '.join(ON_DELETE)}")
    if f.list and f.on_delete == "cascade":
        raise TableError(f"{f.name}: a list of refs takes a deleted row's id out of the list (unset) or refuses the "
                         "delete (restrict); cascade would delete the row for one id of its list")
    if f.required and not f.list and f.on_delete == "unset":
        raise TableError(f"{f.name}: a required ref cannot be unset when its row is deleted: restrict or cascade")
    return f


def _check_vector_spec(f: Field) -> Field:
    """A vector field's spec, with its similarity filled in (COSINE unless given). Its dimensions may be
    left out when it has a model, until the table store finds them by embedding a probe text."""
    if f.list or f.indexed or f.unique or f.fulltext:
        raise TableError(f"{f.name}: a vector field is never a list, indexed, unique or full-text: a search "
                         "compares every row")
    if f.dimensions is not None and (isinstance(f.dimensions, bool) or not isinstance(f.dimensions, int)
                                     or not 1 <= f.dimensions <= MAX_DIMENSIONS):
        raise TableError(f"{f.name}: dimensions is 1 to {MAX_DIMENSIONS}")
    if f.dimensions is None and f.model is None:
        raise TableError(f"{f.name}: a vector field needs its dimensions, or a model that says them")
    f = replace(f, similarity=f.similarity or "COSINE")
    if f.similarity not in SIMILARITIES:
        raise TableError(f"{f.name}: similarity is one of {', '.join(SIMILARITIES)}")
    if (f.model is None) != (f.from_ is None):
        raise TableError(f"{f.name}: model and from go together: the model embeds the text of the string field from")
    if f.model is not None and (not isinstance(f.model, str) or not f.model.strip() or len(f.model) > 256):
        raise TableError(f"{f.name}: model is an embedding model's ID")
    if f.model is not None and f.required:
        raise TableError(f"{f.name}: a vector embedded from {f.from_} is null in a row without {f.from_}, so it "
                         f"cannot be required; make {f.from_} required instead")
    for prompt in (f.query_prompt, f.document_prompt):
        if prompt is not None and f.model is None:
            raise TableError(f"{f.name}: the prompts go with a model: they are put before the texts it embeds")
        if prompt is not None and (not isinstance(prompt, str) or len(prompt) > MAX_PROMPT):
            raise TableError(f"{f.name}: a prompt is a text of at most {MAX_PROMPT} characters")
    return f


def make_schema(fields: Sequence[Field], strict: bool = False, graph: bool = False, bucket: bool = False) -> TableSchema:
    """A table's schema from its fields; with ``bucket``, a bucket's (``BUCKET``), whose fields are fixed, so none
    are given, and which is never a graph table."""
    if bucket:
        if fields:
            raise TableError(f"A bucket's fields are fixed ({', '.join(BUCKET.fields)}): give none")
        if graph:
            raise TableError("A bucket is a plain table: its rows are files, which relationships do not join")
        return BUCKET
    checked = [check_field_spec(f) for f in fields]
    if len({f.name for f in checked}) != len(checked):
        raise TableError("Each field is declared once")
    # A field is a column, and the database compares column names ignoring case.
    if len({f.name.lower() for f in checked}) != len(checked):
        raise TableError("Field names differ by more than case: the database reads Name and name as one")
    if len(checked) > MAX_FIELDS:
        raise TableError(f"At most {MAX_FIELDS} fields")
    by_name = {f.name: f for f in checked}
    vectors = [f for f in checked if f.type == VECTOR]
    if len(vectors) > 1:
        raise TableError(f"A table has one vector field at most, not {', '.join(f.name for f in vectors)}")
    for f in vectors:
        source = by_name.get(f.from_) if f.from_ is not None else None
        if f.from_ is not None and (source is None or source.type != "string" or source.list):
            raise TableError(f"{f.name}: from names a string field of the table (not a list) to embed: "
                             f"{f.from_!r} is not one")
    return TableSchema(by_name, strict, graph)


def schema_of(*specs: str) -> TableSchema:
    """A schema from "name:type" specs, for the service's own tables: "+" after the type indexes the field,
    "!" makes it unique, "~" full-text, "[]" makes it a list of the type ("tags:string[]", "run_id:string+",
    "seq:integer!", "title:string~")."""
    fields = []
    for spec in specs:
        name, kind = spec.split(":")
        fields.append(Field(name, kind.rstrip("+!~[]"), list="[]" in kind, indexed="+" in kind or "!" in kind,
                            unique="!" in kind, fulltext="~" in kind))
    return make_schema(fields)


def check_name(kind: str, name: str) -> str:
    if len(name) > MAX_NAME or not NAME.fullmatch(name):
        raise TableError(f"Bad {kind} name {name!r}: up to {MAX_NAME} letters, digits and single underscores "
                         "inside, starting with a letter")
    return name


def check_field(name: str) -> str:
    if not FIELD.fullmatch(name):
        raise TableError(f"Bad field name {name!r}: letters, digits and underscores, not starting with a digit")
    return name


def check_filter(name: str) -> tuple[str, str | None]:
    """A filter's name as its field and its operator (None: equality): ``price:gte`` is (price, gte)."""
    if not FILTER.fullmatch(name):
        raise TableError(f"Bad filter {name!r}: a field's name, then maybe a colon and one of "
                         f"{', '.join(OPERATORS)} (price:gte=10)")
    field, _, op = name.partition(":")
    return field, op or None


def check_id(value: Any) -> str:
    if not isinstance(value, str) or not value or len(value) > MAX_ID or value.startswith("_") or "/" in value:
        raise TableError(f"Bad id {value!r}: a string of 1 to {MAX_ID} characters, without '/', not starting with '_'")
    return value


# How deep a row's lists and objects may be nested in one another: well below the depth past which the API cannot
# write its answers (its serializer refuses about 250 deep), so a row the store keeps is one it can give back.
MAX_NESTING = 100


def json_problem(value: Any) -> str | None:
    """What keeps ``value`` (a field's) from being stored: a number that is not finite (NaN, Infinity) anywhere in
    it, which JSON cannot write, or lists and objects nested in one another more than MAX_NESTING deep; None when
    there is nothing. Read without recursion, so no nesting is too deep to read."""
    if isinstance(value, float):
        return None if math.isfinite(value) else f"{value!r} is not a finite number"
    if not isinstance(value, (list, dict)):
        return None
    stack = [(value, 1)]
    while stack:
        item, depth = stack.pop()
        if depth > MAX_NESTING:
            return f"its lists and objects are nested more than {MAX_NESTING} deep"
        for child in item.values() if isinstance(item, dict) else item:
            if isinstance(child, float):
                if not math.isfinite(child):
                    return f"{child!r} is not a finite number"
            elif isinstance(child, (list, dict)):
                stack.append((child, depth + 1))
    return None


def _check_values(values: dict[str, Any], skip: str | None = None) -> None:
    """TableError for a field (but ``skip``, the vector field its own check reads) whose value has a json_problem."""
    for name, value in values.items():
        if name == skip or value is None or isinstance(value, (str, int)):  # a bool is an int
            continue
        problem = json_problem(value)
        if problem is not None:
            raise TableError(f"{name}: {problem}")


def check_row(row: Any, schema: TableSchema = EMPTY) -> dict[str, Any]:
    """``row`` when the table may store it as a row: an object with an id, its field names not reserved, its values
    each one the API can answer with (``json_problem``), and fitting ``schema``; else TableError."""
    if not isinstance(row, dict):
        raise TableError("A row is a JSON object")
    bad = [k for k in row if k.startswith("@")]
    if bad:
        raise TableError(f"Field names starting with @ are reserved: {', '.join(bad)}")
    check_id(row.get("id"))
    vector = schema.vector
    _check_values(row, vector.name if vector is not None else None)
    schema.check(row)
    return row


def check_ref(ref: Any) -> tuple[str, str]:
    """``table/id`` as (table, id)."""
    if not isinstance(ref, str) or ref.count("/") != 1:
        raise TableError(f"Bad row reference {ref!r}: 'table/id'")
    table, row_id = ref.split("/")
    return check_name("table", table), check_id(row_id)


@dataclass(frozen=True)
class EdgeRef:
    type: str
    from_table: str
    from_id: str
    to_table: str
    to_id: str


def check_edge_ref(edge: Any) -> EdgeRef:
    if not isinstance(edge, dict):
        raise TableError("An edge is a JSON object with type, from and to")
    for key in ("type", "from", "to"):
        if key not in edge:
            raise TableError(f"An edge needs {key!r}")
    if not isinstance(edge["type"], str):
        raise TableError("An edge's type is a string")
    return EdgeRef(check_name("edge type", edge["type"]), *check_ref(edge["from"]), *check_ref(edge["to"]))


def check_edge(edge: Any) -> tuple[EdgeRef, dict[str, Any]]:
    """An edge body as its reference and its properties (everything but type, from and to)."""
    ref = check_edge_ref(edge)
    props = {k: v for k, v in edge.items() if k not in ("type", "from", "to")}
    bad = [k for k in props if k.startswith("@")]
    if bad:
        raise TableError(f"Field names starting with @ are reserved: {', '.join(bad)}")
    _check_values(props)
    return ref, props


def check_direction(direction: str) -> str:
    if direction not in DIRECTIONS:
        raise TableError(f"_direction is one of {', '.join(DIRECTIONS)}")
    return direction


def filter_value(raw: str) -> Any:
    """A filter on an undeclared field: JSON numbers, true, false and null as such ("30" quoted is text), else the text."""
    value = _json(raw)
    if value is None and raw != "null":
        return raw
    if isinstance(value, float) and not math.isfinite(value):
        return raw
    return value if isinstance(value, (str, int, float, bool)) or value is None else raw


@dataclass(frozen=True)
class QueryText:
    """A filter's value as a query string writes it (``code=30``, ``code="30"``): text, which ``filter_by`` reads as
    the field's type. The routes that take filters in their query string give them so; every other caller gives the
    value itself."""
    text: str


def filter_in(name: str, declared: Field | None, value: Any) -> list[Any]:
    """The values of a ``name:in`` filter, each as ``filter_by`` reads it: a list, written as JSON in a query
    string."""
    if isinstance(value, QueryText):
        value = _json(value.text)
    if not isinstance(value, list) or not 0 < len(value) <= MAX_IN:
        raise TableError(f"Filter {name}:in: a list of 1 to {MAX_IN} values ({name}:in=[\"a\",\"b\"])")
    return [filter_by(name, declared, v) for v in value]


def filter_by(name: str, declared: Field | None, value: Any) -> Any:
    """A filter's value, as the rows are compared with it. QueryText is read as the declared field's type
    (``Field.parse``), or on a field not declared as ``filter_value`` reads it. Any other value is matched as the value
    it is: a text, a number, true, false or null, of the declared field's type (an item's, for a list), so the text
    "30" or "null" is that text."""
    if declared is not None and declared.type == VECTOR:
        raise TableError(f"Filter {name}: a vector field is searched (POST .../_search), not filtered")
    if isinstance(value, QueryText):
        return declared.parse(value.text) if declared else filter_value(value.text)
    if not (value is None or isinstance(value, (str, int)) or isinstance(value, float) and math.isfinite(value)):
        raise TableError(f"Filter {name}: its value is a text, a number, true, false or null")
    if value is None or declared is None or declared.type in ("any", "object") or _fits(declared.type, value):
        return value
    raise TableError(f"Filter {name}={json.dumps(value)}: the field is {declared.type}")


def words_of(text: str) -> list[str]:
    """The words the full-text index finds in ``text``: lowercased, accents removed, split on what it leaves out
    (IGNORE), as DuckDB's fts splits a row's text."""
    plain = "".join(c for c in unicodedata.normalize("NFKD", text.lower()) if not unicodedata.combining(c))
    return [w for w in re.sub(IGNORE, " ", plain).split(" ") if w]


@dataclass(frozen=True)
class Search:
    """A search box's text read (``search_query``): the words a row must hold (``words``, as the index splits them),
    the words starting so it must hold one of each (``prefixes``), those it must not hold (``excluded``, and
    ``excluded_prefixes``), and the phrases of several words it must hold (``phrases``) or must not (``unwanted``) as
    written, lowercased: the index finds a phrase's words but not their order, so the rows are checked for those. A
    text that only ranks (any_words) has ``rank`` words and nothing a row must hold."""
    words: tuple[str, ...] = ()
    prefixes: tuple[str, ...] = ()
    excluded: tuple[str, ...] = ()
    excluded_prefixes: tuple[str, ...] = ()
    phrases: tuple[str, ...] = ()
    unwanted: tuple[str, ...] = ()
    # Words that rank the rows holding any of them, those holding more and rarer ones higher (BM25).
    rank: tuple[str, ...] = ()
    # What it looks for, lowercased (words, phrases, the starts of word*), to show where a row holds it.
    terms: tuple[str, ...] = field(default=(), compare=False)


def search_query(text: str) -> Search:
    """A search box's text as a search of the full-text fields: every word must be there (in any of them), a
    "quoted phrase" as written, a -word or -"phrase" must not, and word* finds words starting so. Words are as
    the index splits them: on spaces and most punctuation, but a domain, version or address (site.example.com,
    v1.2) is one word. Case and accents do not matter. TableError for text with nothing to find."""
    if len(text) > MAX_SEARCH:
        raise TableError(f"_search is at most {MAX_SEARCH} characters")
    words, prefixes, excluded, excluded_prefixes, phrases, unwanted, terms = [], [], [], [], [], [], []
    for sign, phrase, word in SEARCH_TERM.findall(text):
        stem = word.rstrip("*")
        if word and word != stem:
            split = words_of(stem)
            if len(split) == 1:
                (excluded_prefixes if sign else prefixes).append(split[0])
                if not sign:
                    terms.append(split[0])
                continue
            word = stem  # a * after more than one word goes: they are searched as words
        found = words_of(word or phrase)
        if not found:
            continue  # punctuation alone: the index keeps no word of it
        if not word and len(found) > 1:
            written = " ".join(phrase.lower().replace("\\", " ").split())
            (unwanted if sign else phrases).append(written)
            if not sign:
                terms.append(written)
                words.extend(found)
            continue  # an unwanted phrase's words apart are no reason to leave a row out
        (excluded if sign else words).extend(found)
        if not sign:
            terms.append(" ".join(found))
    if not words and not prefixes and not phrases:
        raise TableError("_search needs a word to find; -excluded words alone find nothing")
    return Search(tuple(dict.fromkeys(words)), tuple(dict.fromkeys(prefixes)), tuple(dict.fromkeys(excluded)),
                  tuple(dict.fromkeys(excluded_prefixes)), tuple(phrases), tuple(unwanted), terms=tuple(terms))


def any_words(text: str) -> Search | None:
    """A text's words as a search that only ranks: the rows holding any of them, those holding more of them and rarer
    ones scoring higher (BM25); its first MAX_ANY_WORDS words. None for a text with no word."""
    words = tuple(dict.fromkeys(words_of(text)))[:MAX_ANY_WORDS]
    return Search(rank=words) if words else None


def merge_patch(target: Any, patch: Any) -> Any:
    """``patch`` applied to ``target`` by JSON Merge Patch (RFC 7396): null removes a field."""
    if not isinstance(patch, dict):
        return patch
    result = dict(target) if isinstance(target, dict) else {}
    for key, value in patch.items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = merge_patch(result.get(key), value)
    return result


BAD_CURSOR = "Bad cursor: pass the 'next' value of the previous page"


def encode_cursor(position: int, key: str = "o") -> str:
    """A page's next: the offset of the next page's first row, or under another ``key`` another place in the order
    (the seq after which evidence search's newest-first pages go on: "s")."""
    return _encoded({key: position})


def decode_cursor(cursor: str, key: str = "o") -> int:
    """The place a page's ``next`` names (``encode_cursor``); TableError (400) for anything else, a number the
    database's integers cannot hold among it."""
    position = _decoded(cursor).get(key)
    if not isinstance(position, int) or not 0 <= position < 2 ** 63:
        raise TableError(BAD_CURSOR)
    return position


def encode_place(*values: Any) -> str:
    """A page's next as the last row's place in an order of several columns: its values of them, which the next page
    goes on after (``Where.after``), whatever was deleted or added before it."""
    return _encoded({"p": list(values)})


def decode_place(cursor: str, *types: type) -> tuple:
    """The place a page's ``next`` names (``encode_place``), a value of each of ``types`` (a float may be written
    as an integer); TableError (400) for anything else."""
    place = _decoded(cursor).get("p")
    if not isinstance(place, list) or len(place) != len(types) or not all(map(_is_a, place, types)):
        raise TableError(BAD_CURSOR)
    return tuple(place)


# The longest cursor that holds a place's values; past it, it names the row by its last key (``next_place``).
MAX_CURSOR = 2048
# The Python type of a value of each DuckDB type a list is ordered by.
PLACE_TYPES: dict[str, type] = {"VARCHAR": str, "BIGINT": int, "DOUBLE": float, "BOOLEAN": bool}


def placed(keys: Sequence[Key]) -> str:
    """The columns that give a row's values of ``keys``, to be selected beside it: ``_k0``, ``_k1``..."""
    return "".join(f", {key.expr} AS _k{i}" for i, key in enumerate(keys))


def _order(keys: Sequence[Key]) -> int:
    """A number that tells one order from another, so a cursor is taken only by the order it was made in."""
    return zlib.crc32(", ".join(map(str, keys)).encode())


def next_place(rows: Sequence[dict[str, Any]], keys: Sequence[Key], limit: int) -> str | None:
    """The next page's cursor when ``rows`` (read with ``placed``, one past ``limit``) hold more than a page: the
    page's last row's values of the keys, and its order's number. When they are longer than MAX_CURSOR (a long text
    sorted by), it names the row by its value of the last key instead (id, unique), and its place is looked up
    (``place_of``). None on the last page."""
    if len(rows) <= limit:
        return None
    last = rows[limit - 1]
    cursor = _encoded({"p": [last[f"_k{i}"] for i in range(len(keys))], "o": _order(keys)})
    return cursor if len(cursor) <= MAX_CURSOR else _encoded({"r": last[f"_k{len(keys) - 1}"], "o": _order(keys)})


def place_of(cursor: str | None, keys: Sequence[Key],
             row_place: Callable[[Any], Sequence[Any] | None] | None = None) -> tuple | None:
    """The place a page's ``next`` names (``next_place``): a value of each key's type, or null where the key may be
    one; for a cursor naming its row, that row's place, from ``row_place`` (None when the row is gone: Conflict, to
    start again). None for no cursor; TableError (400) for anything else, a cursor of another order among it."""
    if cursor is None:
        return None
    value = _decoded(cursor)
    if value.get("o") != _order(keys):
        raise TableError(BAD_CURSOR)
    if "r" in value:
        if row_place is None or value["r"] is None or not _placeable(value["r"], keys[-1]):
            raise TableError(BAD_CURSOR)
        found = row_place(value["r"])
        if found is None:
            raise Conflict("The row this page went on from is gone: start again from the first page")
        return tuple(found)
    place = value.get("p")
    if not isinstance(place, list) or len(place) != len(keys) or not all(map(_placeable, place, keys)):
        raise TableError(BAD_CURSOR)
    return tuple(place)


def _placeable(value: Any, key: Key, kind: str | None = None) -> bool:
    """Whether ``value`` may be a place's value of ``key`` (of ``kind``, an item's type for a list's items)."""
    kind = kind or key.kind
    if value is None:
        return key.nulls is not None
    if kind.endswith("[]"):
        return isinstance(value, list) and all(_placeable(v, key, kind[:-2]) for v in value)
    wanted = PLACE_TYPES.get(kind)
    return wanted is not None and _is_a(value, wanted) and (wanted is bool or not isinstance(value, bool))


def _is_a(value: Any, kind: type) -> bool:
    """Whether ``value`` is of ``kind`` and fits the database: a whole number its integers hold, a string without a
    lone surrogate (a bad escape in the cursor's JSON)."""
    if kind is float:
        return isinstance(value, float) or (isinstance(value, int) and not isinstance(value, bool) and abs(value) < 2 ** 63)
    if kind is str:
        return isinstance(value, str) and value.encode("utf-8", "replace").decode() == value
    if kind is int:
        return isinstance(value, int) and not isinstance(value, bool) and -2 ** 63 <= value < 2 ** 63
    return isinstance(value, kind)


def _encoded(value: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(value).encode()).decode().rstrip("=")


def _decoded(cursor: str) -> dict[str, Any]:
    try:
        value = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (binascii.Error, ValueError, TypeError):
        raise TableError(BAD_CURSOR) from None
    if not isinstance(value, dict):
        raise TableError(BAD_CURSOR)
    return value


def sort_keys(spec: str | None) -> list[tuple[str, bool]]:
    """A list's ``_sort`` (fields, comma-separated, ``-field`` descending) as (field, descending) pairs."""
    if not spec:
        return []
    return [(f.lstrip("-"), f.startswith("-")) for f in (s.strip() for s in spec.split(",")) if f.lstrip("-")]


def observe(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Which fields the rows hold, how often, with which types: a list as ``list<item type>`` (``list<any>``
    when its items differ, ``list`` when it is empty)."""
    present: Counter = Counter()
    types: dict[str, Counter] = {}
    for row in rows:
        for name, value in row.items():
            if name == "id":
                continue
            present[name] += 1
            kind = kind_of(value)
            if kind == "list":
                items = {kind_of(v) for v in value if v is not None}
                kind = "list" if not items else f"list<{items.pop() if len(items) == 1 else 'any'}>"
            types.setdefault(name, Counter())[kind] += 1
    return {"sampled": len(rows), "fields": [
        {"name": n, "present": present[n], "types": dict(types[n].most_common())} for n in sorted(present)]}


def row_type_name(workspace: str, table: str) -> str:
    """The table as messages name it: ``workspace.table``."""
    return f"{workspace}.{table}"


def row_type(workspace: str, table: str) -> str:
    """The table in SQL: its workspace's schema, then itself."""
    return f"{quote(workspace)}.{quote(table)}"


# A table in SQL, for stores that keep their data in /db tables (evals/, evidence/, tasks/, enrichers/, playground/, buckets/).
table_type = row_type


def edges_of(workspace: str) -> str:
    """The table of the workspace's edges in SQL."""
    return f"{quote(workspace)}.{EDGES}"


def fts_schema(workspace: str, table: str) -> str:
    """The schema DuckDB's fts keeps a table's full-text index in (fts_<schema>_<table>), in SQL."""
    return quote(f"fts_{workspace}_{table}")


def check_workspace_name(name: str) -> str:
    """A workspace's name: a name (``check_name``) that DuckDB does not hold already or keep (``RESERVED``)."""
    check_name("workspace", name)
    if name.lower() in RESERVED or name.lower().startswith(RESERVED_PREFIX):
        raise TableError(f"{name!r} is a name the database keeps for itself ({', '.join(RESERVED)} and names starting "
                         f"with {RESERVED_PREFIX}): pick another")
    return name


def ordered(row: dict[str, Any]) -> dict[str, Any]:
    """The row with ``id`` first, as clients expect to see it."""
    return {"id": row.get("id"), **{k: v for k, v in row.items() if k != "id"}}

