"""/jobs: jobs, their types, their input files and their schedules."""


from pydantic import ConfigDict

from tasks.schedule import ScheduleSpec
from .common import OPEN, Json, Out
from .tasks import Task


class Jobs(Out):
    jobs: list[Task]
    next: str | None = None


class FileEntry(Out):
    """A file in DATA_DIR/datasets or in a job's folder: its path there, and its size."""
    path: str
    bytes: int


class Files(Out):
    files: list[FileEntry]


class ColumnSummary(Out):
    """One column of a data file, as DuckDB reads it."""
    name: str
    # DuckDB's type: BIGINT, DOUBLE, VARCHAR, DATE, TIMESTAMP, ...
    type: str
    min: str | None
    max: str | None
    # Approximate, so within a few percent of the true count
    distinct: int | None
    # Numbers only
    mean: float | None
    # The share of rows without a value, 0 to 1
    missing: float


class FileSummary(Out):
    rows: int
    columns: list[ColumnSummary]
    # The first rows, each column by name
    head: list[Json]


class JobType(Out):
    name: str
    description: str
    # "default" for the service's own interpreter, else a JOB_ENVS_DIR environment
    env: str
    # Whether that environment is set up (a job in one that is not is refused); the setup-env job sets it up
    env_ready: bool
    # Whether it was set up from its requirements file as it is now, with the torch JOB_DEVICE asks for (on Linux);
    # false: the setup-env job updates it
    env_current: bool
    # The JSON Schema of its params
    params: Json
    # The JSON Schema of its result, or null
    result: Json | None


class JobLimits(Out):
    max_running_jobs: int
    num_cpus: int
    device: str
    max_upload_bytes: int


class JobTypes(Out):
    jobs: list[JobType]
    limits: JobLimits


class Schedule(ScheduleSpec):
    """A schedule: its spec, as POST and PUT take it, with its kind and id, when it was made and changed, its next and
    last run, and the last task's id and status."""
    model_config = ConfigDict(**OPEN, json_schema_serialization_defaults_required=True)

    id: str
    kind: str
    created: float
    updated: float
    next_run: float | None
    last_run: float | None
    last_task_id: str | None
    last_status: str | None


class Schedules(Out):
    schedules: list[Schedule]
