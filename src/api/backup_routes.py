"""
/admin/backups: backups of everything the service keeps, taken while it runs (backup/). A backup is one archive in
BACKUP_DIR of the database and every other file of DATA_DIR, sealed with age to BACKUP_RECIPIENTS when it names any;
the newest BACKUP_KEEP are kept. Restoring is done with the service stopped: ``python main.py restore <archive>
[--identity key.txt]`` (docs/GUIDE.md, Backups). All of it needs the admin key; the Backups tab of Settings in /admin
is a client of these routes.
"""

from typing import ClassVar

from fastapi import APIRouter, Response
from fastapi.responses import FileResponse

from core.bodies import NoExtra
from tasks.runner import public
from tasks.schedule import Cadence
from . import deps
from . import responses

router = APIRouter(prefix="/admin/backups", tags=["backups"], dependencies=deps.ADMIN)


class ScheduleRequest(Cadence, NoExtra):
    """When backups are taken; neither stops them."""

    OPTIONAL: ClassVar[bool] = True


@router.get("", **responses.answering(responses.Backups))
async def list_backups(backups: deps.Backups):
    """Every backup, newest first (a handful: the newest BACKUP_KEEP are kept), each sealed or plain, with the
    recipients each is sealed to (BACKUP_RECIPIENTS, set in .env or the environment only), the schedule that takes them and the newest backup
    task."""
    task = await backups.latest()
    return {"backups": await backups.list(), "folder": str(backups.folder), "keep": backups.keep,
            "recipients": backups.recipients, "schedule": await backups.schedule(),
            "task": public(task) if task else None}


@router.post("", **responses.answering(responses.Task), status_code=202)
async def start_backup(backups: deps.Backups):
    """Take a backup now, as a task (``kind`` backup); the one queued already, if one is."""
    return public(await backups.start())


@router.put("/schedule", **responses.answering(responses.BackupSchedule))
async def set_schedule(backups: deps.Backups, body: ScheduleRequest):
    """Take backups on a cron expression or every ``interval_s`` seconds; neither stops the schedule. 422 for both,
    or a cron expression or interval it cannot run on."""
    return {"schedule": await backups.set_schedule(body.cron, body.interval_s)}


@router.get("/{name}", response_class=FileResponse,
            responses={200: {"description": "The archive", "content": {"application/octet-stream": {"schema": {
                "type": "string", "format": "binary"}}}}})
async def download_backup(backups: deps.Backups, name: str):
    """The backup's archive: a tar compressed with zstd (``tar --zstd -xf``), whose last member, the manifest, names
    each file with its SHA-256 and the files it ``skipped`` (padded with zeros: delete them after unpacking by hand).
    A plain one (.tar.zst) holds the evidence's signing key and the keys typed into /admin, encrypted with the master
    key: keep it as safe as the service. A sealed one (.tar.zst.age) is age, opened only by an identity of its
    recipients (``age -d -i key.txt``), and holds those keys opened too, in backup-keys.json, which a restore saves
    again under its machine's master key: delete it after unpacking by hand."""
    return FileResponse(backups.path(name), media_type="application/octet-stream", filename=name)


@router.delete("/{name}", status_code=204, response_class=Response)
async def delete_backup(backups: deps.Backups, name: str):
    """Delete a backup."""
    await backups.delete(name)
    return Response(status_code=204)
