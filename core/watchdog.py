"""
A child's process group ends when the service that started it goes away, however it goes (SIGKILL, out of memory):
a job's process (jobs/worker.py) and a model server's command (models/servers/processes.py) would outlive it
otherwise, a job keeping its CPUs busy with nobody to report to, a server its GPU memory, and the next start would
run a second one. The standard library only: it runs in the jobs' environments, and as a script before a model
server's command, which gets no PYTHONPATH of ours.

    python core/watchdog.py <parent pid> <command> [args...]   the command, in this process group, watched
"""

import contextlib
import os
import signal
import subprocess
import sys
import threading
import time
from typing import List, Optional


def exit_with_parent(every: float = 2.0, parent: Optional[int] = None) -> None:
    """End this process group if the process that started it, ``parent`` (this one's parent as it starts, unless
    given), goes away: this one's parent is then another. Given, a parent gone before this started is seen too."""
    parent = os.getppid() if parent is None else parent

    def watch() -> None:
        while True:
            time.sleep(every)
            if os.getppid() != parent:
                # SIGKILL, not SIGTERM: SIGTERM would end this process first, leaving no one to stop children that
                # ignore it (Ray's monitor).
                os.killpg(os.getpgrp(), signal.SIGKILL)

    threading.Thread(target=watch, daemon=True, name="exit-with-parent").start()


def main(argv: List[str]) -> int:
    """Run ``argv[1:]`` watched, the service being ``argv[0]``; its exit status. The service stops it by signalling
    the group, which the command hears: this waits for it to end, so the service's wait is the command's."""
    exit_with_parent(parent=int(argv[0]))
    argv = argv[1:]
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: None)  # a handler, not SIG_IGN, which the command would inherit
    try:
        code = subprocess.call(argv)
    except FileNotFoundError:
        print(f"{argv[0]} not found", file=sys.stderr)
        return 127
    if code < 0:  # ended by a signal: end by it too, so the service sees what ended the command
        with contextlib.suppress(OSError, ValueError):  # SIGKILL takes no handler, and needs none reset
            signal.signal(-code, signal.SIG_DFL)
        os.kill(os.getpid(), -code)
    return code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
