"""/admin/backups: the backups of the database and the data folder (api/backup_routes.py, backup/)."""

from .common import Out
from .jobs import Schedule
from .tasks import Task


class Backup(Out):
    # backup-<UTC date>-<time>.tar.zst (.age when sealed): its name, as GET /admin/backups/{name} downloads it
    name: str
    size: int
    # When it was finished (Unix time)
    created: float
    # Sealed with age to recipients, which only an identity of theirs opens; plain otherwise
    sealed: bool


class Backups(Out):
    """Every backup, newest first, where they are kept and how many, the schedule that takes them and the newest
    backup task (running, or how the last one went)."""
    backups: list[Backup]
    folder: str
    # The newest this many are kept; 0 keeps every one
    keep: int
    # The age recipients each backup is sealed to (BACKUP_RECIPIENTS, set in .env or the environment, never from
    # /admin); none: they are plain
    recipients: list[str]
    schedule: Schedule | None
    task: Task | None


class BackupSchedule(Out):
    # None: no schedule takes backups
    schedule: Schedule | None
