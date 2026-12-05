"""
Backups of everything the service keeps, taken while it runs: runner.py takes
them as a kind of task, on demand or on a schedule; archive.py writes one (a
database snapshot and the data folder's files, with a manifest of their
hashes, compressed with zstd); seal.py seals one with age to the operator's
recipients and opens it with their identity; restore.py checks and unpacks
one, with the service stopped.
"""

from .restore import Restored, RestoreError, check, checked, restore
from .runner import Backups

__all__ = ["Backups", "Restored", "RestoreError", "check", "checked", "restore"]
