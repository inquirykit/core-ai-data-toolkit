"""
The process a run's Script nodes of one environment share (workflows/scripts.py starts it), sandboxed before any code
is read:

    <job environment>/bin/python -I -B workflows/script_harness.py <workdir>

It is run by path, in a job environment's Python (JOB_ENVS_DIR/<env>, requirements-<env>.txt), and imports nothing of
the service: only the standard library, nono_py and what the code imports. First, before it reads a line, it
applies the sandbox to itself (nono: Landlock on Linux, Seatbelt on macOS): it may read its environment's Python and
packages and read and write ``workdir``, nothing else; no network. On macOS it may also start no program (no fork, no
exec) and reach no mach service, the clipboard's among them. Linux has no mach services and Landlock no rule for
programs: there a program it starts is held to the same files and no network. It writes {"ready": true}, or
{"error": ...} with "sandbox": false when the sandbox could not be applied (no nono_py, a system without it).

Then each line in is a node's code, {"load": {"node": id, "code": ...}}, run in a namespace of its own and answered
{"ready": true} or {"error": ...}; or a page for a node loaded, {"node": id, "rows": [...], "params": {...}}, answered
{"rows": [what run gave]} or {"error": ...}. The code defines ``run(rows)``, or ``run(rows, params)`` to get the
node's params as well (a parameter named ``params`` gets them); run may give a polars DataFrame, sent as its rows. The nodes of one run in one environment share
the process (scripts.py). A spare (scripts.py) is sent {"preload": [module names]} before any code: it imports each it
can, skipping any that fails, and answers {"ready": true}.

While a page runs, the code may call ``ask(task, model, inputs)``: it writes {"ask": {"task", "model", "inputs"}} and
waits for the service's {"answer": [...]}, each input's result or {"error": why}, which it returns; an ask the node
does not allow is answered {"error": why}, which it raises (RuntimeError). Lines still go one each way in turn, so
ask is for run's own thread only.

What the code prints goes to stderr, a file in ``workdir`` the service reads when this process dies: stdout is
the service's. Lines in and out are JSON; a value JSON has no type for (a date) goes out as its text.
"""

import contextlib
import importlib
import inspect
import json
import os
import sys
import threading
import time
import traceback
from collections.abc import Callable
from typing import Any

SOURCE = "<script>"
ERROR_CHARS = 2000
# The largest file the code may write, its prints' log included (RLIMIT_FSIZE): a write past it is an OSError. Per
# file only: nothing caps the workdir as a whole.
FILE_BYTES = 1 << 30


def told(e: BaseException) -> str:
    """The error as the script's author reads it: the line of their code it came from, and the exception."""
    lines = [frame.lineno for frame in traceback.extract_tb(e.__traceback__) if frame.filename == SOURCE]
    where = f"line {lines[-1]}: " if lines else ""
    if isinstance(e, SyntaxError) and e.filename == SOURCE:
        where = f"line {e.lineno}: "
    return (where + "".join(traceback.format_exception_only(e)).strip())[:ERROR_CHARS]


def sandbox(workdir: str) -> None:
    """Allow reading this Python and its packages (the environment, and the Python it was made from) and the
    workdir, writing the workdir only, no file past FILE_BYTES; block the network; on macOS, deny starting programs
    and mach services. Irreversible, for this process and any it starts."""
    import resource

    import nono_py as nono

    if not nono.is_supported():
        raise RuntimeError(f"no sandbox on this system ({nono.support_info()})")
    caps = nono.CapabilitySet()
    for path in {sys.prefix, sys.base_prefix}:
        caps.allow_path(path, nono.AccessMode.READ)
    caps.allow_path(workdir, nono.AccessMode.READ_WRITE)
    caps.block_network()
    if sys.platform == "darwin":  # Seatbelt rules; nono ignores them on Linux
        caps.platform_rule("(deny mach-lookup)")
        caps.platform_rule("(deny process-fork)")
        caps.platform_rule("(deny process-exec*)")  # nono's profile allows exec, which runs a program without a fork
    # Never above a hard limit the service was started with (ulimit -f), which no process may raise.
    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]
    cap = FILE_BYTES if hard == resource.RLIM_INFINITY else min(FILE_BYTES, hard)
    resource.setrlimit(resource.RLIMIT_FSIZE, (cap, cap))
    nono.apply(caps)


def ends_with(parent: int) -> None:
    """Exit once the service that started this process is gone: it runs in a session of its own, so when the
    service dies nothing else would end it, and a busy script would run on, uncounted."""
    while os.getppid() == parent:
        time.sleep(1)
    os._exit(1)


def loaded(code: str, ask: Callable[..., Any]) -> tuple[Callable[..., Any], bool] | None:
    """The code's ``run`` (None if it defines none), and whether it takes the node's params too: only when it has a
    parameter named ``params``, so code written for run(rows) runs as it did, whatever else it takes."""
    namespace: dict[str, Any] = {"__name__": "script", "ask": ask}
    exec(compile(code, SOURCE, "exec"), namespace)
    run = namespace.get("run")
    if not callable(run):
        return None
    try:
        return run, "params" in inspect.signature(run).parameters
    except (TypeError, ValueError):  # no signature (a builtin, run = dict): run(rows)
        return run, False


def main(argv: list[str]) -> int:
    workdir = argv[0]
    threading.Thread(target=ends_with, args=(os.getppid(),), daemon=True).start()
    # The service's channel is the stdout this process started with; the code's prints go to stderr (its log file).
    channel = os.fdopen(os.dup(1), "w", encoding="utf-8")
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    def send(**message: object) -> None:
        channel.write(json.dumps(message, default=str) + "\n")
        channel.flush()

    def ask(task: str, model: str, inputs: list[Any]) -> list[Any]:
        """``model``'s answer for each of ``inputs`` to ``task``: its result, or {"error": why} where it failed."""
        if threading.current_thread() is not threading.main_thread():
            raise RuntimeError("ask() is for run's own thread only, not one it starts")
        send(ask={"task": task, "model": model, "inputs": inputs})
        reply = json.loads(sys.stdin.readline())
        if "error" in reply:
            raise RuntimeError(f"ask() was refused: {reply['error']}")
        return reply["answer"]

    try:
        sandbox(workdir)
    except Exception as e:
        send(error=f"The sandbox could not be applied: {type(e).__name__}: {e}"[:ERROR_CHARS], sandbox=False)
        return 3
    os.chdir(workdir)
    send(ready=True)
    nodes: dict[str, tuple[Callable[..., Any], bool]] = {}
    for line in sys.stdin:
        if not line.strip():
            continue
        message = json.loads(line)
        if "preload" in message:
            for name in message["preload"]:
                # One not there, or failing: the code that imports it says so when it loads.
                with contextlib.suppress(Exception):
                    importlib.import_module(name)
            send(ready=True)
            continue
        if "load" in message:
            try:
                found = loaded(message["load"]["code"], ask)
            except BaseException as e:
                send(error=told(e))
                continue
            if found is None:
                send(error="The code defines no run(rows)")
                continue
            nodes[message["load"]["node"]] = found
            send(ready=True)
            continue
        run, takes_params = nodes[message["node"]]
        try:
            rows = run(message["rows"], params=message["params"]) if takes_params else run(message["rows"])
            if hasattr(rows, "to_dicts"):  # a polars DataFrame
                rows = rows.to_dicts()
            send(rows=rows)
        except Exception as e:
            send(error=told(e))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
