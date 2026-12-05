"""Backups: the database copied while it is written, packed with the data folder's files, kept as the newest few, and
restored with the service stopped."""

import io
import json
import tarfile
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from backup import RestoreError, check, restore
from backup.archive import MANIFEST, Progress, data_files, write
from core.config import Config
from db import Database
from db.tables import Field, TableStore, make_schema
from tests.waits import until


@pytest.fixture(scope="module")
def client():
    with TestClient(app_module.app) as c:
        yield c


def _fruit_store(database: Database) -> TableStore:
    store = TableStore(database)
    store._create_workspace("w")
    store._set_schema("w", "t", make_schema([Field("text", "string", fulltext=True)]))
    return store


def test_a_snapshot_taken_while_rows_are_written_opens_with_the_stores_and_holds_them(tmp_path):
    """The copy is one transaction's view of the database, taken while another thread writes: opened by the service's
    own stores, it holds every row it saw, its full-text index answers, and its write numbers go on past its rows."""
    database = Database(str(tmp_path / "data" / "toolkit.duckdb"), snapshot_dir=str(tmp_path / "data" / ".snapshot"))
    store = _fruit_store(database)
    store._upsert("w", "t", {"id": "a", "text": "apple"})
    assert [r["id"] for r in store._list("w", "t", search="apple")[0]] == ["a"]
    stop, written = threading.Event(), []

    def write_rows():
        while not stop.is_set():
            n = len(written)
            store._upsert("w", "t", {"id": f"r{n}", "text": f"pear {n}"})
            written.append(n)

    writer = threading.Thread(target=write_rows)
    writer.start()
    try:
        until(lambda: len(written) > 20, what="rows written before the snapshot")
        path = database.snapshot("copy.duckdb")
        until(lambda: len(written) > 40, what="rows written after it")
    finally:
        stop.set()
        writer.join(5)
        database.close()

    copy = Database(path)
    try:
        copied = TableStore(copy)
        ids = {r["id"] for r in copied._list("w", "t", limit=1000)[0]}
        # The rows it holds are the first ones written, without a gap: one transaction's view.
        n = len(ids) - 1
        assert n >= 20 and ids == {"a", *(f"r{i}" for i in range(n))}
        assert [r["id"] for r in copied._list("w", "t", search="apple")[0]] == ["a"]
        newest = copy.open().rows('SELECT max(_seq) AS s FROM "w"."t"')[0]["s"]
        copied._upsert("w", "t", {"id": "new", "text": "plum"})
        assert [r["id"] for r in copied._list("w", "t", search="plum")[0]] == ["new"]
        assert copy.open().rows('SELECT _seq AS s FROM "w"."t" WHERE id = \'new\'')[0]["s"] > newest
    finally:
        copy.close()


def test_the_database_reaches_no_other_folder_than_the_snapshots(tmp_path):
    database = Database(str(tmp_path / "toolkit.duckdb"), snapshot_dir=str(tmp_path / "snaps"))
    try:
        db = database.open()
        with pytest.raises(Exception, match="Permission|access"):
            db.execute(f"COPY (SELECT 1) TO '{tmp_path / 'out.csv'}'")
        with pytest.raises(ValueError):
            database.snapshot("../escape.duckdb")
    finally:
        database.close()


def _wait_for_backup(client) -> dict:
    def ended():
        task = client.get("/admin/backups").json()["task"]
        return task if task and task["status"] in ("succeeded", "failed", "cancelled") else None
    task = until(ended, timeout=30, what="the backup task to end")
    assert task["status"] == "succeeded", task
    return task


def test_a_backup_holds_the_data_and_restores_into_a_folder(client, tmp_path):
    assert client.post("/db", json={"name": "backed"}).status_code == 201
    assert client.put("/db/backed/notes/_bulk", json={"rows": [{"id": "1", "text": "kept"}]}).status_code == 204
    extra = Config.JOBS_DIR / "backup-test" / "log.txt"
    extra.parent.mkdir(parents=True, exist_ok=True)
    extra.write_text("a job's log")
    r = client.post("/admin/backups")
    assert r.status_code == 202 and r.json()["kind"] == "backup"
    task = _wait_for_backup(client)
    name = task["result"]["name"]
    listed = client.get("/admin/backups").json()
    assert name in [b["name"] for b in listed["backups"]] and listed["folder"] == str(Config.BACKUP_DIR)
    assert (Config.BACKUP_DIR / name).stat().st_mode & 0o077 == 0, "readable by the service's user only"
    assert not list((Config.BACKUP_DIR / ".snapshot").glob("*")), "the snapshot goes once packed"

    download = client.get(f"/admin/backups/{name}")
    assert download.status_code == 200 and download.headers["content-type"] == "application/x-tar"
    archive = tmp_path / name
    archive.write_bytes(download.content)
    manifest = check(archive)
    paths = {f["path"] for f in manifest["files"]}
    assert {"toolkit.duckdb", "jobs/backup-test/log.txt"} <= paths
    assert not any(p.startswith("backups/") or p.endswith(".wal") for p in paths)

    restored = tmp_path / "data"
    (restored / "old").mkdir(parents=True)
    _, aside = restore(archive, restored, keep=[])
    assert (aside / "old").is_dir() and not (restored / "old").exists()
    assert (restored / "jobs" / "backup-test" / "log.txt").read_text() == "a job's log"
    database = Database(str(restored / "toolkit.duckdb"))
    try:
        assert TableStore(database)._get("backed", "notes", "1")["text"] == "kept"
    finally:
        database.close()


def _archive(tmp_path: Path, files: dict[str, bytes]) -> Path:
    source = tmp_path / "source"
    for name, data in files.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(data)
    snapshot = tmp_path / "snap.duckdb"
    snapshot.write_bytes(b"database")
    out = tmp_path / "backup-20250101-000000.tar"
    write(out, ("toolkit.duckdb", snapshot), data_files(source, []), "test", Progress())
    return out


def test_a_streamed_file_that_shrinks_while_it_is_packed_is_skipped_and_the_backup_ends(tmp_path, monkeypatch):
    from backup import archive

    monkeypatch.setattr(archive, "WHOLE", 1024)
    source = tmp_path / "source"
    (source / "jobs").mkdir(parents=True)
    big = source / "jobs/checkpoint.bin"
    big.write_bytes(b"x" * 500_000)
    (source / "files").mkdir()
    (source / "files/keep").write_bytes(b"y" * 5000)
    real = tarfile.TarFile.gettarinfo

    def rewritten_as_it_is_packed(self, name=None, arcname=None, fileobj=None):
        info = real(self, name, arcname, fileobj)
        if arcname == "jobs/checkpoint.bin":
            big.write_bytes(b"x" * 1000)  # a running job starts its checkpoint again
        return info

    monkeypatch.setattr(tarfile.TarFile, "gettarinfo", rewritten_as_it_is_packed)
    snapshot = tmp_path / "snap.duckdb"
    snapshot.write_bytes(b"database")
    out = tmp_path / "backup-20250101-000000.tar"
    manifest = write(out, ("toolkit.duckdb", snapshot), data_files(source, []), "test", Progress())
    assert [s["path"] for s in manifest["skipped"]] == ["jobs/checkpoint.bin"]
    assert "changed while it was packed" in manifest["skipped"][0]["error"]
    # The archive holds the rest, as its manifest says.
    assert [f["path"] for f in check(out)["files"]] == ["toolkit.duckdb", "files/keep"]


def test_a_restore_sets_aside_what_was_there_and_keeps_the_backups(tmp_path):
    archive = _archive(tmp_path, {"files/w/b/1": b"bytes", "secrets.json": b"{}"})
    data = tmp_path / "data"
    for name in ("toolkit.duckdb", "files/w/b/old", "backups/backup-x.tar"):
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_bytes(b"before")
    manifest, aside = restore(archive, data, keep=[data / "backups"])
    assert manifest["version"] == "test"
    assert (data / "toolkit.duckdb").read_bytes() == b"database" and (data / "files/w/b/1").read_bytes() == b"bytes"
    assert (aside / "toolkit.duckdb").read_bytes() == b"before" and (aside / "files/w/b/old").exists()
    assert (data / "backups/backup-x.tar").read_bytes() == b"before"
    assert sorted(p.name for p in data.iterdir()) == ["backups", aside.name, "files", "secrets.json", "toolkit.duckdb"]


def test_an_archive_inside_the_data_folder_is_refused_before_anything_moves(tmp_path):
    data = tmp_path / "data"
    archive = _archive(tmp_path, {"secrets.json": b"{}"})
    inside = data / "downloaded.tar"
    inside.parent.mkdir()
    inside.write_bytes(archive.read_bytes())
    (data / "toolkit.duckdb").write_bytes(b"before")
    with pytest.raises(RestoreError, match="is inside"):
        restore(inside, data, keep=[data / "backups"])
    assert (data / "toolkit.duckdb").read_bytes() == b"before" and not list(data.glob("before-restore-*"))


def test_the_settings_file_inside_the_data_folder_is_neither_packed_nor_restored_over(tmp_path):
    data = tmp_path / "data"
    archive = _archive(tmp_path, {"settings.env": b"ADMIN_API_KEY=old", "secrets.json": b"{}"})
    (data / "settings.env").parent.mkdir(parents=True)
    (data / "settings.env").write_text("ADMIN_API_KEY=new")
    restore(archive, data, keep=[data / "backups", data / "settings.env"])
    assert (data / "settings.env").read_text() == "ADMIN_API_KEY=new" and (data / "secrets.json").exists()


def _rewritten(archive: Path, change) -> None:
    """The archive with its members passed through ``change(name, data)``: None drops one."""
    with tarfile.open(archive) as tar:
        members = [(m, tar.extractfile(m).read()) for m in tar.getmembers()]
    with tarfile.open(archive, "w") as tar:
        for member, data in members:
            data = change(member.name, data)
            if data is not None:
                member.size = len(data)
                tar.addfile(member, io.BytesIO(data))


@pytest.mark.parametrize("change, said", [
    (lambda name, data: b"other" if name == "secrets.json" else data, "not the file|hash"),
    (lambda name, data: None if name == MANIFEST else data, "no backup manifest"),
    (lambda name, data: None if name == "secrets.json" else data, "disagree"),
    (lambda name, data: json.dumps({**json.loads(data), "format": 9}).encode() if name == MANIFEST else data, "format"),
])
def test_a_damaged_archive_is_refused_before_anything_moves(tmp_path, change, said):
    archive = _archive(tmp_path, {"secrets.json": b"{}"})
    _rewritten(archive, change)
    data = tmp_path / "data"
    data.mkdir()
    (data / "toolkit.duckdb").write_bytes(b"before")
    with pytest.raises(RestoreError, match=said):
        restore(archive, data, keep=[])
    assert [p.name for p in data.iterdir()] == ["toolkit.duckdb"]


def test_only_the_newest_are_kept(client):
    backups = client.app.state.backups
    keep = backups.keep
    Config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    names = [f"backup-2000010{i}-000000.tar" for i in range(1, 5)]
    for name in names:
        (Config.BACKUP_DIR / name).write_bytes(b"")
    try:
        backups.keep = 2
        newest = [b["name"] for b in backups._list()[:2]]
        deleted = backups._prune("")
        assert [b["name"] for b in backups._list()] == newest and set(deleted) >= set(names[:2])
    finally:
        backups.keep = keep
        for name in names:
            (Config.BACKUP_DIR / name).unlink(missing_ok=True)


def test_backups_of_one_second_go_by_time_and_the_one_made_is_never_deleted(client):
    import os

    backups = client.app.state.backups
    keep = backups.keep
    Config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    first, second = Config.BACKUP_DIR / "backup-29990101-000000.tar", Config.BACKUP_DIR / "backup-29990101-000000-2.tar"
    first.write_bytes(b"")
    second.write_bytes(b"")
    os.utime(first, (4_000_000_000, 4_000_000_000))
    os.utime(second, (4_000_000_001, 4_000_000_001))
    try:
        assert [b["name"] for b in backups._list()[:2]] == [second.name, first.name]
        backups.keep = 1
        assert second.name not in backups._prune(second.name) and second.exists() and not first.exists()
    finally:
        backups.keep = keep
        first.unlink(missing_ok=True)
        second.unlink(missing_ok=True)


@pytest.mark.parametrize("name", ["..%2Fsecrets.json", "secrets.json", "backup-20000101-000000.tar", ".snapshot"])
def test_a_name_that_is_not_a_backup_there_is_not_found(client, name):
    assert client.get(f"/admin/backups/{name}").status_code == 404
    assert client.delete(f"/admin/backups/{name}").status_code == 404


def test_a_schedule_takes_backups_and_can_be_stopped(client):
    r = client.put("/admin/backups/schedule", json={"interval_s": 3600})
    assert r.status_code == 200, r.text
    schedule = r.json()["schedule"]
    assert schedule["kind"] == "backup" and schedule["interval_s"] == 3600
    assert client.put("/admin/backups/schedule", json={"cron": "0 3 * * *"}).json()["schedule"]["id"] == schedule["id"]
    assert client.get("/admin/backups").json()["schedule"]["cron"] == "0 3 * * *"
    task = client.portal.call(client.app.state.backups.scheduler.run, schedule["id"])
    assert task["kind"] == "backup" and task["schedule_id"] == schedule["id"]
    _wait_for_backup(client)
    assert client.put("/admin/backups/schedule", json={}).json()["schedule"] is None
    assert client.get("/admin/backups").json()["schedule"] is None
    assert client.put("/admin/backups/schedule", json={"cron": "0 3 * * *", "interval_s": 3600}).status_code == 422


def test_a_backup_resumed_after_its_archive_was_made_ends_with_it(client):
    """A restored database holds the backup task that took it as running (its snapshot was taken then): when the
    service starts, that task resumes, finds the archive it names and succeeds, rather than failing or backing up
    again."""
    Config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    made = Config.BACKUP_DIR / "backup-20000105-000000.tar"
    made.write_bytes(b"archive")
    try:
        backups = client.app.state.backups
        result = client.portal.call(backups._run, {"id": "resumed", "state": {"name": made.name}})
        assert result == {"name": made.name, "size": 7}
    finally:
        made.unlink()


def test_a_backup_cancelled_as_it_starts_stops(tmp_path, monkeypatch):
    """A cancel in a backup's first moments, before it has named its archive, stops it: no copy of the database is
    taken, and no archive made."""
    import asyncio
    import time

    from backup.runner import Backups
    from tasks import runner as runner_module
    from tasks.runner import TaskRunner
    from tasks.schedule import Scheduler
    from tasks.store import TaskStore
    from tests.waits import until_async

    monkeypatch.setattr(runner_module, "STOP_WAIT", 1.0)
    data = tmp_path / "data"
    database = Database(str(data / "toolkit.duckdb"), snapshot_dir=str(data / "backups" / ".snapshot"))

    async def scenario():
        tasks = TaskRunner(TaskStore(database, TableStore(database)))
        backups = Backups(database, tasks, Scheduler(tasks), data, data / "backups", 3, "0")
        new_name, naming, loop = backups._new_name, asyncio.Event(), asyncio.get_running_loop()

        def slow_name():  # the moments before the name is kept, widened
            loop.call_soon_threadsafe(naming.set)
            time.sleep(0.3)
            return new_name()

        backups._new_name = slow_name
        taken, snapshot = [], database.snapshot
        database.snapshot = lambda *args, **kwargs: taken.append(args) or snapshot(*args, **kwargs)
        await tasks.start()
        task = await backups.start()
        await naming.wait()
        await tasks.cancel(task["id"])
        ended = await until_async(lambda: _ended(tasks, task["id"]), 20)
        await tasks.stop()
        return ended, await backups.list(), taken

    async def _ended(tasks, id):
        row = await tasks.get(id)
        return row if row["status"] not in ("queued", "running") else None

    try:
        ended, archives, taken = asyncio.run(scenario())
    finally:
        database.close()
    assert ended["status"] == "cancelled" and archives == [] and taken == []
