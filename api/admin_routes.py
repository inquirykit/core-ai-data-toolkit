"""
The /admin dashboard: a page (see api/pages.py) plus the JSON it polls.

The page itself holds no data and needs no key; every /admin/* data route
needs the admin key (see deps.require_admin_key). Loading, unloading and
clearing models use the existing /models routes, which need the same key.
PUT /admin/limits changes the cache's memory budget live and saves it to the
.env file.

Live state (loaded models, memory) is this process's. The request log (each
request, its inputs and outputs while kept) and model events come from the
monitoring tables in the database, so they survive restarts.
"""

import logging
import time
from typing import Literal

from fastapi import APIRouter, Query
from pydantic import BaseModel, Field

from core.config import Config
from monitoring import HOURS_KEPT_DAYS, summarize, system
from core.errors import NotFound, Refused
from db.tables import decode_cursor, encode_cursor
from . import deps
from . import responses
from .settings import write_settings

router = APIRouter(prefix="/admin", dependencies=deps.ADMIN)

WINDOWS = {"1h": 3600, "24h": 86400, "7d": 7 * 86400}
# A timeline covers at most as long as the hourly summary is kept, and at this many points at most.
MAX_SPAN_S = HOURS_KEPT_DAYS * 86400
MAX_BUCKETS = 240


@router.get("/stats", **responses.answering(responses.Stats))
async def stats(store: deps.Monitoring, manager: deps.Manager, window: responses.Window = "1h"):
    """Process and cache state now, plus request metrics over ``window`` (1h, 24h or 7d): totals, per-model stats and a
    timeline of at most 60 points, those of 24h and 7d whole hours from the hourly summary."""
    until = time.time()
    since = until - WINDOWS[window]
    if store is None:
        metrics = summarize([], since, until)
    else:
        metrics = await store.summary(since, until)
    return {
        "window": window,
        "monitoring": {
            "enabled": store is not None,
            "dropped": store.dropped if store is not None else 0,
            "retention_days": Config.MONITORING_RETENTION_DAYS,
        },
        "process": {"device": manager.device, **system.snapshot()},
        "cache": manager.get_cache_status(),
        **metrics,
    }


@router.get("/timeline", **responses.answering(responses.Timeline))
async def timeline(
    store: deps.Monitoring,
    since: float = Query(..., description="Unix time the range starts at"),
    until: float | None = Query(None, description="Unix time the range ends at (now when left out)"),
    buckets: int = Query(120, ge=1, le=MAX_BUCKETS),
):
    """Request metrics over any range: totals, per-model stats and a timeline of ``buckets`` points.

    The Activity & logs page zooms with this: a narrower range gets the same
    number of points, so each covers less time. A range longer than six hours,
    or older than the request history, is summed up from the hourly summary:
    its points are whole hours, and it starts at the hour ``since`` falls in.
    """
    until = time.time() if until is None else until
    if until <= since:
        raise Refused("until must be after since")
    if until - since > MAX_SPAN_S:
        raise Refused(f"The range may cover at most {MAX_SPAN_S // 86400} days")
    if store is None:
        return summarize([], since, until, buckets)
    return await store.summary(since, until, buckets)


@router.get("/events", **responses.answering(responses.ModelEvents))
async def events(
    store: deps.Monitoring,
    after_id: int = Query(0, ge=0, le=deps.INT64_MAX),
    limit: int = Query(100, ge=1, le=500),
    since: float | None = Query(None, description="Only events at or after this Unix time"),
    until: float | None = Query(None, description="Only events at or before this Unix time"),
):
    """Model loads, failed loads, unloads and evictions, newest first."""
    if store is None:
        return {"events": []}
    return {"events": await store.events(after_id, limit, since, until)}


@router.get("/audit", **responses.answering(responses.AuditEntries))
async def audit_log(
    log: deps.Audit,
    limit: int = Query(100, ge=1, le=500),
    cursor: deps.Cursor = None,
    method: Literal["POST", "PUT", "PATCH", "DELETE"] | None = Query(None),
    route: str | None = Query(None, max_length=200, description="Part of the route or the path asked for"),
    actor: responses.Actor | None = Query(None, description="The key it carried"),
    outcome: Literal["ok", "refused", "failed"] | None = Query(None, description="2xx and 3xx, 4xx, or 5xx"),
    since: float | None = Query(None, description="Only entries at or after this Unix time"),
    until: float | None = Query(None, description="Only entries at or before this Unix time"),
    key_id: str | None = Query(None, max_length=64, description="The client key it carried"),
):
    """The audit log, newest first, a page at a time: every change made through an admin's route or the setup wizard,
    and every delete, refused ones too (api/audit.py). It holds the method, route, path, key, address and status,
    never a body."""
    if log is None:
        return {"entries": [], "on": False, "retention_days": Config.AUDIT_RETENTION_DAYS}
    before = decode_cursor(cursor, "i") if cursor else None
    entries = await log.entries(limit + 1, before, method, route, actor, outcome, since, until, key_id)
    after = encode_cursor(entries[limit - 1]["id"], "i") if len(entries) > limit else None
    return {**responses.page("entries", entries[:limit], after), "on": True,
            "retention_days": Config.AUDIT_RETENTION_DAYS}


@router.get("/requests", **responses.answering(responses.RequestRows))
async def recent_requests(
    store: deps.Monitoring,
    limit: int = Query(50, ge=1, le=500),
    since: float | None = Query(None, description="Only requests at or after this Unix time"),
    until: float | None = Query(None, description="Only requests at or before this Unix time"),
    status: responses.RequestStatus | None = Query(None),
    model: str | None = Query(None, max_length=200, description="Part of the model ID or task"),
    tag: str | None = Query(None, max_length=64, description="A tag it was given (X-Trace-Tag)"),
    session: str | None = Query(None, max_length=128, description="Its session (X-Session-Id)"),
    q: str | None = Query(None, max_length=200, description="Words its input or output holds (while its traces are kept)"),
    key_id: str | None = Query(None, max_length=64, description="The client key that sent it"),
):
    """The latest requests, newest first, each with the first words of its input and output while they are kept:
    GET /admin/traces/{trace_id} has them whole. ``capture`` says how long they are kept."""
    capture = {"enabled": bool(store and store.tracing), "retention_days": store.traces_kept_days if store else 0,
               "max_chars": Config.TRACE_MAX_CHARS, "dropped": store.dropped if store else 0}
    if store is None:
        return {"requests": [], "capture": capture}
    rows = await store.recent_requests(limit, since, until, status, model, tag, session, q, key_id)
    return {"requests": rows, "capture": capture}


@router.get("/traces/{trace_id}", **responses.answering(responses.Trace))
async def get_trace(store: deps.Monitoring, trace_id: str):
    """One input of a request with its output, and the request's model, outcome and timing; 404 once it is gone
    (TRACE_RETENTION_DAYS), or while the request history is off."""
    if store is None:
        raise NotFound("The request history is off: MONITORING_RETENTION_DAYS is 0")
    return await store.trace(trace_id)


@router.get("/logs", **responses.answering(responses.Logs))
async def logs(
    buffer: deps.Logs,
    after_id: int = Query(0, ge=0, le=deps.INT64_MAX),
    limit: int = Query(500, ge=1, le=2000),
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] | None = Query(None),
):
    """This process's latest log lines, oldest first, from an in-memory buffer (see monitoring/logs.py)."""
    return {
        "lines": buffer.lines(after_id, limit, level),
        "capacity": buffer.capacity,
        "level": logging.getLevelName(logging.getLogger().getEffectiveLevel()),
    }


@router.get("/config", **responses.answering(responses.AdminConfig))
async def config(client_keys: deps.ClientKeys):
    """Every setting's effective value, with keys and secrets reduced to whether they are set."""
    return {"settings": Config.described(), "warnings": Config.warnings(client_keys=client_keys.made_any())}


class LimitsRequest(BaseModel):
    model_config = {"extra": "forbid"}

    max_memory_gb: float = Field(..., ge=0, le=4096, description="Budget for loaded models; 0: none")


@router.put("/limits", **responses.answering(responses.LimitsResult))
async def set_limits(store: deps.Monitoring, manager: deps.Manager, body: LimitsRequest):
    """Change MAX_MEMORY_GB now, and save it to the .env file.

    A lower budget evicts idle models at once; models busy with a request stay
    until it finishes.
    """
    values = {"MAX_MEMORY_GB": str(body.max_memory_gb)}
    notes = []
    # Before Config.apply, which makes it look like it came from the file.
    if Config.set_by_environment("MAX_MEMORY_GB"):
        notes.append("MAX_MEMORY_GB is also set in the environment, which wins over the saved value when the server restarts.")
    await write_settings(values)
    evicted = await manager.set_limits(body.max_memory_gb)
    Config.apply(values)

    if store is not None:
        store.record_event(kind="limits", model_key="cache", detail=f"MAX_MEMORY_GB={values['MAX_MEMORY_GB']}")

    if manager.cache.over_limits():
        notes.append("Busy models keep the cache over the new budget until their requests finish.")
    return {
        "max_memory_gb": manager.cache.max_memory_gb,
        "evicted": evicted,
        "env_file": str(Config.ENV_FILE),
        "notes": notes,
    }
