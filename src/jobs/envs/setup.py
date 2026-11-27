"""
Install or update a job environment, JOB_ENVS_DIR/<name>, from requirements-<name>.txt, with
scripts/setup_job_env.sh (its output is the job's log).

The Set up button of /admin queues it, so an environment is installed only when an admin asks: AutoGluon's is about
1.8 GB. It runs in the service's own environment, which has uv (a dependency of the service, found with
``uv.find_uv_bin()``, since the service's bin/ may not be on PATH). Cancelling it leaves the environment not ready:
the script writes the ready marker last (core/procs.py, ``env_python``). On Linux it picks torch's build from
JOB_DEVICE (``torch_backend``).
"""

import os
import subprocess
import sys
from pathlib import Path

from pydantic import Field, field_validator

from jobs import Job, JobContext, JobParams, JobResult, register_job

# The project folder (above src/jobs/envs/), where the requirements files and scripts/ are.
ROOT = Path(__file__).resolve().parents[3]
# Where torch's build is a choice: PyPI's Linux torch is the CUDA one.
LINUX = sys.platform.startswith("linux")


def requirements(name: str) -> Path:
    return ROOT / f"requirements-{name}.txt"


def torch_backend(device: str) -> str | None:
    """The torch uv installs into a job environment (its UV_TORCH_BACKEND), from JOB_DEVICE. On Linux, where PyPI's
    torch is the CUDA build with about 2.4 GB of NVIDIA's libraries: the CPU build while jobs keep off GPUs (cpu, the
    default), else ``auto``, the CUDA build that fits the host's driver (the CPU one when there is none). None
    elsewhere: macOS has one build."""
    if not LINUX:
        return None
    return "cpu" if device == "cpu" else "auto"


def ready_contents(name: str, device: str) -> bytes:
    """What scripts/setup_job_env.sh writes to ``.ready`` when it installs ``name`` for ``device``: the requirements
    file, then the torch backend it used. An environment whose ``.ready`` differs is out of date (``env_current``)."""
    backend = torch_backend(device)
    return requirements(name).read_bytes() + (f"# UV_TORCH_BACKEND={backend}\n".encode() if backend else b"")


class SetupParams(JobParams):
    name: str = Field(..., pattern=r"^[a-z0-9-]{1,64}$", description="The environment: requirements-<name>.txt names its packages")

    @field_validator("name")
    @classmethod
    def has_requirements(cls, name: str) -> str:
        if not requirements(name).is_file():
            known = sorted(p.name[len("requirements-"):-len(".txt")] for p in ROOT.glob("requirements-*.txt"))
            raise ValueError(f"No requirements-{name}.txt; the environments are {', '.join(known) or 'none'}")
        return name


class SetupResult(JobResult):
    env: str
    python: str = Field(..., description="Its interpreter, which the jobs of that environment run in")


@register_job("setup-env")
class SetupEnv(Job):
    """Install or update a job environment (AutoGluon's, say) from its requirements file"""

    Params = SetupParams
    Result = SetupResult

    def run(self, ctx: JobContext, p: SetupParams) -> SetupResult:
        from uv import find_uv_bin

        ctx.progress(None, f"installing the {p.name} environment")
        env = {**os.environ, "UV": find_uv_bin()}
        env.pop("UV_TORCH_BACKEND", None)  # JOB_DEVICE decides, whatever the service was started with
        backend = torch_backend(ctx.device)
        if backend:
            env["UV_TORCH_BACKEND"] = backend
        subprocess.run(["sh", str(ROOT / "scripts" / "setup_job_env.sh"), p.name], env=env, check=True)
        envs = Path(os.environ.get("JOB_ENVS_DIR") or ROOT / "envs")
        return SetupResult(env=p.name, python=str(envs / p.name / "bin" / "python"))
