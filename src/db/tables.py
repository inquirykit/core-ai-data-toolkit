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
- a table's *actions* are named writes a client runs (a counter added to,
  fields set on a row that meets a condition, a row made): actions.py.

What is kept beside a workspace rather than in it (views/'s views and
dashboards) goes when the workspace is dropped. ``on_drop`` holds whom to tell,
as ``files`` does for buckets, since db/ cannot import those packages; and
``on_vector_added`` whom to tell of a vector field added to a table, whose rows
written before have no vectors (ingest/ fills them).
"""

from .ddl import SCAN_BATCH, Ddl  # noqa: F401
from .refs import BACK_LIMIT, EXPAND_DEPTH, Refs  # noqa: F401
from .rows import Filters, Rows, check_filters, decoded, split_words, words_held  # noqa: F401
from .actions import ActionName, ActionSpec  # noqa: F401
from .schema import TableSchema  # noqa: F401
from .vectors import PROBE, Embed, Prompts, Rerank, Vectors  # noqa: F401
from .workspaces import (DEFAULT, FILES, KEPT_PREFIX, UNDECLARED, VECTOR_MAX_ROWS, FileKeeper, Managed,  # noqa: F401
                         Schemas, Workspaces)
# Also importable from here: what the packages above use of schema.py, which they do not import (tests/test_layers.py,
# PUBLIC: db/ is theirs as db, db.tables, db.graph and db.specs).
from .schema import (EMPTY, Conflict, Field, QueryText, TableError, check_id, check_name, decode_cursor, decode_place,  # noqa: F401
                     encode_cursor, encode_place, filter_value, json_problem, make_schema, merge_patch, schema_of, search_query,
                     sort_keys, table_type)
from .schema import (BUCKET, DECLARED_FIELD, DIRECTIONS, FIELD, FILTER, GRAPH_MAX_EDGES, GRAPH_MAX_NODES, MAX_DEPTH,  # noqa: F401
                     MAX_DIMENSIONS, MAX_FILE_NAME, MAX_IN, MAX_K, MAX_NAME, MAX_PROMPT, MAX_SEARCH, NAME, ON_DELETE,
                     SIMILARITIES, TYPES)


class TableStore(Ddl, Refs, Rows, Vectors):
    """The /db tables of every workspace, as the module's docstring tells: its parts are the classes it is made of, each
    on Workspaces, which makes the state they share."""
