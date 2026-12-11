"""
/admin/model-servers: the model servers and their providers, edited from /admin.

All need the admin key. Changes go to the saved file in DATA_DIR, never to
MODEL_SERVERS_FILE, and take effect at once: a model whose entry changed is
unloaded once its requests finish and loads from the new entry on its next
request. Commands run on this host, so a change may only keep the ``cmd``
and ``env`` of the file's entry and of the one in effect, unless
MODEL_SERVERS_ALLOW_COMMANDS is on. An entry may instead name an engine
the file sets up (llama.cpp, mlx-lm...) and give its fields: the program
and its flags stay the file's, so no setting is needed for that. The
dashboard's Model servers section is a client of these routes.

A provider's API key is for its URL: the URL cannot change while it has one, a
new provider cannot take one already set, and no enricher or remote may name it
(settings.check_secret_name), so the admin key alone cannot send a key to
another host. A key is never answered, only whether one is set. These rules
are ServerStore's (models/servers/entries.py); the routes run its edits on a
thread, since it reads and writes the files.
"""

import asyncio
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, ConfigDict, Field

from models import ModelManager, servers
from models.servers import (
    REMOTE_TASKS, ModelEntry, Provider, ServerStore, dump_entry, key_variable, provider_key, tasks,
)
from core.errors import NotFound
from . import audit, deps, responses
from .settings import SecretRequest, save_secret

router = APIRouter(prefix="/admin/model-servers", tags=["model servers"], dependencies=deps.ADMIN)


class ProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    model_id: str = Field(..., min_length=1, max_length=200)
    entry: ModelEntry | None = Field(None, description="A draft to probe instead of the entry in effect")


def _store() -> ServerStore:
    return ServerStore.from_config()


async def _listing(manager: ModelManager, store: ServerStore, notes: list[str] = ()) -> dict[str, Any]:
    """Everything the Model servers section shows."""
    effective = await asyncio.to_thread(store.effective)
    serving = {e.info.model_id: e.model.backend for e in manager.cache.entries.values() if e.model.backend}
    providers = []
    for name, provider in sorted(effective.providers.items()):
        origin = effective.origin("providers", name)
        file_provider = effective.file.providers.get(name)
        providers.append({
            "name": name, **provider.model_dump(mode="json"), "origin": origin, "used_by": effective.users(name),
            "key_set": bool(provider_key(name)),
            "file_provider": file_provider.model_dump(mode="json") if origin == "replaced" else None,
        })
    engines = [
        {"name": name, "description": engine.description, "command": engine.display(),
         "args_schema": engine.args_schema()}
        for name, engine in sorted(effective.engines.items())
    ]
    models = []
    for model_id, spec in sorted(effective.models.items()):
        origin = effective.origin("models", model_id)
        file_spec = effective.file.models.get(model_id)
        status = manager.model_state(model_id, spec.task)
        # A name for a model is served by what serves that one, as the manager tells its requests.
        target = spec.names(effective.models)
        models.append({
            "model_id": model_id, **dump_entry(spec), "origin": origin,
            "file_entry": dump_entry(file_spec) if origin == "replaced" else None,
            "status": status,
            "serving": serving.get(target or model_id) or (
                f"in-process: {target}" if target and status == "loaded" else None),
        })
    return {
        "file": str(store.file),
        "file_exists": store.file.is_file(),
        "saved_file": str(store.saved),
        "commands_allowed": store.allow_commands,
        "tasks": tasks(),
        "remote_tasks": list(REMOTE_TASKS),
        "engines": engines,
        "providers": providers,
        "models": models,
        "problems": [{"where": where, "message": message} for where, message in effective.problems.items()],
        "notes": list(notes),
    }


async def _applied(manager: ModelManager, store: ServerStore) -> dict[str, Any]:
    """Serve what the files say now, and the listing, with notes on what that did."""
    loaded = {e.info.model_id for e in manager.cache.entries.values()}
    changed = await servers.reload(manager.cache)
    notes = [f"{m} was unloaded; its next request loads it from the new entry" for m in changed if m in loaded]
    # A model a name named, which nothing names now.
    still = {e.info.model_id for e in manager.cache.entries.values()}
    notes += [f"{m} was unloaded: no name names it now" for m in sorted(loaded - still - set(changed))]
    return await _listing(manager, store, notes)


@router.get("", **responses.answering(responses.ModelServers))
async def list_model_servers(manager: deps.Manager) -> dict[str, Any]:
    """The providers and models in effect: the file's, each replaced by the one saved from /admin. Each says where it
    comes from (``file``, ``saved``, ``replaced``), each model its status and what serves it now, and the entries that
    could not be read are listed as problems."""
    return await _listing(manager, _store())


@router.put("/providers/{name}", **responses.answering(responses.ModelServers))
async def put_provider(manager: deps.Manager, name: str, provider: Provider) -> dict[str, Any]:
    """Create or replace a provider; every model on it uses the new settings. 409 for a new URL while it has an API
    key, which was given for the old one, and for a new provider whose key is already set, which was given for no URL
    here: such a provider goes in the file."""
    store = _store()
    await asyncio.to_thread(store.save_provider, name, provider)
    return await _applied(manager, store)


@router.delete("/providers/{name}", **responses.answering(responses.ModelServers))
async def delete_provider(manager: deps.Manager, keys: deps.Keys, name: str) -> dict[str, Any]:
    """Remove a saved provider, or the saved changes to one in the file (which comes back). 409 while a model
    uses it. Its saved API key goes too, unless the file's version has the same URL."""
    store = _store()
    if await asyncio.to_thread(store.provider_key_goes, name):
        await save_secret(keys, key_variable(name), "", provider=True)
    await asyncio.to_thread(store.delete_provider, name)
    return await _applied(manager, store)


@router.put("/providers/{name}/key", **responses.answering(responses.ModelServers))
async def put_provider_key(manager: deps.Manager, keys: deps.Keys, name: str, body: SecretRequest) -> dict[str, Any]:
    """Save a provider's API key, encrypted, or with an empty value remove it. It is sent as a bearer token with every
    request to the provider from now on, loaded models included. 409 when the server's environment sets it, 503
    without a master key (SECRETS_MASTER_KEY)."""
    store = _store()
    if name not in (await asyncio.to_thread(store.effective)).providers:
        raise NotFound(f"No provider named {name!r}")
    await save_secret(keys, key_variable(name), body.value.strip(), provider=True)
    return await _listing(manager, store)


@router.put("/models/{model_id:path}", **responses.answering(responses.ModelServers))
async def put_model(manager: deps.Manager, model_id: str, entry: ModelEntry) -> dict[str, Any]:
    """Create or replace a model's entry: its task and its backend. 403 for a command (``cmd``, ``env``) the file does
    not give, unless MODEL_SERVERS_ALLOW_COMMANDS. An engine backend needs no such leave, since its program is the
    file's: 400 for args its engine refuses."""
    store = _store()
    await asyncio.to_thread(store.save_model, model_id, entry)
    return await _applied(manager, store)


@router.delete("/models/{model_id:path}", **responses.answering(responses.ModelServers))
async def delete_model(manager: deps.Manager, model_id: str) -> dict[str, Any]:
    """Remove a saved entry, or the saved changes to one in the file (which comes back)."""
    store = _store()
    await asyncio.to_thread(store.delete_model, model_id)
    return await _applied(manager, store)


@router.post("/probe", **responses.answering(responses.ModelServerProbe))
@audit.reads
async def probe_model(body: ProbeRequest) -> dict[str, Any]:
    """Probe an entry's backend (the entry in effect, or a draft) the way a load would. Nothing starts."""
    if body.entry is not None:
        spec = servers.draft(body.model_id, body.entry)
    else:
        spec = servers.specs().get(body.model_id)
        if spec is None:
            raise NotFound(f"No model server entry for {body.model_id}")
    # The file's engines as they are now, so one just added there can be tried before anything reloads.
    engines = (await asyncio.to_thread(_store().read_file)).engines
    return {"model_id": body.model_id, **(await servers.probe(spec, engines)).as_dict()}
