"""
Resolving a model server entry when it loads: its backends probed and the
first that can serve it chosen (see the package's docstring), and the model
that runs there handed to the cache: a ServerModel, which talks to an
OpenAI-compatible server, or for a hub backend the in-process model itself.
probe() for the /admin page.
"""

import asyncio
import contextlib
import logging
import shutil
import time
from dataclasses import asdict, dataclass
from typing import Any
from collections.abc import Callable
from urllib.parse import urlsplit

from .. import memory
from ..base import BaseModel, Resolved, TryNextBackend
from ..cache import CapacityError
from . import processes
from .entries import Backend, ServerSpec, provider_key, with_provider, without_credentials
from .openai_client import CannotServe, OpenAIClient, bearer
from .processes import _sleeping
from .registry import _failed, _providers, _specs

logger = logging.getLogger(__name__)

# Seconds a url backend has to answer when probed: a hosted service's model list is long and comes over the internet.
PROBE_TIMEOUT = 5.0
# Seconds a backend that failed to start, or refused the model (a 401, 403 or 404), is skipped for.
FAILED_COOLDOWN = 60.0


class NoBackend(CapacityError):
    """None of a model's backends can serve it now (routes answer 503 with the reasons)."""


# ------------------------------------------------------------------ probing
@dataclass
class Probe:
    """What probing found for one backend. ``state``: "ok", "unlisted" (answers without listing the
    model; used only when nothing else can serve it) or "unavailable"."""

    index: int
    label: str
    kind: str
    state: str
    detail: str
    # The server is another toolkit (its model list says so)
    peer: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def _cooling(model_id: str, index: int) -> tuple[float, str] | None:
    """(seconds since this backend failed, why) while it is still skipped; else None."""
    failed = _failed.get((model_id, index))
    if failed is None:
        return None
    ago = time.monotonic() - failed[0]
    return (ago, failed[1]) if ago < FAILED_COOLDOWN else None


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


def _probe_cmd(spec: ServerSpec, backend: Backend, probe: Probe) -> Probe:
    if spec.model_id in _sleeping:
        probe.state, probe.detail = "ok", "asleep; wakes in seconds"
        return probe
    found = shutil.which(backend.cmd[0])
    if found is None:
        probe.detail = f"{backend.cmd[0]} is not installed (not found on PATH)"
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


async def _probe(spec: ServerSpec, index: int) -> Probe:
    configured_backend = spec.backends[index]
    probe = Probe(index, configured_backend.label(), configured_backend.kind, "unavailable", "")
    try:
        backend = with_provider(configured_backend, _providers)
    except KeyError:
        probe.detail = f"no provider named {configured_backend.provider!r}"
        return probe
    cooling = _cooling(spec.model_id, index)
    if cooling is not None:
        ago, why = cooling
        probe.detail = f"failed {ago:.0f} s ago ({why}); skipped for {FAILED_COOLDOWN - ago:.0f} s more"
        return probe
    if backend.cmd:
        return _probe_cmd(spec, backend, probe)
    if backend.hub:
        return _probe_hub(spec, backend, probe)
    return await _probe_url(backend, backend.upstream_model or spec.model_id, probe)


async def probe(spec: ServerSpec) -> tuple[list[Probe], int | None]:
    """Every backend's probe, and the index of the one a load would use now (None: none can serve it)."""
    probes = list(await asyncio.gather(*(_probe(spec, i) for i in range(len(spec.backends)))))
    for state in ("ok", "unlisted"):
        chosen = next((p.index for p in probes if p.state == state), None)
        if chosen is not None:
            return probes, chosen
    return probes, None


# ------------------------------------------------------------------ resolve
@dataclass(kw_only=True)
class Chosen(Resolved):
    """A model server entry resolved to its backend at ``index`` (``ServerModel.resolve``): the model is the one that
    runs there, the in-process model itself for a hub backend."""

    spec: ServerSpec
    index: int

    async def start(self) -> None:
        """Load the model. A backend that fails to start, while another may still serve the entry, is skipped for
        FAILED_COOLDOWN seconds and the load moves on (``TryNextBackend``: the manager resolves the entry again)."""
        try:
            await self.model.start()
        except Exception as e:
            if not _another(self.spec, self.index):
                raise
            _failed[(self.model_id, self.index)] = (time.monotonic(), str(e)[:300])
            label = self.spec.backends[self.index].label()
            raise TryNextBackend(f"{self.model_id}: {label} failed ({e}); trying the next backend") from e
        logger.info("%s is served by %s", self.model_id, self.model.backend)


def _another(spec: ServerSpec, index: int) -> bool:
    """Whether a backend of ``spec`` other than ``index`` is not being skipped."""
    return any(i != index and _cooling(spec.model_id, i) is None for i in range(len(spec.backends)))


# -------------------------------------------------------------------- model
class ServerModel(BaseModel):
    """A model answered by an OpenAI-compatible server, the backend of its entry that ``resolve`` chose."""

    kind = "server"

    @classmethod
    def operator_chose(cls, model_id: str) -> bool:
        return model_id in _specs

    @classmethod
    async def resolve(cls, model_id: str, task: str, device: str, options: dict[str, Any]) -> Resolved:
        """The first of the entry's backends that can serve it now (see the package's docstring), what runs it there
        and its size: a ServerModel for a server, the in-process model itself for a hub backend. NoBackend when
        none can."""
        spec = _specs[model_id]
        probes, index = await probe(spec)
        if index is None:
            reasons = "; ".join(f"{p.label}: {p.detail}" for p in probes)
            # Retry-After: when the first backend skipped is tried again, if one is.
            skips = [FAILED_COOLDOWN - c[0] for i in range(len(spec.backends)) if (c := _cooling(model_id, i))]
            raise NoBackend(f"{model_id}: no backend can serve it now ({reasons})",
                            min(skips, default=FAILED_COOLDOWN / 2))
        for p in probes[:index]:
            logger.info("%s: skipping %s (%s)", model_id, p.label, p.detail)
        backend = with_provider(spec.backends[index], _providers)
        label = f"{backend.label()}: {backend.hub or backend.upstream_model or model_id}"
        model: BaseModel
        if backend.hub:
            from .. import registry

            options = {**options, **backend.load_settings()}
            model = registry.resolve(backend.hub, task)(backend.hub, task, device, options)
            model.backend = label
        else:
            if probes[index].state == "unlisted":
                logger.warning("%s: %s %s; using it, as no other backend can serve it",
                               model_id, probes[index].label, probes[index].detail)
            model = cls(model_id, task, device, options, backend=backend, spec=spec, index=index, label=label,
                        peer=probes[index].peer)
        estimate = int(backend.memory_gb * memory.GB) if backend.memory_gb else await model.estimate_bytes()
        return Chosen(model, model_id, estimate, spec=spec, index=index)

    def __init__(self, model_id: str, task: str, device: str, options: dict[str, Any], *, backend: Backend,
                 spec: ServerSpec, index: int, label: str, peer: bool):
        super().__init__(model_id, task, device, options)
        # The backend's settings, the provider's filled in, and the entry it is backend ``index`` of.
        self.server, self.spec, self.index = backend, spec, index
        self.max_concurrency = backend.max_concurrency
        self.backend = self._first_hop = label
        self.peer = peer
        self.upstream = None if backend.cmd else backend.provider or urlsplit(backend.url).netloc.rpartition("@")[2]
        self.ended: str | None = None

    @classmethod
    def prompts(cls, model_id: str, revision: str | None = None) -> dict[str, str]:
        """The prompts of the model the entry's first hub backend runs, at its revision; none without one."""
        from .. import registry

        spec = _specs.get(model_id)
        backend = next((b for b in spec.backends if b.hub), None) if spec else None
        cls = registry.resolve(backend.hub, spec.task) if backend else None
        # An entry's hub model is never another entry (see _probe_hub), so neither are its prompts.
        return {} if cls in (None, ServerModel) else cls.prompts(backend.hub, backend.revision)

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
        """The weights of the first backend that loads files on this machine, as the model that runs a hub backend
        finds them (a trained classifier's folder); None if all run elsewhere."""
        from .. import registry

        spec = _specs.get(model_id)
        for backend in spec.backends if spec else ():
            if backend.cmd:
                return backend.upstream_model or model_id
            if backend.hub:
                try:
                    runs_it = registry.resolve(backend.hub, spec.task)
                except registry.UnsupportedModel:
                    return backend.hub
                return backend.hub if runs_it is ServerModel else runs_it.weights_source(backend.hub)
        return None

    def find_revision(self) -> str | None:
        """The weights of the server this service starts, in the Hub cache; none for a server elsewhere."""
        if not self.server.cmd:
            return None
        from ..hub import commit_of

        return commit_of(self._upstream)

    async def estimate_bytes(self) -> int | None:
        if not self.server.cmd:
            return 0  # runs elsewhere; uses none of this machine's memory
        return await asyncio.to_thread(memory.estimate_bytes, self._upstream)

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
        # Only a server that started properly sleeps; one that failed to start is stopped.
        asleep = (
            self.server.on_evict == "sleep" and self.is_loaded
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
            else:
                result = await self.client.chat(request, on_text)
        except (httpx.ConnectError, httpx.ConnectTimeout) as e:
            # Nothing reached the server: it went away (Ollama quit, say). The cache drops this
            # instance and the manager retries the request once, on the backend chosen next.
            self.ended = "gone"
            raise TryNextBackend(f"{self.model_id}: {self.server.label()} stopped answering ({e})") from e
        except (httpx.RemoteProtocolError, httpx.ReadError) as e:
            if self.ended or not self.is_loaded:
                # Another request found the server gone or refusing, and the cache dropped this instance, closing its
                # connections under this one (``ended`` is put back once it is unloaded): on, as that one went.
                raise TryNextBackend(f"{self.model_id}: {self.server.label()} was dropped meanwhile") from e
            await self._seen_ending()
            raise
        except CannotServe as e:
            raise self._cannot_serve(e) from e
        # Another toolkit says which of its backends answered: ours goes on to it (none: a model of its own).
        hop = self.client.toolkit
        if hop is not None:
            self.peer = True
            self.backend = f"{self._first_hop} → {hop.get('backend') or 'in-process'}"
        return result

    def _cannot_serve(self, e: CannotServe) -> Exception:
        """The server answered 401, 403 or 404: most often it cannot serve the model at all (a key it does not take, a
        model it does not have), but it may be this request's own (a moderation 403, an image it cannot find). With
        another backend free, this instance is dropped (the cache sees it gone), its backend skipped for
        FAILED_COOLDOWN seconds and the request tried on the next (``TryNextBackend``). With none, nothing is ended,
        so one request cannot take the model from every client: this one is refused as NoBackend (503), which stops
        an eval run or a workflow's page rather than fail each row."""
        said = f"{self.model_id}: {self.server.label()} cannot serve it ({e})"
        if _specs.get(self.model_id) != self.spec:
            # The entry was edited meanwhile: the request goes to it as it is now, and nothing of it is marked.
            self.ended = "reconfigured"
            return TryNextBackend(f"{said}; the entry has changed since")
        if not _another(self.spec, self.index):
            return NoBackend(said, FAILED_COOLDOWN / 2)
        self.ended = "refused"
        _failed[(self.model_id, self.index)] = (time.monotonic(), str(e)[:300])
        return TryNextBackend(f"{said}; trying the next backend")

    @property
    def _upstream(self) -> str:
        return self.server.upstream_model or self.model_id
