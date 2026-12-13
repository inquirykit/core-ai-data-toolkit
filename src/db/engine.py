"""
The embedded DuckDB database every store shares, and what stores build on.

DuckDB runs inside this process: no server. Its database is one file in
DATA_DIR, opened on first use. One process can open it, so there is one
``Database``, made by api/app.py and handed to every store.

Its calls block, so they never run on the event loop. A store's async methods
run them on the database's own thread pool (``Database.run``; ``on_pool`` makes
a blocking method such a coroutine), and a store's background writer
(BatchWriter) writes on a thread of its own. Each thread works through a cursor
of its own (``Database.open`` gives it its ``Conn``), so a transaction is the
thread's: it begins, commits or rolls back on that cursor.

An error DuckDB cannot go on from (a commit that ran out of DATABASE_MEMORY,
say) leaves the open database refusing every call until it is opened again.
The call that meets it is answered DatabaseFailed (503), and the database is
closed, to be opened again by the next call: what was committed is there.

At open, the database loads its full-text extension (``fts``; downloaded the
first time) and then turns off DuckDB's access to files outside the database,
so SQL an admin sends cannot read or write files, attach databases or install
extensions. One folder stays in reach, ``snapshot_dir``, where a backup's copy
of the database is written (``snapshot``) and which holds it only until the
backup has packed it.

A store declares its tables on ``DocumentStore`` (``SCHEMA``, or ``TABLES`` for
/db tables), or records in the background as a QueuedStore. There are no
migrations of data: the data is test data, made again by a fresh database.
"""

import asyncio
import contextlib
import functools
import itertools
import json
import logging
import os
import queue
import random
import re
import threading
import time
import weakref
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from typing import TYPE_CHECKING, Any, NamedTuple
from collections.abc import Callable, Iterator, Sequence

import duckdb

from core.errors import Conflict, Unavailable

if TYPE_CHECKING:
    from .tables import TableStore

logger = logging.getLogger(__name__)

# The sequence every /db table's rows take their write number (_seq) from: the full-text index knows what it holds by
# the number it was built at (rows.py).
SEQUENCE = "main.tk_seq"
# What a snapshot's file is attached as while the database is copied into it (Database.snapshot).
SNAPSHOT = "tk_snapshot"
# A named parameter in a statement's text ($name). DuckDB refuses a value for a parameter the statement does not name,
# so a call passes only those it names.
PARAM = re.compile(r"\$([A-Za-z_][A-Za-z0-9_]*)")


class Index(NamedTuple):
    """One of a table's indexes."""
    name: str
    columns: tuple[str, ...]
    unique: bool


def _literal(text: str) -> str:
    """Text inside a SQL string literal ('...'), for the statements that take no parameter (SET, ATTACH)."""
    return text.replace("'", "''")


def quote(name: str) -> str:
    """A name as a DuckDB identifier, quoted: names are checked before they reach here, but quoting keeps a word
    DuckDB reserves (default, order...) a name."""
    return '"' + name.replace('"', '""') + '"'


# A whole DOUBLE up to this is read back as an int (beyond, an int could not stand for it exactly).
EXACT = 2 ** 53


def _plain(value: Any, kind: str) -> Any:
    """A value DuckDB hands back as JSON-ready Python: a JSON column's text read, a fixed-size array (a vector) as a
    list, a whole DOUBLE as an int (3 written to a number column reads back 3, not 3.0, as JSON has one number)."""
    if value is None:
        return None
    if kind == "JSON":
        return json.loads(value)
    if isinstance(value, tuple):
        return list(value)
    if kind == "DOUBLE" and isinstance(value, float) and value.is_integer() and abs(value) < EXACT:
        return int(value)
    return value


def _decoded(description: Any, rows: list[tuple]) -> list[dict[str, Any]]:
    if description is None:
        return []
    columns = [(d[0], str(d[1])) for d in description]
    return [{name: _plain(value, kind) for (name, kind), value in zip(columns, row)} for row in rows]


class DatabaseFailed(Unavailable):
    """DuckDB met an error it cannot go on from, and the database is opened again: what was being written is not
    kept."""


class Conn:
    """A thread's cursor on the shared database: its statements, and its transaction."""

    def __init__(self, cursor: Any, generation: int, database: Database):
        self.cursor = cursor
        self.generation = generation
        self.database = database
        self._depth = 0

    def _run(self, sql: str, params: dict[str, Any] | None) -> Any:
        if params:
            named = set(PARAM.findall(sql))
            params = {k: v for k, v in params.items() if k in named}
        return self._execute(sql, params or None)

    def _execute(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        """The cursor's execute, but that an error that left the database unusable is DatabaseFailed, once the
        database is closed to be opened again (``Database.failed``). A commit that fails for want of memory is such
        an error, though DuckDB raises it as a plain transaction error: only the next statement says so."""
        try:
            return self.cursor.execute(sql, params)
        except (duckdb.FatalException, duckdb.TransactionException, duckdb.ConnectionException) as e:
            if isinstance(e, duckdb.FatalException) or not self._usable():
                self._depth = 0
                self.database.failed(self.generation, e)
                raise DatabaseFailed("The database met an error it cannot go on from, and was opened again; what "
                                     f"was being written is not kept ({str(e).splitlines()[0]}). If it ran out of "
                                     "memory, raise DATABASE_MEMORY, or send less at once") from None
            raise

    def _usable(self) -> bool:
        """Whether the database still takes statements, after a transaction or connection error: one closed
        meanwhile by another thread's failure (``Database.failed``), or invalidated, does not."""
        if self.generation != self.database.generation:
            return False
        try:
            self.cursor.execute("SELECT 1")
        except (duckdb.FatalException, duckdb.ConnectionException):
            return False
        except duckdb.Error:
            # A transaction aborted by the error, which the caller rolls back: the database itself is fine.
            pass
        return True

    def _read[T](self, sql: str, params: dict[str, Any] | None, read: Callable[[Any, Any], T]) -> T:
        """``read(result, description)`` of the statement's result. Another thread's failure (``Database.failed``)
        that closed the database between the statement's end and the read leaves nothing to read: DatabaseFailed,
        never an empty answer."""
        result = self._run(sql, params)
        try:
            description = result.description
            if description is not None or self.generation == self.database.generation:
                return read(result, description)
        except (duckdb.Error, TypeError):
            if self.generation == self.database.generation:
                raise
        raise DatabaseFailed("The database was opened again as this statement ended, after another call's error it "
                             "could not go on from, so its answer was lost; send it again") from None

    def rows(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """The rows a query returns, as dicts: JSON columns read, vectors as lists."""
        return self._read(sql, params, lambda result, description: _decoded(description, result.fetchall()))

    def first(self, sql: str, params: dict[str, Any] | None, n: int) -> list[dict[str, Any]]:
        """The first ``n`` rows a query returns, as ``rows`` gives them; the rest are never read."""
        return self._read(sql, params, lambda result, description: _decoded(description, result.fetchmany(n)))

    def execute(self, sql: str, params: dict[str, Any] | None = None) -> int:
        """Run a statement; how many rows it changed (0 for one that changes no rows)."""

        def changed(result: Any, description: Any) -> int:
            if description and len(description) == 1 and description[0][0] == "Count":
                found = result.fetchall()
                return int(found[0][0]) if found else 0
            return 0

        return self._read(sql, params, changed)

    @contextmanager
    def transaction(self, read_only: bool = False) -> Iterator[Conn]:
        """A transaction on this thread's cursor: committed when the block ends, rolled back when it raises. One
        begun inside another is part of it. In a ``read_only`` one, DuckDB refuses any statement that writes,
        however the SQL hides it (a WITH that inserts is a SELECT to its parser); it is never part of another."""
        if self._depth:
            if read_only:
                raise RuntimeError("A read-only transaction cannot be part of another")
            self._depth += 1
            try:
                yield self
            finally:
                self._depth -= 1
            return
        self._execute("BEGIN TRANSACTION READ ONLY" if read_only else "BEGIN TRANSACTION")
        self._depth = 1
        try:
            yield self
        except BaseException:
            self._depth = 0
            self._rollback()
            raise
        self._depth = 0
        try:
            self._execute("COMMIT")
        except BaseException:
            self._rollback()
            raise

    def _rollback(self) -> None:
        # A transaction a failed statement aborted, or one DuckDB ended itself: either way it is over afterwards.
        with suppress(duckdb.Error):
            self.cursor.execute("ROLLBACK")


class Database:
    """The embedded DuckDB database in the file ``path``, opened on first use, and the thread pools its calls run on.

    DuckDB calls block; they run on ``threads`` threads, never on the event loop. Those that may take long (a view's or
    an admin's SQL, a schema change checking every row: ``long=True``) run on a pool of their own, of ``threads - 1``,
    so however many of them run, a row's read or write still finds a thread (four slow reads held every thread before,
    and a get by id waited seconds behind them)."""

    def __init__(self, path: str, memory: str = "1GB", threads: int = 4, snapshot_dir: str | None = None):
        self.path = path
        self.memory = memory
        self.threads = threads
        # The one folder DuckDB may still write to once its file access is off: where ``snapshot`` puts its copies.
        self.snapshot_dir = os.path.abspath(snapshot_dir) if snapshot_dir else None
        self._con: Any | None = None
        self._generation = 0
        self._local = threading.local()
        self._open_lock = threading.Lock()
        self._pools: dict[bool, ThreadPoolExecutor] = {}
        # The threads' cursors on this opening, closed before it is opened again (``open``).
        self._conns: weakref.WeakSet[Conn] = weakref.WeakSet()

    async def run(self, fn: Callable, *args: Any, long: bool = False) -> Any:
        """Run the blocking ``fn(*args)`` on the database's thread pool, the long calls' with ``long``."""
        pool = self._pools.get(long)
        if pool is None:
            size = max(1, self.threads - 1) if long else self.threads
            pool = self._pools[long] = ThreadPoolExecutor(max_workers=size, thread_name_prefix="duckdb-long" if long else "duckdb")
        return await asyncio.get_running_loop().run_in_executor(pool, fn, *args)

    def open(self) -> Conn:
        """This thread's cursor on the database, which is opened (or made) on first use. Blocking."""
        conn = getattr(self._local, "conn", None)
        if conn is not None and conn.generation == self._generation and self._con is not None:
            return conn
        with self._open_lock:
            if self._con is None:
                # A cursor of the last opening left open (its thread was running a statement as the database was
                # closed: ``failed``) keeps that opening's DuckDB alive, which connecting again would get back. One
                # still running is not closed: they are all tried again, until connecting works.
                for old in list(self._conns):
                    with suppress(duckdb.Error):
                        old.cursor.close()
                self._con = self._connect()
                self._conns.clear()
                self._generation += 1
            conn = self._local.conn = Conn(self._con.cursor(), self._generation, self)
            self._conns.add(conn)
        return conn

    @property
    def generation(self) -> int:
        """Which opening of the database this is: a cursor of an earlier one is closed."""
        return self._generation if self._con is not None else -1

    def failed(self, generation: int, error: BaseException) -> None:
        """Close the database after an error it cannot go on from (Conn._execute), so the next call opens it again;
        once for each opening, however many threads meet the error. Blocking."""
        with self._open_lock:
            if self._con is None or generation != self._generation:
                return
            logger.error("The database met an error it cannot go on from and is opened again: %s", error)
            # Marked closed before it is: a reader whose result the close takes then knows why (Conn._read).
            con, self._con = self._con, None
            with suppress(duckdb.Error):
                con.close()

    def _connect(self) -> Any:
        folder = os.path.dirname(os.path.abspath(self.path))
        os.makedirs(folder, exist_ok=True)
        made = not os.path.exists(self.path)
        try:
            con = duckdb.connect(self.path, config={"memory_limit": self.memory})
        except duckdb.IOException as e:
            if "lock" not in str(e).lower():
                raise
            raise Unavailable(f"The database {self.path} is open in another process (is the service already "
                              f"running? lsof {self.path} shows which). Only one process can open it.") from None
        try:
            con.execute("INSTALL fts")
            con.execute("LOAD fts")
        except duckdb.Error as e:
            con.close()
            # The last opening, which a cursor still running keeps alive, given back: invalidated, or with access to
            # files already off.
            if not isinstance(e, (duckdb.FatalException, duckdb.PermissionException)):
                raise Unavailable("The database needs DuckDB's full-text extension (fts), which could not be "
                                  f"loaded: {e}. It is downloaded the first time; offline, install it once with network "
                                  "(python -c \"import duckdb; duckdb.connect().execute('INSTALL fts')\")") from None
            raise DatabaseFailed("The database is opened again once the statements running as it failed have "
                                 f"ended; send it again ({str(e).splitlines()[0]})") from None
        # Times in UTC whatever the host's zone, for every cursor (Database.open's included): a time written without
        # a zone ('2026-12-05 10:00'::TIMESTAMPTZ), now() and date_trunc in a view's SQL, and a Parquet file's
        # TIMESTAMPTZ read the same on every machine, as the service's own times (seconds since 1970) do.
        con.execute("SET GLOBAL TimeZone = 'UTC'")
        # Last: once off, DuckDB's access to other files cannot be turned on again while the database is open. The
        # snapshots' folder is named before, the one it still reaches; it holds a copy only while a backup takes it.
        if self.snapshot_dir:
            con.execute(f"SET allowed_directories = ['{_literal(self.snapshot_dir + os.sep)}']")
        con.execute("SET enable_external_access = false")
        con.execute(f"CREATE SEQUENCE IF NOT EXISTS {SEQUENCE}")
        if made:
            logger.info("Created the DuckDB database at %s", self.path)
        return con

    def has_table(self, schema: str, name: str) -> bool:
        return bool(self.open().rows("SELECT 1 FROM duckdb_tables() WHERE schema_name = $s AND table_name = $t",
                                     {"s": schema, "t": name}))

    def has_schema(self, name: str) -> bool:
        return bool(self.open().rows("SELECT 1 FROM duckdb_schemas() WHERE schema_name = $s", {"s": name}))

    def columns(self, schema: str, table: str) -> dict[str, str]:
        """The table's columns and their types, in order."""
        rows = self.open().rows("SELECT column_name AS c, data_type AS t FROM duckdb_columns() WHERE schema_name = $s "
                                "AND table_name = $t ORDER BY column_index", {"s": schema, "t": table})
        return {r["c"]: r["t"] for r in rows}

    def indexes(self, schema: str, table: str) -> list[Index]:
        """The table's indexes (made by CREATE INDEX; its primary key is not one of them)."""
        rows = self.open().rows("SELECT index_name AS n, expressions AS e, is_unique AS u FROM duckdb_indexes() "
                                "WHERE schema_name = $s AND table_name = $t", {"s": schema, "t": table})
        return [Index(r["n"], tuple(_index_columns(r["e"])), bool(r["u"])) for r in rows]

    def snapshot(self, name: str) -> str:
        """Copy the whole database, as one transaction sees it, into a new database file ``name`` in ``snapshot_dir``,
        while the service goes on reading and writing: every schema, table, index, sequence and macro (the full-text
        indexes are tables and macros). Its path. Blocking, and long for a large database (``run(..., long=True)``)."""
        if not self.snapshot_dir:
            raise RuntimeError("This database was opened without a snapshot folder")
        if os.sep in name or name.startswith("."):
            raise ValueError(f"A snapshot's name is a plain file name: {name!r}")
        os.makedirs(self.snapshot_dir, exist_ok=True)
        path = os.path.join(self.snapshot_dir, name)
        db = self.open()
        source = db.rows("SELECT current_database() AS d")[0]["d"]
        try:
            db.execute(f"ATTACH '{_literal(path)}' AS {quote(SNAPSHOT)}")
            try:
                db.execute(f"COPY FROM DATABASE {quote(source)} TO {quote(SNAPSHOT)}")
            finally:
                db.execute(f"DETACH {quote(SNAPSHOT)}")
        except duckdb.Error as e:  # the disk full, say: a later try may have room
            raise Unavailable(f"The database could not be copied: {db_message(e)}") from None
        return path

    def close(self) -> None:
        """Close the database (it reopens on next use), once the calls running on its pool have finished; those
        queued but not begun are dropped. Blocking."""
        pools, self._pools = self._pools, {}
        for pool in pools.values():
            pool.shutdown(wait=True, cancel_futures=True)
        with self._open_lock:
            if self._con is not None:
                con, self._con = self._con, None
                self._generation += 1
                try:
                    con.close()
                except duckdb.Error as e:
                    # A thread not of the pool (a background writer that outlived its wait) is mid-statement: the
                    # database is let go as ``failed`` lets it go, and that statement may not be kept.
                    logger.warning("The database was closed while a statement still ran: %s", e)


def _index_columns(expressions: Any) -> list[str]:
    """The columns of an index, from duckdb_indexes()' expressions: text such as ``[n, '"Name"']``."""
    if isinstance(expressions, str):
        expressions = [e.strip() for e in expressions.strip("[]").split(",") if e.strip()]
    return [str(e).strip("'").strip('"') for e in expressions or []]


def open_elsewhere(path: str) -> bool:
    """Whether another process has the database in ``path`` open: DuckDB then refuses this process a connection, even
    to read. Only for a process that has not opened the database itself."""
    if not os.path.exists(path):
        return False
    try:
        duckdb.connect(path, read_only=True).close()
    except duckdb.IOException as e:
        return "lock" in str(e).lower()
    except duckdb.Error:
        return False
    return False


def db_message(e: Exception) -> str:
    """DuckDB's own words in one of its errors, without its error class's name, cut to 400 characters: what a refusal
    tells the caller."""
    text = str(e)
    return re.sub(r"^[A-Za-z ]+ Error: ", "", text.split("\n\nLINE")[0]).strip()[:400]


class Clash(Conflict):
    """A write that stored a row (or an edge) whose key another write stored meanwhile, which it could not see: run
    again, it finds that one and replaces it (or says it exists). A 409 only when it clashes every time."""


def conflicted(e: BaseException) -> bool:
    """Whether a write failed because another transaction changed what it changed (DuckDB is optimistic), or stored
    a row of the same key (a primary key's, a unique index's) first, which this one could not see, so running it
    again can succeed: an upsert run again updates that row."""
    if isinstance(e, Clash):
        return True
    text = str(e)
    if isinstance(e, duckdb.TransactionException):
        return "onflict" in text or "constraint violation" in text
    return isinstance(e, duckdb.ConstraintException) and ("violates primary key" in text
                                                          or "violates unique constraint" in text)


_trying = threading.local()


def last_try() -> bool:
    """Whether this thread runs the last try ``retry_concurrent`` gives a write. A write of /db rows holds its
    tables' gates alone for it (``_writing``, rows.py), so no other write clashes with it: under load one that
    clashed once clashes again about four times in five, so more tries would only make a 409 rarer."""
    return getattr(_trying, "last", False)


def retry_concurrent(work: Callable[[], Any], attempts: int = 8) -> Any:
    """Run ``work``, again after a concurrent change to the same rows undid it: a Conflict when it does every time."""
    for attempt in range(attempts):
        _trying.last = attempt == attempts - 1
        try:
            return work()
        except Exception as e:
            if not conflicted(e):
                raise
            if attempt == attempts - 1:
                if isinstance(e, Conflict):
                    raise
                raise Conflict("Other writes changed the same rows at the same time, every time this was tried: "
                               "send it again") from None
            # Spread the retries, so writers that clashed do not clash again in step.
            time.sleep(random.uniform(0.01, 0.03) * (attempt + 1))
        finally:
            _trying.last = False


def retried(method: Callable) -> Callable:
    """A store's write run again, whole, after a concurrent change to the same rows: it re-reads what it needs."""
    @functools.wraps(method)
    def wrapper(self, *args: Any, **kwargs: Any) -> Any:
        return retry_concurrent(lambda: method(self, *args, **kwargs))
    return wrapper


class Gate:
    """A lock that many hold together (``shared``) or one holds alone (``alone``), which waits for those inside to
    leave and keeps new ones out meanwhile. A table's writes share its gate and a change of its schema has it alone
    (ddl.py), since that change copies the rows into a new table, and DuckDB would not tell it of a row committed
    meanwhile, which the copy misses. Not reentrant: a thread takes a gate once."""

    def __init__(self) -> None:
        self._turn = threading.Condition()
        self._inside = 0
        self._alone = False

    @contextmanager
    def shared(self) -> Iterator[None]:
        with self._turn:
            self._turn.wait_for(lambda: not self._alone)
            self._inside += 1
        try:
            yield
        finally:
            with self._turn:
                self._inside -= 1
                self._turn.notify_all()

    @contextmanager
    def alone(self) -> Iterator[None]:
        with self._turn:
            self._turn.wait_for(lambda: not self._alone)
            self._alone = True
            self._turn.wait_for(lambda: not self._inside)
        try:
            yield
        finally:
            with self._turn:
                self._alone = False
                self._turn.notify_all()


class Key(NamedTuple):
    """One key of a list's order: SQL ``expr``, the DuckDB type of its values (a cursor's are cast back to it), whether
    it descends, and where its nulls go ("last", DuckDB's default, or "first"; None for a key never null)."""
    expr: str
    kind: str = "VARCHAR"
    desc: bool = False
    nulls: str | None = "last"

    def __str__(self) -> str:
        """The key as ORDER BY takes it."""
        nulls = f" NULLS {self.nulls.upper()}" if self.nulls else ""
        return f"{self.expr}{' DESC' if self.desc else ''}{nulls}"


class Where:
    """A query's conditions, added one at a time, each value a parameter of its own (``$_w0``, ``$_w1``...). A value
    that is None or "" adds nothing, so each of a list's filters is one call: ``f"SELECT * FROM t{where} ..."``
    with ``where.params``."""

    def __init__(self, *conditions: str):
        self.terms: list[str] = list(conditions)
        self.params: dict[str, Any] = {}

    def add(self, column: str, op: str, value: Any) -> Where:
        """``column op value`` (``ts >= 1.5``), unless the value is None or ""."""
        if value is not None and value != "":
            self.terms.append(f"{column} {op} {self._param(value)}")
        return self

    def among(self, column: str, values: Sequence[Any] | None) -> Where:
        """``column`` is one of ``values``, unless there are none."""
        if values:
            self.terms.append(f"{column} = ANY({self._param(list(values))})")
        return self

    def after(self, columns: Sequence[str], place: Sequence[Any] | None) -> Where:
        """The row comes after ``place`` in the order of ``columns``, each ascending: a page that goes on from the
        last row of the one before (its values of them), not from an offset, so a row deleted or added before it
        does not make the page skip or repeat one. Unless there is no place."""
        if place is not None:
            self.terms.append(f"({', '.join(columns)}) > ({', '.join(self._param(v) for v in place)})")
        return self

    def beyond(self, keys: Sequence[Key], place: Sequence[Any] | None) -> Where:
        """The row comes after ``place`` (the last row's values of ``keys``) in their order, each key either way and
        with its nulls first or last: as ``after``, a page that goes on from where the one before stopped. A row is
        past the place when it equals it on the keys before one and is past it on that one. Unless there is no
        place."""
        if place is None:
            return self
        past, same = [], []
        for key, value in zip(keys, place, strict=True):
            column = key.expr
            if value is None:
                beyond = f"{column} IS NOT NULL" if key.nulls == "first" else None
                equal = f"{column} IS NULL"
            else:
                given = f"CAST({self._param(value)} AS {key.kind})"
                beyond = f"{column} {'<' if key.desc else '>'} {given}"
                if key.nulls == "last":
                    beyond = f"({beyond} OR {column} IS NULL)"
                equal = f"{column} = {given}"
            if beyond:
                past.append(" AND ".join([*same, beyond]))
            same.append(equal)
        self.terms.append("(" + " OR ".join(f"({p})" for p in past) + ")" if past else "false")
        return self

    def contains(self, column: str, value: Any) -> Where:
        """The list ``column`` holds ``value``, unless it is None or ""."""
        if value is not None and value != "":
            self.terms.append(f"list_contains({column}, {self._param(value)})")
        return self

    def like(self, columns: Sequence[str], text: str | None) -> Where:
        """One of ``columns`` holds ``text``, ignoring case: as written, since LIKE's wildcards in it (% for any
        characters, _ for one) are escaped."""
        if text:
            escaped = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            param = self._param(f"%{escaped}%")
            self.terms.append("(" + " OR ".join(f"{c} ILIKE {param} ESCAPE '\\'" for c in columns) + ")")
        return self

    def _param(self, value: Any) -> str:
        name = f"_w{len(self.params)}"
        self.params[name] = value
        return f"${name}"

    def __str__(self) -> str:
        return f" WHERE {' AND '.join(self.terms)}" if self.terms else ""


def on_pool(method: Callable) -> Callable:
    """A store's blocking method, made a coroutine that runs it on the database's thread pool.

    ``get = on_pool(_get)`` keeps the blocking ``_get`` for the store's own blocking code to call.
    """
    @functools.wraps(method)
    async def run(self: Store, *args: Any, **kwargs: Any) -> Any:
        return await self._run(functools.partial(method, self, *args, **kwargs))
    return run


def on_long_pool(method: Callable) -> Callable:
    """``on_pool`` for a call that may take long (a view's or an admin's SQL): on the long calls' pool (``Database``)."""
    @functools.wraps(method)
    async def run(self: Store, *args: Any, **kwargs: Any) -> Any:
        return await self._run(functools.partial(method, self, *args, **kwargs), long=True)
    return run


class Store:
    """What every store builds on: the shared database, and its thread pool for the blocking calls."""

    def __init__(self, database: Database):
        self.database = database

    async def _run(self, fn: Callable, *args: Any, long: bool = False) -> Any:
        """``fn(*args)`` on the database's pool (the long calls' with ``long``)."""
        return await self.database.run(fn, *args, long=long)

    def _db(self) -> Conn:
        return self.database.open()

    @staticmethod
    def _rows(db: Conn, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        return db.rows(sql, params)

    def _select(self, sql: str, params: dict[str, Any] | None = None) -> list[dict[str, Any]]:
        """The rows a query returns. Blocking."""
        return self._db().rows(sql, params)

    def _one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any] | None:
        """The first row a query returns, or None. Blocking."""
        rows = self._select(sql, params)
        return rows[0] if rows else None

    def _commit(self, db: Conn, work: Callable[[], Any]) -> Any:
        """Run ``work`` in a transaction, again after a concurrent change to the same rows; what it returns. What it
        changes from what it reads, it reads in ``work``, so a run again reads what the other change wrote."""
        def once():
            with db.transaction():
                return work()

        return retry_concurrent(once)

    def _command(self, sql: str, params: dict[str, Any] | None = None) -> int:
        """Run one write in its own transaction (again after a concurrent change); how many rows it changed."""
        db = self._db()

        def once() -> int:
            with db.transaction():
                return db.execute(sql, params)

        return retry_concurrent(once)


class DocumentStore(Store):
    """A store of its own tables in the shared database (evals, tasks, the evidence ledger, monitoring...).

    ``SCHEMA`` maps each table (in DuckDB's ``main`` schema, a ``tk_`` name) to its ``props`` (column -> DuckDB type:
    VARCHAR, BIGINT, DOUBLE, BOOLEAN, JSON, VARCHAR[]...) and ``indexes`` ((columns, unique) pairs; one column, or
    several comma-separated for a composite index). On first use each table is made, or given the columns and indexes
    it lacks. Subclasses extend ``_ensure_schema`` for more. A row written (``_insert``) holds those columns only; a
    JSON column takes any JSON value.

    ``TABLES`` are /db tables (db/tables.py) the store keeps its rows in, in the workspace ``WORKSPACE``
    (or the one it is made for), which /db shows the admin read-only as kept by ``OWNER``: declared to the
    TableStore when the store is made, and made, or brought up to date, on first use, like ``SCHEMA``'s tables.
    A workspace of that name an admin made through /db is refused, not taken over.
    """

    SCHEMA: dict[str, dict[str, Any]] = {}
    WORKSPACE = ""
    OWNER = ""
    TABLES: dict[str, Any] = {}

    def __init__(self, database: Database, tables: TableStore | None = None,
                 workspace: str | None = None):
        super().__init__(database)
        self._ready = False
        self._schema_lock = threading.Lock()
        self._t = tables
        self.workspace = workspace or self.WORKSPACE
        if tables is not None and self.TABLES:
            tables.manage(self.workspace, self.OWNER, self.TABLES)

    def _db(self) -> Conn:
        db = self.database.open()
        if not self._ready:
            with self._schema_lock:
                if not self._ready:
                    self._ensure_schema(db)
                    self._ready = True
        return db

    def _delete_older(self, table: str, column: str, cutoff: float) -> int:
        """Delete the table's rows whose ``column`` is below ``cutoff`` (a time); how many went. Blocking."""
        return self._command(f"DELETE FROM {table} WHERE {column} < $cutoff", {"cutoff": cutoff})

    def _ensure_schema(self, db: Conn) -> None:
        for table, spec in self.SCHEMA.items():
            columns = self.database.columns("main", table)
            made = not columns
            if made:
                cols = ", ".join(f"{quote(c)} {kind}" for c, kind in spec["props"].items())
                db.execute(f"CREATE TABLE IF NOT EXISTS main.{table} ({cols})")
            else:
                for column, kind in spec["props"].items():
                    if column not in columns:
                        self._change(table, f"ALTER TABLE main.{table} ADD COLUMN {quote(column)} {kind}")
            indexed = {i.columns for i in self.database.indexes("main", table)}
            for cols, unique in spec.get("indexes", []):
                names = tuple(c.strip() for c in cols.split(","))
                if names not in indexed:
                    name = f"{table}_{'_'.join(names)}"
                    statement = (f"CREATE {'UNIQUE ' if unique else ''}INDEX IF NOT EXISTS {quote(name)} "
                                 f"ON main.{table} ({', '.join(quote(c) for c in names)})")
                    if made:
                        db.execute(statement)
                    else:
                        self._change(table, statement)
        if self._t is not None and self.TABLES:
            self._t.ensure_managed(self.workspace)

    def _change(self, table: str, statement: str) -> None:
        """A schema statement a table made earlier lacks (logged, and a failure too: the store still works without
        the new index, say)."""
        try:
            self.database.open().execute(statement)
            logger.info("Schema of %s brought up to date: %s", table, statement)
        except duckdb.Error:
            logger.exception("Could not bring the schema of %s up to date: %s", table, statement)

    def _values(self, table: str, doc: dict[str, Any]) -> dict[str, Any]:
        """``doc`` as the table's columns take it: JSON columns' values as their JSON text. ValueError for a key that
        is not a column (a store's own mistake)."""
        props = self.SCHEMA[table]["props"]
        extra = [k for k in doc if k not in props]
        if extra:
            raise ValueError(f"{table} has no column {', '.join(extra)}: declare it in {type(self).__name__}.SCHEMA")
        return {k: (json.dumps(v) if props[k] == "JSON" and v is not None else v) for k, v in doc.items()}

    def _insert(self, db: Conn, table: str, doc: dict[str, Any]) -> None:
        values = self._values(table, doc)
        names = list(values)
        db.execute(f"INSERT INTO main.{table} ({', '.join(quote(n) for n in names)}) "
                   f"VALUES ({', '.join(f'$p{i}' for i in range(len(names)))})",
                   {f"p{i}": values[n] for i, n in enumerate(names)})

    def _insert_many(self, db: Conn, table: str, docs: Sequence[dict[str, Any]],
                     made: dict[str, Callable[[str], str]] | None = None) -> None:
        """Insert rows in one statement: each column's values as a list, unnested together. ``made`` turns the SQL of
        a column's value as given into the SQL of what it keeps, so DuckDB does that work, not the caller's thread."""
        if not docs:
            return
        props = self.SCHEMA[table]["props"]
        rows = [self._values(table, d) for d in docs]
        names = [c for c in props if any(c in r for r in rows)]
        lists = {f"p{i}": [r.get(n) for r in rows] for i, n in enumerate(names)}
        # A JSON column's values go in as text and are read as JSON; the others as their own type.
        cast = lambda n: "VARCHAR" if props[n] == "JSON" else props[n]
        keep = made or {}
        select = ", ".join(keep.get(n, str)(f"unnest($p{i}::{cast(n)}[])") for i, n in enumerate(names))
        db.execute(f"INSERT INTO main.{table} ({', '.join(quote(n) for n in names)}) SELECT {select}", lists)


_STOP = object()


class _Written(threading.Event):
    """A flush's marker on a BatchWriter's queue. A wait on the event loop is woken by the writer when it is set
    (``until``), so it neither polls nor holds a thread."""

    def __init__(self) -> None:
        super().__init__()
        self._guard = threading.Lock()
        self._woken: set[tuple[asyncio.AbstractEventLoop, asyncio.Future]] = set()

    def set(self) -> None:
        with self._guard:
            super().set()
            woken, self._woken = self._woken, set()
        for loop, future in woken:
            with contextlib.suppress(RuntimeError):  # its loop has closed
                loop.call_soon_threadsafe(_done, future)

    async def until(self, timeout: float) -> bool:
        """Wait on the event loop until it is set, at most ``timeout`` seconds: whether it was."""
        loop = asyncio.get_running_loop()
        waiter = (loop, loop.create_future())
        with self._guard:
            if self.is_set():
                return True
            self._woken.add(waiter)
        try:
            await asyncio.wait_for(waiter[1], timeout)
            return True
        except TimeoutError:
            return False
        finally:
            with self._guard:
                self._woken.discard(waiter)


def _done(future: asyncio.Future) -> None:
    if not future.done():
        future.set_result(None)


class BatchWriter:
    """Writes queued items in batches on one background thread, so whoever records never waits.

    A full queue drops the item (counted in ``dropped``). A batch the database
    refuses is written again an item at a time, so a row it cannot hold costs
    only itself. The thread starts on first use, and again after ``close``.
    """

    def __init__(self, write: Callable[[list[Any]], None], name: str, max_queue: int = 5000, batch_size: int = 200):
        self.write = write
        self.name = name
        self.batch_size = batch_size
        self.dropped = 0
        self._queue: queue.Queue[Any] = queue.Queue(maxsize=max_queue)
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # The last marker queued while nothing was put after it, which a wait may share (``mark``); a put clears it.
        self._marking = threading.Lock()
        self._shared: _Written | None = None

    def put(self, item: Any) -> None:
        self._ensure()
        with self._marking:
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                self.dropped += 1
                return
            self._shared = None

    def _ensure(self) -> None:
        with self._lock:
            if self._thread is None or not self._thread.is_alive():
                self._thread = threading.Thread(target=self._loop, name=self.name, daemon=True)
                self._thread.start()

    def _loop(self) -> None:
        stopping = False
        while not stopping:
            batch = [self._queue.get()]
            while len(batch) < self.batch_size:
                try:
                    batch.append(self._queue.get_nowait())
                except queue.Empty:
                    break
            stopping = any(item is _STOP for item in batch)
            # A flush's marker: set once the items queued before it are written.
            marks = [item for item in batch if isinstance(item, _Written)]
            items = [item for item in batch if item is not _STOP and not isinstance(item, _Written)]
            try:
                if items:
                    self._write(items)
            finally:
                for mark in marks:
                    mark.set()

    def _write(self, items: list[Any]) -> None:
        try:
            self.write(items)
            return
        except Exception:
            if len(items) == 1:
                logger.exception("%s could not write a row", self.name)
                return
        # One at a time: what the database refuses is lost alone, said once for the batch.
        lost: list[BaseException] = []
        for item in items:
            try:
                self.write([item])
            except Exception as e:
                lost.append(e)
        if lost:
            logger.error("%s could not write %d of %d rows: %s", self.name, len(lost), len(items), lost[0],
                         exc_info=lost[0])

    def mark(self) -> _Written | None:
        """A marker behind everything put so far, set once those are written; None when the queue is full. Waits
        with nothing put between them share one, so a burst of them takes one place on the queue, not one each."""
        self._ensure()
        with self._marking:
            if self._shared is None:
                written = _Written()
                try:
                    self._queue.put_nowait(written)
                except queue.Full:
                    return None
                self._shared = written
            return self._shared

    def flush(self, timeout: float = 30) -> bool:
        """Block until everything put so far is written, or ``timeout`` seconds have passed: whether it was. It waits
        for a marker queued behind those items, not for an empty queue, which a busy service may never have."""
        deadline = time.monotonic() + timeout
        written = self.mark()
        if written is None:  # the queue is full: wait for room
            written = _Written()
            try:
                self._queue.put(written, timeout=timeout)
            except queue.Full:
                return False
        return written.wait(max(0.0, deadline - time.monotonic()))

    def close(self, timeout: float = 10) -> None:
        """Write what is queued and stop the thread."""
        thread = self._thread
        if thread is not None and thread.is_alive():
            self._queue.put(_STOP)
            thread.join(timeout=timeout)


class QueuedStore(DocumentStore):
    """A store that records in the background: rows go onto a queue its BatchWriter writes, so whoever records
    never waits. ``_write`` gets the queued items, (table, row) pairs unless a store says otherwise; ``prune``
    deletes the rows of each ``RETAINED`` (table, time column) older than ``retention_days``."""

    RETAINED: Sequence[tuple[str, str]] = ()

    def __init__(self, database: Database, writer: str, retention_days: float, max_queue: int,
                 batch_size: int = 200, tables: TableStore | None = None):
        super().__init__(database, tables)
        self.retention_days = retention_days
        self.writer = BatchWriter(self._write, writer, max_queue, batch_size)
        # Ids that increase in the order rows are recorded, for the stores whose lists page by them.
        self._ids = itertools.count(time.time_ns() // 1000)
        self._id_lock = threading.Lock()

    @property
    def dropped(self) -> int:
        """Rows not kept because the queue was full."""
        return self.writer.dropped

    def _next_id(self) -> int:
        with self._id_lock:
            return next(self._ids)

    def _write(self, items: list[Any]) -> None:
        db = self._db()
        by_table: dict[str, list[dict[str, Any]]] = {}
        for table, doc in items:
            by_table.setdefault(table, []).append(doc)
        self._commit(db, lambda: [self._insert_many(db, table, docs) for table, docs in by_table.items()])

    def _prune(self) -> Any:
        cutoff = time.time() - self.retention_days * 86400
        return sum(self._delete_older(table, column, cutoff) for table, column in self.RETAINED)

    async def prune(self) -> Any:
        """Delete what is older than the retention (api/app.py runs this hourly); how many went."""
        return await self._run(self._prune)

    def flush(self, timeout: float = 30) -> bool:
        """Block until everything recorded so far is written, or ``timeout`` seconds have passed: whether it was."""
        return self.writer.flush(timeout)

    async def written(self, timeout: float) -> bool:
        """``flush`` on the event loop, holding no thread: whether everything recorded so far was written within
        ``timeout`` seconds. False at once when the queue is full: it is so far behind that it would not be."""
        written = self.writer.mark()
        return written is not None and await written.until(timeout)

    def close(self) -> None:
        """Write what is queued and stop the writer. Recording again restarts it."""
        self.writer.close()
