"""
Main entry point for the Core AI & Data toolkit service: ``python main.py`` serves it, and ``python main.py restore
<archive>`` restores a backup (backup/restore.py) while it is stopped.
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
    """Restore the backup ``args`` names (a path, or a name in BACKUP_DIR) into DATA_DIR; the exit status."""
    from backup import RestoreError, restore
    from db.engine import open_elsewhere

    if len(args) != 1:
        print("Usage: python main.py restore <archive>  (a path, or a backup's name in BACKUP_DIR)", file=sys.stderr)
        return 2
    archive = Path(args[0])
    if not archive.exists() and (Config.BACKUP_DIR / args[0]).exists():
        archive = Config.BACKUP_DIR / args[0]
    if not archive.is_file():
        print(f"No backup at {archive}", file=sys.stderr)
        return 1
    if open_elsewhere(str(Config.DATABASE_PATH)):
        _warn_running(str(Config.DATABASE_PATH))
        print("Stop the service before restoring a backup.", file=sys.stderr)
        return 1
    print(f"Checking {archive}...")
    try:
        manifest, aside = restore(archive, Config.DATA_DIR, keep=[Config.BACKUP_DIR, Config.ENV_FILE])
    except RestoreError as e:
        print(f"Not restored: {e}", file=sys.stderr)
        return 1
    n = len(manifest["files"])
    print(f"Restored {n} file{'' if n == 1 else 's'} from {archive} (version {manifest['version']}) into "
          f"{Config.DATA_DIR}.\nWhat was there before is in {aside}: delete it once the service runs as it should.")
    return 0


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
