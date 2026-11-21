"""
The /admin dashboard: a page (see api/pages.py) plus the JSON it polls.

The page itself holds no data and needs no key; every /admin/* data route
needs the admin key (see deps.require_admin_key). Loading, unloading and
clearing models use the existing /models routes, which need the same key.
PUT /admin/limits changes the cache's memory budget live and saves it to the
.env file; PUT /admin/config does that for every setting /admin may change
(``admin=`` in core/config.py), and POST /admin/restart starts the service
again for those that take effect on a restart.

Live state (loaded models, memory) is this process's. The request log (each
request, its inputs and outputs while kept) and model events come from the
monitoring tables in the database, so they survive restarts.
"""

import asyncio
import logging
import time
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Query, Request
from pydantic import BaseModel, Field

from core import envfile
from core.bodies import NoExtra
from core.config import SETTINGS, Config, documented, flag, items
from monitoring import HOURS_KEPT_DAYS, FeedbackFilter, summarize, system
from core.errors import Conflict, NotFound, Refused
from db.tables import decode_cursor, encode_cursor
from . import deps
from . import responses
from .settings import settings_text, write_settings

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
    feedback: FeedbackFilter | None = Query(None, description="Its first input's feedback: any, a good score (at "
                                                              "least 0.5), a bad one, or a correction"),
):
    """The latest requests, newest first, each with the first words of its input and output while they are kept, and
    the feedback on its first input: GET /admin/traces/{trace_id} has them whole. ``capture`` says how long they are
    kept."""
    capture = {"enabled": bool(store and store.tracing), "retention_days": store.traces_kept_days if store else 0,
               "max_chars": Config.TRACE_MAX_CHARS, "dropped": store.dropped if store else 0}
    if store is None:
        return {"requests": [], "capture": capture}
    rows = await store.recent_requests(limit, since, until, status, model, tag, session, q, key_id, feedback)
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


KINDS: dict[Any, str] = {flag: "flag", items: "list", int: "integer", float: "number"}


def _fields(saved: dict[str, str]) -> dict[str, dict[str, Any]]:
    """What /admin shows to change each setting: whether it may and when that takes effect, its kind of value, its
    comment in env.example, and the value the .env file holds when the running one is not yet it."""
    about = documented()
    fields = {}
    for name, spec in SETTINGS.items():
        field: dict[str, Any] = {"applies": spec.admin, "kind": KINDS.get(spec.parse, "text"), "about": about.get(name, "")}
        if spec.minimum is not None:
            field["minimum"] = spec.minimum
        if Config.set_by_environment(name):
            field["environment"] = True
        elif spec.admin is not None:
            field["default"] = spec.default_value()
            if name in saved:
                try:
                    value = spec.check(saved[name])
                except ValueError:
                    value = saved[name]
                if value != getattr(Config, name):
                    field["saved"] = value
        fields[name] = field
    return fields


def _read_env_file() -> dict[str, str]:
    return envfile.parse(Config.ENV_FILE.read_text()) if Config.ENV_FILE.is_file() else {}


@router.get("/config", **responses.answering(responses.AdminConfig))
async def config(request: Request, client_keys: deps.ClientKeys):
    """Every setting's effective value, with keys and secrets reduced to whether they are set, and what /admin needs to
    change them (``fields``): those it may change apply "now" or on "restart", and one whose saved value waits for a
    restart says it (``saved``). ``restart``: whether POST /admin/restart can restart this process."""
    saved = await asyncio.to_thread(_read_env_file)
    return {"settings": Config.described(), "warnings": Config.warnings(client_keys=client_keys.made_any()),
            "fields": _fields(saved), "restart": _restarter(request) is not None}


Value = bool | int | float | Annotated[str, Field(max_length=4096)] | list[Annotated[str, Field(max_length=512)]]


class ConfigRequest(NoExtra):
    values: dict[str, Value] = Field(..., min_length=1, description="Settings by name, each a flag, number, text or "
                                     "list as GET /admin/config gives its kind")


@router.put("/config", **responses.answering(responses.ConfigChanged))
async def change_config(store: deps.Monitoring, manager: deps.Manager, body: ConfigRequest):
    """Change settings /admin may change (``applies`` in GET /admin/config) and save them to the .env file. Those that
    apply "now" take effect at once; the others once the service restarts (POST /admin/restart). Refused whole when
    one is not a setting /admin may change or not a value it takes (400), or is set by a real environment variable,
    which would win over the file (409)."""
    texts = settings_text(body.values)
    await write_settings(texts)
    now = {name: text for name, text in texts.items() if SETTINGS[name].admin == "now"}
    evicted: list[str] = []
    if "MAX_MEMORY_GB" in now:
        evicted = await _set_memory(store, manager, SETTINGS["MAX_MEMORY_GB"].check(now["MAX_MEMORY_GB"]))
    Config.apply(now)
    return {"applied": sorted(now), "on_restart": sorted(set(texts) - set(now)), "evicted": evicted,
            "env_file": str(Config.ENV_FILE)}


def _restarter(request: Request):
    # From app.state, not deps: main.py puts it there when it runs the server itself, which a test client, a reloader
    # (RELOAD) or a server started some other way does not.
    return getattr(request.app.state, "restart", None)


@router.post("/restart", status_code=202, **responses.answering(responses.Restarting))
async def restart(request: Request):
    """Restart the service, so the settings saved for a restart take effect: it stops as it does on Ctrl-C (running
    tasks resume after, models unload, the database closes) and starts again in the same process, the pages reconnect
    when it is back. 409 when it was not started by main.py without RELOAD: restart it the way it was started."""
    stop = _restarter(request)
    if stop is None:
        raise Conflict("This service cannot restart itself (it was not started by main.py, or RELOAD is on): restart "
                       "it the way it was started")
    # After the answer has gone out.
    asyncio.get_running_loop().call_later(0.5, stop)
    return {"restarting": True}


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
    evicted = await _set_memory(store, manager, body.max_memory_gb)
    Config.apply(values)

    if manager.cache.over_limits():
        notes.append("Busy models keep the cache over the new budget until their requests finish.")
    return {
        "max_memory_gb": manager.cache.max_memory_gb,
        "evicted": evicted,
        "env_file": str(Config.ENV_FILE),
        "notes": notes,
    }


async def _set_memory(store: deps.Monitoring, manager: deps.Manager, max_memory_gb: float) -> list[str]:
    """Give the cache its new budget, evicting idle models to fit (their keys), and note it among the model events."""
    evicted = await manager.set_limits(max_memory_gb)
    if store is not None:
        store.record_event(kind="limits", model_key="cache", detail=f"MAX_MEMORY_GB={max_memory_gb}")
    return evicted
