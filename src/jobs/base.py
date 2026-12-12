"""
What a job file writes: a Job subclass with its Params, Result and run().

This module is imported twice: by the service, which reads each job's name
and schemas, and by the worker process that runs a job in its environment's
interpreter (see jobs/worker.py). That environment may be another Python with
other packages (AutoGluon's, say), so this module needs nothing but pydantic,
and job files import their heavy libraries inside run().
"""

import os
import threading
import time
from pathlib import Path
from typing import Annotated, Any
from collections.abc import Callable

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, ValidationInfo

# Where job input files live (DATA_DIR/datasets): in the worker's environment, which the runner sets. The service
# checks a job's params with its own folder as the validation context's ``data_dir`` instead.
DATA_DIR_ENV = "JOB_DATA_DIR"
# A job's progress goes to the service at most this often (seconds): a job may report once per row of millions, and
# each report is a line through the pipe the service reads.
PROGRESS_EVERY = 0.25


# The validation context the worker reads a job's params with: its DataFiles become absolute paths.
RESOLVED = {"resolve_data_files": True}


def _inside_data_dir(value: str, info: ValidationInfo) -> str:
    context = info.context or {}
    base = Path(context.get("data_dir") or os.environ[DATA_DIR_ENV]).resolve()
    path = (base / value).resolve()
    if not path.is_relative_to(base) or not path.is_file():
        raise ValueError(f"{value!r} must be a file inside DATA_DIR/datasets")
    if context.get("resolve_data_files"):
        return str(path)
    return path.relative_to(base).as_posix()


# A job parameter naming an input file: a path relative to DATA_DIR/datasets
# (POST /jobs/data uploads there). It is checked when the job is submitted and
# kept relative, so a job's row and its schedule hold no host's path and still
# hold when the folder moves; run() gets it as an absolute path.
DataFile = Annotated[
    str,
    Field(min_length=1, max_length=1024, description="A file inside DATA_DIR/datasets (see GET /jobs/data)"),
    AfterValidator(_inside_data_dir),
]


class JobParams(BaseModel):
    """Base for a job's parameters: unknown fields are an error."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())


class JobResult(BaseModel):
    """Base for a job's result: fields beyond it are dropped."""

    model_config = ConfigDict(extra="ignore", protected_namespaces=())


class JobContext:
    """What run() gets besides its params. Built by the worker.

    id:       the job's ID.
    workdir:  the job's own directory; write outputs here (``path()``).
              GET /jobs/{id}/files lists and serves what is in it.
    num_cpus: CPU cores the job may use (JOB_NUM_CPUS; the service keeps one).
    device:   "cpu", "cuda", "mps" or "auto" (JOB_DEVICE). With "cpu", CUDA
              is already hidden from the process.
    """

    def __init__(self, id: str, workdir: Path, num_cpus: int, device: str,
                 emit: Callable[..., None] = lambda **_: None):
        self.id = id
        self.workdir = Path(workdir)
        self.num_cpus = num_cpus
        self.device = device
        self._emit = emit
        # Progress held back by the throttle, the time the last went out, and the timer that sends the held one.
        self._lock = threading.Lock()
        self._pending: tuple[float | None, str] | None = None
        self._sent = 0.0
        self._timer: threading.Timer | None = None

    def path(self, *parts: str) -> Path:
        """A path inside the job's directory."""
        return self.workdir.joinpath(*parts)

    def progress(self, fraction: float | None = None, message: str = "") -> None:
        """Report progress: ``fraction`` done (0 to 1, None if unknown) and what is happening.

        Anything the job prints or logs goes to its log (GET /jobs/{id}/log);
        this is the short status line next to it. Reports go out at most every PROGRESS_EVERY seconds; one held
        back goes out when that time is up, so the last report is never lost.
        """
        if fraction is not None:
            fraction = min(max(float(fraction), 0.0), 1.0)
        with self._lock:
            self._pending = (fraction, message[:500])
            wait = self._sent + PROGRESS_EVERY - time.monotonic()
            if wait <= 0:
                self._send()
            elif self._timer is None:
                self._timer = threading.Timer(wait, self.flush)
                self._timer.daemon = True
                self._timer.start()

    def flush(self) -> None:
        """Send the progress held back, if any: the worker calls it before the job's result or error."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            if self._pending is not None:
                self._send()

    def _send(self) -> None:
        fraction, message = self._pending
        self._pending, self._sent = None, time.monotonic()
        self._emit(type="progress", fraction=fraction, message=message)


class Job:
    """Base class for every job.

    Subclasses set ``Params`` (a JobParams subclass: what POST /jobs takes),
    optionally ``Result`` (a JobResult subclass: what run() returns, checked),
    and write ``run(ctx, params)``: plain blocking code, run in its own
    process. Register the class with ``@register_job`` (jobs/registry.py).
    """

    Params: type = JobParams
    Result: type | None = None
    # The param naming what the job works on (autogluon-predict's predictor), kept as its task's ``ref``, so
    # GET /jobs?ref=<value> lists that thing's jobs however many others came since.
    ref_param: str | None = None

    # Set by @register_job.
    name: str = ""
    env: str = "default"
    description: str = ""

    def run(self, ctx: JobContext, params: Any) -> Any:
        raise NotImplementedError
