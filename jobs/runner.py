"""
JobRunner: jobs, the kind of task (tasks/runner.py) that runs a script in its own process.

Every job runs as ``python -m jobs.worker`` in its environment's interpreter
(the service's own for env "default", JOB_ENVS_DIR/<env> otherwise), in a new
process group. So a job can use libraries the service cannot install, a crash
or out-of-memory kill takes down only the job, and cancelling it kills the
whole group, the processes the job started included (Ray's, for example).

Jobs are one kind of the task runner's: at most ``max_running`` run at once,
and the rest wait, the most urgent first, then the oldest. Their rows live in the TaskStore (the
database, which only this process opens); the log in
<workdir>/job.log. A job a stopped service left running (it ends itself when
the service goes away) is marked failed at the next start. Jobs can be
scheduled: the runner declares them to the Scheduler (tasks/schedule.py).
"""

import asyncio
import contextlib
import json
import logging
import os
import shutil
import signal
import sys
import time
import uuid
from pathlib import Path
from typing import Any
from collections.abc import Awaitable, Callable

from core import procs
from core.errors import Conflict, NotFound, Refused
from core import PROJECT_ROOT
from tasks.runner import FINISHED, Kind, TaskFailed, TaskRunner, retry_policy
from tasks.schedule import Schedulable, Scheduler

from . import registry
from .base import DATA_DIR_ENV
from .data import DataFiles, existing, listing
from .envs.setup import ready_contents

logger = logging.getLogger(__name__)

# Seconds between SIGTERM and SIGKILL when stopping a job.
STOP_GRACE = 10.0
# Progress is written to the store at most this often.
PROGRESS_EVERY = 0.5
# Longest line read from a worker's channel (its result).
CHANNEL_LIMIT = 64 * 1024 * 1024
# A job's log in its folder, and the most of it one read of a following client takes.
LOG_FILE = "job.log"
LOG_READ_BYTES = 1024 * 1024

__all__ = ["JobRunner"]


class JobRunner:
    def __init__(
        self,
        tasks: TaskRunner,
        scheduler: Scheduler,
        jobs_dir: Path,
        envs_dir: Path,
        data_dir: Path,
        max_upload_bytes: int,
        max_running: int = 1,
        num_cpus: int = 0,
        device: str = "cpu",
        unload: Callable[[str, str], Awaitable[Any]] | None = None,
        serving: Callable[[str], list[str]] | None = None,
    ):
        self.tasks = tasks
        # Unloads a model (its ID and task; NotFound when it is not loaded): a job deleted takes the model it trained.
        self.unload = unload
        # The model server entries that serve a model (its ID) under their own names, which a job deleted would leave
        # serving nothing (models/servers, serving).
        self.serving = serving
        # The service's one Scheduler (api/app.py), which the schedule routes reach through the runner.
        self.scheduler = scheduler
        self.jobs_dir = Path(jobs_dir)
        self.envs_dir = Path(envs_dir)
        self.data_dir = Path(data_dir)
        # The job files check their params' input files against it here too, not only in the worker (jobs/base.py,
        # which imports nothing of the service's).
        os.environ[DATA_DIR_ENV] = str(self.data_dir)
        # The input files there, as the routes upload, list and summarize them (data.py).
        self.data = DataFiles(self.data_dir, max_upload_bytes)
        self.max_running = max(1, max_running)
        # 0: every core but one, which stays with the service.
        self.num_cpus = num_cpus or max(1, (os.cpu_count() or 2) - 1)
        self.device = device
        self._processes: dict[str, asyncio.subprocess.Process] = {}
        tasks.add(Kind("job", run=self._run, stop=self._stop, concurrency=self.max_running, event="job.finished",
                       finished=self._keep_last))
        scheduler.add(Schedulable("job", check=self._check_scheduled, submit=self.submit))

    @staticmethod
    def _check_scheduled(name: str, params: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        """A schedule's job and params, checked: UnknownJob (a Refused) for a name that is not a job, the params'
        ValidationError for params its schema rejects."""
        job = registry.get(name)
        return job.name, job.cls.Params.model_validate(params).model_dump(mode="json")

    # -------------------------------------------------------------- queries
    def python_for(self, env: str) -> str | None:
        """The interpreter of ``env``, or None if it has not been set up."""
        if env == "default":
            return sys.executable
        python = procs.env_python(self.envs_dir, env)
        return str(python) if python else None

    def env_ready(self, env: str) -> bool:
        return self.python_for(env) is not None

    def env_current(self, env: str) -> bool:
        """Whether ``env`` was set up from its requirements file as it is now, with the torch JOB_DEVICE asks for (else
        the pages offer an update)."""
        if env == "default":
            return True
        try:
            return (self.envs_dir / env / ".ready").read_bytes() == ready_contents(env, self.device)
        except OSError:
            return False

    def workdir(self, id: str) -> Path:
        return self.jobs_dir / id

    # ------------------------------------------------------------ its folder
    async def files(self, id: str) -> list[dict[str, Any]]:
        """The files in the job's folder: params, log, result and its outputs."""
        return await asyncio.to_thread(listing, self.workdir(id))

    def file(self, id: str, path: str) -> Path:
        """The file ``path`` of the job's folder: Refused outside it, NotFound when there is none."""
        return existing(self.workdir(id), path)

    async def log_tail(self, id: str, size: int) -> str:
        """The last ``size`` bytes of the job's log (what it and its libraries printed), as text."""
        path = self.workdir(id) / LOG_FILE

        def read() -> str:
            if not path.is_file():
                return ""
            with open(path, "rb") as f:
                f.seek(max(0, path.stat().st_size - size))
                return f.read().decode("utf-8", errors="replace")

        return await asyncio.to_thread(read)

    async def log_from(self, id: str, offset: int) -> tuple[bytes, int]:
        """The job's log from ``offset`` on, a MB at most, and where the next read starts."""
        path = self.workdir(id) / LOG_FILE

        def read() -> tuple[bytes, int]:
            if not path.is_file():
                return b"", offset
            with open(path, "rb") as f:
                f.seek(offset)
                data = f.read(LOG_READ_BYTES)
            return data, offset + len(data)

        return await asyncio.to_thread(read)

    async def get(self, id: str) -> dict[str, Any]:
        """The job ``id``; NotFound for no task, or a task of another kind."""
        row = await self.tasks.lookup(id)
        if row is None or row["kind"] != "job":
            raise NotFound("Job not found")
        return row

    # ------------------------------------------------------------- commands
    async def submit(self, name: str, params: Any, schedule_id: str | None = None,
                     webhook_url: str | None = None, priority: str = "normal", retries: int = 0,
                     retry_delay_s: float | None = None, timeout_s: float | None = None) -> dict[str, Any]:
        """Check and queue a job. Refused for an unknown job, bad params, retries or timeout, or a missing
        environment. A job that fails is retried ``retries`` times, and one that runs past ``timeout_s`` fails
        (tasks/runner.py)."""
        job = registry.get(name)
        try:
            checked = job.cls.Params.model_validate(params or {})
            policy = retry_policy(retries, retry_delay_s, timeout_s)
        except ValueError as e:  # the params' ValidationError, or the retries
            raise Refused(str(e)) from e
        if not self.env_ready(job.env):
            raise Refused(
                f"Job {name!r} runs in the {job.env!r} environment, which is not set up: set it up from /admin "
                f"(the setup-env job), or run scripts/setup_job_env.sh {job.env}"
            )
        id = uuid.uuid4().hex[:16]
        workdir = self.workdir(id)
        workdir.mkdir(parents=True)
        dumped = checked.model_dump(mode="json")
        (workdir / "params.json").write_text(checked.model_dump_json(indent=2))
        ref = dumped.get(job.cls.ref_param) if job.cls.ref_param else None
        try:
            row = await self.tasks.submit("job", id=id, job=name, params=dumped, priority=priority, ref=ref,
                                          schedule_id=schedule_id, webhook_url=webhook_url, **policy)
        except Exception:
            # Not queued: no job would ever delete its folder.
            shutil.rmtree(workdir, ignore_errors=True)
            raise
        logger.info("Queued job %s (%s, %s priority)", id, name, priority)
        return row

    async def cancel(self, id: str) -> dict[str, Any]:
        """Cancel a queued job, or stop a running one (its whole process group). A finished one is left as is."""
        await self.get(id)
        return await self.tasks.cancel(id)

    async def delete(self, id: str) -> dict[str, Any]:
        """Remove a finished job and its files; returns its row. Conflict while it is queued or running, or while a
        model server entry serves the model it trained (Serve as), which would then serve nothing. A model it trained
        goes too, and is unloaded if it was loaded: after its files, so a request arriving in between finds nothing to
        load again."""
        row = await self.get(id)
        if row["status"] not in FINISHED:
            raise Conflict("Cancel the job before deleting it")
        trained = row["result"].get("model_id") if isinstance(row.get("result"), dict) else None
        if trained and self.serving is not None and (names := self.serving(trained)):
            entries = "that entry" if len(names) == 1 else "those entries"
            raise Conflict(f"{trained} is served as {', '.join(names)}: point {entries} at another model, or delete "
                           f"{'it' if len(names) == 1 else 'them'}, before the job")
        await asyncio.to_thread(shutil.rmtree, self.workdir(id), ignore_errors=True)
        await self.tasks.delete(id)
        result = row.get("result")
        if self.unload is not None and isinstance(result, dict) and result.get("model_id") and result.get("task"):
            with contextlib.suppress(NotFound):  # not loaded
                await self.unload(result["model_id"], result["task"])
        return row

    async def _keep_last(self, row: dict[str, Any]) -> None:
        """A scheduled job ended: its schedule's older ended jobs past its ``keep_last`` go, with their files; one that
        trained a model stays, as the model is served from its folder."""
        if not row.get("schedule_id"):
            return
        try:
            keep = (await self.scheduler.get(row["schedule_id"])).get("keep_last")
        except NotFound:
            return  # the schedule is gone: its jobs stay until deleted
        if not keep:
            return
        for old in await self.tasks.ended_for_schedule(row["schedule_id"], keep):
            if not (isinstance(old.get("result"), dict) and old["result"].get("model_id")):
                with contextlib.suppress(NotFound):  # another of its jobs, ending at the same time, deleted it
                    await self.delete(old["id"])

    # ------------------------------------------------------------ execution
    async def _run(self, row: dict[str, Any]) -> Any:
        """The job's process, from start to exit: its result, or TaskFailed with what went wrong."""
        id = row["id"]
        try:
            job = registry.get(row["job"])
        except registry.UnknownJob as e:
            raise TaskFailed(str(e)) from e
        python = self.python_for(job.env)
        if python is None:
            raise TaskFailed(f"Environment {job.env!r} is not set up")

        workdir = self.workdir(id)
        env = procs.python_env(
            self.device == "cpu",
            JOB_ID=id,
            **{DATA_DIR_ENV: str(self.data_dir)},
            # Where the environments are, for the setup-env job.
            JOB_ENVS_DIR=str(self.envs_dir),
            JOB_NUM_CPUS=str(self.num_cpus),
            JOB_DEVICE=self.device,
            # Libraries that size their thread pools from these stay within num_cpus.
            OMP_NUM_THREADS=str(self.num_cpus),
            MKL_NUM_THREADS=str(self.num_cpus),
        )
        process = await asyncio.create_subprocess_exec(
            python, "-m", "jobs.worker", *job.target, str(workdir),
            cwd=str(PROJECT_ROOT), env=env, stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            start_new_session=True, limit=CHANNEL_LIMIT,
        )
        self._processes[id] = procs.track(process)
        logger.info("Started job %s (%s) as pid %d", id, job.name, process.pid)
        if (await self.get(id))["cancel"]:  # cancelled as it started: it ends as cancelled
            await procs.stop(process, STOP_GRACE)

        outcome: dict[str, Any] = {}
        try:
            with open(workdir / LOG_FILE, "ab") as log:
                if row["retried"]:  # the same log goes on: mark where this run starts
                    log.write(f"\n--- retry {row['retried']} of {row['retries']} ---\n".encode())
                await asyncio.gather(
                    self._read_channel(id, process.stdout, outcome, log),
                    self._copy_log(process.stderr, log),
                )
            code = await process.wait()
        except asyncio.CancelledError:
            # The service is shutting down; the task runner marks the job interrupted.
            await asyncio.shield(procs.stop(process, STOP_GRACE))
            raise
        finally:
            self._processes.pop(id, None)
            procs.untrack(process)
            # Children the job left behind (a Ray worker, say).
            procs.signal_group(process.pid, signal.SIGKILL)

        if "result" in outcome and code == 0:
            return outcome["result"]
        # A cancel killed it: the task runner sees the cancel and marks it cancelled.
        raise TaskFailed(outcome.get("error") or _exit_reason(code))

    async def _stop(self, row: dict[str, Any]) -> None:
        """Stop a running job's process group; its run then ends and the job is marked cancelled."""
        process = self._processes.get(row["id"])
        if process is not None:
            await procs.stop(process, STOP_GRACE)

    async def _read_channel(self, id: str, stream: asyncio.StreamReader, outcome: dict[str, Any], log) -> None:
        last_write = 0.0
        pending = None
        while True:
            line = await stream.readline()
            if not line:
                break
            try:
                message = json.loads(line)
            except ValueError:
                log.write(line)  # not a message; keep it in the log
                continue
            kind = message.get("type")
            if kind == "progress":
                pending = (message.get("fraction"), message.get("message") or "")
                if time.monotonic() - last_write >= PROGRESS_EVERY:
                    await self.tasks.progress(id, *pending)
                    last_write, pending = time.monotonic(), None
            elif kind == "result":
                outcome["result"] = message.get("result")
            elif kind == "error":
                outcome["error"] = message.get("error")
        if pending is not None:
            await self.tasks.progress(id, *pending)

    @staticmethod
    async def _copy_log(stream: asyncio.StreamReader, log) -> None:
        while True:
            chunk = await stream.read(65536)
            if not chunk:
                return
            log.write(chunk)
            log.flush()


def _exit_reason(code: int | None) -> str:
    if code is not None and code < 0:
        name = signal.Signals(-code).name
        hint = " (out of memory?)" if code == -signal.SIGKILL else ""
        return f"The job's process was killed by {name}{hint}; see its log"
    return f"The job's process exited with code {code}; see its log"
