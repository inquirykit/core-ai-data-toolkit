"""
Reading and writing a table's rows: a part of TableStore (tables.py, where the
model is told). Filters, sorts, full-text search and pages for the lists;
inserts, upserts, patches, deletes and transactions, each checked against the
table's schema and its owner, with unique-key clashes answered as Conflicts
(``_writing``).

A row is stored as its columns: a declared field's in its own, the others
together in ``_rest`` (a JSON object), and ``_seq``, the number of the write
that last changed it (from one sequence, so it grows with every write). Read
back, a row holds the fields it has a value for, as it was written.

Filters are on top-level fields: equality, or the operator written after the
field (``price:gte``, ``status:in``: schema.OPERATORS). A filter's value is matched as the
value it is: a text, a number, true, false or null, of a declared field's type,
so the text "30" is no number. Only the text a query string wrote (QueryText)
is read first, as the field's type (schema.filter_by). On a declared field the
filter is the one predicate it needs (``=``, a comparison, or ``list_contains``
for a list), which the field's index serves when it has one. On a field kept in
``_rest``, a list matches when it holds the value, and any other value must
equal it; a comparison takes the values of its value's kind (numbers, or
texts). Field names and sort keys are checked against
FIELD (filters against FILTER) before they reach SQL, and values always go in
as parameters.

A table's ``fulltext`` fields share one index (DuckDB's fts, BM25). A search
(``_search``, read by schema.search_query) finds the rows that hold its words
in any of them, the best match first unless sorted otherwise.

The index does not follow writes: it holds the rows as they were when it was
built, and beside it (HELD) the ``_seq`` each one had then. No other row has
that number, nor the row's next write, so a row with one of them is as the
index holds it. A search reads the index for those rows, and scans the others
for the same words, split as the index splits them (schema.words_of, IGNORE).
So a row is found as soon as its write commits, even a write that took its
number before the build and committed after it (a sequence is not part of a
transaction). Those rows have no score yet, and come first. A search rebuilds
the index when a row was written since it was built (a ``_seq`` past the newest
it saw), unless it was rebuilt a moment ago (within REBUILD_SPACING times what
the last build took). So a table written all the time is rebuilt about a
twentieth of the time at most.
"""

import functools
import json
import logging
import re
import threading
import time
from contextlib import ExitStack, contextmanager
from typing import Any
from collections.abc import Iterable, Iterator, Sequence

import duckdb

from core.errors import Refused

from .actions import ActionSpec, check_inc, described, resolved
from .engine import SEQUENCE, Clash, Conn, Key, Where, last_try, on_pool, quote, retried
from .workspaces import Workspaces
from .refs import expand_tree
from .schema import (column_type, edges_of, fts_schema, ordered, row_type, check_edge, check_edge_ref, EdgeRef, check_field, check_filter, check_name, check_row, Conflict, EMPTY, next_place, place_of, placed,
    Field, filter_by, filter_in, IGNORE, MAX_ANY_WORDS, merge_patch, OPERATORS, words_of, NotFound, Search, search_query, TableError, TABLES, TableSchema)
import builtins

logger = logging.getLogger(__name__)

# A unique value held twice, as DuckDB says it: as the statement runs (naming the field), or when two rows of the same
# transaction hold it, or at the commit when another transaction stored it meanwhile (naming the value only).
DUPLICATE = re.compile(r'Duplicate key "([^":]+): (.*?)" violates')
DUPLICATE_AT_COMMIT = re.compile(r'(?:PRIMARY KEY or UNIQUE )?constraint violation: duplicate key "(.*?)"', re.I)
# A search waits for the full-text index to be rebuilt when rows changed since its last build, unless that build was
# less than this many times its own length ago: about a twentieth of the time at most goes to rebuilding.
REBUILD_SPACING = 20
# A rebuild of a table with no rows records this as the write it holds up to.
NO_ROWS = -1
# The table, in a full-text index's schema, of the rows it holds: their write numbers (_seq) as it was built. So a
# store's own UPDATE of a full-text field gives the row a new number, as a write here does (evidence's search rows).
HELD = "tk_held"


Filters = Sequence[tuple[str, Any]]  # (field, or field:operator; the value as it is, or QueryText)
# A row's id, filtered as a declared string field is.
ID = Field("id", "string")


Sort = Sequence[tuple[str, bool]]  # (field, descending)


Row = dict[str, Any]


def _ends(refs: Iterable[EdgeRef]) -> list[str]:
    """The names an edge write touches: each edge's type and the tables at its ends."""
    return [name for ref in refs for name in (ref.type, ref.from_table, ref.to_table)]


def decoded(raw: dict[str, Any], vector: str | None = None) -> Row:
    """A row as the database gives it (its columns), as it was written: the fields with a value, ``_rest``'s among
    them (a declared field written as null is noted there, ``_encoded``), without ``_seq`` and a search's ``_score``.
    A column's NULL alone is no field."""
    row = {k: v for k, v in raw.items() if v is not None and not k.startswith("_") and k != vector}
    rest = raw.get("_rest")
    if isinstance(rest, dict):
        row.update({k: v for k, v in rest.items() if k not in row and k != vector})
    return row


def split_words(text: str) -> str:
    """SQL for the words of the text ``text`` (SQL) as the full-text index splits them (schema.words_of): between
    spaces, a space at either end, so ``contains(…, ' word ')`` finds a word and ``contains(…, ' start')`` a word
    starting so."""
    return f"(' ' || regexp_replace(strip_accents(lower(coalesce({text}, ''))), '{IGNORE}', ' ', 'g') || ' ')"


def _words(fields: Sequence[str]) -> str:
    """SQL for a row's full-text fields' words (split_words)."""
    return split_words("concat_ws(' ', " + ", ".join(quote(f) for f in fields) + ")")


def words_held(words: str, text: str) -> tuple[str, dict[str, Any]]:
    """The condition that ``words`` (SQL: text split by split_words, such as a column kept so) holds every word of
    ``text``, and its parameters: a scan, for text with no index (traces). One that holds nothing when the text has
    no word."""
    found = list(dict.fromkeys(words_of(text)))
    if not found:
        return "false", {}
    params = {f"_word{i}": w for i, w in enumerate(found)}
    return "(" + " AND ".join(f"contains({words}, ' ' || $_word{i} || ' ')" for i in range(len(found))) + ")", params


class Rows(Workspaces):
    """TableStore's reads and writes of rows (a part of TableStore: tables.py)."""

    @contextmanager
    def _writing(self, workspace: str = "", tables: Iterable[str] = (), deleting: Iterable[str] = ()) -> Iterator[Conn]:
        """A transaction whose unique-key clashes (within it, or with a concurrent writer) are Conflicts. It holds
        the gates of the tables whose rows it writes (``tables``), so their schemas do not change meanwhile (ddl.py);
        it waits for a change under way, after which the rows are checked again (``_fits``). One that writes a joined
        table also holds the workspace's ref lock and the gates of all its joined tables, which its refs' checks and
        cascades read and write (refs.py). The gate of a graph table it deletes rows of (``deleting``) it holds
        alone: an edge put at a row as the row is deleted sees the row, the delete does not see the edge, and DuckDB
        finds no clash between them. On a write's last try (``last_try``) it holds every gate alone, so no other
        write clashes with it."""
        db = self._db()
        tables, deleting = set(tables), set(deleting)
        joined = bool(tables & self._joined(workspace))
        with ExitStack() as gates:
            if joined:
                gates.enter_context(self._ref_lock(workspace))
                # Stable now: what is joined changes only under the lock.
                tables |= self._joined(workspace)
            for table in sorted(tables):
                gate = self._gate(workspace, table)
                alone = last_try() or (table in deleting and self._schema(workspace, table).graph)
                gates.enter_context(gate.alone() if alone else gate.shared())
            if not joined and tables & self._joined(workspace):
                raise Clash("A ref to a table this write touches was declared meanwhile; send it again")
            try:
                with db.transaction():
                    yield db
            except (duckdb.ConstraintException, duckdb.TransactionException) as e:
                text = str(e)
                # A key (a row's id, an edge's ends and type) stored by a write that committed meanwhile, which this
                # one could not see: it runs again (``retried``) and finds it. A write never stores a key twice.
                if "violates primary key" in text or (isinstance(e, duckdb.TransactionException)
                                                      and DUPLICATE_AT_COMMIT.search(text)):
                    raise Clash("Another write stored the same row or edge at the same time; send it again") from None
                found = DUPLICATE.search(text)
                if found:
                    name, value = found.groups()
                    raise Conflict(f"Another row already has {name} = {value!r}, and {name} is unique") from None
                at_commit = DUPLICATE_AT_COMMIT.search(text)
                if at_commit:
                    raise Conflict(f"Two rows would hold the unique value {at_commit.group(1)!r}") from None
                if isinstance(e, duckdb.ConstraintException):
                    raise TableError(f"The write breaks a rule of the table: {e}") from None
                raise

    def _fits(self, workspace: str, puts: dict[str, list[Row]], checked: dict[str, TableSchema],
              merge: bool = False) -> None:
        """Check the rows again where their table's schema is no longer the one they were checked against
        (``checked``), as it changed while the write waited at its gate: within ``_writing``, where it cannot
        change again. NotFound when the table was dropped meanwhile; a Clash, which runs the write again to make it,
        when the write that made it dropped it again as it failed (``_unmade``). Rows to ``merge`` are checked once
        merged."""
        for table, rows in puts.items():
            if rows and not self._has(workspace, table):
                if (workspace, table) in self._unmade:
                    raise Clash(f"{workspace}/{table} was made by a write that failed and dropped it; send it again")
                raise NotFound(f"{workspace}/{table} was dropped while the write waited for it")
            schema = self._schema(workspace, table)
            if not merge and schema is not checked.get(table):
                for row in rows:
                    check_row(row, schema)

    # ------------------------------------------------------------ the rows' columns
    def _read_rows(self, workspace: str, table: str, rest: str, params: dict[str, Any], *, vector: bool = False,
                   source: str | None = None) -> list[Row]:
        """The table's rows ``rest`` selects (its WHERE, ORDER BY, LIMIT), decoded; without the vector field, whose
        hundreds of numbers a row are read only with the row alone (``_get``), unless ``vector``. ``source`` is what
        they are read from, when not the table itself (a search's, which adds its score)."""
        rows, leave_out = self._raw_rows(workspace, table, rest, params, vector=vector, source=source)
        return [decoded(r, leave_out) for r in rows]

    def _raw_rows(self, workspace: str, table: str, rest: str, params: dict[str, Any], *, vector: bool = False,
                  source: str | None = None, also: str = "") -> tuple[list[dict[str, Any]], str | None]:
        """``_read_rows``'s rows as the database gives them, with the columns ``also`` adds (``, expr AS _name``,
        which ``decoded`` leaves out), and the vector field left out (None when none)."""
        field = self._schema(workspace, table).vector
        leave_out = field.name if field is not None and not vector else None
        columns = f"* EXCLUDE ({quote(leave_out)})" if leave_out else "*"
        return self._query(f"SELECT {columns}{also} FROM {source or row_type(workspace, table)}{rest}", params), leave_out

    def _encoded(self, workspace: str, table: str, rows: Sequence[Row]) -> tuple[str, list[str], dict[str, Any]]:
        """The rows as one INSERT takes them: ``INSERT INTO … SELECT`` each column's values as a list, unnested
        together, so a thousand rows are one statement, not a thousand; and the columns' names. The fields a row does
        not declare go into ``_rest``. Each row gets its ``_seq`` in the order given."""
        schema = self._schema(workspace, table)
        names, columns, params = ["id"], ["unnest($id::VARCHAR[])"], {"id": [row["id"] for row in rows]}
        for i, (name, f) in enumerate(schema.fields.items()):
            kind = column_type(f)
            names.append(quote(name))
            values = [row.get(name) for row in rows]
            if kind == "JSON":
                columns.append(f"unnest($c{i}::VARCHAR[])::JSON")
                values = [None if value is None else json.dumps(value) for value in values]
            else:
                columns.append(f"unnest($c{i}::{kind}[])")
            params[f"c{i}"] = values
        rests = []
        for row in rows:
            extra = {k: v for k, v in row.items() if k != "id" and k not in schema.fields}
            # A declared field written as null is kept as written: its column is NULL either way, so the null is noted
            # among the rest, and the row reads back with it (``decoded``) where a field never written stays out.
            extra.update({k: None for k in schema.fields if k in row and row[k] is None})
            rests.append(json.dumps(extra) if extra else None)
        names += ["_rest", "_seq"]
        columns += ["unnest($rest::VARCHAR[])::JSON", f"nextval('{SEQUENCE}')"]
        params["rest"] = rests
        return f"INSERT INTO {row_type(workspace, table)} ({', '.join(names)}) SELECT {', '.join(columns)}", names, params

    def _put(self, db: Conn, workspace: str, table: str, rows: Sequence[Row], renumber: bool = True) -> None:
        """Store the rows whole, each replacing any with its id: of rows sharing an id the last, at its place (a
        statement may not change a row twice), so it ends as one write after another would leave it. A unique value
        is checked once the whole statement is in, not row by row: rows handing values on among themselves (a takes
        b's, b a new one) are stored, where one write after another would have refused the first. A row replaced
        keeps its write number (``_seq``) without ``renumber``: an action's count, which is no new row."""
        last: dict[str, Row] = {}
        for row in reversed(rows):
            last.setdefault(row["id"], row)
        if not last:
            return
        insert, names, params = self._encoded(workspace, table, list(reversed(last.values())))
        updates = ", ".join(f"{n} = excluded.{n}" for n in names if n != "id" and (renumber or n != "_seq"))
        db.execute(f"{insert} ON CONFLICT (id) DO UPDATE SET {updates}", params)

    def _add(self, db: Conn, workspace: str, table: str, row: Row) -> None:
        """Store a new row: a Conflict (``_writing``) when its id is taken."""
        insert, _, params = self._encoded(workspace, table, [row])
        db.execute(insert, params)

    def write_rows(self, db: Conn, workspace: str, table: str, rows: Sequence[Row]) -> None:
        """For a store that keeps its rows in this table: store ``rows`` whole on ``db``, in the store's transaction,
        each replacing any with its id, as a write here does (unchecked: the store's rows are its own). It takes no gate
        (ddl.py): the store's tables change only as it declares them, before it writes. Blocking."""
        self._put(db, workspace, table, rows)

    def write_row(self, db: Conn, workspace: str, table: str, row: Row) -> None:
        """``write_rows`` of one row."""
        self._put(db, workspace, table, [row])

    def add_rows(self, db: Conn, workspace: str, table: str, rows: Sequence[Row]) -> list[dict[str, Any]]:
        """``write_rows`` of rows whose ids are new, which none can have: a plain insert, without the replacing that
        costs a write about twice as long (an error when an id is taken). The rows as stored, their columns as a
        ``SELECT *`` reads them (``decoded`` makes them the rows). Blocking."""
        insert, _, params = self._encoded(workspace, table, list(rows))
        return db.rows(f"{insert} RETURNING *", params)

    def _delete_ids(self, db: Conn, workspace: str, table: str, ids: list[str]) -> int:
        """Delete these rows, and the edges at them: how many rows were there to delete."""
        if self._schema(workspace, table).graph:
            db.execute(f"DELETE FROM {edges_of(workspace)} WHERE (from_table = $t AND from_id = ANY($ids)) OR "
                       "(to_table = $t AND to_id = ANY($ids))", {"t": table, "ids": ids})
        return db.execute(f"DELETE FROM {row_type(workspace, table)} WHERE id = ANY($ids)", {"ids": ids})

    # ---------------------------------------------------------------- filters
    @staticmethod
    def _where(filters: Filters, schema: TableSchema, rest: str = "_rest",
               ids: bool = True) -> tuple[list[str], dict[str, Any]]:
        """The filters as conditions and their parameters, each value as ``filter_by`` reads it: on a declared field
        (``id`` among them), equality as its type (a list holding the value); on another, its JSON value equal to the
        value's, or a list of them holding it. ``field:ne`` is the opposite of equality, a row without the field among
        those it keeps; ``field:gt`` (gte, lt, lte) compares a number or a text, as the field's type on a declared one,
        else with the values of the same kind (a number with numbers, a text with texts); ``field:in`` is equality
        with any of a list's values.

        ``rest`` is the JSON column the fields not declared are in: a row's ``_rest``, or an edge's ``props``, whose
        properties have no ``id`` column (``ids`` False: an ``id`` there is a property like any other)."""
        terms, params = [], {}
        for i, (key, given) in enumerate(filters):
            name, op = check_filter(key)
            declared = ID if name == "id" and ids else schema.fields.get(name)
            if op == "in":
                values = filter_in(name, declared, given)
                params.update({f"v{i}_{j}": v for j, v in enumerate(values)})
                terms.append("(" + " OR ".join(Rows._equal(name, declared, v, f"v{i}_{j}", rest)
                                               for j, v in enumerate(values)) + ")")
                continue
            value = filter_by(name, declared, given)
            if op not in (None, "ne"):
                terms.append(Rows._compared(name, declared, op, value, f"v{i}", rest))
                params[f"v{i}"] = value
                continue
            term = Rows._equal(name, declared, value, f"v{i}", rest)
            if value is not None:
                params[f"v{i}"] = value
            # NULL (no value to compare) counts as not equal.
            terms.append(f"({term}) IS NOT TRUE" if op == "ne" else term)
        return terms, params

    @staticmethod
    def _equal(name: str, declared: Field | None, value: Any, param: str, rest: str = "_rest") -> str:
        """The condition that the field's value equals ``$param``, ``value`` (a list holding it), or is null."""
        if declared and column_type(declared) != "JSON":
            col = quote(name)
            if value is None:
                return f"{col} IS NULL"
            return f"list_contains({col}, ${param})" if declared.list else f"{col} = ${param}"
        json_value = Rows._json_value(name, declared, rest)
        if value is None:
            return f"({json_value} IS NULL OR json_type({json_value}) = 'NULL')"
        return (f"(CASE WHEN json_type({json_value}) = 'ARRAY' THEN list_contains(CAST({json_value} AS "
                f"JSON[]), to_json(${param})) ELSE {json_value} = to_json(${param}) END)")

    @staticmethod
    def _json_value(name: str, declared: Field | None, rest: str = "_rest") -> str:
        """SQL for a field's value as JSON: a declared JSON column's, or the field's in ``rest`` (``_rest``, or an
        edge's ``props``). Read back through ->, which writes the JSON as to_json does: a letter beyond ASCII as
        itself, where json.dumps wrote an escape."""
        return f"({quote(name)} -> '$')" if declared else f"({rest} -> '$.\"{name}\"')"

    @staticmethod
    def _compared(name: str, declared: Field | None, op: str, value: Any, param: str, rest: str = "_rest") -> str:
        """The condition that the field's value is greater (or less...) than ``$param``, ``value``."""
        if value is None or isinstance(value, bool) or not isinstance(value, (int, float, str)):
            raise TableError(f"Filter {name}:{op}: compare a number or a text")
        if declared and declared.list:
            raise TableError(f"Filter {name}:{op}: {name} is a list, filtered by =, :ne and :in")
        sign = OPERATORS[op]
        if declared and column_type(declared) != "JSON":
            return f"{quote(name)} {sign} ${param}"
        json_value = Rows._json_value(name, declared, rest)
        if isinstance(value, str):
            return f"(CASE WHEN json_type({json_value}) = 'VARCHAR' THEN {json_value} ->> '$' END) {sign} ${param}"
        return (f"(CASE WHEN json_type({json_value}) IN ('UBIGINT', 'BIGINT', 'DOUBLE') THEN ({json_value} ->> '$')"
                f"::DOUBLE END) {sign} ${param}")

    @staticmethod
    def _sort_keys(schema: TableSchema, name: str, desc: bool, rest: str = "_rest") -> list[Key]:
        """A field to sort by, as the keys of an order: its column (a JSON one's by its text, as DuckDB orders it); an
        undeclared one's (in ``rest``: ``_rest``, or an edge's ``props``) numbers by their value, then its other
        values by their text."""
        check_field(name)
        f = schema.fields.get(name)
        if f is not None:
            kind = column_type(f)
            return [Key(f"{quote(name)}::VARCHAR", "VARCHAR", desc) if kind == "JSON" else Key(quote(name), kind, desc)]
        value = f"({rest} -> '$.\"{name}\"')"
        number = f"(CASE WHEN json_type({value}) IN ('UBIGINT', 'BIGINT', 'DOUBLE') THEN ({value} ->> '$')::DOUBLE END)"
        return [Key(number, "DOUBLE", desc), Key(f"({value} ->> '$')", "VARCHAR", desc)]

    # -------------------------------------------------------------- full-text
    def _fulltext_lock(self, workspace: str, table: str) -> threading.Lock:
        with self._schema_lock:
            return self._rebuild_locks.setdefault((workspace, table), threading.Lock())

    def _fresh_index(self, workspace: str, table: str) -> int | None:
        """The write the table's full-text index holds up to, rebuilt first when rows changed since and the last build
        was not just now (REBUILD_SPACING); None while it has no index."""
        key = (workspace, table)
        built = self._fulltext_seq.get(key)
        latest = self._query(f"SELECT coalesce(max(_seq), {NO_ROWS}) AS s FROM {row_type(workspace, table)}")[0]["s"]
        if built is not None and latest <= built:
            return built
        at, took = self._fulltext_built.get(key, (0.0, 0.0))
        if built is not None and time.time() - at < REBUILD_SPACING * took:
            return built
        with self._fulltext_lock(workspace, table):
            if self._fulltext_seq.get(key) != built:
                return self._fulltext_seq.get(key)  # another search rebuilt it meanwhile
            return self._rebuild_index(workspace, table)

    def _rebuild_index(self, workspace: str, table: str) -> int | None:
        """Build the table's full-text index again over every row, and note the write it holds up to."""
        fields = self._schema(workspace, table).fulltext
        if not fields:
            return None
        start = time.monotonic()
        db = self._db()
        t = row_type(workspace, table)
        with db.transaction():
            # The index, the rows it holds and the number are read in one transaction, so they agree.
            seq = db.rows(f"SELECT coalesce(max(_seq), {NO_ROWS}) AS s FROM {t}")[0]["s"]
            name = t.replace("'", "''")
            columns = ", ".join(f"'{f}'" for f in fields)
            db.execute(f"PRAGMA create_fts_index('{name}', 'id', {columns}, stemmer = 'none', stopwords = 'none', "
                       f"ignore = '{IGNORE}', overwrite = 1)")
            db.execute(f"CREATE OR REPLACE TABLE {fts_schema(workspace, table)}.{HELD} AS SELECT _seq FROM {t}")
            db.execute(f"UPDATE {TABLES} SET fts_seq = $s WHERE workspace = $n AND name = $t",
                       {"s": seq, "n": workspace, "t": table})
        self._fulltext_seq[(workspace, table)] = seq
        self._fulltext_built[(workspace, table)] = (time.time(), time.monotonic() - start)
        return seq

    def searching(self, workspace: str, table: str, found: Search | None = None,
                  rank: Search | None = None) -> tuple[str, list[str], dict[str, Any]]:
        """What a search of the table's full-text fields reads from and the conditions a row must meet, with their
        parameters: the table with its rows' ``_score`` (BM25, higher better; NULL for a row the index does not hold
        as it is now, which comes first: ORDER BY _score DESC NULLS FIRST), for ``found`` (schema.search_query) and the
        words ``rank`` ranks by (schema.any_words: a row holds one of them). TableError for a table
        with no full-text field. For TableStore's lists, and for stores that search their own tables in SQL
        (evidence/store.py). Blocking: it may rebuild the index first."""
        fields = self._schema(workspace, table).fulltext
        if not fields:
            raise TableError(f"{table} has no full-text field to search: make a string field full-text in its schema")
        words = _words(fields)
        terms: list[str] = []
        params: dict[str, Any] = {}

        def holds(word: str, name: str, start_only: bool = False) -> str:
            params[name] = word
            after = "" if start_only else " || ' '"
            return f"contains({words}, ' ' || ${name}{after})"

        if found is not None:
            terms += [f"NOT {holds(w, f'_fx{i}')}" for i, w in enumerate(found.excluded)]
            terms += [holds(p, f"_fp{i}", start_only=True) for i, p in enumerate(found.prefixes)]
            terms += [f"NOT {holds(p, f'_fq{i}', start_only=True)}" for i, p in enumerate(found.excluded_prefixes)]
            for i, (phrase, wanted) in enumerate([(p, True) for p in found.phrases] + [(p, False) for p in found.unwanted]):
                params[f"_fh{i}"] = phrase
                any_field = " OR ".join(f"contains(lower(coalesce({quote(f)}, '')), $_fh{i})" for f in fields)
                terms.append(f"({any_field})" if wanted else f"NOT ({any_field})")
        must = found.words if found is not None else ()
        any_of = rank.rank if rank is not None else ()
        # The words a row must hold, every one of the search's and one of those it is ranked by: each as the index
        # matches them (all of them, or any) and as a row it does not hold is scanned for them.
        wanted = []
        if must:
            wanted.append((" ".join(must), 1, " AND ".join(holds(w, f"_fw{i}") for i, w in enumerate(must))))
        if any_of:
            wanted.append((" ".join(any_of), 0,
                           "(" + " OR ".join(holds(w, f"_fr{i}") for i, w in enumerate(any_of)) + ")"))
        ranking = (" ".join(any_of), 0) if any_of else ((" ".join(must), 1) if must else None)
        built = self._fresh_index(workspace, table)
        t = row_type(workspace, table)
        if built is None:
            # No index yet: every row is scanned, none scored.
            terms += [scanned for _, _, scanned in wanted]
            return f"(SELECT *, NULL::DOUBLE AS _score FROM {t})", terms, params
        index = fts_schema(workspace, table)
        # A row the index holds as it is now: its write number is one the index saw (``_held``).
        held = "(h._seq IS NOT NULL)"
        if rank is None and found is not None and found.prefixes:
            # BM25 scores words, not their starts: a word* scores as the index's words that start so, the commonest
            # first, any of them (with the search's words too).
            started = [r["term"] for p in found.prefixes for r in self._query(
                f"SELECT term FROM {index}.dict WHERE starts_with(term, $p) ORDER BY df DESC, term LIMIT {MAX_ANY_WORDS}",
                {"p": p})]
            if started:
                ranking = (" ".join([*must, *started]), 0)
        for i, (query, conjunctive, scanned) in enumerate(wanted):
            params[f"_fm{i}"] = query
            terms.append(f"(CASE WHEN _held THEN {index}.match_bm25(id, $_fm{i}, conjunctive := {conjunctive}) "
                         f"IS NOT NULL ELSE {scanned} END)")
        score = "NULL::DOUBLE"
        if ranking is not None:
            params["_fs"] = ranking[0]
            # A row the index holds scores 0 when it has none of the words it is ranked by (one a word* finds by a
            # word past those that rank it), so it comes after the others, not first with the unscored.
            score = (f"CASE WHEN {held} THEN coalesce({index}.match_bm25(r.id, $_fs, conjunctive := {ranking[1]}), 0) "
                     "END")
        return (f"(SELECT r.*, {held} AS _held, {score} AS _score FROM {t} AS r "
                f"LEFT JOIN {index}.{HELD} AS h ON h._seq = r._seq)"), terms, params

    # ------------------------------------------------------------------ reads
    def _filtered(self, workspace: str, table: str, filters: Filters, search: str | None,
                  rank: Search | None = None) -> tuple[str | None, str, dict[str, Any]]:
        """What a list of rows reads from (None: the table) and its WHERE, with the parameters."""
        schema = self._schema(workspace, table)
        terms, params = self._where(filters, schema)
        source = None
        if search is not None or rank is not None:
            source, words, more = self.searching(workspace, table, search_query(search) if search is not None else None,
                                                 rank)
            terms, params = terms + words, {**params, **more}
        return source, (" WHERE " + " AND ".join(terms) if terms else ""), params

    def _count(self, workspace: str, table: str, filters: Filters = (), search: str | None = None) -> int:
        if not self._has(workspace, table):
            return 0
        source, where, params = self._filtered(workspace, table, filters, search)
        rows = self._query(f"SELECT count(*) AS n FROM {source or row_type(workspace, table)}{where}", params)
        return rows[0]["n"] if rows else 0

    def _list(self, workspace: str, table: str, filters: Filters = (), sort: Sort = (), limit: int = 100,
              cursor: str | None = None, search: str | None = None,
              expand: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """One page of rows the filters (and the search, the best match first unless sorted) select, going on after
        the row the ``cursor`` names, each with what its ``expand`` paths reach (refs.py), and the cursor of the next
        page (None on the last): the page's last row's place in the order, so a row added or deleted before it never
        makes the next page skip or repeat one."""
        if not self._has(workspace, table):
            return [], None
        schema = self._schema(workspace, table)
        if schema.vector is not None and any(f == schema.vector.name for f, _ in sort):
            raise TableError(f"{schema.vector.name} is a vector field: rows are not sorted by it")
        keys = [key for f, desc in sort if f != "id" for key in self._sort_keys(schema, f, desc)]
        if search is not None and not sort:
            keys.append(Key("_score", "DOUBLE", desc=True, nulls="first"))
        # id last breaks ties, so the order is total and a place names one row.
        keys.append(Key("id", desc=next((desc for f, desc in sort if f == "id"), False), nulls=None))
        source, where, params = self._filtered(workspace, table, filters, search)
        read = source or row_type(workspace, table)

        def row_place(row_id: str) -> list[Any] | None:
            found = self._query(f"SELECT {placed(keys)[2:]} FROM {read}{where or ' WHERE true'} AND id = $_at",
                                {**params, "_at": row_id})
            return [found[0][f"_k{i}"] for i in range(len(keys))] if found else None

        past = Where().beyond(keys, place_of(cursor, keys, row_place))
        if past.terms:
            where = f"{where} AND {past.terms[0]}" if where else f" WHERE {past.terms[0]}"
        params.update(past.params, _limit=limit + 1)
        plan = self._plan(workspace, table, expand_tree(expand)) if expand else []
        raw, leave_out = self._raw_rows(workspace, table, f"{where} ORDER BY {', '.join(map(str, keys))} LIMIT $_limit",
                                        params, source=source, also=placed(keys))
        page = [ordered(decoded(r, leave_out)) for r in raw[:limit]]
        self._expand_rows(workspace, page, plan, [0])
        return page, next_place(raw, keys, limit)

    async def list(self, workspace: str, table: str, filters: Filters = (), sort: Sort = (), limit: int = 100,
                   cursor: str | None = None, search: str | None = None,
                   expand: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """``_list``; one with a ``search`` is a long call (Database), since it may rebuild the table's index first."""
        return await self._run(functools.partial(self._list, workspace, table, filters, sort, limit, cursor, search,
                                                 expand), long=search is not None)

    async def count(self, workspace: str, table: str, filters: Filters = (), search: str | None = None) -> int:
        """``_count``; one with a ``search`` is a long call, as ``list``'s is."""
        return await self._run(functools.partial(self._count, workspace, table, filters, search), long=search is not None)

    def _page_after(self, workspace: str, table: str, filters: Filters, search: str | None, after: str | None,
                    limit: int) -> builtins.list[Row]:
        """Up to ``limit`` rows the filters and the search select, without their vector, by id, after the id ``after``
        (from the first with None): a whole table read a page at a time, each from where the last ended, so a page
        costs the same however far in it is (an export)."""
        if not self._has(workspace, table):
            return []
        source, where, params = self._filtered(workspace, table, filters, search)
        if after is not None:
            where += f"{' AND' if where else ' WHERE'} id > $_after"
            params["_after"] = after
        params["_limit"] = limit
        rows = self._read_rows(workspace, table, f"{where} ORDER BY id LIMIT $_limit", params, source=source)
        return [ordered(r) for r in rows]

    async def page_after(self, workspace: str, table: str, filters: Filters = (), search: str | None = None,
                         after: str | None = None, limit: int = 1000) -> builtins.list[Row]:
        """``_page_after``; one with a ``search`` is a long call, as ``list``'s is."""
        return await self._run(functools.partial(self._page_after, workspace, table, filters, search, after, limit),
                               long=search is not None)

    def _undeclared(self, workspace: str, table: str, filters: Filters, search: str | None) -> builtins.list[str]:
        """The fields not declared that the rows the filters and the search select hold, by name."""
        if not self._has(workspace, table):
            return []
        source, where, params = self._filtered(workspace, table, filters, search)
        rows = self._query(f"SELECT DISTINCT unnest(json_keys(_rest)) AS k FROM {source or row_type(workspace, table)}"
                           f"{where} ORDER BY k", params)
        declared = self._schema(workspace, table).fields
        return [r["k"] for r in rows if r["k"] not in declared]

    async def undeclared(self, workspace: str, table: str, filters: Filters = (),
                         search: str | None = None) -> builtins.list[str]:
        """``_undeclared``: a scan of every row the filters select, a long call."""
        return await self._run(functools.partial(self._undeclared, workspace, table, filters, search), long=True)

    def _get(self, workspace: str, table: str, row_id: str, db: Conn | None = None) -> dict[str, Any] | None:
        """The row, whole: its vector too."""
        if not self._has(workspace, table):
            return None
        rows = self._query(f"SELECT * FROM {row_type(workspace, table)} WHERE id = $id", {"id": row_id}, db)
        return ordered(decoded(rows[0])) if rows else None

    def _get_expanded(self, workspace: str, table: str, row_id: str, expand: str | None) -> dict[str, Any]:
        plan = self._plan(workspace, table, expand_tree(expand)) if expand else []
        row = self._get(workspace, table, row_id)
        if row is None:
            raise NotFound(f"No row {row_id!r} in {workspace}/{table}")
        self._expand_rows(workspace, [row], plan, [0])
        return row

    async def get(self, workspace: str, table: str, row_id: str, expand: str | None = None) -> dict[str, Any]:
        """The row, whole, with what its ``expand`` paths reach (refs.py)."""
        return await self._run(self._get_expanded, workspace, table, row_id, expand)

    def _written_after(self, workspace: str, table: str, after: int, upto: int | None, limit: int,
                       filters: Filters = ()) -> tuple[builtins.list[dict[str, Any]], int]:
        """Up to ``limit`` rows (without their vector) the filters select, as the list's do, last written after write
        number ``after`` and, with ``upto``, no later than it, oldest write first, each with its write number in
        ``_seq``, and the number of the last one (``after`` when none). A reader that keeps the number reads every row
        once, and again only once it is written again (a workflow's run, whose Notify tells of each version of a row
        once)."""
        if not self._has(workspace, table):
            return [], after
        schema = self._schema(workspace, table)
        leave_out = schema.vector.name if schema.vector is not None else None
        columns = f"* EXCLUDE ({quote(leave_out)})" if leave_out else "*"
        terms, params = self._where(filters, schema)
        terms.append("_seq > $after")
        params.update(after=after, limit=limit)
        if upto is not None:
            terms.append("_seq <= $upto")
            params["upto"] = upto
        rows = self._query(f"SELECT {columns} FROM {row_type(workspace, table)} WHERE {' AND '.join(terms)} "
                           "ORDER BY _seq LIMIT $limit", params)
        return ([{**ordered(decoded(r, leave_out)), "_seq": r["_seq"]} for r in rows],
                (rows[-1]["_seq"] if rows else after))

    written_after = on_pool(_written_after)

    def _filters_fit(self, workspace: str, table: str, filters: Filters) -> None:
        """``check_filters`` against the table as it is now (no table yet: as on fields not declared)."""
        check_filters(filters, self._schema(workspace, table))

    filters_fit = on_pool(_filters_fit)

    def _last_write(self, workspace: str, table: str) -> int:
        """The number of the table's newest write (0 for none, or no table), once no write to the table is under way.
        A write takes its rows' numbers as it starts and may commit after a later one: a reader that goes up to the
        later one's number and keeps it (a workflow's run) would pass the earlier rows for good. A store's own writes
        (``write_rows``) take no gate, so a kept table's rows can still come late."""
        if not self._has(workspace, table):
            return 0
        with self._gate(workspace, table).alone():
            if not self._has(workspace, table):  # dropped while it waited
                return 0
            rows = self._query(f"SELECT max(_seq) AS last FROM {row_type(workspace, table)}", {})
        return rows[0]["last"] or 0

    last_write = on_pool(_last_write)

    def _bulk_get(self, workspace: str, table: str, ids: builtins.list[str]) -> builtins.list[dict[str, Any]]:
        """The rows with these ids, in the order asked, without their vector; missing ones are left out."""
        if not self._has(workspace, table) or not ids:
            return []
        rows = self._read_rows(workspace, table, " WHERE id = ANY($ids)", {"ids": list(ids)})
        by_id = {r["id"]: ordered(r) for r in rows}
        return [by_id[i] for i in dict.fromkeys(ids) if i in by_id]

    bulk_get = on_pool(_bulk_get)

    # ----------------------------------------------------------------- writes
    @retried
    def _insert(self, workspace: str, table: str, row: dict[str, Any], *, owner: str | None = None,
                action: str | None = None) -> dict[str, Any]:
        """Add a new row; Conflict if its id (or a unique field's value) is taken. Its table is made if missing, and
        dropped again if the write fails (``_making``). One a create ``action`` makes is refused when the table no
        longer has it: it was dropped (and made again here) or changed while the run waited."""
        self._check_owner(workspace, [table], owner)
        schema = self._schema(workspace, table) if self._has(workspace, table) else EMPTY
        check_row(row, schema)
        with self._making(workspace, [table], [], owner), self._writing(workspace, [table]) as db:
            if action is not None and not getattr(self._schema(workspace, table).actions.get(action), "create", False):
                raise NotFound(f"{workspace}/{table} has no action {action!r}: it was dropped or changed meanwhile")
            self._fits(workspace, {table: [row]}, {table: schema})
            if self._get(workspace, table, row["id"], db) is not None:
                raise Conflict(f"Row {row['id']!r} already exists in {workspace}/{table}; PUT replaces it")
            self._check_room(workspace, table, self._schema(workspace, table), [row["id"]], db)
            self._add(db, workspace, table, row)
            self._settle_refs(db, workspace, {table: [row["id"]]}, {})
        return ordered(row)

    async def insert(self, workspace: str, table: str, row: dict[str, Any], *,
                     owner: str | None = None, action: str | None = None) -> dict[str, Any]:
        row = (await self._embedded(workspace, {table: [row]}, owner))[table][0]
        return await self._run(functools.partial(self._insert, workspace, table, row, owner=owner, action=action))

    @retried
    def _upsert(self, workspace: str, table: str, row: dict[str, Any], *, owner: str | None = None) -> bool:
        """Store ``row``, replacing any with its id. True when it was new. Its table is made as ``_insert``'s is."""
        self._check_owner(workspace, [table], owner)
        schema = self._schema(workspace, table) if self._has(workspace, table) else EMPTY
        check_row(row, schema)
        with self._making(workspace, [table], [], owner), self._writing(workspace, [table]) as db:
            self._fits(workspace, {table: [row]}, {table: schema})
            created = self._get(workspace, table, row["id"], db) is None
            if created:  # one already there always has room (``_check_room``): no count of the table for it
                self._check_room(workspace, table, self._schema(workspace, table), [row["id"]], db)
            self._put(db, workspace, table, [row])
            self._settle_refs(db, workspace, {table: [row["id"]]}, {})
        return created

    async def upsert(self, workspace: str, table: str, row: dict[str, Any], *, owner: str | None = None) -> bool:
        row = (await self._embedded(workspace, {table: [row]}, owner))[table][0]
        return await self._run(functools.partial(self._upsert, workspace, table, row, owner=owner))

    @retried
    def _patch(self, workspace: str, table: str, row_id: str, patch: dict[str, Any], *,
               owner: str | None = None) -> dict[str, Any]:
        """Merge ``patch`` into the row (RFC 7396) and return the result; NotFound if there is none."""
        self._check_owner(workspace, [table], owner)
        if "id" in patch and patch["id"] != row_id:
            raise TableError("A patch cannot change a row's id")
        if not self._has(workspace, table):
            raise NotFound(f"No row {row_id!r} in {workspace}/{table}")
        with self._writing(workspace, [table]) as db:
            current = self._get(workspace, table, row_id, db)
            if current is None:
                raise NotFound(f"No row {row_id!r} in {workspace}/{table}")
            row = check_row({**merge_patch(current, patch), "id": row_id}, self._schema(workspace, table))
            self._put(db, workspace, table, [row])
            self._settle_refs(db, workspace, {table: [row_id]}, {})
        return ordered(row)

    async def patch(self, workspace: str, table: str, row_id: str, patch: dict[str, Any], *,
                    owner: str | None = None) -> dict[str, Any]:
        """``_patch``; a patch that sets the text a vector field is embedded from gets that text's vector."""
        patch = (await self._embedded(workspace, {table: [patch]}, owner, patch=True))[table][0]
        return await self._run(functools.partial(self._patch, workspace, table, row_id, patch, owner=owner))

    # ---------------------------------------------------------------- actions
    async def actions(self, workspace: str, table: str) -> dict[str, Any]:
        """The table's actions by name, as saved, and the parameters each takes (actions.py's ``described``): none
        for a table not made yet."""
        await self._loaded_now()
        schema = self._schema(workspace, table)
        return described(schema.actions, schema)

    def _action(self, workspace: str, table: str, name: str, create: bool) -> tuple[ActionSpec, TableSchema]:
        """The table's action ``name`` and the schema it is run against: NotFound for none; Refused for one run by
        the other route (a create on a row, or a change of a row with none)."""
        schema = self._schema(workspace, table)
        action = schema.actions.get(name) if self._has(workspace, table) else None
        if action is None:
            raise NotFound(f"{workspace}/{table} has no action {name!r}")
        if action.create != create:
            raise Refused(f"{name} makes a row: POST /db/{workspace}/{table}/_actions/{name}" if action.create else
                          f"{name} changes a row: POST /db/{workspace}/{table}/{{row_id}}/_actions/{name}")
        return action, schema

    async def create_by(self, workspace: str, table: str, name: str, given: dict[str, Any], new_id: str) -> dict[str, Any]:
        """Run the table's create action ``name`` with the parameters ``given``: the row its ``set`` says, as an
        insert adds it (Conflict when its id is taken), with ``new_id`` when it says no id."""
        await self._loaded_now()
        action, schema = self._action(workspace, table, name, create=True)
        _, row, _ = resolved(action, given, schema)
        return await self.insert(workspace, table, {"id": new_id, **row}, action=name)

    async def act(self, workspace: str, table: str, row_id: str, name: str, given: dict[str, Any]) -> dict[str, Any]:
        """Run the table's action ``name`` on the row, with the parameters ``given``, and return the row: NotFound
        for no row or action, Conflict when the row does not meet its ``if``. The row is written as a patch writes
        it; one that only adds (``inc``) keeps the row's write number, so a counter is no change to a workflow
        reading new rows or to the full-text index. A table's actions run one at a time, so none undoes another's
        count; a write of the row some other way meanwhile is a clash, and the action runs again (``retried``)."""
        await self._loaded_now()
        action, schema = self._action(workspace, table, name, create=False)
        when, patch, inc = resolved(action, given, schema)
        if patch:
            patch = (await self._embedded(workspace, {table: [patch]}, None, patch=True))[table][0]
        return await self._run(functools.partial(self._act, workspace, table, row_id, when, patch, inc))

    def _act(self, workspace: str, table: str, row_id: str, when: Filters, patch: dict[str, Any],
             inc: dict[str, Any]) -> dict[str, Any]:
        self._check_owner(workspace, [table], None)
        with self._acting.setdefault((workspace, table), threading.Lock()):
            return self._acted(workspace, table, row_id, when, patch, inc)

    @retried
    def _acted(self, workspace: str, table: str, row_id: str, when: Filters, patch: dict[str, Any],
               inc: dict[str, Any]) -> dict[str, Any]:
        with self._writing(workspace, [table]) as db:
            if not self._has(workspace, table):
                raise NotFound(f"{workspace}/{table} was dropped while the action waited for it")
            schema = self._schema(workspace, table)
            check_inc(schema, inc)
            current = self._get(workspace, table, row_id, db)
            if current is None:
                raise NotFound(f"No row {row_id!r} in {workspace}/{table}")
            t = row_type(workspace, table)
            if when:
                terms, params = self._where(when, schema)
                if not self._query(f"SELECT 1 FROM {t} WHERE id = $id AND {' AND '.join(terms)}",
                                   {**params, "id": row_id}, db):
                    raise Conflict(f"Row {row_id!r} does not meet the action's condition "
                                   f"({', '.join(f'{k}={v!r}' for k, v in when)})")
            row = merge_patch(current, patch)
            row.update({f: (row.get(f) or 0) + v for f, v in inc.items()})
            row = check_row({**row, "id": row_id}, schema)
            # Written whole, as any write is, even for counts alone: DuckDB does not see an UPDATE in place of a row
            # clash with another write's upsert of it when the table has an index, and one of the two was lost
            # (a count, or a PATCH's fields). Counts alone keep the row's write number: no new row to a workflow
            # reading new ones, nor to the full-text index.
            self._put(db, workspace, table, [row], renumber=bool(patch))
            if patch:
                self._settle_refs(db, workspace, {table: [row_id]}, {})
        return ordered(row)

    @retried
    def _transaction(self, workspace: str, puts: dict[str, builtins.list[dict[str, Any]]] | None = None,
                     deletes: dict[str, builtins.list[str]] | None = None, edges: Sequence[dict[str, Any]] = (),
                     delete_edges: Sequence[dict[str, Any]] = (), *, owner: str | None = None,
                     merge: bool = False) -> int:
        """Upsert ``puts``, store ``edges``, delete ``delete_edges`` and then ``deletes`` (table -> rows or ids),
        all at once or none of it: how many rows of ``deletes`` were there to delete (not those their refs' cascades
        deleted). With ``merge``, each row put is merged over the one of its id (``_merged``)."""
        puts, deletes = puts or {}, deletes or {}
        tables = self._tables(workspace)
        checked = {table: tables.get(check_name("table", table), EMPTY) for table in puts}
        for table, rows in puts.items():
            for row in rows:
                # A row to merge is checked whole, once merged.
                check_row(row, EMPTY if merge else checked[table])
        for table in deletes:
            check_name("table", table)
        checked_edges = [check_edge(e) for e in edges]
        edge_refs = [check_edge_ref(e) for e in delete_edges]
        self._check_owner(workspace, [*puts, *deletes, *_ends(ref for ref, _ in checked_edges), *_ends(edge_refs)], owner)
        # Deleting from a table that does not exist yet deletes nothing: only puts need tables. The gates are those of
        # every table it writes that exists (once the puts' are made), edges' ends among them, so a drop of one waits
        # for it (ddl.py); a table a client only names gets none, so names made up leave no gate behind. It deletes
        # only from those: a table made meanwhile is one it holds no gate of.
        ends = [t for ref, _ in checked_edges for t in (ref.from_table, ref.to_table)]
        with self._making(workspace, [t for t, rows in puts.items() if rows], [ref.type for ref, _ in checked_edges],
                          owner):
            gated = {t for t in {*puts, *deletes, *ends} if t in self._tables(workspace)}
            with self._writing(workspace, list(gated), [t for t, ids in deletes.items() if ids]) as db:
                # A drop it waited for may have taken one of them meanwhile: that one deletes nothing.
                deleting = {t: ids for t, ids in deletes.items() if ids and t in gated and self._has(workspace, t)}
                self._fits(workspace, puts, checked, merge)
                for table, rows in puts.items():
                    if merge:
                        rows = self._merged(workspace, table, rows)
                    self._check_room(workspace, table, tables.get(table, EMPTY), [row["id"] for row in rows], db)
                    self._put(db, workspace, table, rows)
                # Edges after the rows they may join, and before the rows they may hang on go.
                if checked_edges or edge_refs:
                    self._apply_edges(db, workspace, checked_edges, edge_refs, gated)
                deleted = sum(self._delete_ids(db, workspace, table, ids) for table, ids in deleting.items())
                self._settle_refs(db, workspace, {table: [row["id"] for row in rows] for table, rows in puts.items()},
                                  deleting)
        return deleted

    def _apply_edges(self, db: Conn, workspace: str, puts: builtins.list[tuple[EdgeRef, dict[str, Any]]],
                     deletes: builtins.list[EdgeRef], gated: set[str]) -> None:
        """Store and delete edges within a transaction: GraphStore's (graph.py); a plain table store has none."""
        raise TableError("Edges need the graph store")

    async def transaction(self, workspace: str, puts: dict[str, builtins.list[dict[str, Any]]] | None = None,
                          deletes: dict[str, builtins.list[str]] | None = None, edges: Sequence[dict[str, Any]] = (),
                          delete_edges: Sequence[dict[str, Any]] = (), *, owner: str | None = None,
                          merge: bool = False) -> int:
        """``_transaction``, the rows' vectors embedded first, all of them in one batch per model, once the owner of
        every table and edge type it touches is known to be ``owner``. A row to ``merge`` is embedded as a patch is:
        only when it sets the text, else its vector stays as stored."""
        if puts:
            touched = [*(check_name("table", t) for t in deletes or {}),
                       *_ends(check_edge(e)[0] for e in edges), *_ends(check_edge_ref(e) for e in delete_edges)]
            puts = await self._embedded(workspace, puts, owner, patch=merge, touched=touched)
        return await self._run(functools.partial(self._transaction, workspace, puts, deletes, edges, delete_edges,
                                                 owner=owner, merge=merge))

    async def delete(self, workspace: str, table: str, ids: builtins.list[str], *, owner: str | None = None) -> int:
        """Delete the rows with these ids; ids with no row are ignored: how many there were."""
        return await self.transaction(workspace, deletes={table: ids}, owner=owner)

    async def bulk_put(self, workspace: str, table: str, rows: builtins.list[dict[str, Any]], *,
                       owner: str | None = None) -> None:
        await self.transaction(workspace, puts={table: rows}, owner=owner)

    async def put_fitting(self, workspace: str, table: str, rows: builtins.list[dict[str, Any]], *,
                          owner: str | None = None, merge: bool = False,
                          dry: bool = False) -> builtins.list[tuple[int, str]]:
        """``bulk_put`` (each row merged over its stored one, with ``merge``) of the rows the table takes, their vectors embedded once for
        all of them: the index of each it refuses (a rule broken, a unique value taken, a ref to no row) and why, found
        by halving the write. With ``dry`` nothing is written or embedded: the rows are checked against the table's
        schema alone, as they would be merged (a unique value taken or a ref to no row only a write finds)."""
        if dry:
            return await self._run(functools.partial(self._misfits, workspace, table, rows, merge))
        refused: builtins.list[tuple[int, str]] = []
        embedded = (await self._embedded(workspace, {table: rows}, owner, patch=merge, refused=refused))[table]

        async def write(items: builtins.list[tuple[int, dict[str, Any]]]) -> None:
            try:
                await self._run(functools.partial(self._transaction, workspace, {table: [row for _, row in items]},
                                                  owner=owner, merge=merge))
            except (Refused, Conflict) as e:
                if len(items) == 1:
                    refused.append((items[0][0], str(e)))
                    return
                await write(items[:len(items) // 2])
                await write(items[len(items) // 2:])

        kept = [(i, row) for i, row in enumerate(embedded) if row is not None]
        if kept:
            await write(kept)
        return sorted(refused)

    def _misfits(self, workspace: str, table: str, rows: builtins.list[Row],
                 merge: bool) -> builtins.list[tuple[int, str]]:
        there = self._has(workspace, table)
        schema = self._schema(workspace, table)  # EMPTY for one the first write makes, which still checks ids
        stored = {r["id"]: r for r in self._read_rows(workspace, table, " WHERE id = ANY($ids)",
                                                      {"ids": [row["id"] for row in rows]})} if merge and there else {}
        refused: builtins.list[tuple[int, str]] = []
        for i, row in enumerate(rows):
            whole = {**stored.get(row["id"], {}), **row}
            try:
                check_row(whole, schema)
            except Refused as e:
                refused.append((i, str(e)))
                continue
            if merge:
                stored[row["id"]] = whole
        return refused

    def _merged(self, workspace: str, table: str, rows: builtins.list[Row]) -> builtins.list[Row]:
        """``rows`` each over the stored row of its id (a later one of the same id over the earlier), checked whole
        against the table's schema. Within the write's transaction, on its thread's cursor."""
        if not self._has(workspace, table):
            raise NotFound(f"{workspace}/{table} was dropped while the write waited for it")
        stored = {r["id"]: r for r in self._read_rows(workspace, table, " WHERE id = ANY($ids)",
                                                      {"ids": [row["id"] for row in rows]}, vector=True)}
        schema, out = self._schema(workspace, table), []
        for row in rows:
            stored[row["id"]] = merged = {**stored.get(row["id"], {}), **row}
            out.append(check_row(merged, schema))
        return out


def check_filters(filters: Filters, schema: TableSchema = EMPTY) -> None:
    """Refuses (TableError) the filters a read of a table of ``schema`` would refuse, as a read takes them
    (``Rows._where``): with no schema, their shape alone (an ``:in`` a list, a comparison a number or a text, an
    ``id`` a text), as on fields not declared."""
    Rows._where(filters, schema)
