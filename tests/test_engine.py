"""The shared database's schema handling: declared tables brought up to date, and a close that waits for the work
on its pool."""

import asyncio
import os
import shutil
import subprocess
import sys
import threading
import time
from contextlib import suppress

import duckdb
import pytest


from db import DocumentStore
from db.tables import TableStore, schema_of
from tests.waits import until


def test_the_database_closes_once_the_call_running_on_its_pool_is_done(own_db):
    """A call whose caller was cancelled (a loop stopped at shutdown) runs on, on its pool thread: the database
    closes after it, so its schema change is kept, never cut by the close."""
    started, gate = threading.Event(), threading.Event()

    def make_type():
        db = own_db.open()
        started.set()
        gate.wait(10)
        db.execute("CREATE TABLE main.tk_late (x INTEGER)")

    async def cancelled_on_the_pool():
        call = asyncio.ensure_future(own_db.run(make_type))
        assert await asyncio.to_thread(started.wait, 10)
        call.cancel()

    asyncio.run(cancelled_on_the_pool())
    closing = threading.Thread(target=own_db.close)
    closing.start()
    closing.join(0.3)
    assert closing.is_alive(), "closed beside the call still running"
    gate.set()
    closing.join(10)
    assert not closing.is_alive()
    # Opened again: the table the call made was saved.
    assert own_db.has_table("main", "tk_late")


def test_long_calls_never_take_the_threads_of_the_short_ones(own_db):
    """However many long calls (a view's SQL, a schema change) run, a row's read finds a thread at once."""
    import time

    def slow():
        time.sleep(0.5)

    def quick():
        return own_db.open().rows("SELECT 1 AS one")

    async def scenario():
        # As many as there are threads: enough to take every one, were the long calls on the short ones' pool.
        slow_calls = [asyncio.create_task(own_db.run(slow, long=True)) for _ in range(own_db.threads)]
        await asyncio.sleep(0.05)
        started = time.monotonic()
        assert await own_db.run(quick) == [{"one": 1}]
        waited = time.monotonic() - started
        await asyncio.gather(*slow_calls)
        return waited

    assert asyncio.run(scenario()) < 0.3


def test_a_type_from_an_earlier_version_gets_the_declared_props_and_indexes(own_db):
    class Before(DocumentStore):
        SCHEMA = {"tk_thing": {"props": {"id": "VARCHAR"}, "indexes": [("id", True)]}}

    class After(DocumentStore):
        SCHEMA = {"tk_thing": {"props": {"id": "VARCHAR", "kind": "VARCHAR", "n": "BIGINT", "text": "VARCHAR"},
                               "indexes": [("id", True), ("kind", False), ("kind, n", False)]}}

    Before(own_db)._db()
    assert set(own_db.columns("main", "tk_thing")) == {"id"}
    After(own_db)._db()
    assert own_db.columns("main", "tk_thing") == {"id": "VARCHAR", "kind": "VARCHAR", "n": "BIGINT", "text": "VARCHAR"}
    assert {(i.columns, i.unique) for i in own_db.indexes("main", "tk_thing")} == {
        (("id",), True), (("kind",), False), (("kind", "n"), False)}
    # Up to date already: nothing is made twice.
    After(own_db)._db()
    assert len(own_db.indexes("main", "tk_thing")) == 3


def test_a_managed_table_gets_the_schema_declared_now(own_db):
    tables = TableStore(own_db)
    tables.manage("svc", "a test", {"things": schema_of("name:string")})
    tables.ensure_managed("svc")
    # A later version of the store declares more.
    later = TableStore(own_db)
    later.manage("svc", "a test", {"things": schema_of("name:string", "kind:string+")})
    later.ensure_managed("svc")
    assert later._schema("svc", "things").fields["kind"].indexed
    # Saved, so a store opened later reads it back.
    assert TableStore(own_db)._schema("svc", "things").fields["kind"].indexed
    assert (("kind",), False) in {(i.columns, i.unique) for i in own_db.indexes("svc", "things")}


def test_a_managed_workspace_is_made_when_the_workspaces_are_first_loaded(own_db):
    """/db lists the service's workspaces before their stores are first used."""
    tables = TableStore(own_db)
    tables.manage("svc", "a test", {"things": schema_of("name:string")})
    listed = {n["name"]: n for n in tables._listing(managed=True)[0]}
    assert "svc" not in {n["name"] for n in tables._listing()[0]}
    assert listed["svc"]["managed"] == "a test"
    assert [t["name"] for t in listed["svc"]["tables"]] == ["things"]


def test_a_managed_workspace_stays_managed_when_no_store_declares_it(own_db):
    """The database marks the workspace as managed, so a run that does not declare it (a store of an earlier version
    kept it, say) still keeps it from clients."""
    import asyncio

    from db.tables import UNDECLARED, Conflict

    tables = TableStore(own_db)
    tables.manage("svc", "a test", {"things": schema_of("name:string")})
    tables.ensure_managed("svc")
    later = TableStore(own_db)
    assert asyncio.run(later.owner("svc")) == UNDECLARED
    assert later._describe("svc")["managed"] == UNDECLARED
    assert asyncio.run(later.owner("other")) is None
    with pytest.raises(Conflict, match="kept by the service"):
        later._create_workspace("svc")


def test_a_store_does_not_take_over_a_workspace_made_through_db(own_db):
    """An admin's workspace of the name a store keeps is refused, not taken over: its rows stay the admin's."""
    import asyncio

    from db.tables import TableSchema

    tables = TableStore(own_db)
    tables._create_workspace("mine")
    asyncio.run(tables.upsert("mine", "notes", {"id": "n1", "text": "kept"}))
    tables.manage("mine", "a test", {"notes": TableSchema()})
    with pytest.raises(RuntimeError, match="made through /db"):
        tables.ensure_managed("mine")
    assert asyncio.run(tables.owner("mine")) == "a test"
    # The database does not mark it as kept: a run that does not declare it leaves it to the admin.
    assert asyncio.run(TableStore(own_db).owner("mine")) is None


def test_a_plain_table_store_refuses_edges(own_db):
    """Edges are the graph store's (db/graph.py); a TableStore says so instead of failing inside."""
    import asyncio

    from db.tables import TableError

    tables = TableStore(own_db)
    tables.manage("plain", "a test", {})
    tables.ensure_managed("plain")
    with pytest.raises(TableError, match="graph store"):
        asyncio.run(tables.transaction("plain", edges=[{"type": "knows", "from": "a/1", "to": "a/2"}], owner="a test"))


def test_a_database_that_meets_a_fatal_error_is_opened_again(tmp_path):
    """A commit past the memory limit leaves DuckDB refusing every later call until the database is opened again:
    the write is DatabaseFailed (503), and a later call finds the database open again with what was committed, though
    another thread was running a statement as it failed and keeps its cursor (a pool thread does)."""
    from db import Database
    from db.engine import DatabaseFailed

    database = Database(str(tmp_path / "toolkit.duckdb"), memory="32MB")
    started, release = threading.Event(), threading.Event()

    def busy():
        db = database.open()
        started.set()
        with suppress(duckdb.Error, DatabaseFailed):
            db.rows("SELECT count(*) AS n FROM range(600000000) AS r(i) WHERE i % 7 = 3")
        release.wait(30)

    other = threading.Thread(target=busy)
    try:
        db = database.open()
        db.execute("CREATE TABLE main.t (id VARCHAR PRIMARY KEY, s VARCHAR)")
        db.execute("CREATE INDEX t_s ON main.t (s)")
        db.execute("INSERT INTO main.t VALUES ('kept', 'x')")
        other.start()
        started.wait(10)
        # Which size fails at the commit, not as the statement runs (which DuckDB survives), is DuckDB's to say.
        for n in (600_000, 450_000, 800_000, 300_000):
            try:
                with db.transaction():
                    db.execute(f"INSERT INTO main.t SELECT 'r{n}-' || i, 'code-' || i FROM range(0, {n}) AS r(i)")
                db.execute("DELETE FROM main.t WHERE id <> 'kept'")
            except duckdb.OutOfMemoryException:
                continue
            except DatabaseFailed as e:
                assert "DATABASE_MEMORY" in str(e)
                break
        else:
            pytest.skip("No insert here failed at its commit, as one past the memory limit does elsewhere")

        def read():
            with suppress(DatabaseFailed):
                return database.open().rows("SELECT id FROM main.t")

        assert until(read, what="the database opened again") == [{"id": "kept"}]
    finally:
        release.set()
        other.join(30)
        database.close()


@pytest.mark.skipif(shutil.which("lsof") is None, reason="lsof tells which process has a file open")
def test_a_result_the_database_was_closed_under_is_database_failed(own_db):
    """Another thread's fatal error closes the database between a statement's end and the read of its result: the
    read is DatabaseFailed, never an empty answer, a count of 0 or a raw error."""
    from db.engine import DatabaseFailed

    own_db.open().execute("CREATE TABLE main.tk_one AS SELECT 1 AS x")
    for statement in (lambda db: db.rows("SELECT x FROM main.tk_one"),
                      lambda db: db.execute("UPDATE main.tk_one SET x = 1")):
        db = own_db.open()
        run = db._run

        def closed_after(sql, params, db=db, run=run):
            result = run(sql, params)
            own_db.failed(db.generation, RuntimeError("another thread's fatal error"))
            return result

        db._run = closed_after
        with pytest.raises(DatabaseFailed):
            statement(db)
    assert own_db.open().rows("SELECT x FROM main.tk_one") == [{"x": 1}]


def test_a_close_while_another_thread_runs_a_statement_still_closes(own_db):
    """A background writer that outlived shutdown's wait for it is mid-statement: the database closes all the same,
    and opens again afterwards."""
    own_db.open().execute("CREATE TABLE main.tk_kept AS SELECT 1 AS x")
    running: list = []

    def slow():
        running.append(own_db.open())
        with suppress(duckdb.Error):
            running[0].rows("SELECT count(*) FROM range(3000000000) AS r(i) WHERE i % 7 = 3")

    thread = threading.Thread(target=slow)
    thread.start()
    until(lambda: running)
    time.sleep(0.3)
    own_db.close()
    running[0].cursor.interrupt()
    thread.join(30)
    assert own_db.has_table("main", "tk_kept")


def test_another_process_that_has_the_database_open_is_found_with_its_pid(tmp_path):
    """What main.py's banner says when the service is already running: that the file is open elsewhere, and by whom."""
    import main
    from db.engine import open_elsewhere

    path = str(tmp_path / "toolkit.duckdb")
    # The holder keeps its connection (one let go is closed, and its lock with it).
    holder = subprocess.Popen([sys.executable, "-c", f"import duckdb, time; c = duckdb.connect({path!r}); "
                               "c.execute('CREATE TABLE x (i INT)'); print(flush=True); time.sleep(30)"],
                              stdout=subprocess.PIPE, text=True)
    try:
        holder.stdout.readline()
        assert open_elsewhere(path)
        assert main._lock_holder(path) == str(holder.pid)
    finally:
        holder.kill()
        holder.wait()


def test_no_workspace_is_named_as_the_database(own_db):
    """DuckDB names the database after its file (toolkit.duckdb in DATA_DIR), and SQL cannot tell a schema of that
    name from it: a workspace of the name is refused."""
    from db.graph import GraphStore
    from db.schema import TableError

    store = GraphStore(own_db)
    for name in ("toolkit", "Toolkit"):
        with pytest.raises(TableError, match="keeps for itself"):
            store._create_workspace(name)


def test_a_spec_store_keeps_specs_by_scope_and_name(own_db):
    """Replacing a spec keeps when it was made and its extras; a list goes by the name each gives itself, a page at a
    time; a scope is forgotten whole."""
    import time as clock

    from db.schema import decode_cursor
    from db.specs import SpecStore

    class Things(SpecStore):
        TABLE = "tk_test_thing"
        EXTRA = {"seen": "BIGINT"}

    things = Things(own_db)
    first = things._save("w", "b", {"name": "beta"})
    assert things._save("w", "a", {"name": "alpha", "n": 1})["created"] > 0
    assert things._set("w", "b", seen=3) and not things._set("w", "nope", seen=1)
    clock.sleep(0.01)
    again = things._save("w", "b", {"name": "beta", "n": 2})
    assert again == {"name": "beta", "n": 2, "created": first["created"], "updated": again["updated"], "seen": 3}
    assert again["updated"] > first["created"]
    assert things._save("w", "c", {"name": "gamma"}, create=False) is None and things._find("w", "c") is None
    page, after = things._page("w", 1, 0)
    assert [s["name"] for s in page] == ["alpha"] and decode_cursor(after) == 1
    assert [s["name"] for s in things._page("w", 1, 1)[0]] == ["beta"] and things._page("w", 1, 1)[1] is None
    things._save("other", "a", {"name": "elsewhere"})
    assert things._remove("w", "a") and not things._remove("w", "a")
    assert things._forget("w") == 1 and things._all("w") == [] and len(things._all("other")) == 1


def test_saves_of_one_new_spec_at_once_leave_one(own_db):
    """Two saves of a name neither sees yet: the one that clashes runs again and replaces the other's."""
    from concurrent.futures import ThreadPoolExecutor

    from db.specs import SpecStore

    class Things(SpecStore):
        TABLE = "tk_test_race"

    things = Things(own_db)
    for round in range(20):
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda n, round=round: things._save("w", f"n{round}", {"name": f"n{round}", "by": n}), range(4)))
    assert len(things._all("w")) == 20


def test_a_write_that_conflicts_every_time_is_a_conflict(monkeypatch):
    from core.errors import Conflict
    from db import engine

    monkeypatch.setattr(engine.time, "sleep", lambda s: None)

    def clashing():
        raise duckdb.TransactionException("TransactionContext Error: Conflict on update!")

    with pytest.raises(Conflict):
        engine.retry_concurrent(clashing)


def test_a_flush_waits_for_what_was_queued_not_for_an_empty_queue():
    """A writer kept busy by a steady stream never has an empty queue: a flush still returns once what was queued
    when it asked is written, so a caller holding a pool thread for it (feedback on a trace not yet written) is not
    kept for as long as the traffic lasts."""
    import time

    from db import BatchWriter

    written: list[int] = []

    def write(items):
        time.sleep(0.005)
        written.extend(items)

    # Writes are slower than the gap between puts, so every batch finds new items queued behind it.
    writer = BatchWriter(write, "test-writer")
    stop = threading.Event()

    def traffic():
        n = 0
        while not stop.is_set():
            writer.put(n)
            n += 1
            time.sleep(0.0005)

    feeder = threading.Thread(target=traffic, daemon=True)
    feeder.start()
    try:
        time.sleep(0.2)
        writer.put("mine")
        started = time.monotonic()
        assert writer.flush(timeout=5)
        assert time.monotonic() - started < 1
        assert "mine" in written
    finally:
        stop.set()
        feeder.join()
        writer.close()


def test_a_flush_gives_up_after_its_bound():
    """A writer stuck on a write: the flush returns False at its bound rather than holding its caller."""
    import time

    from db import BatchWriter

    release = threading.Event()
    writer = BatchWriter(lambda items: release.wait(10), "test-stuck-writer")
    writer.put(1)
    started = time.monotonic()
    assert writer.flush(timeout=0.2) is False
    assert time.monotonic() - started < 2
    release.set()
    assert writer.flush(timeout=5)
    writer.close()


def test_a_marker_is_shared_only_until_an_item_is_put():
    """Waits that start with nothing put since the last marker share it; one that starts after an item was put gets
    a marker behind that item, never the earlier one."""
    from db import BatchWriter

    release = threading.Event()
    writer = BatchWriter(lambda items: release.wait(10), "test-marking-writer")
    writer.put(1)
    first = writer.mark()
    assert writer.mark() is first
    writer.put(2)
    second = writer.mark()
    assert second is not first and writer.mark() is second
    release.set()
    assert second.wait(5) and first.is_set()
    writer.close()


def test_times_are_read_in_utc_whatever_the_hosts_zone(tmp_path):
    # In a process of its own, as DuckDB takes the host's zone when it first loads.
    script = (
        "import sys; from db import Database; d = Database(sys.argv[1]); c = d.open()\n"
        "print(c.rows(\"SELECT current_setting('TimeZone') AS z, "
        "epoch('2026-12-05 10:00'::TIMESTAMPTZ) AS t, '2026-12-05 10:00'::TIMESTAMPTZ::VARCHAR AS s\"))\n"
        "d.close()"
    )
    env = {**os.environ, "TZ": "Europe/Berlin", "PYTHONPATH": os.pathsep.join(sys.path)}
    out = subprocess.run([sys.executable, "-c", script, str(tmp_path / "t.duckdb")], env=env, capture_output=True,
                         text=True, check=True).stdout
    assert out.strip() == "[{'z': 'UTC', 't': 1796464800, 's': '2026-12-05 10:00:00+00'}]"
