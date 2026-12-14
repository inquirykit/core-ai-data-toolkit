"""
/admin/config and /admin/restart: the settings /admin shows and changes, and a restart for those that take effect on
one.

GET /admin/config answers every setting, with what /admin needs to change it. PUT /admin/config changes the settings
/admin may change (``admin=`` in core/config.py), the cache's memory budget among them, and saves them to the .env file
(api/settings.py's ``write_settings``); POST /admin/restart starts the service again for those that take effect on a
restart. All need the admin key.
"""

import asyncio
from typing import Annotated, Any

from fastapi import APIRouter, Request
from pydantic import Field

from core import envfile
from core.bodies import NoExtra
from core.config import SETTINGS, Config, documented, flag, items
from core.errors import Conflict
from . import deps
from . import responses
from .settings import settings_text, write_settings

router = APIRouter(prefix="/admin", dependencies=deps.ADMIN)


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
    # ast-grep-ignore: route-reads-app-state
    return getattr(request.app.state, "restart", None)


@router.post("/restart", status_code=202, **responses.answering(responses.Restarting))
async def restart(request: Request):
    """Restart the service, so the settings saved for a restart take effect: it stops as it does on Ctrl-C (running
    tasks resume after, but a job, which fails as interrupted; models unload, the database closes) and starts again in
    the same process, the pages reconnect when it is back. 409 when it was not started by main.py without RELOAD: restart it the way it was started."""
    stop = _restarter(request)
    if stop is None:
        raise Conflict("This service cannot restart itself (it was not started by main.py, or RELOAD is on): restart "
                       "it the way it was started")
    # After the answer has gone out.
    asyncio.get_running_loop().call_later(0.5, stop)
    return {"restarting": True}


async def _set_memory(store: deps.Monitoring, manager: deps.Manager, max_memory_gb: float) -> list[str]:
    """Give the cache its new budget, evicting idle models to fit (their keys), and note it among the model events."""
    evicted = await manager.set_limits(max_memory_gb)
    if store is not None:
        store.record_event(kind="limits", model_key="cache", detail=f"MAX_MEMORY_GB={max_memory_gb}")
    return evicted
