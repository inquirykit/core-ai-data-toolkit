"""
The model server entries in effect in this process.

load_configured() serves what MODEL_SERVERS_FILE and the saved file say (see
models/servers/entries.py), once, when registry.discover() runs; reload() reads
them again after an edit in /admin, and tests add entries with
register_specs(). Each time, the entries are registered with ServerModel
(models/servers/model.py) last, after registry.unregister dropped the old
registrations, so they win over model files claiming the same IDs.
"""

import contextlib
import logging
from contextlib import contextmanager
from typing import Any
from collections.abc import Iterator

from . import processes
from .entries import Engine, Provider, ServerSpec, ServerStore

logger = logging.getLogger(__name__)

_providers: dict[str, Provider] = {}
_specs: dict[str, ServerSpec] = {}
_engines: dict[str, Engine] = {}


def configured(model_id: str) -> bool:
    """Whether a model server entry lists ``model_id`` (the operator chose it, so it is allowed)."""
    from .. import registry

    registry.discover()
    return model_id in _specs


def providers() -> dict[str, Provider]:
    return dict(_providers)


def specs() -> dict[str, ServerSpec]:
    return dict(_specs)


def serving(model_id: str) -> list[str]:
    """The entries that run ``model_id`` (``hub``) or are another name for it (``same``), by name: a trained model's
    aliases."""
    return sorted(name for name, spec in _specs.items() if model_id in (spec.hub, spec.same))


def _register() -> None:
    """Serve ``_specs`` with ServerModel, registered last, so they win over model files claiming the same IDs."""
    from .model import ServerModel, _unavailable
    from ..registry import ModelCard, register, unregister

    # An entry, its provider or its engine may have changed: what a probe found no longer counts.
    _unavailable.clear()
    unregister(ServerModel)
    for task in dict.fromkeys(s.task for s in _specs.values()):
        register(task=task, ids=[ModelCard(s.model_id, s.description, s.tags) for s in _specs.values()
                                 if s.task == task])(ServerModel)


def register_specs(specs: dict[str, ServerSpec], providers: dict[str, Provider] | None = None,
                   engines: dict[str, Engine] | None = None) -> None:
    """Serve ``specs`` too, beside those already served (tests add theirs this way)."""
    _specs.update(specs)
    _providers.update(providers or {})
    _engines.update(engines or {})
    _register()


def apply(providers: dict[str, Provider], specs: dict[str, ServerSpec], engines: dict[str, Engine]) -> list[str]:
    """Make exactly these the model servers in effect. Returns the model IDs whose serving changed:
    added, edited, removed, or on a provider or an engine that was."""
    edited = {name for name in {*_providers, *providers} if _providers.get(name) != providers.get(name)}
    edited_engines = {name for name in {*_engines, *engines} if _engines.get(name) != engines.get(name)}
    changed = sorted(
        model_id for model_id in {*_specs, *specs}
        if _specs.get(model_id) != specs.get(model_id)
        or (specs.get(model_id) or _specs[model_id]).provider in edited
        or (specs.get(model_id) or _specs[model_id]).engine in edited_engines
    )
    _engines.clear()
    _engines.update(engines)
    _providers.clear()
    _providers.update(providers)
    _specs.clear()
    _specs.update(specs)
    _register()
    return changed


@contextmanager
def restored() -> Iterator[None]:
    """When the block ends, the entries and providers in effect are those of when it began, served again: tests serve
    their own entries this way."""
    saved_specs, saved_providers, saved_engines = dict(_specs), dict(_providers), dict(_engines)
    try:
        yield
    finally:
        _specs.clear()
        _specs.update(saved_specs)
        _providers.clear()
        _providers.update(saved_providers)
        _engines.clear()
        _engines.update(saved_engines)
        _register()


def load_configured() -> None:
    """Serve what MODEL_SERVERS_FILE and the saved file say (registry.discover() calls this once)."""
    store = ServerStore.from_config()
    effective = store.effective()
    for where, problem in effective.problems.items():
        logger.error("Model servers, %s: %s", where, problem)
    apply(effective.providers, effective.models, effective.engines)
    if effective.models:
        logger.info("Model servers: %s", ", ".join(effective.models))


async def reload(cache: Any) -> list[str]:
    """Read the files again and serve what they say now. The changed models' loaded instances are unloaded
    (once their requests finish) and their sleeping servers stopped, so the next request uses the new entry. So is
    a model that a changed name named and no name names now, unless it is an entry, pinned or not (a pin through a
    name is the name's): a retrained classifier's name pointed at the next one lets the old go."""
    named = {spec.same for spec in _specs.values()}
    effective = ServerStore.from_config().effective()
    changed = apply(effective.providers, effective.models, effective.engines)
    left = named - {spec.same for spec in _specs.values()} - set(_specs) - {None}
    for model_id in changed:
        await processes.stop_sleeping(model_id)
    for key, entry in list(cache.entries.items()):
        if entry.info.model_id in changed or entry.info.model_id in left:
            with contextlib.suppress(KeyError):  # unloaded meanwhile
                await cache.remove_model(key, detail="reconfigured")
    return changed
