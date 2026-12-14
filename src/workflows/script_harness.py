"""
The process a Script node's code runs in (workflows/scripts.py starts it), sandboxed before the code is read:

    <job environment>/bin/python -I -B workflows/script_harness.py <workdir>

It is run by path, in a job environment's Python (JOB_ENVS_DIR/<env>, requirements-<env>.txt), and imports nothing of
the service: only the standard library, nono_py and what the code imports. The first line in on stdin is
{"code": ...}. It then applies the sandbox to itself (nono: Landlock on Linux, Seatbelt on macOS): it may read its
environment's Python and packages and read and write ``workdir``, nothing else; no network. On macOS it may also start
no program (no fork, no exec) and reach no mach service, the clipboard's among them. Linux has no mach services
and Landlock no rule for programs: there a program it starts is held to the same files and no network.
Only then does it run the code, which defines ``run(rows)``, and write {"ready": true}, or {"error": ...} with
"sandbox": false when the sandbox could not be applied (no nono_py, a system without it), so the code never ran.
Then each line in is a page, {"rows": [...]}, and each line out {"rows": [what run gave]} or {"error": ...}; run
may give a polars DataFrame, sent as its rows.

What the code prints goes to stderr, a file in ``workdir`` the service reads when this process dies: stdout is
the service's. Lines in and out are JSON; a value JSON has no type for (a date) goes out as its text.
"""

import json
import os
import sys
import threading
import time
import traceback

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

    first = sys.stdin.readline()
    if not first:
        return 0
    code = json.loads(first)["code"]
    try:
        sandbox(workdir)
    except Exception as e:
        send(error=f"The sandbox could not be applied: {type(e).__name__}: {e}"[:ERROR_CHARS], sandbox=False)
        return 3
    os.chdir(workdir)
    namespace: dict[str, object] = {"__name__": "script"}
    try:
        exec(compile(code, SOURCE, "exec"), namespace)
    except BaseException as e:
        send(error=told(e))
        return 1
    run = namespace.get("run")
    if not callable(run):
        send(error="The code defines no run(rows)")
        return 1
    send(ready=True)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            rows = run(json.loads(line)["rows"])
            if hasattr(rows, "to_dicts"):  # a polars DataFrame
                rows = rows.to_dicts()
            send(rows=rows)
        except Exception as e:
            send(error=told(e))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
