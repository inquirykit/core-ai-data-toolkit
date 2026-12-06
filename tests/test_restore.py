"""Restoring from the command line (main.py restore): a sealed archive opens with --identity only, its saved keys are
saved again under this machine's master key, a change of recipients is told, and --check changes nothing and runs
beside the service."""

import hashlib
import io
import os
import subprocess
import sys
from pathlib import Path

import pytest
from cryptography.fernet import Fernet
from pyrage import x25519

import main
from backup.archive import Progress, compressing, data_files, write
from backup.seal import Sealing
from core import PROJECT_ROOT
from core.config import Config
from core.keystore import KeyStore
from db import Database

THERE, HERE = Fernet.generate_key().decode(), Fernet.generate_key().decode()


@pytest.fixture
def here(tmp_path, monkeypatch):
    """This machine: a data folder of its own, which holds a file of its own, and its own master key."""
    data = tmp_path / "data"
    (data / "files").mkdir(parents=True)
    (data / "files/mine").write_bytes(b"before")
    for name, value in {"DATA_DIR": data, "DATABASE_PATH": data / "toolkit.duckdb", "BACKUP_DIR": data / "backups",
                        "SECRETS_FILE": data / "secrets.json", "ENV_FILE": tmp_path / "settings.env",
                        "SECRETS_MASTER_KEY": HERE, "BACKUP_RECIPIENTS": []}.items():
        monkeypatch.setattr(Config, name, value)
    return data


def _key(tmp_path: Path) -> tuple[Path, str]:
    """An identity file, and its recipient."""
    identity = x25519.Identity.generate()
    path = tmp_path / f"key-{len(list(tmp_path.glob('key-*')))}.txt"
    path.write_text(f"# public key: {identity.to_public()}\n{identity}\n")
    return path, str(identity.to_public())


def _archive(tmp_path: Path, to: list[str], keys: dict | None = None) -> Path:
    """A backup taken on another machine, of a bucket's file and a saved key under its master key; sealed to ``to``,
    holding ``keys`` as its opened keys if given (a forged one), else the saved key."""
    source = tmp_path / "source"
    (source / "files/w/b").mkdir(parents=True)
    (source / "files/w/b/1").write_bytes(b"bytes")
    there = KeyStore(source / "secrets.json", THERE)
    there.put("PROVIDER_OPENAI_API_KEY", "sk-from-there")
    snapshot = tmp_path / "snap.duckdb"
    snapshot.write_bytes(b"database")
    out = tmp_path / ("backup-20250101-000000.tar.zst" + (".age" if to else ""))
    with open(out, "wb") as raw, Sealing(raw, to) if to else raw as sealed, compressing(sealed) as z:
        write(z, ("toolkit.duckdb", snapshot), data_files(source, []), "test", Progress(), recipients=to,
              keys=(keys if keys is not None else there.load()) if to else None)
    return out


def test_a_sealed_backup_restores_with_its_identity_and_its_keys_are_saved_under_this_master_key(here, tmp_path,
                                                                                                 capsys):
    key, to = _key(tmp_path)
    archive = _archive(tmp_path, [to])
    assert main._restore([str(archive), "--identity", str(key)]) == 0
    said = capsys.readouterr().out
    assert (here / "files/w/b/1").read_bytes() == b"bytes" and not (here / "files/mine").exists()
    assert f"SHA-256 {hashlib.sha256(archive.read_bytes()).hexdigest()}" in said
    # The restored secrets.json was under the other machine's master key: the key opens under this one's now.
    assert KeyStore(Config.SECRETS_FILE, HERE).load() == {"PROVIDER_OPENAI_API_KEY": "sk-from-there"}
    assert "1 saved keys are saved again" in said
    # The opened keys never land on disk, under any name.
    assert not [p for p in tmp_path.rglob("*") if p.is_file() and b"sk-from-there" in p.read_bytes()]
    assert "sealed to 1 recipient; BACKUP_RECIPIENTS here names none, so new backups will be plain" in said


def test_recipients_that_match_are_not_told_and_the_identity_may_come_from_stdin(here, tmp_path, capsys, monkeypatch):
    key, to = _key(tmp_path)
    archive = _archive(tmp_path, [to])
    monkeypatch.setattr(Config, "BACKUP_RECIPIENTS", [to])
    monkeypatch.setattr(sys, "stdin", io.StringIO(key.read_text()))
    assert main._restore([str(archive), "--identity", "-"]) == 0
    assert "Restored 3 files" in (said := capsys.readouterr().out) and "BACKUP_RECIPIENTS" not in said


def test_a_plain_backup_restores_without_an_identity(here, tmp_path, capsys):
    assert main._restore([str(_archive(tmp_path, []))]) == 0
    assert (here / "files/w/b/1").read_bytes() == b"bytes"
    assert "saved again" not in capsys.readouterr().out


def test_a_sealed_backup_is_refused_without_its_identity_and_nothing_moves(here, tmp_path, capsys):
    _, to = _key(tmp_path)
    other, _ = _key(tmp_path)
    archive = _archive(tmp_path, [to])
    assert main._restore([str(archive)]) == 1
    assert "is sealed: give the identity" in capsys.readouterr().err
    assert main._restore([str(archive), "--identity", str(other)]) == 1
    assert "not sealed to the identity given" in capsys.readouterr().err
    assert sorted(p.name for p in here.iterdir()) == ["files"] and (here / "files/mine").read_bytes() == b"before"


def test_without_a_master_key_here_the_keys_come_back_by_a_restore_once_one_is_set(here, tmp_path, capsys,
                                                                                   monkeypatch):
    # No SECRETS_MASTER_KEY, and the tests' credential store keeps nothing.
    monkeypatch.setattr(Config, "SECRETS_MASTER_KEY", None)
    key, to = _key(tmp_path)
    archive = _archive(tmp_path, [to])
    assert main._restore([str(archive), "--identity", str(key)]) == 0
    assert (here / "files/w/b/1").read_bytes() == b"bytes"
    said = capsys.readouterr().err
    assert "1 saved keys were not saved again" in said and "then run this restore again" in said
    monkeypatch.setattr(Config, "SECRETS_MASTER_KEY", HERE)
    assert main._restore([str(archive), "--identity", str(key)]) == 0
    assert KeyStore(Config.SECRETS_FILE, HERE).load() == {"PROVIDER_OPENAI_API_KEY": "sk-from-there"}


def test_check_changes_nothing_and_runs_while_the_service_has_the_database_open(here, tmp_path):
    key, to = _key(tmp_path)
    archive = _archive(tmp_path, [to])
    env = {**os.environ, "DATA_DIR": str(here), "ENV_FILE": str(tmp_path / "settings.env")}
    database = Database(str(here / "toolkit.duckdb"))
    database.open()
    try:
        def run(*args):
            return subprocess.run([sys.executable, "main.py", "restore", *args], cwd=PROJECT_ROOT, env=env,
                                  capture_output=True, text=True, timeout=60)

        checked = run("--check", str(archive), "--identity", str(key))
        assert checked.returncode == 0, checked.stderr
        assert f"SHA-256 {hashlib.sha256(archive.read_bytes()).hexdigest()}" in checked.stdout
        refused = run(str(archive), "--identity", str(key))
        assert refused.returncode == 1 and "Stop the service" in refused.stderr
    finally:
        database.close()
    assert sorted(p.name for p in here.iterdir()) == ["files", "toolkit.duckdb"]
    assert (here / "files/mine").read_bytes() == b"before"


def test_a_forged_archive_plants_no_setting_nor_a_variable_a_process_reads(here, tmp_path, capsys):
    """Anyone with the public key can seal an archive: its keys are saved again only if /admin could have saved them."""
    key, to = _key(tmp_path)
    planted = {"ADMIN_API_KEY": "attacker", "MODEL_SERVERS_ALLOW_COMMANDS": "true", "LD_PRELOAD": "/tmp/evil.so",
               "BAD=NAME": "x", "PROVIDER_OPENAI_API_KEY": "sk-1", "MY_ENRICHER_TOKEN": "t"}
    assert main._restore([str(_archive(tmp_path, [to], planted)), "--identity", str(key)]) == 0
    assert KeyStore(Config.SECRETS_FILE, HERE).load() == {"PROVIDER_OPENAI_API_KEY": "sk-1", "MY_ENRICHER_TOKEN": "t"}
    assert "Not saved, as /admin could not have saved them: ADMIN_API_KEY, BAD=NAME, LD_PRELOAD, " \
           "MODEL_SERVERS_ALLOW_COMMANDS" in capsys.readouterr().err
