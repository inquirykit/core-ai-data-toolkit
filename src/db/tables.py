"""
Tables of JSON rows grouped in workspaces, in the embedded DuckDB database
every store shares (engine.py; one process can open it). This module tells the
model as a whole. TableStore is made of parts, its base classes, each in a
module of its own that tells its detail; graph.py's GraphStore, the store the
service runs, adds edges.

A workspace is a DuckDB schema of its name, plus a record in
``main.tk_workspace`` that may hold a ``label`` (free text). Only the admin
makes or drops one. ``default`` always exists: it is made when the workspaces
are first loaded, and cannot be dropped, though its tables can. The names the
database keeps (main, toolkit, fts_...: schema.RESERVED) are refused, and so is
the database's own name (its file's), which SQL could not tell from a schema's.
Two names that differ only by case are one to DuckDB. The workspaces of the
service's own stores are *managed* (``manage``): the list leaves them out
unless asked.

What the service keeps is written only by the part of it that keeps it. A
managed workspace is its store's, every table of it. A *kept* table (``keep``)
is one whose name starts with a prefix its owner declared (evidence's
``evidence_``), in any workspace; its owner makes it (``ensure_tables``). An
edge type of such a name is the owner's too, since tables and edge types share
a workspace's names. Every write here (rows, edges, a table, a schema, a label,
a drop) takes the writer as ``owner``, and is refused (Forbidden, naming the
keeper) when it touches what another keeps. Dropping a workspace that holds
kept tables or edge types is refused whole, before anything is dropped. /db
passes no owner, so there they are read-only. Stores that write their own types
in SQL (DocumentStore) are not checked.

A *bucket* is a table of files (schema.py) whose rows only its file routes
write (buckets/, as ``owner=FILES``), so each row has its bytes on disk.
Through /db its rows are read as any table's, but a row or edge write is
refused (Forbidden) as for a kept table, and so is a schema put (TableError).
Unlike a kept table, a bucket is the admin's to drop, alone or with its
workspace. Its bytes are in a folder named after its workspace and itself, kept
by ``files`` (buckets/, which api/app.py gives, since db/ cannot import it).
``files`` is asked before a bucket is made: Unavailable when the store was
given none, Conflict when the folder already holds files. It is told when
buckets are dropped, and removes their folders. A bucket whose folder would be
another bucket's on a disk that ignores case is refused too.

A table is the DuckDB table ``"<workspace>"."<table>"``, with a unique ``id``
(ddl.py tells its columns). An admin makes it, or its first write does. Names
are letters, digits and single underscores (never two in a row, nor one at
either end). A table and an edge type of a workspace never share a name, case
aside, and no two tables share the name DuckDB gives their full-text index
(fts_<workspace>_<table>: a_b/c and a/b_c would).

Each table has a schema, empty unless an admin declares one: fields with a type
(a list of it, if ``list``), maybe required, indexed or unique, and ``strict``
to refuse fields not declared. Rows are checked against it here, on every
write, since DuckDB would quietly convert (2.7 into an integer column is 3).
The schema is a record in ``main.tk_table``. A declared field is a typed
column, and an indexed one has an index too, but for a list: DuckDB indexes
none, so its filters scan. Changing the schema checks the rows already there
first.

Some fields and tables do more, each told in its own module:

- a string field marked ``fulltext`` is searched by its words (``_search``),
  with one index per table: rows.py;
- a ``ref`` field holds ids of rows of a table of the workspace, checked on
  every write and followed by deletes and reads: refs.py;
- a table may have one ``vector`` field, embedded by a model from a text field
  and searched for the nearest rows: vectors.py;
- the rows of a *graph* table (``graph``, chosen when it is made) can be joined
  by edges: graph.py;
- a table's *actions* are named changes of one row a client runs (a counter
  added to, fields set on a row that meets a condition): actions.py.

What is kept beside a workspace rather than in it (views/'s views and
dashboards) goes when the workspace is dropped. ``on_drop`` holds whom to tell,
as ``files`` does for buckets, since db/ cannot import those packages; and
``on_vector_added`` whom to tell of a vector field added to a table, whose rows
written before have no vectors (ingest/ fills them).
"""

import threading
from collections.abc import Awaitable, Callable

from .ddl import SCAN_BATCH, Ddl  # noqa: F401
from .engine import Database, Gate, Store
from .refs import BACK_LIMIT, EXPAND_DEPTH, Refs  # noqa: F401
from .rows import Filters, Rows, decoded, words_held  # noqa: F401
from .actions import MAX_ACTIONS, ActionName, ActionSpec  # noqa: F401
from .schema import TableSchema  # noqa: F401
from .vectors import PROBE, VECTOR_MAX_ROWS, Embed, Prompts, Rerank, Vectors  # noqa: F401
from .workspaces import (DEFAULT, FILES, KEPT_PREFIX, UNDECLARED, FileKeeper, Managed, Schemas,  # noqa: F401
                         Workspaces)
# Also importable from here: what the packages above use of schema.py, which they do not import (tests/test_layers.py,
# PUBLIC: db/ is theirs as db, db.tables, db.graph and db.specs).
from .schema import (EMPTY, Conflict, Field, QueryText, TableError, check_id, check_name, decode_cursor, decode_place,  # noqa: F401
                     encode_cursor, encode_place, filter_value, json_problem, make_schema, merge_patch, schema_of, search_query,
                     sort_keys, table_type)
from .schema import (DIRECTIONS, FIELD, FILTER, GRAPH_MAX_EDGES, GRAPH_MAX_NODES, MAX_DEPTH, MAX_DIMENSIONS, MAX_FILE_NAME,  # noqa: F401
                     MAX_K, MAX_NAME, MAX_PROMPT, MAX_SEARCH, NAME, ON_DELETE, SIMILARITIES, TYPES)


class TableStore(Workspaces, Ddl, Refs, Rows, Vectors, Store):
    """The /db tables of every workspace, as the module's docstring tells: its parts are the mixins it is made of,
    which share the state made here."""

    def __init__(self, database: Database, vector_max_rows: int = VECTOR_MAX_ROWS,
                 embed_max_chars: int | None = None, *, embed: Embed | None = None,
                 prompts: Prompts | None = None, rerank: Rerank | None = None):
        super().__init__(database)
        # What vector fields with a model embed with (api/app.py gives the model manager's); None refuses those writes
        # (Unavailable).
        self.embed = embed
        # An embedding model's own prompts, which a vector field made without its prompts takes; None: it has none.
        self.prompts = prompts
        # What a search with a reranker reads its candidates with; None refuses those searches (Unavailable).
        self.rerank = rerank
        self.vector_max_rows = vector_max_rows
        # The longest text the embedder takes (MAX_INPUT_CHARS), so a row with a longer one is refused by name.
        self.embed_max_chars = embed_max_chars
        # What keeps the buckets' bytes; None refuses making a bucket (Unavailable).
        self.files: FileKeeper | None = None
        # Told that a workspace was dropped, while the schema lock is still held (so it is not made again meanwhile):
        # what is kept beside a workspace goes with it (views/, which db/ cannot import: api/app.py adds Views.forget).
        # Blocking; a failure is logged, as the workspace is gone already.
        self.on_drop: list[Callable[[str], None]] = []
        # Told (workspace, table) once a schema change made a vector field with a model: the rows there have none yet
        # (ingest/'s fill, which db/ cannot import: api/app.py adds VectorFill.vector_added). A failure is logged.
        self.on_vector_added: list[Callable[[str, str], Awaitable[None]]] = []
        # Loaded once, kept current by this process's schema changes. Once loaded it is read without the lock,
        # which only schema changes take, so a slow one (a scan of every row, an index build, a drop) holds up the
        # other schema changes and not every request.
        self._schemas: Schemas | None = None
        self._loaded = False
        # workspace -> its edge types
        self._edge_types: dict[str, set] = {}
        # (workspace, table) -> the write its full-text index holds up to (None: no index), when it was last built
        # and how long that took (time.time(), seconds), and a lock per table for its rebuilds (rows.py).
        self._fulltext_seq: dict[tuple[str, str], int | None] = {}
        self._fulltext_built: dict[tuple[str, str], tuple[float, float]] = {}
        self._rebuild_locks: dict[tuple[str, str], threading.Lock] = {}
        # (workspace, table) -> the lock its actions run under, one at a time (rows.py).
        self._acting: dict[tuple[str, str], threading.Lock] = {}
        self._schema_lock = threading.RLock()
        # (workspace, table) of tables a write made and dropped again as it failed (ddl.py's _making), until one is
        # made again: a write that found one there before the drop runs again to make it (rows.py's _fits), where
        # one an admin dropped is gone for it. Changed under the schema lock.
        self._unmade: set[tuple[str, str]] = set()
        # (workspace, table) -> its gate: its writes share it, a change of its schema has it alone (ddl.py). Got under
        # a lock of their own, as writes never take the schema lock.
        self._gates: dict[tuple[str, str], Gate] = {}
        self._gates_lock = threading.Lock()
        # workspace -> its ref lock (refs.py), got under the gates' lock.
        self._ref_locks: dict[str, threading.RLock] = {}
        # Workspaces the service keeps its own data in, as its stores declare them: made by the service, written
        # only by their store, admin-only through /db (api/table_routes.py), never made or dropped there.
        self.managed: dict[str, Managed] = {}
        # The workspaces the database marks as managed, declared by a store of this run or not (UNDECLARED).
        self._marked: set = set()
        # Kept tables: a prefix of table names -> what keeps every table so named, in any workspace (``keep``).
        self.kept: dict[str, str] = {}
