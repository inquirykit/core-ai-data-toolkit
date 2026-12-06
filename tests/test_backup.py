"""Backups: the database copied while it is written, packed with the data folder's files, kept as the newest few, and
restored with the service stopped."""

import hashlib
import io
import json
import os
import stat
import tarfile
import threading
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from backup import RestoreError, check, restore
from pyrage import x25519

from backup import archive as archive_module
from backup.archive import KEYS, MANIFEST, Progress, compressing, data_files, decompressing, write
from backup.seal import Opening, identities
from core.config import SETTINGS, Config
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
    database = client.app.state.backups.database
    snapshot, taken = database.snapshot, []

    def snapshot_seen(name):
        taken.append(Path(snapshot(name)))
        return str(taken[-1])

    database.snapshot = snapshot_seen
    tasks, sent = client.app.state.backups.tasks, []
    announce = tasks.announce

    async def heard(event, about, urls):
        sent.append((event, about))
        await announce(event, about, urls)

    tasks.announce = heard
    try:
        r = client.post("/admin/backups")
        assert r.status_code == 202 and r.json()["kind"] == "backup"
        task = _wait_for_backup(client)
    finally:
        del database.snapshot
        tasks.announce = announce
    name = task["result"]["name"]
    listed = client.get("/admin/backups").json()
    assert name in [b["name"] for b in listed["backups"]] and listed["folder"] == str(Config.BACKUP_DIR)
    assert (Config.BACKUP_DIR / name).stat().st_mode & 0o077 == 0, "readable by the service's user only"
    # The plain copy of the database is made in the data folder, never in the backups' (which may be a share).
    assert [p.parent for p in taken] == [Config.SNAPSHOT_DIR] and Config.SNAPSHOT_DIR.parent == Config.DATA_DIR
    assert not taken[0].exists(), "the snapshot goes once packed"
    assert not list(Config.BACKUP_DIR.glob(".*")), "nothing of the backup's making is left in its folder"

    download = client.get(f"/admin/backups/{name}")
    assert download.status_code == 200 and download.headers["content-type"] == "application/octet-stream"
    # The result names the file's SHA-256, and so does the webhook that tells of it: a copy kept off the machine.
    sha256 = hashlib.sha256(download.content).hexdigest()
    assert task["result"]["sha256"] == sha256
    assert [(e, a["result"]["sha256"]) for e, a in sent if a["id"] == task["id"]] == [("backup.finished", sha256)]
    archive = tmp_path / name
    archive.write_bytes(download.content)
    manifest = _check(archive)
    paths = {f["path"] for f in manifest["files"]}
    assert {"toolkit.duckdb", "jobs/backup-test/log.txt"} <= paths
    assert not any(p.startswith(("backups/", ".")) or p.endswith(".wal") for p in paths)

    restored = tmp_path / "data"
    (restored / "old").mkdir(parents=True)
    aside = restore(archive, restored, keep=[]).aside
    assert (aside / "old").is_dir() and not (restored / "old").exists()
    assert (restored / "jobs" / "backup-test" / "log.txt").read_text() == "a job's log"
    database = Database(str(restored / "toolkit.duckdb"))
    try:
        assert TableStore(database)._get("backed", "notes", "1")["text"] == "kept"
    finally:
        database.close()


@pytest.mark.parametrize("sealed", [False, True])
def test_an_archive_that_does_not_read_back_fails_the_backup_and_is_deleted(client, monkeypatch, sealed):
    """The archive is read back and checked before it is given its name, a sealed one with the file key it was sealed
    with: a writer that breaks it (here bytes after its end) fails the task, and leaves neither the archive nor its
    partial file."""
    real = archive_module.write
    if sealed:
        monkeypatch.setattr(client.app.state.backups, "recipients", [str(x25519.Identity.generate().to_public())])

    def broken(out, *args, **kwargs):
        manifest = real(out, *args, **kwargs)
        out.write(b"not a tar")
        return manifest

    monkeypatch.setattr(archive_module, "write", broken)
    before = [b["name"] for b in client.get("/admin/backups").json()["backups"]]
    assert client.post("/admin/backups").status_code == 202
    task = until(lambda: (t := client.get("/admin/backups").json()["task"]) and t["status"] in ("succeeded", "failed")
                 and t, timeout=30, what="the backup to end")
    assert task["status"] == "failed" and "did not read back" in task["error"] and "past its end" in task["error"]
    assert [b["name"] for b in client.get("/admin/backups").json()["backups"]] == before
    assert not list(Config.BACKUP_DIR.glob(".*")) and not list(Config.SNAPSHOT_DIR.glob("*"))


def _members(path: Path, key=None) -> dict[str, bytes]:
    """The archive's members, opened with ``key`` (identities) when it is sealed."""
    with open(path, "rb") as f:
        source = Opening(f, key) if key else f
        with decompressing(source) as z, tarfile.open(fileobj=z, mode="r|") as tar:
            return {m.name: tar.extractfile(m).read() for m in tar}


def test_a_sealed_backup_opens_with_the_identity_and_holds_the_saved_keys(client, monkeypatch):
    """A backup sealed to the recipients opens with an identity of theirs, holds what a plain one does and the saved
    keys, opened, and leaves nothing plain behind; the keys reach neither the task nor its webhook."""
    backups, keys = client.app.state.backups, client.app.state.keys
    keys.put("BACKUP_TEST_KEY", "sk-sealed-in-the-archive")
    tasks, sent = client.app.state.backups.tasks, []
    announce = tasks.announce

    async def heard(event, about, urls):
        sent.append(about)

    tasks.announce = heard
    try:
        assert client.post("/admin/backups").status_code == 202
        plain = _wait_for_backup(client)["result"]
        assert not plain["sealed"] and plain["name"].endswith(".tar.zst")
        identity = x25519.Identity.generate()
        to = str(identity.to_public())
        monkeypatch.setattr(backups, "recipients", [to])  # BACKUP_RECIPIENTS, as create_app() hands it
        assert client.post("/admin/backups").status_code == 202
        task = _wait_for_backup(client)
    finally:
        tasks.announce = announce
        keys.put("BACKUP_TEST_KEY", "")
    sealed = task["result"]
    assert sealed["sealed"] and sealed["recipients"] == 1 and sealed["name"].endswith(".tar.zst.age")
    assert sealed["keys"] >= 1 and "keys" not in plain
    listed = client.get("/admin/backups").json()
    assert listed["recipients"] == [to]
    assert {(b["name"], b["sealed"]) for b in listed["backups"]} >= {(plain["name"], False), (sealed["name"], True)}
    path = Config.BACKUP_DIR / sealed["name"]
    assert path.read_bytes().startswith(b"age-encryption.org/v1\n")
    assert hashlib.sha256(path.read_bytes()).hexdigest() == sealed["sha256"]

    with open(path, "rb") as f:
        manifest = check(f, identities(str(identity)))
    assert manifest["recipients"] == [to]
    plain_files = {f["path"] for f in _check(Config.BACKUP_DIR / plain["name"])["files"]}
    assert {f["path"] for f in manifest["files"]} == plain_files
    members = _members(path, identities(str(identity)))
    assert json.loads(members[KEYS])["BACKUP_TEST_KEY"] == "sk-sealed-in-the-archive"
    assert KEYS not in _members(Config.BACKUP_DIR / plain["name"])
    # Never in what the task keeps, nor in what its webhook tells.
    assert "sk-sealed" not in json.dumps(task) and "sk-sealed" not in json.dumps(sent)
    assert not list(Config.BACKUP_DIR.glob(".*")) and not list(Config.SNAPSHOT_DIR.glob("*"))
    with open(path, "rb") as f, pytest.raises(RestoreError, match="not sealed to"):
        check(f, identities(str(x25519.Identity.generate())))


@pytest.mark.parametrize("sealed", [False, True])
def test_what_a_restore_by_hand_left_in_the_data_folder_is_not_packed(client, monkeypatch, sealed):
    """tar -x of an archive leaves its manifest, and its keys without --exclude, in the data folder: the next backup
    packs neither, so it reads back, and a plain one never holds the opened keys."""
    identity = x25519.Identity.generate()
    if sealed:
        monkeypatch.setattr(client.app.state.backups, "recipients", [str(identity.to_public())])
    left = [Config.DATA_DIR / MANIFEST, Config.DATA_DIR / KEYS]
    for path in left:
        path.write_text('{"version": "0", "files": []}')
    try:
        assert client.post("/admin/backups").status_code == 202
        name = _wait_for_backup(client)["result"]["name"]
    finally:
        for path in left:
            path.unlink()
    members = _members(Config.BACKUP_DIR / name, identities(str(identity)) if sealed else None)
    assert list(members).count(MANIFEST) == 1 and json.loads(members[MANIFEST])["version"] != "0"
    assert (KEYS in members) == sealed and b'"files": []' not in members.get(KEYS, b"")


def test_a_recipient_that_would_not_seal_stops_startup(monkeypatch):
    monkeypatch.setenv("BACKUP_RECIPIENTS", "age1notakey")
    with pytest.raises(ValueError, match="BACKUP_RECIPIENTS='age1notakey' is not a valid value: .*mistyped"):
        SETTINGS["BACKUP_RECIPIENTS"].read()


def test_an_identity_given_for_a_recipient_is_never_shown(monkeypatch):
    """In the file age-keygen writes, the public key is a comment and the identity the one line that is not."""
    identity = x25519.Identity.generate()
    for value in (str(identity), f"{identity.to_public()},{str(identity).lower()}"):
        monkeypatch.setenv("BACKUP_RECIPIENTS", value)
        with pytest.raises(ValueError, match=r"=\(hidden\) .*an identity .*the public key \(age1") as refused:
            SETTINGS["BACKUP_RECIPIENTS"].read()
        said = str(refused.value)
        assert str(identity)[16:] not in said.upper() and str(identity.to_public()) not in said


def test_the_recipients_cannot_be_changed_from_admin(client, tmp_path, monkeypatch):
    """Whoever names a recipient can read the saved keys a sealed backup holds: the admin key may not."""
    monkeypatch.setattr(Config, "ENV_FILE", tmp_path / "settings.env")  # should the PUT write one
    field = client.get("/admin/config").json()["fields"]["BACKUP_RECIPIENTS"]
    assert field["applies"] is None
    to = str(x25519.Identity.generate().to_public())
    r = client.put("/admin/config", json={"values": {"BACKUP_RECIPIENTS": [to]}})
    assert r.status_code == 400, r.text
    assert Config.BACKUP_RECIPIENTS == [] and not Config.ENV_FILE.exists()
    assert client.app.state.backups.recipients == []


def _check(archive: Path) -> dict:
    with open(archive, "rb") as f:
        return check(f)


def _write(out: Path, source: Path, tmp_path: Path) -> dict:
    """An archive of ``source``'s files, with a database snapshot, written to ``out`` as the runner writes one."""
    snapshot = tmp_path / "snap.duckdb"
    snapshot.write_bytes(b"database")
    with open(out, "wb") as raw, compressing(raw) as z:
        return write(z, ("toolkit.duckdb", snapshot), data_files(source, []), "test", Progress())


def _archive(tmp_path: Path, files: dict[str, bytes]) -> Path:
    source = tmp_path / "source"
    for name, data in files.items():
        (source / name).parent.mkdir(parents=True, exist_ok=True)
        (source / name).write_bytes(data)
    out = tmp_path / "backup-20250101-000000.tar.zst"
    _write(out, source, tmp_path)
    return out


def test_an_archive_streams_into_a_pipe_which_cannot_seek(tmp_path):
    source = tmp_path / "source"
    (source / "files").mkdir(parents=True)
    (source / "files/a").write_bytes(os.urandom(300_000))
    snapshot = tmp_path / "snap.duckdb"
    snapshot.write_bytes(b"database")
    read_end, write_end = os.pipe()
    received = []
    reader = threading.Thread(target=lambda: received.append(os.fdopen(read_end, "rb").read()))
    reader.start()
    with os.fdopen(write_end, "wb") as pipe, compressing(pipe) as z:
        manifest = write(z, ("toolkit.duckdb", snapshot), data_files(source, []), "test", Progress())
    reader.join(10)
    assert check(io.BytesIO(received[0])) == manifest
    assert [f["path"] for f in manifest["files"]] == ["toolkit.duckdb", "files/a"]


def test_a_streamed_file_that_shrinks_while_it_is_packed_is_padded_skipped_and_not_restored(tmp_path, monkeypatch):
    monkeypatch.setattr(archive_module, "WHOLE", 1024)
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
    out = tmp_path / "backup-20250101-000000.tar.zst"
    manifest = _write(out, source, tmp_path)
    assert [s["path"] for s in manifest["skipped"]] == ["jobs/checkpoint.bin"]
    assert "shrank while it was packed" in manifest["skipped"][0]["error"]
    # It is in the archive at the size its header gave, zeros after what was left of it.
    with open(out, "rb") as f, decompressing(f) as z, tarfile.open(fileobj=z, mode="r|") as tar:
        held = {m.name: tar.extractfile(m).read() for m in tar if m.isfile()}
    assert held["jobs/checkpoint.bin"] == b"x" * 1000 + bytes(499_000)
    # The archive holds the rest, as its manifest says, and a restore leaves the padded file out.
    assert [f["path"] for f in _check(out)["files"]] == ["toolkit.duckdb", "files/keep"]
    data = tmp_path / "data"
    restore(out, data, keep=[])
    assert (data / "files/keep").read_bytes() == b"y" * 5000 and not (data / "jobs").exists()


def test_a_restore_sets_aside_what_was_there_and_keeps_the_backups(tmp_path):
    archive = _archive(tmp_path, {"files/w/b/1": b"bytes", "secrets.json": b"{}"})
    data = tmp_path / "data"
    for name in ("toolkit.duckdb", "files/w/b/old", "backups/backup-x.tar.zst"):
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_bytes(b"before")
    done = restore(archive, data, keep=[data / "backups"])
    manifest, aside = done.manifest, done.aside
    assert manifest["version"] == "test"
    assert (data / "toolkit.duckdb").read_bytes() == b"database" and (data / "files/w/b/1").read_bytes() == b"bytes"
    assert (aside / "toolkit.duckdb").read_bytes() == b"before" and (aside / "files/w/b/old").exists()
    assert (data / "backups/backup-x.tar.zst").read_bytes() == b"before"
    assert sorted(p.name for p in data.iterdir()) == ["backups", aside.name, "files", "secrets.json", "toolkit.duckdb"]


def test_an_archive_inside_the_data_folder_is_refused_before_anything_moves(tmp_path):
    data = tmp_path / "data"
    archive = _archive(tmp_path, {"secrets.json": b"{}"})
    inside = data / "downloaded.tar.zst"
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
    """The archive with its members passed through ``change(name, data)``: None drops one, a list puts several in its
    place (name, data)."""
    with open(archive, "rb") as f, decompressing(f) as z, tarfile.open(fileobj=z, mode="r|") as tar:
        members = [(m, tar.extractfile(m).read()) for m in tar]
    with open(archive, "wb") as f, compressing(f) as z, tarfile.open(fileobj=z, mode="w|") as tar:
        for member, data in members:
            changed = change(member.name, data)
            for name, data in changed if isinstance(changed, list) else [] if changed is None else [(member.name, changed)]:
                info = tarfile.TarInfo(name)
                info.size = len(data)
                tar.addfile(info, io.BytesIO(data))


def _skipping(name, data):
    """The manifest saying secrets.json was skipped."""
    manifest = json.loads(data)
    manifest["files"] = [f for f in manifest["files"] if f["path"] != "secrets.json"]
    return json.dumps({**manifest, "skipped": [{"path": "secrets.json", "error": "shrank"}]}).encode()


def _manifest(data, **fields):
    """The manifest with ``fields`` changed, None dropping one."""
    manifest = {**json.loads(data), **fields}
    return json.dumps({k: v for k, v in manifest.items() if v is not None}).encode()


@pytest.mark.parametrize("change, said", [
    (lambda name, data: b"other" if name == "secrets.json" else data, "not the file"),
    (lambda name, data: None if name == MANIFEST else data, "no backup manifest"),
    (lambda name, data: None if name == "secrets.json" else data, "disagree"),
    # A member neither named nor skipped, one twice, and one after the manifest
    (lambda name, data: [(name, data), ("files/extra", b"x")] if name == "secrets.json" else data, "disagree"),
    (lambda name, data: [(name, data), (name, data)] if name == "secrets.json" else data, "twice"),
    (lambda name, data: [(name, data), ("files/extra", b"x")] if name == MANIFEST else data, "past its manifest"),
    # A skipped member is let through, but not unpacked (above), and a manifest of a format to come is refused
    (lambda name, data: _skipping(name, data) if name == MANIFEST else data, None),
    (lambda name, data: json.dumps({**json.loads(data), "format": 3}).encode() if name == MANIFEST else data, "format"),
    # What a restore prints once done: a forged manifest's is refused before
    (lambda name, data: _manifest(data, version=None) if name == MANIFEST else data, "version or recipients"),
    (lambda name, data: _manifest(data, recipients=5) if name == MANIFEST else data, "version or recipients"),
    (lambda name, data: _manifest(data, recipients=[{}]) if name == MANIFEST else data, "version or recipients"),
])
def test_a_damaged_archive_is_refused_before_anything_moves(tmp_path, change, said):
    archive = _archive(tmp_path, {"secrets.json": b"{}"})
    _rewritten(archive, change)
    data = tmp_path / "data"
    data.mkdir()
    (data / "toolkit.duckdb").write_bytes(b"before")
    if said is None:
        restore(archive, data, keep=[])
        assert (data / "toolkit.duckdb").read_bytes() == b"database" and not (data / "secrets.json").exists()
        return
    with pytest.raises(RestoreError, match=said):
        restore(archive, data, keep=[])
    assert [p.name for p in data.iterdir()] == ["toolkit.duckdb"]


def test_bytes_after_the_end_of_an_archive_are_refused(tmp_path):
    archive = _archive(tmp_path, {"secrets.json": b"{}"})
    with open(archive, "rb") as f, decompressing(f) as z:
        tar = z.read()
    # Past the tar's end, inside the compressed stream
    with open(archive, "wb") as f, compressing(f) as z:
        z.write(tar + b"more")
    with pytest.raises(RestoreError, match="past its end"):
        _check(archive)
    # After the compressed stream
    with open(archive, "wb") as f, compressing(f) as z:
        z.write(tar)
    with open(archive, "ab") as f:
        f.write(b"more")
    with pytest.raises(RestoreError, match="damaged"):
        _check(archive)


def _tree(folder: Path) -> dict[str, bytes]:
    """Every file under ``folder``, by its path in it, with its bytes."""
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in sorted(folder.rglob("*")) if p.is_file()}


def test_a_truncated_archive_is_refused_before_anything_moves(tmp_path):
    archive = _archive(tmp_path, {"files/w/b/1": b"x" * 20_000, "secrets.json": b"{}"})
    with open(archive, "r+b") as f:
        f.truncate(archive.stat().st_size // 2)
    data = tmp_path / "data"
    data.mkdir()
    (data / "toolkit.duckdb").write_bytes(b"before")
    with pytest.raises(RestoreError, match="damaged|not a backup"):
        restore(archive, data, keep=[])
    assert [p.name for p in data.iterdir()] == ["toolkit.duckdb"]


def test_an_unpack_that_fails_part_way_puts_the_data_back(tmp_path, monkeypatch):
    archive = _archive(tmp_path, {"files/w/b/1": b"new", "files/w/b/2": b"new", "secrets.json": b"{}"})
    data = tmp_path / "data"
    for name in ("toolkit.duckdb", "files/w/b/1", "files/w/b/old", "evidence/keys/k.pem", "backups/backup-x.tar"):
        (data / name).parent.mkdir(parents=True, exist_ok=True)
        (data / name).write_bytes(b"before " + name.encode())
    before = _tree(data)
    real, made = tarfile.TarFile.makefile, []

    def disk_full_at_the_third(self, tarinfo, targetpath):
        made.append(targetpath)
        if len(made) == 3:
            raise OSError(28, "No space left on device")
        return real(self, tarinfo, targetpath)

    monkeypatch.setattr(tarfile.TarFile, "makefile", disk_full_at_the_third)
    with pytest.raises(RestoreError, match="No space left.*as it was"):
        restore(archive, data, keep=[data / "backups"])
    assert _tree(data) == before
    assert not list(data.glob("before-restore-*")) and not (data / "secrets.json").exists()


def test_an_unpack_interrupted_part_way_puts_the_data_back_too(tmp_path, monkeypatch):
    archive = _archive(tmp_path, {"files/w/b/1": b"new", "secrets.json": b"{}"})
    data = tmp_path / "data"
    (data / "files/w/b").mkdir(parents=True)
    (data / "files/w/b/1").write_bytes(b"before")
    before = _tree(data)
    real = tarfile.TarFile.makefile

    def interrupted(self, tarinfo, targetpath):
        if tarinfo.name == "secrets.json":
            raise KeyboardInterrupt()
        return real(self, tarinfo, targetpath)

    monkeypatch.setattr(tarfile.TarFile, "makefile", interrupted)
    with pytest.raises(KeyboardInterrupt):
        restore(archive, data, keep=[])
    assert _tree(data) == before and not list(data.glob("before-restore-*"))


def test_two_restores_in_one_second_set_aside_into_two_folders(tmp_path, monkeypatch):
    import importlib

    # The module, which backup's restore (the function) hides.
    monkeypatch.setattr(importlib.import_module("backup.restore").time, "strftime", lambda *args: "before-restore-20250101-000000")
    archive = _archive(tmp_path, {"secrets.json": b"{}"})
    data = tmp_path / "data"
    data.mkdir()
    (data / "toolkit.duckdb").write_bytes(b"before")
    first = restore(archive, data, keep=[]).aside
    second = restore(archive, data, keep=[]).aside
    assert first != second and (first / "toolkit.duckdb").read_bytes() == b"before"
    assert (second / "toolkit.duckdb").read_bytes() == b"database"


def test_a_backups_folder_below_the_top_of_the_data_folder_stays_in_place(tmp_path):
    archive = _archive(tmp_path, {"files/w/b/1": b"bytes", "store/other": b"restored"})
    data = tmp_path / "data"
    backups = data / "store" / "backups"
    backups.mkdir(parents=True)
    kept = backups / archive.name
    kept.write_bytes(archive.read_bytes())
    (data / "store" / "other").write_bytes(b"before")
    (data / "store" / "mine").write_bytes(b"before")
    (data / "toolkit.duckdb").write_bytes(b"before")
    aside = restore(kept, data, keep=[backups]).aside
    assert kept.read_bytes() == archive.read_bytes()
    assert (data / "toolkit.duckdb").read_bytes() == b"database" and (data / "store/other").read_bytes() == b"restored"
    assert not (data / "store/mine").exists() and (aside / "store/mine").read_bytes() == b"before"
    assert (aside / "toolkit.duckdb").read_bytes() == b"before" and not (aside / "store/backups").exists()


def test_files_come_back_with_their_modes(tmp_path):
    source = tmp_path / "source"
    record = source / "evidence/captures/c1/record.json"
    record.parent.mkdir(parents=True)
    record.write_bytes(b"{}")
    os.chmod(record, 0o444)
    archive = tmp_path / "backup-20250101-000000.tar.zst"
    _write(archive, source, tmp_path)
    data = tmp_path / "data"
    restore(archive, data, keep=[])
    assert stat.S_IMODE((data / "evidence/captures/c1/record.json").stat().st_mode) == 0o444


def _old_archive(path: Path) -> Path:
    """An archive as the versions before wrote one: a bare tar, its manifest of format 1 last."""
    manifest = json.dumps({"format": 1, "files": [], "skipped": []}).encode()
    with tarfile.open(path, "w", format=tarfile.PAX_FORMAT) as tar:
        for name, data in {"secrets.json": b"{}", MANIFEST: manifest}.items():
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return path


def test_an_archive_of_the_format_before_is_listed_kept_by_keep_and_refused_by_a_restore(client, tmp_path):
    Config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    old = _old_archive(Config.BACKUP_DIR / "backup-20000106-000000.tar")
    try:
        assert {"name": old.name, "sealed": False}.items() <= next(
            b for b in client.get("/admin/backups").json()["backups"] if b["name"] == old.name).items()
        assert client.get(f"/admin/backups/{old.name}").content == old.read_bytes()
        data = tmp_path / "data"
        data.mkdir()
        with pytest.raises(RestoreError, match="format before .* restore it with the version that made it"):
            restore(old, data, keep=[])
        assert list(data.iterdir()) == []
        assert client.delete(f"/admin/backups/{old.name}").status_code == 204 and not old.exists()
    finally:
        old.unlink(missing_ok=True)


def test_the_snapshot_folder_of_the_versions_before_is_removed(client):
    old = Config.BACKUP_DIR / ".snapshot"
    old.mkdir(parents=True, exist_ok=True)
    (old / "backup-20000101-000000.duckdb").write_bytes(b"a plain copy a crash left")
    client.app.state.backups._new_name(False)
    assert not old.exists()


def test_only_the_newest_are_kept(client):
    backups = client.app.state.backups
    keep = backups.keep
    Config.BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    names = ["backup-20000101-000000.tar", *(f"backup-2000010{i}-000000.tar.zst" for i in range(2, 5))]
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
    first = Config.BACKUP_DIR / "backup-29990101-000000.tar.zst"
    second = Config.BACKUP_DIR / "backup-29990101-000000-2.tar.zst"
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


@pytest.mark.parametrize("name", ["..%2Fsecrets.json", "secrets.json", "backup-20000101-000000.tar.zst",
                                  "backup-20000101-000000.tar", ".snapshot"])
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
    made = Config.BACKUP_DIR / "backup-20000105-000000.tar.zst"
    made.write_bytes(b"archive")
    try:
        backups = client.app.state.backups
        result = client.portal.call(backups._run, {"id": "resumed", "state": {"name": made.name}})
        assert result == {"name": made.name, "size": 7, "sha256": hashlib.sha256(b"archive").hexdigest(),
                          "sealed": False}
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
    database = Database(str(data / "toolkit.duckdb"), snapshot_dir=str(data / ".snapshot"))

    async def scenario():
        tasks = TaskRunner(TaskStore(database, TableStore(database)))
        backups = Backups(database, tasks, Scheduler(tasks), data, data / "backups", 3, "0")
        new_name, naming, loop = backups._new_name, asyncio.Event(), asyncio.get_running_loop()

        def slow_name(*args):  # the moments before the name is kept, widened
            loop.call_soon_threadsafe(naming.set)
            time.sleep(0.3)
            return new_name(*args)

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
