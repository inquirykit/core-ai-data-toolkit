"""
The processes Script nodes run in (nodes.py, the Script node): Python an admin wrote, run on each page of a
workflow's rows in a process of its own, sandboxed before the code is read: it reads and writes only its own folder,
with no network, and on macOS starts no program and reaches no mach service, the clipboard's included
(script_harness.py says how, and what Linux allows).

The Script nodes of a run (a run, a dry run, an invoke: nodes.Scope) that name one environment share one process,
started at the first page any of them gets and ended with the run; each node's code is loaded into it at the node's
first page, in a namespace of its own. So a run's pages pay the start (Python, the sandbox, the code's imports: about
half a second with polars) once, and nothing the code keeps reaches another run. A namespace is no wall: the nodes
share the process's folder and working directory, its log, its imported modules and builtins, and one can reach the
other's objects. That is the same admin's code in the same run, so sharing a process trusts no one more. A page that takes longer than the node's timeout, or a run cancelled
while a page is under way, ends the process at once: an answer it still owes would be out of step. Any failure ends
the run (nodes run one at a time), so a process ended for one node is never asked by another. While a page runs, its
code may ask models (ask(), script_harness.py): the page answers each ask through what the node passes it, so this
module asks no model itself, and the time that takes is not the page's.

The process runs a job environment's Python (JOB_ENVS_DIR/<env>, made by the setup-env job), never the service's,
with an environment of its own: none of the service's variables, so no key or proxy reaches it. If the sandbox cannot
be applied there (no nono_py in the environment, a system without Landlock or Seatbelt), the code does not run: 503.
Scripts are off unless the operator turns them on (WORKFLOW_SCRIPTS), and SCRIPT_PROCESSES caps the processes at once,
the only bound on their memory on macOS. This module never reads the settings: api/app.py passes them (``ScriptHost``).

Spares (SCRIPT_SPARES) take the start off an invoke: for each environment a run started a process of in the last
IDLE_S, ``refill`` (an every() loop of api/app.py's) keeps that many processes started, sandboxed and with the modules
imported that the code loaded there imports first (its leading import lines, before any of its code runs), waiting for
their first code. A run's start takes one (a few ms, where a start is 0.2 to 0.8 s), and it ends with that run as any
process does: a spare is used once, so it carries nothing from one run to another. A spare, ready or still starting,
holds one of the SCRIPT_PROCESSES places and gives it up to a run that finds none free; one whose environment was set
up again since it started (its ``.ready``) is ended unused.
"""

import ast
import asyncio
import contextlib
import json
import logging
import shutil
import signal
import sys
import tempfile
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from core import procs
from core.errors import Forbidden, Refused, ServiceError, Unavailable

logger = logging.getLogger(__name__)

HARNESS = Path(__file__).with_name("script_harness.py")
# Seconds a process waits for a place among SCRIPT_PROCESSES before it gives up: 503.
SLOT_WAIT_S = 30
# The process's stderr: the code's prints and its tracebacks, kept in its folder; the end of it says why it died.
LOG = "stderr.log"
# The most of an error's text kept: the end of the log, a refusal the code is told.
ERROR_CHARS = 2000
# The longest line a page's answer may be.
LINE_LIMIT = 256 * 1024 * 1024
# Seconds after its last run's start that an environment's spares are kept; then they end and it is forgotten.
IDLE_S = 600
# Seconds a spare has to start and import what it is given.
SPARE_START_S = 60
# The most module names an environment's spares import.
IMPORTS_KEPT = 64
# Seconds between ``refill``'s runs (api/app.py), so the next invoke finds a spare again soon after one is taken.
REFILL_S = 1.0


class ScriptFailed(Refused):
    """The code failed (an exception, a timeout, its process gone), saying why in the words its author needs."""


class ScriptHost:
    """Scripts as the service lets them run, from api/app.py: at all (``enabled``, WORKFLOW_SCRIPTS), in the job
    environments of ``envs_dir`` (JOB_ENVS_DIR), ``processes`` at once (SCRIPT_PROCESSES), each in a folder of its own
    in ``work_dir`` (DATA_DIR/.scripts), with ``spares`` (SCRIPT_SPARES) waiting per environment used lately."""

    def __init__(self, enabled: bool, envs_dir: Path, processes: int = 4, *, work_dir: Path, spares: int = 0):
        self.enabled = enabled
        self.envs_dir = envs_dir
        self.work_dir = work_dir
        self.processes = processes
        self.slots = asyncio.Semaphore(processes)
        self.live: set[Harness] = set()
        self.spares = spares
        # By environment: the spares ready, when a run last started a process (monotonic), and the leading imports
        # of the code loaded there.
        self.kept: dict[str, list[Harness]] = {}
        self.used: dict[str, float] = {}
        self.imports: dict[str, list[str]] = {}
        # The spare ``refill`` is starting, holding a place a run that finds none free cancels it for; and the runs
        # waiting for a place, while which no spare starts.
        self.starting: asyncio.Future[Harness | None] | None = None
        self.waiting = 0

    def clear(self) -> None:
        """Remove the folders left in ``work_dir`` by the processes of a service that died (killed, crashed): run
        at startup, before any process of this one has a folder there."""
        for leftover in self.work_dir.glob("script-*"):
            _removed(leftover)

    def allowed(self) -> None:
        """Forbidden while scripts are off."""
        if not self.enabled:
            raise Forbidden("Script nodes are off: the service's operator turns them on (WORKFLOW_SCRIPTS=true)")

    def check(self, env: str) -> Path:
        """The Python of environment ``env``; Forbidden while scripts are off, Unavailable until it is set up."""
        self.allowed()
        # macOS's sandbox lets a process whose folder is under the system's per-user temporary folders
        # (/var/folders) look names up in DNS, a way out for what it read: never there.
        if sys.platform == "darwin" and self.work_dir.resolve().is_relative_to("/private/var/folders"):
            raise Unavailable(f"Scripts cannot run in {self.work_dir}: under /var/folders, macOS's sandbox lets them "
                              "use DNS. Set DATA_DIR elsewhere")
        python = procs.env_python(self.envs_dir, env)
        if python is None:
            raise Unavailable(f"The {env} environment is not set up: run the setup-env job with name {env} (/admin, "
                              f"Jobs), or scripts/setup_job_env.sh {env}")
        # Absolute, as the process starts in its own folder; not resolved, as a link names the environment's Python.
        return python.absolute()

    async def start(self, env: str, timeout: float) -> Harness:
        """A process of environment ``env``, sandboxed and ready for code, once one of the places is free."""
        python = self.check(env)
        self.used[env] = time.monotonic()
        while kept := self.kept.get(env):
            if self._fresh(kept[-1]):
                spare = kept.pop()
                self.live.add(spare)
                return spare
            await self._drop(kept[-1])
        self.waiting += 1
        try:
            # None free: a spare gives its place, the one starting or one ready (of any environment), so a run never
            # waits for a spare.
            if self.slots.locked():
                if self.starting:
                    self.starting.cancel()
                elif spare := next((s for spares in self.kept.values() for s in spares), None):
                    await self._drop(spare)
            await asyncio.wait_for(self.slots.acquire(), SLOT_WAIT_S)
        except TimeoutError:
            raise Unavailable(f"{self.processes} scripts are running already (SCRIPT_PROCESSES): try again when one "
                              "ends") from None
        finally:
            self.waiting -= 1
        try:
            harness = await Harness.start(self, env, python, timeout)
        except BaseException:
            self.slots.release()
            raise
        self.live.add(harness)
        return harness

    async def refill(self) -> None:
        """Start the spares missing for each environment used in the last IDLE_S, one at a time, while places are free
        and no run waits for one; forget an environment idle longer, or that can no longer run (scripts turned off,
        the environment gone, a spare that cannot start), and end its spares."""
        for env in list(self.used):
            try:
                python = self.check(env) if time.monotonic() - self.used[env] <= IDLE_S else None
            except ServiceError:
                python = None
            if python is None:
                await self._forget(env)
                continue
            for spare in [s for s in self.kept.get(env, []) if not self._fresh(s)]:
                await self._drop(spare)
            while len(self.kept.get(env, [])) < self.spares and not self.waiting and not self.slots.locked():
                await self.slots.acquire()  # free: no wait
                self.starting = asyncio.ensure_future(self._spare(env, python))
                try:
                    spare = await self.starting
                except asyncio.CancelledError:
                    task = asyncio.current_task()
                    if task is None or task.cancelling():  # the refill is stopped, not a run taking the place
                        raise
                    break
                except ServiceError as e:
                    logger.warning("A spare of the %s environment could not start: %s", env, e)
                    await self._forget(env)
                    break
                finally:
                    self.starting = None
                if spare is None:
                    break
                self.kept.setdefault(env, []).append(spare)
                if self.waiting:  # a run came for its place
                    await self._drop(spare)
                    break

    async def _spare(self, env: str, python: Path) -> Harness | None:
        """A spare of ``env`` with its imports done, holding the place ``refill`` took for it, which it gives back if
        it does not start (a run cancelling it among them); None if it died importing, whose imports are forgotten."""
        imports = self.imports.get(env, [])
        try:
            spare = await Harness.start(self, env, python, SPARE_START_S)
        except BaseException:
            self.slots.release()
            raise
        try:
            if imports:
                await spare._ask({"preload": imports}, SPARE_START_S, "importing")
            return spare
        except BaseException as e:
            self.slots.release()
            await spare._end()
            if not isinstance(e, ScriptFailed):
                raise
            self.imports.pop(env, None)
            return None

    async def close(self) -> None:
        """End every spare: at shutdown, once ``refill`` no longer runs."""
        for env in {*self.used, *self.kept}:
            await self._forget(env)

    async def _forget(self, env: str) -> None:
        """No more spares for ``env``, and those it has end."""
        self.used.pop(env, None)
        self.imports.pop(env, None)
        for spare in list(self.kept.get(env, [])):
            await self._drop(spare)
        self.kept.pop(env, None)

    def _fresh(self, spare: Harness) -> bool:
        """Whether ``spare`` still runs and its environment's ``.ready`` is the one it started with, so its modules
        are the environment's: one set up again (or being) since is not, whatever the clocks say."""
        return spare.process.returncode is None and spare.marked is not None and spare.marked == _marked(
            self.envs_dir, spare.env)

    async def _drop(self, spare: Harness) -> None:
        """End a spare still kept, never used, and give back its place; once, however many ask."""
        kept = self.kept.get(spare.env, [])
        if spare in kept:
            kept.remove(spare)
            self.slots.release()
            await spare._end()

    def remember(self, env: str, names: list[str]) -> None:
        """Add ``names``, the leading imports of code loaded in ``env``, to what its spares import (IMPORTS_KEPT at
        most)."""
        self.imports[env] = list(dict.fromkeys([*self.imports.get(env, []), *names]))[:IMPORTS_KEPT]


class Harness:
    """One environment's process for one run: ``load`` gives it a node's code, ``page`` sends that node rows,
    ``close`` ends it and deletes its folder."""

    def __init__(self, host: ScriptHost, env: str, process: asyncio.subprocess.Process, workdir: Path,
                 marked: float | None):
        self.host = host
        self.env = env
        self.process = process
        self.workdir = workdir
        # The mtime of its environment's .ready as it started: a spare whose environment's differs now is stale.
        self.marked = marked
        self.loaded: set[str] = set()

    @classmethod
    async def start(cls, host: ScriptHost, env: str, python: Path, timeout: float) -> Harness:
        marked = _marked(host.envs_dir, env)
        workdir = Path(await asyncio.to_thread(_made, host.work_dir))
        try:
            with open(workdir / LOG, "wb") as log:  # noqa: ASYNC230 (a local file, opened once a harness)
                # -I: none of PYTHON*'s variables, no user packages, not the harness's folder (the service's code) on
                # its path; -B: no bytecode written beside what it imports.
                process = procs.track(await asyncio.create_subprocess_exec(
                    str(python), "-I", "-B", str(HARNESS), str(workdir), cwd=str(workdir), env=_environment(workdir),
                    stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=log,
                    start_new_session=True, limit=LINE_LIMIT,
                ))
        except BaseException as e:
            shutil.rmtree(workdir, ignore_errors=True)
            if isinstance(e, OSError):  # too many processes or open files: not the script's fault
                raise Unavailable(f"A script's process could not start: {e}") from e
            raise
        harness = cls(host, env, process, workdir, marked)
        try:
            reply = await harness._ask(None, timeout, "starting")
            if reply.get("sandbox") is False:
                raise Unavailable(f"Scripts cannot run on this service: {reply.get('error')}")
        except BaseException:
            await harness._end()
            raise
        return harness

    async def load(self, node: str, code: str, timeout: float) -> None:
        """Run node ``node``'s code (its imports, its ``run``), once; ScriptFailed when it raised or took too long."""
        if node not in self.loaded:
            reply = await self._ask({"load": {"node": node, "code": code}}, timeout, "loading its code")
            if not reply.get("ready"):
                raise ScriptFailed(str(reply.get("error", "ask() is for run, not while the code loads")))
            self.loaded.add(node)
            if self.host.spares:
                self.host.remember(self.env, await asyncio.to_thread(_leading_imports, code))

    async def page(self, node: str, rows: list[dict[str, Any]], params: dict[str, Any], timeout: float,
                   answer: Callable[[bytes], Awaitable[list[Any]]]) -> Any:
        """What node ``node``'s ``run`` gave for ``rows``; ScriptFailed when it raised, took longer than ``timeout``
        or its process ended. ``answer`` answers each ask() line of the code (script_harness.py) with a list, or
        refuses it with a ValueError (Refused), which the code raises; the time it takes is not the page's. Anything
        else it raises (Unavailable, Forbidden) ends the process, which waits for an answer, and is raised."""
        message: dict[str, Any] = {"node": node, "rows": rows, "params": params}
        clock, left = asyncio.get_running_loop().time, timeout
        while True:
            started = clock()
            line = await self._line(message, timeout, "on a page", left)
            left -= clock() - started
            if not line.startswith(b'{"ask"'):
                break
            message = await self._answered(line, answer)
        reply = await asyncio.to_thread(_parsed, line)
        if "error" in reply:
            raise ScriptFailed(str(reply["error"]))
        return reply.get("rows")

    async def _answered(self, line: bytes, answer: Callable[[bytes], Awaitable[list[Any]]]) -> dict[str, Any]:
        try:
            return {"answer": await answer(line)}
        except ValueError as e:
            return {"error": str(e)[:ERROR_CHARS]}
        except BaseException:
            self._kill()
            raise

    async def _ask(self, message: dict[str, Any] | None, timeout: float, doing: str) -> dict[str, Any]:
        """The process's answer to ``message``, or (None) the line it writes once it is ready."""
        return await asyncio.to_thread(_parsed, await self._line(message, timeout, doing))

    async def _line(self, message: dict[str, Any] | None, timeout: float, doing: str,
                    left: float | None = None) -> bytes:
        """The line the process answers ``message`` with, within ``left`` seconds of its ``timeout`` (all of it unless
        said)."""
        if self.process.returncode is not None:
            raise ScriptFailed(f"Its process has ended{await self._why()}")
        # A page's rows, an ask's answers: large, so off the event loop, as is reading the answer.
        sent = None if message is None else await asyncio.to_thread(_dumped, message)

        async def exchange() -> bytes:
            if sent is not None:
                self.process.stdin.write(sent)
                await self.process.stdin.drain()
            return await self.process.stdout.readline()

        try:
            line = await asyncio.wait_for(exchange(), timeout if left is None else left)
        except TimeoutError:
            self._kill()
            raise ScriptFailed(f"No answer after {timeout:g} s {doing}: its process was stopped") from None
        except (BrokenPipeError, ConnectionResetError):
            line = b""
        except BaseException:
            # Cancelled (the run stopped) between the question and its answer: the process is out of step.
            self._kill()
            raise
        if not line:
            await self.process.wait()
            raise ScriptFailed(f"Its process ended (exit {self.process.returncode}) {doing}{await self._why()}")
        return line

    async def _why(self) -> str:
        """The end of what the process wrote to stderr, which says why it died (a crash, out of memory)."""
        try:
            text = await asyncio.to_thread(_tail, self.workdir / LOG)
        except OSError:
            return ""
        return f": {text.strip()[-ERROR_CHARS:]}" if text.strip() else ""

    def _kill(self) -> None:
        if self.process.returncode is None:
            procs.signal_group(self.process.pid, signal.SIGKILL)

    async def close(self) -> None:
        """End the process and give back its place; once."""
        if self not in self.host.live:
            return
        self.host.live.discard(self)
        self.host.slots.release()
        await self._end()

    async def _end(self) -> None:
        """End the process (its whole group: anything it started) and delete its folder, all of it even when
        cancelled."""
        self._kill()
        procs.untrack(self.process)

        async def ended() -> None:
            # What it left on its channel is read and dropped: a full reader stops reading, and the process's end,
            # which wait() waits for, would never be seen.
            while await self.process.stdout.read(1 << 20):
                pass
            with contextlib.suppress(ProcessLookupError):
                await self.process.wait()
            await asyncio.to_thread(_removed, self.workdir)

        await asyncio.shield(ended())


def _marked(envs_dir: Path, env: str) -> float | None:
    """When environment ``env`` was last set up (its ``.ready``'s mtime), None while it is not."""
    try:
        return (envs_dir / env / ".ready").stat().st_mtime
    except OSError:
        return None


def _leading_imports(code: str) -> list[str]:
    """The modules the import statements at the top of ``code`` name (a docstring aside): what a spare may import
    before the code comes, as none of the code runs before them."""
    try:
        body = ast.parse(code).body
    except SyntaxError:
        return []
    if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant):
        body = body[1:]
    names: list[str] = []
    for statement in body:
        if isinstance(statement, ast.Import):
            names += [alias.name for alias in statement.names]
        elif isinstance(statement, ast.ImportFrom):
            names += [statement.module] if statement.module and not statement.level else []
        else:
            break
    return names


def _dumped(message: dict[str, Any]) -> bytes:
    return json.dumps(message, default=str).encode() + b"\n"


def _parsed(line: bytes) -> Any:
    """A line of the process's; ScriptFailed for one nested deeper than Python reads."""
    try:
        return json.loads(line)
    except RecursionError:
        raise ScriptFailed("Its answer is nested too deep to read") from None


def _removed(folder: Path) -> None:
    """Delete a script's folder. One the script made undeletable (a folder it took every permission from, a file it
    made immutable) is left, and logged."""
    shutil.rmtree(folder, ignore_errors=True)
    if folder.exists():
        logger.warning("A script's folder could not be deleted: %s", folder)


def _made(work_dir: Path) -> str:
    work_dir.mkdir(parents=True, exist_ok=True)
    return tempfile.mkdtemp(prefix="script-", dir=work_dir)


def _tail(path: Path) -> str:
    """The end of a log, however long the script made it: what ERROR_CHARS keeps, and some more for its line breaks."""
    with open(path, "rb") as f:
        f.seek(max(0, f.seek(0, 2) - 4 * ERROR_CHARS))
        return f.read().decode(errors="replace")


def _environment(workdir: Path) -> dict[str, str]:
    """What the process gets of an environment: its folder as home and temp, UTF-8. Not core.procs.child_env, which
    passes on the Hub token, the proxies and the PYTHON* variables a model's process needs: a script needs none."""
    return {"HOME": str(workdir), "TMPDIR": str(workdir), "LANG": "C.UTF-8", "PYTHONIOENCODING": "utf-8",
            "PATH": "/usr/bin:/bin"}


__all__ = ["Harness", "ScriptFailed", "ScriptHost"]
