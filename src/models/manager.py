"""
Model manager for handling model loading, caching, and inference
"""

import asyncio
import logging
import time
import uuid
from pathlib import Path
from typing import Any
from collections.abc import Awaitable, Callable, Sequence

from pydantic import BaseModel as PydanticModel, ValidationError

from core.config import Config
from core.errors import Conflict, Forbidden, NotFound, Refused, ServiceError, Unavailable, describe
from core.priorities import HIGH
from . import device as devices, hub, memory, registry, contracts
from .base import BaseModel, NullMonitor, Resolved, TryNextBackend
from .cache import CapacityError, Entry, ModelCache
from .events import Call, ClientLeft, ModelState, RequestContext, RequestEvent, Sink, request_context

logger = logging.getLogger(__name__)

# Where an allowed model ID that no class claims is listed.
DEFAULT_TASK = "text-generation"
# The tasks ``embed`` and ``rerank`` run.
EMBEDDING = "embedding"
RERANK = "rerank"


class LoadFailed(Unavailable):
    """A model did not load (its weights out of reach, its server would not start): no request's fault, so a
    workflow's page, an eval run or an import stops and is tried again later, rather than fail each row in turn. Named
    by the load's error type only, as any error nobody expected is, unless DEBUG; the error itself is its cause, and
    its traceback is in the log."""


def _ms_since(started: float) -> float:
    return (time.perf_counter() - started) * 1000


def _parse_inputs(contract: contracts.TaskContract, requests: list[Any], batch: bool) -> list[Any]:
    """Each request validated into the task's input model; in a batch, an error names the input it is about."""
    if not batch:
        return [contract.parse_input(request) for request in requests]
    parsed = []
    for index, request in enumerate(requests):
        try:
            parsed.append(contract.parse_input(request))
        except ValueError as e:
            raise ValueError(f"inputs[{index}]: {e}") from e
    return parsed


def _with_defaults(
    contract: contracts.TaskContract, requests: list[Any], batch: bool, defaults: dict[str, Any]
) -> list[Any]:
    """Each request with ``defaults`` filled in where it leaves them out, then validated. A request to a model with
    defaults reaches here unchecked (the route cannot tell what they fill in), so what is still wrong is Refused,
    saying where and what, as the route's 422 would have."""
    parsed = []
    for index, request in enumerate(requests):
        if isinstance(request, PydanticModel):
            request = request.model_dump(exclude_unset=True)
        if isinstance(request, dict):
            # A field sent as null is left out too: the OpenAI routes send every field they take.
            request = {**defaults, **{k: v for k, v in request.items() if v is not None or k not in defaults}}
        try:
            parsed.append(contract.parse_input(request))
        except ValidationError as e:
            said = "; ".join(f"{'.'.join(map(str, error['loc'])) or 'input'}: "
                             f"{error['msg'].removeprefix('Value error, ')}" for error in e.errors())
            raise Refused(f"inputs[{index}]: {said}" if batch else said) from None
    return parsed


def _runs_as(model_id: str, task: str) -> str:
    """``registry.runs_as``, for a look at what is loaded: a name that cannot load stands for itself, which nothing
    holds, rather than failing a listing."""
    try:
        return registry.runs_as(model_id, task)
    except (registry.UnsupportedModel, Unavailable):
        return model_id


def _total(results: list[Any], name: str) -> int | None:
    """The sum of the ``name`` counts over ``results``; None when none of them has one."""
    counts = [count for count in (getattr(result, name, None) for result in results) if count is not None]
    return sum(counts) if counts else None


class ModelManager:
    """Manages model loading, caching, and inference.

    Concurrency model: a model loads at most once, and only one model loads
    at a time (see models/cache.py). Each loaded model runs up to its
    ``max_concurrency`` requests at once (1 for in-process models, the
    sane default for a single accelerator; more for model servers, which
    batch), and is never evicted while a request is using it. Different
    models run concurrently because the blocking torch work happens in
    worker threads.

    Every request becomes one RequestEvent for each of ``sinks`` (see
    models/events.py); every load, eviction and unload is reported to
    ``monitor`` (monitoring.Metrics). By default nothing is kept.
    """

    def __init__(
        self,
        max_memory_gb: float = 8.0,
        device: str = "auto",
        monitor: Any = None,
        wait_timeout: float = 120.0,
        sinks: Sequence[Sink] = (),
        batch_wait_s: float = 0.0,
        allowed: Callable[[str], bool] | None = None,
        keep_s: float = 0.0,
        turn_s: float = 0.0,
    ):
        self.monitor = monitor or NullMonitor()
        self.sinks = list(sinks)
        # Whether clients may use a model ID (the allow-list, api/deps.py); None allows any.
        self.allowed = allowed
        self.device = devices.resolve(device)
        self.cache = ModelCache(max_memory_gb, monitor=self.monitor, device=self.device,
                                wait_timeout=wait_timeout, batch_wait_s=batch_wait_s, keep_s=keep_s, turn_s=turn_s)
        # The weights (their sources) being deleted from the Hub cache now, which no load may read meanwhile.
        self._deleting: set[str] = set()
        logger.info("Using device: %s", self.device)

    @staticmethod
    def _create_model_key(model_id: str, task: str) -> str:
        """Create unique key for model caching"""
        return f"{model_id}:{task}"

    def _key(self, model_id: str, task: str) -> str:
        """The cache's key for ``model_id``: the model's that runs it, so each name of a model finds the one loaded."""
        return self._create_model_key(_runs_as(model_id, task), task)

    async def _resolve(self, model_id: str, task: str, options: dict[str, Any]) -> Resolved:
        """What runs ``model_id`` for ``task`` and the memory it will need (``BaseModel.resolve``): UnsupportedModel (a
        ValueError) if no class serves the pair, NoBackend (503) for a model server entry whose backend cannot serve it
        now."""
        model_class = registry.resolve(model_id, task)
        return await model_class.resolve(model_id, task, self.device, options)

    async def _checkout(self, model_id: str, task: str, priority: int = HIGH, **options) -> tuple[Entry, bool]:
        """(entry, whether it was loaded now); the caller checks it back in. ``model_id``: the one that runs
        (``registry.runs_as``). ``priority``: models/events.py."""
        model_key = self._create_model_key(model_id, task)

        async def create() -> Resolved:
            if self._weights_source(model_id, task) in self._deleting:
                raise Conflict(f"{model_id}'s weights are being deleted: load it again once they are")
            resolved = await self._resolve(model_id, task, options)
            logger.info("Loading %s for %s with %s", model_id, task, type(resolved.model).__name__)
            return resolved

        def loaded(model: BaseModel, seconds: float) -> None:
            self.monitor.record_event(
                kind="load", model_key=model_key, duration_ms=seconds * 1000, detail=type(model).__name__
            )

        # A failed load is raised as LoadFailed, unless it is a refusal saying what is wrong.
        started = time.perf_counter()
        try:
            return await self.cache.checkout(model_key, create, on_load=loaded, priority=priority)
        except (registry.UnsupportedModel, CapacityError):
            # Nothing was loaded.
            raise
        except Exception as e:
            self.monitor.record_event(
                kind="load_failed", model_key=model_key, duration_ms=_ms_since(started), detail=type(e).__name__
            )
            if isinstance(e, (ServiceError, ValueError)):
                raise
            logger.exception("Loading %s for %s failed", model_id, task)
            raise LoadFailed(describe(e, f"{model_id} could not be loaded for {task}", Config.DEBUG)) from e

    def check_allowed(self, model_id: str) -> None:
        """Forbidden (403) unless ``allowed`` lets clients use ``model_id``. Every load, run and estimate asked for
        from outside checks it here, so no route needs to; preloading (the operator's own list) does not."""
        if self.allowed is not None and not self.allowed(model_id):
            raise Forbidden("model_id is not allowed: not in ALLOWED_MODELS, or not one of this key's models")

    async def load_model(self, model_id: str, task: str, pin: bool = False, **options) -> BaseModel:
        """Load a model with caching. ``options`` (torch_dtype, max_memory) reach the model.

        ``pin`` keeps it loaded until it is unloaded explicitly.
        """
        self.check_allowed(model_id)
        return await self._load(model_id, task, pin, **options)

    async def _load(self, model_id: str, task: str, pin: bool = False, **options) -> BaseModel:
        runs_as = registry.runs_as(model_id, task)
        entry, _ = await self._checkout(runs_as, task, **options)
        if pin and not entry.pinned:
            self.cache.set_pinned(self._create_model_key(runs_as, task), True)
        await self.cache.checkin(entry)
        return entry.model

    def set_pinned(self, model_id: str, task: str, pinned: bool) -> None:
        """Pin (never evict) or unpin a loaded model, and so every name of it. NotFound if it is not loaded."""
        try:
            self.cache.set_pinned(self._key(model_id, task), pinned)
        except KeyError:
            raise NotFound(f"Model {self._create_model_key(model_id, task)} not found in cache") from None

    def parse_model_spec(self, spec: str) -> tuple[str, str]:
        """``"model_id:task"`` or ``"model_id"`` (the task a model file claims it for, else text-generation)."""
        model_id, sep, task = spec.rpartition(":")
        if sep and task in registry.known_tasks():
            return model_id, task
        return spec, (registry.claimed_tasks(spec) or [DEFAULT_TASK])[0]

    async def preload(self, specs: list[str], pinned: list[str] = ()) -> None:
        """Load ``specs`` and ``pinned`` (which stay loaded) one by one at startup; a failure is logged, not raised."""
        wanted = [(s, False) for s in specs] + [(s, True) for s in pinned]
        for spec, pin in wanted:
            model_id, task = self.parse_model_spec(spec)
            try:
                await self._load(model_id, task, pin=pin)
                logger.info("Preloaded %s for %s%s", model_id, task, " (pinned)" if pin else "")
            except Exception as e:  # a refusal says why; a load that failed (LoadFailed) logged its traceback
                logger.warning("Could not preload %s for %s: %s", model_id, task, e)

    async def run_inference(
        self, model_id: str, task: str, request: Any, on_text: Callable[[str], Any] | None = None
    ) -> dict[str, Any]:
        """Run inference on a model, loading it first if needed.

        ``request`` is the task's input model or a dict it validates; the
        result is the task's output model (see models/contracts.py).
        """
        async def one(model: BaseModel, requests: list[Any]) -> list[Any]:
            return [await model.run(requests[0], on_text)]

        # A request not streamed may share a forward pass with others arriving now (models/batching.py).
        results, trace_ids, info = await self._serve(model_id, task, [request], one, batch=False, grouped=on_text is None)
        # The trace of this request (GET /admin/traces/{id}), when tracing is on.
        return {"result": results[0], **info, "trace_id": trace_ids[0]}

    def _bulk(self, model_id: str, task: str) -> int:
        """How many texts each request of a bulk embed carries: a batch for a model that batches, so a request someone
        waits on is at most one batch behind it; else as many as the task takes (a model server's, one HTTP call
        each)."""
        entry = self.cache.entries.get(self._key(model_id, task))
        return (entry.line.batch_size if entry is not None else None) or Config.MAX_EMBEDDING_INPUTS

    async def embed(self, model_id: str, texts: list[str]) -> tuple[list[list[float]], int]:
        """The texts' vectors by ``model_id`` (the embedding task), in requests of a batch of texts each (``_bulk``),
        and the tokens they took: what a /db vector field with a model embeds with (api/app.py hands this to the table
        store)."""
        vectors: list[list[float]] = []
        tokens = start = 0
        while start < len(texts):
            size = self._bulk(model_id, EMBEDDING)
            output = await self.run_inference(model_id, EMBEDDING, {"texts": texts[start:start + size]})
            vectors.extend(output["result"].embeddings)
            tokens += output["result"].tokens
            start += size
        return vectors, tokens

    async def rerank(self, model_id: str, query: str, documents: list[str]) -> tuple[list[float], int]:
        """Each document's relevance to ``query`` by the rerank model ``model_id``, in the documents' order, in requests
        of as many documents as the task takes (MAX_EMBEDDING_INPUTS; a reranker's scores are comparable across
        requests), and the tokens they took: what a /db search with a reranker reads its candidates with (api/app.py
        hands this to the table store). A search someone waits on, so not cut into batches as a bulk embed is."""
        scores: list[float] = []
        tokens = 0
        for start in range(0, len(documents), Config.MAX_EMBEDDING_INPUTS):
            part = documents[start:start + Config.MAX_EMBEDDING_INPUTS]
            # Every document scored, whatever top_n the model's defaults give.
            request = {"query": query, "documents": part, "top_n": len(part)}
            output = (await self.run_inference(model_id, RERANK, request))["result"]
            by_index = {r.index: r.score for r in output.results}
            if set(by_index) != set(range(len(part))):
                raise contracts.ContractViolation(f"{model_id} scored {len(by_index)} of the {len(part)} documents it "
                                                  "was given, without top_n: it must score each")
            scores.extend(by_index[i] for i in range(len(part)))
            tokens += output.tokens
        return scores, tokens

    async def prompts(self, model_id: str) -> dict[str, str]:
        """``model_id``'s own prompts for embedding, by name (``BaseModel.prompts``): what a /db vector field made
        without its prompts takes (api/app.py hands this to the table store, which embeds with the model first, so
        ALLOWED_MODELS has been checked). In a thread: it may fetch a file from the Hub."""
        return await asyncio.to_thread(lambda: registry.prompts(registry.runs_as(model_id, EMBEDDING)))

    async def run_batch(self, model_id: str, task: str, requests: list[Any]) -> dict[str, Any]:
        """Run several requests on a model at once, loading it first if needed.

        They hold one of the model's slots together. A model with
        predict_batch() answers them in one call (several to a forward pass);
        others answer them one by one. Results come back in request order.
        """
        if not requests:
            raise ValueError("Give at least one input")

        async def together(model: BaseModel, parsed: list[Any]) -> list[Any]:
            return await model.run_batch(parsed)

        results, trace_ids, info = await self._serve(model_id, task, list(requests), together, batch=True)
        return {"results": results, **info, "trace_ids": trace_ids}

    async def _serve(
        self, model_id: str, task: str, requests: list[Any],
        call: Callable[[BaseModel, list[Any]], Awaitable[list[Any]]], batch: bool, grouped: bool = False,
    ) -> tuple[list[Any], list[str], dict[str, Any]]:
        """Validate ``requests``, check the model out, run ``call(model, requests)`` on its line (``Line.run``), check
        it back in, and report it.

        The call is one RequestEvent; each input in it has its own trace id,
        so a trace is always one input with its output. Returns the results,
        their trace IDs, and the response fields both routes share. With
        ``grouped``, the one request goes through the model's batcher when it
        has one, sharing a slot and a forward pass with others arriving now.
        """
        # Before anything is recorded: a model outside the allow-list is no request of this model's, nor is a task it
        # does not serve (UnsupportedModel, a 400), so a task a client makes up leaves no count behind (/metrics). A
        # made-up model ID of a task a family serves still does with ALLOWED_MODELS empty, which the settings warn of.
        self.check_allowed(model_id)
        # The name asked for stays on the request (its allow-list, event and trace); the model it names runs it.
        runs_as, defaults = registry.request(model_id, task)
        # What a name for a model run here says answered it, as its own model server entry's hub backend would.
        named = f"in-process: {runs_as}" if runs_as != model_id else None
        model_key = self._create_model_key(runs_as, task)
        start_time = time.time()
        started = time.perf_counter()
        trace_ids = [uuid.uuid4().hex for _ in requests]
        # None set: work nobody tagged, low and not traced (models/events.py).
        context = request_context.get() or RequestContext()
        if trace_ids and context.trace_id is None and not context.skip:
            context.trace_id = trace_ids[0]
        cold = False
        backend = revision = None
        try:
            # Reject a bad request before it loads (or evicts) anything.
            contract = contracts.get(task)
            if contract is not None:
                requests = (_with_defaults(contract, requests, batch, defaults) if defaults
                            else _parse_inputs(contract, requests, batch))
            for attempt in (1, 2):
                entry, loaded = await self._checkout(runs_as, task, priority=context.priority)
                cold = cold or loaded
                backend, revision = entry.model.backend or named, entry.model.revision
                try:
                    # Overloaded (503) if it would wait for the model longer than MODEL_WAIT_TIMEOUT.
                    results = await entry.line.run(requests, call, context.priority, grouped)
                    break
                except TryNextBackend as e:
                    # Its server went away before the request reached it, or its entry changed meanwhile: once more,
                    # on an instance loaded anew. Twice is the service's, not this request's (503).
                    if attempt == 2:
                        raise CapacityError(str(e)) from e
                    logger.warning("%s; trying again", e)
                finally:
                    await self.cache.checkin(entry)
                    if not entry.model.alive:
                        # Its server died or went away: drop it, so the next request starts a new one.
                        await self.cache.discard(model_key, entry, entry.model.ended or "crashed")
            # A model server on another toolkit has heard by now where that one went on to.
            backend = entry.model.backend or named
        except (Exception, asyncio.CancelledError) as e:
            # A request the client got wrong (a ValueError: a bad input, an unknown model) is theirs, and so is one
            # its caller stopped waiting for (a client that left, a task cancelled); a full cache (errors.Unavailable)
            # or anything else is ours.
            self._report(RequestEvent(
                model_id=model_id, task=task,
                status="client_error" if isinstance(e, (ValueError, asyncio.CancelledError, ClientLeft)) else "error",
                duration_ms=_ms_since(started), cold=cold, calls=[Call(t, r) for t, r in zip(trace_ids, requests)],
                backend=backend, error=type(e).__name__, error_message=f"{type(e).__name__}: {str(e)[:500]}",
                context=context,
            ))
            raise
        self._report(RequestEvent(
            model_id=model_id, task=task, status="ok", duration_ms=_ms_since(started), cold=cold,
            calls=[Call(t, r, out) for t, r, out in zip(trace_ids, requests, results)], backend=backend,
            prompt_tokens=_total(results, "prompt_tokens"), completion_tokens=_total(results, "completion_tokens"),
            context=context, items=sum(max(1, entry.model.items_in(r)) for r in requests),
        ))
        return results, trace_ids, {
            "model_used": model_key,
            "processing_time": time.time() - start_time,
            # True when this request had to load the model first.
            "cold_start": cold,
            # Which backend of a model server answered; None for other models.
            "backend": backend,
            # The Hub commit of the weights that answered; None when they are not from the Hub cache.
            "revision": revision,
        }

    def _report(self, event: RequestEvent) -> None:
        """Hand ``event`` to every sink; one that fails is logged, and neither the request nor the others notice."""
        for sink in self.sinks:
            try:
                sink(event)
            except Exception:
                logger.exception("A request sink failed: %r", sink)

    async def unload_model(self, model_id: str, task: str) -> None:
        """Unload a model, and so every name of it."""
        model_key = self._key(model_id, task)
        try:
            await self.cache.remove_model(model_key)
        except KeyError:
            raise NotFound(f"Model {model_key} not found in cache") from None

    def model_state(self, model_id: str, task: str) -> ModelState:
        """"loaded", "loading" or "unloaded"."""
        return self.cache.state(self._key(model_id, task))

    def parallelism(self, model_id: str, task: str) -> int | None:
        """How many requests the model gets through best at once: a full batch for one that answers several in one
        pass, else as many as it runs at once (its slots); None while it is not loaded."""
        entry = self.cache.entries.get(self._key(model_id, task))
        if entry is None:
            return None
        return entry.line.batch_size or entry.line.max_concurrency

    def width(self, model_id: str, task: str) -> Width:
        """A gate for one caller's many requests to the model: one at a time until the model is loaded, then
        ``parallelism`` at once (``Width``)."""
        return Width(self, model_id, task)

    def is_loaded(self, model_id: str) -> bool:
        """Whether ``model_id`` is loaded for any task (the task runner starts work on loaded models first)."""
        return any(info.model_id == _runs_as(model_id, info.task) for info in self.cache.model_info.values())

    def get_cache_status(self) -> dict[str, Any]:
        """The cache's figures, and each loaded model's other names (model server entries that are names for it)."""
        status = self.cache.get_cache_stats()
        names = registry.names()
        for key, details in status["model_details"].items():
            details["names"] = [name for name in names.get(details["model_id"], ())
                                if self._key(name, details["task"]) == key]
        return status

    async def set_limits(self, max_memory_gb: float) -> list[str]:
        """Change MAX_MEMORY_GB live; returns the model keys evicted to meet it."""
        return await self.cache.set_limits(max_memory_gb)

    async def clear_all_models(self) -> None:
        """Clear all models from cache"""
        await self.cache.clear_cache()

    def get_available_models(self, allowed_models: list[str] | None = None) -> dict[str, list[str]]:
        """Registered model IDs by task.

        With ``allowed_models``, only those are listed, and those the operator
        chose here, which clients may use whatever the list says (a model
        server's entry, a model a job trained); including allowed IDs no class
        lists (filed under the task a class claims them for by pattern, else
        text-generation). It reads the jobs' folders, so it blocks.
        """
        models_by_task = registry.catalog()
        if allowed_models:
            listed = {m for ids in models_by_task.values() for m in ids}
            for task in models_by_task:
                models_by_task[task] = [m for m in models_by_task[task]
                                        if m in allowed_models or registry.operator_chose(m)]
            for model_id in allowed_models:
                if model_id not in listed:
                    task = (registry.claimed_tasks(model_id) or [DEFAULT_TASK])[0]
                    models_by_task.setdefault(task, []).append(model_id)
        return models_by_task

    async def get_catalog(self, allowed_models: list[str] | None = None) -> list[dict[str, Any]]:
        """Every task with its models, as the model browser shows them (GET /models/catalog).

        The models are the listed ones (see ``get_available_models``) with
        their cards, then, without ``allowed_models``, loaded models nobody
        lists. ``any_id`` says whether the task takes IDs beyond those (a
        fallback class serves any Hub ID); ``patterns`` are the ID patterns
        its classes claim. The tasks come in the order they were defined, each
        with its category and label. Nothing here downloads or reaches the network.
        """
        on_disk = await asyncio.to_thread(memory.cached_weights)
        by_task = await asyncio.to_thread(self.get_available_models, allowed_models)
        if not allowed_models:
            for info in self.cache.model_info.values():
                listed = by_task.setdefault(info.task, [])
                if info.model_id not in listed:
                    listed.append(info.model_id)
        cards = await asyncio.to_thread(registry.cards)
        defined = contracts.defined()
        return [
            {
                "task": task,
                "description": defined[task].description if task in defined else "",
                **contracts.place(task),
                "any_id": not allowed_models and registry.accepts_any_id(task),
                "patterns": [] if allowed_models else registry.patterns(task),
                "models": [
                    self._catalog_model(model_id, task, cards.get(task, {}).get(model_id), on_disk)
                    for model_id in by_task[task]
                ],
            }
            for task in contracts.ordered(by_task)
        ]

    @staticmethod
    def _entry(model_id: str, task: str) -> registry.Entry | None:
        try:
            return registry.entry_for(model_id, task)
        except registry.UnsupportedModel:
            return None

    @classmethod
    def _weights_source(cls, model_id: str, task: str) -> str | None:
        """The Hub ID or local folder ``model_id`` loads its files from for ``task`` (``BaseModel.weights_source``), the
        model's it is a name for."""
        model_id = _runs_as(model_id, task)
        entry = cls._entry(model_id, task)
        return entry.cls.weights_source(model_id) if entry is not None else model_id

    async def delete_weights(self, model_id: str, task: str) -> int:
        """Delete from the Hub cache the weights ``model_id`` loads for ``task``: the bytes freed. NotFound when the
        cache holds none, Refused when they are a folder of their own (a trained model's, a path), Conflict while a
        model reading them is loaded or loading."""
        source = self._weights_source(model_id, task)
        if not source:
            raise NotFound(f"{model_id} loads no weights on this machine")
        if Path(source).is_dir():  # noqa: ASYNC240 (one stat, on an admin's delete)
            raise Refused(f"{model_id}'s weights are the folder {source}, not the Hub cache's: delete them there")
        if source in self._deleting:
            raise Conflict(f"{source}'s weights are being deleted already")
        # Marked before the check, so a load that starts while the files go is refused (create in _checkout).
        self._deleting.add(source)
        try:
            held = [key.rsplit(":", 1) for key in self.cache.held()]
            if any(self._weights_source(m, t) == source for m, t in held):
                raise Conflict(f"A model reading {source}'s weights is loaded or loading: unload it first")
            freed = await asyncio.to_thread(hub.delete_repo, source)
        finally:
            self._deleting.discard(source)
        if freed is None:
            raise NotFound(f"{source}'s weights are not in the Hub cache")
        logger.info("Deleted %s's weights from the Hub cache (%.2f GB)", source, freed / memory.GB)
        return freed

    def _catalog_model(
        self, model_id: str, task: str, card: registry.ModelCard | None, on_disk: dict[str, int]
    ) -> dict[str, Any]:
        entry = self._entry(model_id, task)
        source = self._weights_source(model_id, task)
        cached = on_disk.get(source, 0) if source else 0
        disk = cached or (memory.local_weights(source) if source else 0)
        return {
            "id": model_id,
            "description": card.description if card else "",
            "tags": list(card.tags) if card else [],
            "served_by": entry.cls.__name__ if entry else None,
            "kind": entry.cls.kind if entry else None,
            "generic": bool(entry and entry.fallback),
            "status": self.model_state(model_id, task),
            "on_disk_gb": disk / memory.GB if disk else None,
            "in_hub_cache": bool(cached),
        }

    async def plan_load(self, model_id: str, task: str, **options) -> dict[str, Any]:
        """The memory loading ``model_id`` would take and what the cache would do for it now.

        Nothing is loaded or evicted. The estimate may read safetensors
        headers from the Hub. UnsupportedModel if no class serves the pair.
        """
        self.check_allowed(model_id)
        # A model server entry probes its backend here, to size it.
        runs_as = registry.runs_as(model_id, task)
        resolved = await self._resolve(runs_as, task, options)
        need, device = resolved.estimate, resolved.model.memory_device
        plan = self.cache.plan(self._create_model_key(runs_as, task), need or 0, device)
        free, pool = devices.free_bytes(device), devices.pool(device)
        return {
            "model_id": model_id,
            "task": task,
            "estimate_gb": None if need is None else need / memory.GB,
            **plan,
            # The figures of the memory it would take.
            "memory_used_gb": self.cache.used(pool) / memory.GB,
            "max_memory_gb": self.cache.max_memory_gb,
            "free_memory_gb": None if free is None else free / memory.GB,
            "loaded_models": sum(e.pool == pool for e in self.cache.entries.values()),
        }

    def get_available_model_types(self) -> list[dict[str, Any]]:
        """Every registered model class with the IDs and patterns it serves"""
        return registry.describe()


class Width:
    """How many of one caller's requests go to a model at once, for a caller with many (an eval run's page):
    ``async with width:`` around each. While the model is not loaded, one: the first answer loads it, and the rest
    do not queue up on the load. Then as many as the model gets through best (``ModelManager.parallelism``): a full
    batch for one that batches, else as many as it runs at once. So the batcher forms full batches, and a request
    someone waits on finds at most that many of the caller's ahead of it."""

    def __init__(self, manager: ModelManager, model_id: str, task: str):
        self._manager, self._model_id, self._task = manager, model_id, task
        width = manager.parallelism(model_id, task)
        self._gate = asyncio.Semaphore(width or 1)
        self._widened = width is not None

    async def __aenter__(self) -> None:
        await self._gate.acquire()

    async def __aexit__(self, *_: Any) -> None:
        self._gate.release()
        if not self._widened:
            width = self._manager.parallelism(self._model_id, self._task)
            if width is not None:
                self._widened = True
                for _ in range(width - 1):
                    self._gate.release()
