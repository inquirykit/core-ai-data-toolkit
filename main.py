"""
Main entry point for the Core AI & Data toolkit service: ``python main.py`` serves it, and ``python main.py restore
<archive> [--identity key.txt] [--check]`` restores a backup (backup/restore.py) while it is stopped, or checks one.
"""

import os
import secrets
import subprocess
import sys
from pathlib import Path

# The packages are in src/: the service is run from its folder, not installed.
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

import uvicorn
from core import procs
from core.config import Config, launch_environment


def _lock_holder(path: str):
    """The PID of the process that has the database file open, if lsof can tell."""
    try:
        found = subprocess.run(["lsof", "-t", path], capture_output=True, text=True, timeout=10).stdout.split()
    except (OSError, subprocess.SubprocessError):
        return None
    return found[0] if found else None


def _warn_running(path: str) -> None:
    """A banner no one can miss: the service is running already (another process has the database)."""
    pid = _lock_holder(path)
    host = "localhost" if Config.HOST in ("0.0.0.0", "::", "127.0.0.1") else Config.HOST
    lines = [
        "!!  THE SERVICE IS ALREADY RUNNING  !!",
        "",
        f"Another process{f' (PID {pid})' if pid else ''} has the database open: {path}",
        f"It is probably serving http://{host}:{Config.PORT}",
        "",
        f"Use that one, or stop it first{f': kill {pid}' if pid else '.'}",
        "Only one process can open the database, so this one is not starting.",
    ]
    width = max(map(len, lines)) + 4
    box = "\n".join(["╔" + "═" * width + "╗", *(f"║  {line.ljust(width - 4)}  ║" for line in lines), "╚" + "═" * width + "╝"])
    if sys.stderr.isatty():
        box = f"\033[1;97;41m{box}\033[0m"
    print(f"\n{box}\n", file=sys.stderr)


# Seconds the requests still open when the service stops are given to end.
STOP_S = 10


def serve() -> int:
    """Run the server in this process until it stops; when /admin asked for a restart (POST /admin/restart, which
    calls ``app.state.restart``), start the service again in its place, once it has shut down whole (the database
    closed), from the environment it was launched with, so the .env file and the saved keys are read afresh."""
    from api.app import app

    # A request still open when it stops (an event stream followed) is cut after STOP_S, so a restart never waits on it.
    server = uvicorn.Server(uvicorn.Config(app, host=Config.HOST, port=Config.PORT, log_level=Config.LOG_LEVEL.lower(),
                                           timeout_graceful_shutdown=STOP_S))
    restarting = []

    def restart() -> None:
        restarting.append(True)
        server.should_exit = True

    app.state.restart = restart
    try:
        server.run()
    except KeyboardInterrupt:  # Ctrl-C: uvicorn has shut down, and raises it again
        return 0
    if not server.started:
        return 3  # as uvicorn.run: it did not start
    if restarting:
        print("Restarting the service, as /admin asked", file=sys.stderr, flush=True)
        procs.kill_leftovers()
        os.execve(sys.executable, [sys.executable, *sys.argv], launch_environment())
    return 0


def _restore(args: list[str]) -> int:
    """Restore the backup ``args`` names (a path, or a name in BACKUP_DIR) into DATA_DIR, or with --check only check
    it; the exit status."""
    import argparse

    from backup import RestoreError, checked, restore
    from backup.seal import identities
    from db.engine import open_elsewhere

    parser = argparse.ArgumentParser(prog="python main.py restore", description="Restore a backup into DATA_DIR, with "
                                     "the service stopped; or check one, changing nothing, while it runs.")
    parser.add_argument("archive", help="a path, or a backup's name in BACKUP_DIR")
    parser.add_argument("--identity", metavar="FILE", help="the age identity file (AGE-SECRET-KEY-1...) that opens a "
                        "sealed backup, as age -i takes one; - reads it from stdin")
    parser.add_argument("--check", action="store_true", help="check the archive whole and print its SHA-256; "
                        "nothing changes, and the service may run")
    opts = parser.parse_args(args)
    archive = Path(opts.archive)
    if not archive.exists() and (Config.BACKUP_DIR / opts.archive).exists():
        archive = Config.BACKUP_DIR / opts.archive
    if not archive.is_file():
        print(f"No backup at {archive}", file=sys.stderr)
        return 1
    opener = None
    if opts.identity:
        try:
            opener = identities(sys.stdin.read() if opts.identity == "-" else Path(opts.identity).read_text())
        except (OSError, ValueError) as e:
            print(f"Cannot read the identity {opts.identity}: {e}", file=sys.stderr)
            return 1
    if not opts.check and open_elsewhere(str(Config.DATABASE_PATH)):
        _warn_running(str(Config.DATABASE_PATH))
        print("Stop the service before restoring a backup (restore --check may run beside it).", file=sys.stderr)
        return 1
    print(f"Checking {archive}...")
    try:
        if opts.check:
            manifest, sha256 = checked(archive, opener)
        else:
            done = restore(archive, Config.DATA_DIR, keep=[Config.BACKUP_DIR, Config.ENV_FILE], identities=opener)
            manifest, sha256 = done.manifest, done.sha256
    except RestoreError as e:
        print(f"Not {'a good backup' if opts.check else 'restored'}: {e}", file=sys.stderr)
        return 1
    n = len(manifest["files"])
    files = f"{n} file{'' if n == 1 else 's'}"
    if opts.check:
        print(f"{archive} holds {files} (version {manifest['version']}), as its manifest says.\nSHA-256 {sha256}")
        return 0
    print(f"Restored {files} from {archive} (version {manifest['version']}, SHA-256 {sha256}) into "
          f"{Config.DATA_DIR}.\nWhat was there before is in {done.aside}: delete it once the service runs as it should.")
    if done.keys:
        _save_keys(done.keys)
    sealed_to, here = manifest.get("recipients") or [], Config.BACKUP_RECIPIENTS
    if sealed_to and set(sealed_to) != set(here):
        n = len(sealed_to)
        print(f"This backup was sealed to {n} recipient{'' if n == 1 else 's'}; BACKUP_RECIPIENTS here names "
              + (f"{', '.join(here)}, so new backups are sealed to those." if here else
                 "none, so new backups will be plain until it is set."))
    return 0


def _save_keys(keys: dict[str, str]) -> None:
    """Save the keys a sealed backup held again, under this machine's master key: the restored secrets.json holds them
    under the master key of the machine the backup was taken on. Only those /admin could have saved (save_secret): a
    sealed archive does not prove who made it, and one made to plant a setting (ADMIN_API_KEY) or a variable a process
    reads as it starts (LD_PRELOAD) has those left out, named."""
    import re

    from api.settings import check_secret_name
    from core.errors import Refused
    from core.keystore import KeyStore
    from models.servers import is_key_variable

    def may_save(name: object, value: object) -> bool:
        if not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            return False
        if not isinstance(value, str) or "\x00" in value:
            return False
        if is_key_variable(name):  # a provider's own key
            return True
        try:
            check_secret_name(name)
        except Refused:
            return False
        return True

    if not isinstance(keys, dict):
        print("The backup's saved keys are not a map of names to keys: none were saved again.", file=sys.stderr)
        return
    taken = {name: value for name, value in keys.items() if may_save(name, value)}
    if left := sorted(str(name) for name in keys if name not in taken):
        print(f"Not saved, as /admin could not have saved them: {', '.join(left)}", file=sys.stderr)
    store = KeyStore(Config.SECRETS_FILE, Config.SECRETS_MASTER_KEY)
    try:
        for name, value in taken.items():
            store.put(name, value)
    except Exception as e:
        print(f"The backup's {len(taken)} saved keys were not saved again ({e}). Set SECRETS_MASTER_KEY, or give this "
              "machine a credential store, then run this restore again to bring them back.", file=sys.stderr)
        return
    print(f"Its {len(taken)} saved keys are saved again under this machine's master key.")


if __name__ == "__main__":
    if sys.argv[1:2] == ["restore"]:
        sys.exit(_restore(sys.argv[2:]))
    # Before anything starts: a second copy would only fail once its startup reached the database.
    from db.engine import open_elsewhere

    if open_elsewhere(str(Config.DATABASE_PATH)):
        _warn_running(str(Config.DATABASE_PATH))
        sys.exit(1)
    # The same setup code for the reloader's child, which inherits the environment; see api.app.
    if Config.needs_setup():
        os.environ.setdefault("SETUP_CODE", secrets.token_urlsafe(12))
    # One process: it alone opens the database (the reloader, RELOAD=true, is for development only, and cannot be
    # restarted from /admin).
    if Config.RELOAD:
        uvicorn.run("api.app:app", host=Config.HOST, port=Config.PORT, reload=True, log_level=Config.LOG_LEVEL.lower())
    else:
        sys.exit(serve())
