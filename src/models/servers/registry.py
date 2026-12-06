"""
The model server entries in effect in this process.

load_configured() serves what MODEL_SERVERS_FILE and the saved file say (see
models/servers/entries.py), once, when registry.discover() runs; reload() reads
them again after an edit in /admin, and tests add entries with
register_specs(). Each time, the entries are registered with ServerModel
(models/servers/model.py) last, after registry.unregister dropped the old
registrations, so they win over model files claiming the same IDs. The
backends that failed to start or refused the model are kept here too
(ServerModel skips one for a while), and forgotten when their entry, or their
provider's key, changes.
"""

import contextlib
import logging
from contextlib import contextmanager
from typing import Any
from collections.abc import Iterator

from . import processes
from .entries import Provider, ServerSpec, ServerStore

logger = logging.getLogger(__name__)

_providers: dict[str, Provider] = {}
_specs: dict[str, ServerSpec] = {}
# (model ID, backend index) -> when it failed to start or refused the model (time.monotonic()) and why.
_failed: dict[tuple[str, int], tuple[float, str]] = {}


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
    """The entries with a backend that runs ``model_id`` in this process (``hub``), by name: a trained model's
    aliases."""
    return sorted(name for name, spec in _specs.items() if any(b.hub == model_id for b in spec.backends))


def _register() -> None:
    """Serve ``_specs`` with ServerModel, registered last, so they win over model files claiming the same IDs."""
    from .model import ServerModel
    from ..registry import ModelCard, register, unregister

    unregister(ServerModel)
    for task in dict.fromkeys(s.task for s in _specs.values()):
        register(task=task, ids=[ModelCard(s.model_id, s.description, s.tags) for s in _specs.values()
                                 if s.task == task])(ServerModel)


def register_specs(specs: dict[str, ServerSpec], providers: dict[str, Provider] | None = None) -> None:
    """Serve ``specs`` too, beside those already served (tests add theirs this way)."""
    _specs.update(specs)
    _providers.update(providers or {})
    _register()


def apply(providers: dict[str, Provider], specs: dict[str, ServerSpec]) -> list[str]:
    """Make exactly these the model servers in effect. Returns the model IDs whose serving changed:
    added, edited, removed, or on a provider that was."""
    edited = {name for name in {*_providers, *providers} if _providers.get(name) != providers.get(name)}
    changed = sorted(
        model_id for model_id in {*_specs, *specs}
        if _specs.get(model_id) != specs.get(model_id)
        or any(b.provider in edited for b in (specs.get(model_id) or _specs[model_id]).backends)
    )
    _providers.clear()
    _providers.update(providers)
    _specs.clear()
    _specs.update(specs)
    for key in [k for k in _failed if k[0] in changed]:
        del _failed[key]
    _register()
    return changed


def key_changed(provider: str) -> None:
    """Forget the failures of the backends on ``provider``, whose API key was just saved: one it refused (a 401) may
    take the new key."""
    for model_id, index in list(_failed):
        spec = _specs.get(model_id)
        if spec is not None and index < len(spec.backends) and spec.backends[index].provider == provider:
            del _failed[(model_id, index)]


@contextmanager
def restored() -> Iterator[None]:
    """When the block ends, the entries and providers in effect are those of when it began, served again, and no
    backend is remembered as failed: tests serve their own entries this way."""
    saved_specs, saved_providers = dict(_specs), dict(_providers)
    try:
        yield
    finally:
        _specs.clear()
        _specs.update(saved_specs)
        _providers.clear()
        _providers.update(saved_providers)
        _failed.clear()
        _register()


def load_configured() -> None:
    """Serve what MODEL_SERVERS_FILE and the saved file say (registry.discover() calls this once)."""
    store = ServerStore.from_config()
    effective = store.effective()
    for where, problem in effective.problems.items():
        logger.error("Model servers, %s: %s", where, problem)
    apply(effective.providers, effective.models)
    if effective.models:
        logger.info("Model servers: %s", ", ".join(effective.models))


async def reload(cache: Any) -> list[str]:
    """Read the files again and serve what they say now. The changed models' loaded instances are unloaded
    (once their requests finish) and their sleeping servers stopped, so the next request uses the new entry."""
    effective = ServerStore.from_config().effective()
    changed = apply(effective.providers, effective.models)
    for model_id in changed:
        await processes.stop_sleeping(model_id)
        for key in [k for k, e in list(cache.entries.items()) if e.info.model_id == model_id]:
            with contextlib.suppress(KeyError):  # unloaded meanwhile
                await cache.remove_model(key, detail="reconfigured")
    return changed
