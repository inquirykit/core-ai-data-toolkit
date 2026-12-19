"""
Resolving a model server entry when it loads: its backend probed (see the
package's docstring), and the model that runs there handed to the cache: a
ServerModel, which talks to an OpenAI-compatible server, or for a hub backend
the in-process model itself. probe() for the /admin page too.
"""

import asyncio
import contextlib
import logging
import time
from dataclasses import asdict, dataclass
from typing import Any
from collections.abc import Callable
from urllib.parse import urlsplit

from .. import memory
from ..base import BaseModel, Resolved, LoadAgain
from ..cache import CapacityError
from . import processes
from .entries import Backend, Engine, Kind, ServerSpec, filled, provider_key, same_problem, without_credentials
from .openai_client import Busy, CannotServe, OpenAIClient, bearer
from .processes import _sleeping
from .registry import _engines, _providers, _specs

logger = logging.getLogger(__name__)

# Seconds a url backend has to answer when probed: a hosted service's model list is long and comes over the internet.
PROBE_TIMEOUT = 5.0
# Seconds a client is told to wait before asking again for a model its backend cannot serve now.
RETRY_AFTER = 30.0
# Seconds an entry whose backend a slow probe found unavailable (a server that does not answer, up to PROBE_TIMEOUT)
# is refused for that without a probe: the requests that waited behind the probe get its answer, not a probe each.
# A quick answer (a refused key, an unknown model) is not kept: a key saved then counts at once.
UNANSWERED_S = PROBE_TIMEOUT
SLOW_PROBE_S = 1.0
# Entry ID -> (when a slow probe found it unavailable, what was found); forgotten when the entries are applied again.
_unavailable: dict[str, tuple[float, Probe]] = {}


class NoBackend(CapacityError):
    """A model's backend cannot serve it now (routes answer 503 with the reason)."""


# ------------------------------------------------------------------ probing
@dataclass
class Probe:
    """What probing found for an entry's backend. ``state``: "ok", "unlisted" (answers without listing the model;
    a load still tries it) or "unavailable"."""

    label: str
    kind: Kind
    state: str
    detail: str
    # The server is another toolkit (its model list says so)
    peer: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _listed(response: Any) -> list[str] | None:
    """The model IDs of a /v1/models answer, or None when it is not a model list (a /health answer, say)."""
    try:
        data = response.json().get("data")
    except Exception:
        return None
    if not isinstance(data, list):
        return None
    return [str(item.get("id")) for item in data if isinstance(item, dict) and item.get("id")]


def _from_toolkit(response: Any) -> bool:
    """Whether a /v1/models answer is another toolkit's: it says it owns every model it lists."""
    try:
        data = response.json().get("data")
    except Exception:
        return False
    return isinstance(data, list) and bool(data) and all(isinstance(m, dict) and m.get("owned_by") == "ai-toolkit" for m in data)


def _lists(listed: list[str], name: str) -> bool:
    # Ollama lists "qwen3:latest" for "qwen3".
    return name in listed or (":" not in name and f"{name}:latest" in listed)


async def _probe_url(backend: Backend, name: str, probe: Probe) -> Probe:
    import httpx

    try:
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT, auth=bearer(backend.provider)) as client:
            response = await client.get(backend.url + backend.health_path)
    except httpx.ConnectError:
        probe.detail = f"nothing answers at {without_credentials(backend.url)}"
        return probe
    except httpx.TimeoutException:
        probe.detail = f"{without_credentials(backend.url)} did not answer within {PROBE_TIMEOUT:.0f} s"
        return probe
    except httpx.HTTPError as e:
        probe.detail = f"{without_credentials(backend.url)}: {type(e).__name__}"
        return probe
    if response.status_code in (401, 403) and backend.provider:
        probe.detail = (f"{backend.provider} refused its API key" if provider_key(backend.provider)
                        else f"{backend.provider} wants an API key: add it to the provider")
        return probe
    if response.status_code != 200:
        probe.detail = f"{backend.health_path} answered {response.status_code}"
        return probe
    listed = _listed(response)
    probe.peer = _from_toolkit(response)
    if listed is None:
        probe.state, probe.detail = "ok", "answers"
    elif _lists(listed, name):
        probe.state, probe.detail = "ok", f"answers and lists {name}"
    else:
        shown = ", ".join(listed[:6]) + (", ..." if len(listed) > 6 else "")
        probe.state = "unlisted"
        probe.detail = f"answers, but does not list {name}" + (f" (it lists {shown})" if listed else " (it lists none)")
    return probe


def _probe_cmd(spec: ServerSpec, backend: Backend, probe: Probe, engines: dict[str, Engine]) -> Probe:
    if spec.model_id in _sleeping:
        probe.state, probe.detail = "ok", "asleep; wakes in seconds"
        return probe
    found = processes.program(backend)
    missing = [path for path in engines[spec.engine].paths(spec.args) if not path.exists()] if spec.engine else []
    if found is None:
        probe.detail = f"{backend.cmd[0]} is not installed (not found on PATH)"
    elif missing:
        probe.detail = f"{missing[0]} does not exist"
    else:
        probe.state, probe.detail = "ok", f"{found} is installed; it starts when the model loads"
    return probe


def _probe_hub(spec: ServerSpec, backend: Backend, probe: Probe) -> Probe:
    from .. import registry

    try:
        cls = registry.resolve(backend.hub, spec.task)
    except registry.UnsupportedModel as e:
        probe.detail = str(e)
        return probe
    unread = [name for name in backend.load_settings() if name not in cls.load_settings]
    if cls is ServerModel:
        probe.detail = f"{backend.hub} is a model server entry itself, not a model to run here"
    elif unread:
        probe.detail = f"{cls.__name__}, which runs {backend.hub}, does not read {', '.join(unread)}"
    else:
        probe.state, probe.detail = "ok", f"{backend.hub} runs in this process ({cls.__name__})"
    return probe


async def _probe_same(spec: ServerSpec, checked: Probe, engines: dict[str, Engine]) -> Probe:
    from .. import registry

    target = _specs.get(spec.same or "")
    problem = same_problem(spec, _specs)
    if problem:
        checked.detail = problem
    elif target is not None:
        found = await probe(target, engines)
        checked.state, checked.detail, checked.peer = found.state, f"{found.label}: {found.detail}", found.peer
    else:
        try:
            cls = registry.resolve(spec.same, spec.task)
        except registry.UnsupportedModel as e:
            checked.detail = str(e)
        else:
            checked.state, checked.detail = "ok", f"{spec.same} runs in this process ({cls.__name__})"
    return checked


def _named_weights(cmd: tuple[str, ...]) -> tuple[str | None, str | None]:
    """The weights a command names (a GGUF, an MLX folder; the first of them) and their commit: the Hub repo and
    snapshot they are in, as ``hf download`` leaves them, else their path and none. (None, None) when it names none."""
    from ..hub import repo_of

    files = memory.command_weight_files(cmd)
    if not files:
        return None, None
    path = next(iter(files))
    in_cache = repo_of(path)
    return in_cache if in_cache is not None else (str(path), None)


async def _probe_once(spec: ServerSpec) -> Probe:
    """``probe(spec)``, or what a slow one found unavailable less than UNANSWERED_S ago."""
    seen = _unavailable.get(spec.model_id)
    if seen is not None and time.monotonic() - seen[0] < UNANSWERED_S:
        return seen[1]
    started = time.monotonic()
    found = await probe(spec)
    if found.state == "unavailable" and time.monotonic() - started >= SLOW_PROBE_S:
        _unavailable[spec.model_id] = (time.monotonic(), found)
    else:
        _unavailable.pop(spec.model_id, None)
    return found


async def probe(spec: ServerSpec, engines: dict[str, Engine] | None = None) -> Probe:
    """Whether the entry's backend can serve it now, the way a load finds out. Nothing starts. ``engines``: those to
    make its command with, when not the ones in effect (/admin's Test reads the file as it is now)."""
    probe = Probe(spec.label(), spec.kind, "unavailable", "")
    engines = _engines if engines is None else engines
    if spec.same:
        return await _probe_same(spec, probe, engines)
    try:
        backend = filled(spec, _providers, engines)
    except KeyError:
        probe.detail = f"no engine named {spec.engine!r}" if spec.engine else f"no provider named {spec.provider!r}"
        return probe
    except ValueError as e:
        probe.detail = f"{spec.engine}: {e}"
        return probe
    if backend.cmd:
        return _probe_cmd(spec, backend, probe, engines)
    if backend.hub:
        return _probe_hub(spec, backend, probe)
    return await _probe_url(backend, backend.upstream_model or spec.model_id, probe)


# -------------------------------------------------------------------- model
class ServerModel(BaseModel):
    """A model answered by an OpenAI-compatible server, its entry's backend."""

    kind = "server"

    @classmethod
    def operator_chose(cls, model_id: str) -> bool:
        return model_id in _specs

    @classmethod
    def same_as(cls, model_id: str) -> str | None:
        """The model the entry is another name for (its ``same``), so each name of a model loads it once."""
        spec = _specs.get(model_id)
        return spec.same if spec is not None else None

    @classmethod
    def defaults(cls, model_id: str) -> dict[str, Any]:
        spec = _specs.get(model_id)
        return spec.defaults if spec is not None else {}

    @classmethod
    async def resolve(cls, model_id: str, task: str, device: str, options: dict[str, Any]) -> Resolved:
        """What runs the entry's backend and its size: a ServerModel for a server, the in-process model itself for a
        hub backend. NoBackend when the backend cannot serve it now (see the package's docstring)."""
        spec = _specs[model_id]
        found = await _probe_once(spec)
        if found.state == "unavailable":
            raise NoBackend(f"{model_id}: {found.label} cannot serve it now ({found.detail})", RETRY_AFTER)
        backend = filled(spec, _providers, _engines)
        label = f"{backend.label()}: {backend.hub or backend.upstream_model or model_id}"
        model: BaseModel
        if backend.hub:
            from .. import registry

            options = {**options, **backend.load_settings()}
            model = registry.resolve(backend.hub, task)(backend.hub, task, device, options)
            model.backend = label
        else:
            if found.state == "unlisted":
                logger.warning("%s: %s %s; trying it", model_id, found.label, found.detail)
            model = cls(model_id, task, device, options, backend=backend, spec=spec, label=label, peer=found.peer)
        estimate = int(backend.memory_gb * memory.GB) if backend.memory_gb else await model.estimate_bytes()
        return Resolved(model, model_id, estimate)

    def __init__(self, model_id: str, task: str, device: str, options: dict[str, Any], *, backend: Backend,
                 spec: ServerSpec, label: str, peer: bool):
        super().__init__(model_id, task, device, options)
        # The backend's settings, the provider's filled in, and the entry as it was when it loaded.
        self.server, self.spec = backend, spec
        self.engine = _engines.get(spec.engine) if spec.engine else None
        self.max_concurrency = backend.max_concurrency
        self.backend = self._first_hop = label
        self.peer = peer
        self.upstream = None if backend.cmd else backend.provider or urlsplit(backend.url).netloc.rpartition("@")[2]
        self.ended: str | None = None

    @classmethod
    def prompts(cls, model_id: str, revision: str | None = None) -> dict[str, str]:
        """The prompts of the model the entry's hub backend runs, at its revision; none for a server."""
        from .. import registry

        spec = _specs.get(model_id)
        cls = registry.resolve(spec.hub, spec.task) if spec and spec.hub else None
        # An entry's hub model is never another entry (see _probe_hub), so neither are its prompts.
        return {} if cls in (None, ServerModel) else cls.prompts(spec.hub, spec.revision)

    async def _seen_ending(self, within: float = 0.2) -> None:
        """A request to the command's server broke off: give its process a moment to be seen ending (behind its
        watchdog, a few ms after the command), so the cache drops it now rather than at the next request."""
        process = getattr(self, "process", None)
        if process is not None and process.returncode is None:
            with contextlib.suppress(asyncio.TimeoutError):  # still running: a server that broke off one request
                await asyncio.wait_for(process.wait(), within)

    @property
    def alive(self) -> bool:
        if self.ended:
            return False
        process = getattr(self, "process", None)
        return process is None or process.returncode is None

    @classmethod
    def weights_source(cls, model_id: str) -> str | None:
        """The weights the entry's backend loads on this machine, as the model that runs a hub backend finds them (a
        trained classifier's folder), or the weights a started server's command names (``_named_weights``); None for
        a server elsewhere."""
        from .. import registry

        spec = _specs.get(model_id)
        if spec is None or not (spec.cmd or spec.hub or spec.engine):
            return None
        if spec.cmd or spec.engine:
            try:
                backend = filled(spec, _providers, _engines)
            except (KeyError, ValueError):
                return spec.upstream_model or model_id
            return _named_weights(backend.cmd)[0] or backend.upstream_model or model_id
        try:
            runs_it = registry.resolve(spec.hub, spec.task)
        except registry.UnsupportedModel:
            return spec.hub
        return spec.hub if runs_it is ServerModel else runs_it.weights_source(spec.hub)

    def find_revision(self) -> str | None:
        """The weights of the server this service starts, in the Hub cache: its upstream model's, or the snapshot the
        weight files its command names are in. None for a server elsewhere, or for files of their own."""
        if not self.server.cmd:
            return None
        source, commit = _named_weights(self.server.cmd)
        if source:
            return commit
        from ..hub import commit_of

        return commit_of(self._upstream)

    async def estimate_bytes(self) -> int | None:
        """A started server's size: the weight files its command names (a GGUF, an MLX folder), else its upstream
        model's safetensors on the Hub. None when neither tells: the cache then counts what loading took here, which
        a child process does not move, so such an entry wants ``memory_gb``."""
        if not self.server.cmd:
            return 0  # runs elsewhere; uses none of this machine's memory
        return await asyncio.to_thread(
            lambda: memory.command_weights(self.server.cmd) or memory.estimate_bytes(self._upstream)
        )

    # ------------------------------------------------------------ lifecycle
    async def load(self) -> None:
        backend, process = self.server, None
        if backend.cmd:
            process, base_url = (
                await processes.wake(self.model_id, backend) or await processes.spawn(self.model_id, backend)
            )
        else:
            base_url = backend.url
        # Set before the readiness wait, so a failed start still stops it (see unload()).
        self.process = process
        self.client = OpenAIClient(base_url, self._upstream, backend.extra, backend.request_timeout,
                                   auth=bearer(backend.provider))
        if backend.cmd:
            # A server elsewhere already answered its probe.
            await processes.wait_ready(self.model_id, self.client.http, backend, process)

    async def unload(self) -> None:
        client = getattr(self, "client", None)
        if client is not None:
            if self.server.on_evict == "unload" and self.is_loaded and not self.ended:
                await processes.unload_upstream(client.http, self.server.label(), self._upstream)
            await client.aclose()
        process = getattr(self, "process", None)
        if process is None:
            return
        # Only a server that started properly sleeps, and only for the entry it runs: one that failed to start is
        # stopped, and so is one whose entry changed or went since it loaded, which the next load would wake.
        asleep = (
            self.server.on_evict == "sleep" and self.is_loaded and self._as_loaded()
            and process.returncode is None and await processes.sleep(self.model_id, process, client.base_url)
        )
        if not asleep:
            await processes.stop(process)

    # -------------------------------------------------------------- predict
    async def predict(self, request: Any, on_text: Callable[[str], Any] | None = None) -> Any:
        import httpx

        try:
            if self.task == "embedding":
                result = await self.client.embed(request)
            elif self.task == "rerank":
                result = await self.client.rerank(request)
            elif self.task == "speech-to-text":
                result = await self.client.transcribe(request)
            elif self.task == "image-generation":
                result = await self.client.images(request)
            else:
                result = await self.client.chat(request, on_text)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # Nothing reached the server: it went away (Ollama quit, say). The cache drops this instance and the
            # manager retries the request once, which loads the entry again (and finds it gone, or back).
            self.ended = "gone"
            raise LoadAgain(f"{self.model_id}: {self.server.label()} stopped answering ({e})") from e
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:
            if self.ended or not self.is_loaded:
                # Another request found the server gone or the entry changed, and the cache dropped this instance, closing its
                # connections under this one (``ended`` is put back once it is unloaded): on, as that one went.
                raise LoadAgain(f"{self.model_id}: {self.server.label()} was dropped meanwhile") from e
            await self._seen_ending()
            raise
        except httpx.TimeoutException as e:
            # Connected, but no answer in time (a connect that timed out is the server gone, above): a try later may
            # get one.
            raise NoBackend(f"{self.model_id}: {self.server.label()} did not answer in time ({e})") from e
        except CannotServe as e:
            raise self._cannot_serve(e) from e
        except Busy as e:
            raise NoBackend(f"{self.model_id}: {self.server.label()} is busy ({e})", e.retry_after) from e
        # Another toolkit says which backend answered: ours goes on to it (none: a model of its own).
        hop = self.client.toolkit
        if hop is not None:
            self.peer = True
            self.backend = f"{self._first_hop} → {hop.get('backend') or 'in-process'}"
        return result

    def _cannot_serve(self, e: CannotServe) -> Exception:
        """The server answered 401, 403 or 404: most often it cannot serve the model at all (a key it does not take, a
        model it does not have), but it may be this request's own (a moderation 403, an image it cannot find). So
        nothing is ended, and one request cannot take the model from every client: this one is refused as NoBackend
        (503), naming what the server answered, which stops an eval run or a workflow's page rather than fail each
        row. Unless the entry was edited meanwhile: then the request goes to it as it is now (``LoadAgain``)."""
        said = f"{self.model_id}: {self.server.label()} cannot serve it ({e})"
        if not self._as_loaded():
            self.ended = "reconfigured"
            return LoadAgain(f"{said}; the entry has changed since")
        return NoBackend(said, RETRY_AFTER)

    def _as_loaded(self) -> bool:
        """Whether the entry, and its engine, are still as they were when it loaded."""
        return _specs.get(self.model_id) == self.spec and (
            not self.spec.engine or _engines.get(self.spec.engine) == self.engine
        )

    @property
    def _upstream(self) -> str:
        return self.server.upstream_model or self.model_id
