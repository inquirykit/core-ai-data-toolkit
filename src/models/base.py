"""
BaseModel and the torch helpers model files share.

A model file subclasses BaseModel, writes ``load()`` and ``predict()`` as
plain blocking methods, and registers the class with ``@register`` (see
models/registry.py and models/README.md). Everything else (worker threads,
unloading, parameter filtering) is handled here. Which device a model runs
on, its memory and the turns work on an Apple GPU takes are models/device.py's.
"""

import asyncio
import contextlib
import contextvars
import functools
import inspect
import logging
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from collections.abc import Callable, Iterable

from core.background import through_cancels, to_its_end

from . import device as devices
from .contracts import ContractViolation, GeneratedText, get as task_contract

if TYPE_CHECKING:
    from .registry import ModelCard

logger = logging.getLogger(__name__)

_MISSING = object()


class TryNextBackend(RuntimeError):
    """The model's backend cannot serve it, but another may: a model server that failed to start, or one that
    went away before a request reached it. The manager drops the instance and tries again with a fresh one,
    which picks the next backend (see models/servers/model.py)."""


def dtype_name(requested: Any, device: str, half_on_mps: bool = False) -> Any:
    """The dtype ``requested`` names, without importing torch: ``None``/``"auto"`` picks float16 on CUDA, float16 on
    MPS when ``half_on_mps`` (MPS has patchy fp16 support, so only models that opt in) and float32 elsewhere; any
    other request is itself."""
    if requested is None or requested == "auto":
        return "float16" if devices.is_cuda(device) or (device == "mps" and half_on_mps) else "float32"
    return requested


def resolve_torch_dtype(requested: Any, device: str, half_on_mps: bool = False) -> Any:
    """Map a dtype name to a torch dtype: ``dtype_name``'s, looked up on the torch module (``"bfloat16"``)."""
    import torch

    requested = dtype_name(requested, device, half_on_mps)
    if isinstance(requested, str):
        dtype = getattr(torch, requested, None)
        if not isinstance(dtype, torch.dtype):
            raise ValueError(f"Unknown torch dtype: {requested}")
        return dtype
    return requested


def answer_questions(
    model: Any, tokenizer: Any, pairs: list[tuple[str, str]], max_length: int = 512
) -> list[dict[str, Any]]:
    """Extractive QA with a *ForQuestionAnswering model: every (question, context) pair in one forward pass.

    Runs the model directly rather than through ``pipeline("question-answering")``,
    which newer transformers releases no longer ship. Several pairs are padded
    to the longest; padding is masked out, so each pair gets the answer it
    would get alone.
    """
    import torch

    inputs = tokenizer(
        [question for question, _ in pairs],
        [context for _, context in pairs],
        max_length=max_length,
        truncation=True,
        padding=len(pairs) > 1,
        return_tensors="pt",
    ).to(model.device)

    with torch.no_grad():
        outputs = model(**inputs)
        start_scores = outputs.start_logits.float()
        end_scores = outputs.end_logits.float()
        mask = inputs.get("attention_mask")
        if mask is not None:
            start_scores = start_scores.masked_fill(mask == 0, float("-inf"))
            end_scores = end_scores.masked_fill(mask == 0, float("-inf"))
        start_probs = torch.softmax(start_scores, dim=1)
        end_probs = torch.softmax(end_scores, dim=1)

    answers = []
    for row in range(len(pairs)):
        start_idx = int(torch.argmax(start_scores[row]))
        end_idx = max(start_idx, int(torch.argmax(end_scores[row])))
        answer_tokens = inputs["input_ids"][row][start_idx:end_idx + 1]
        answers.append({
            "answer": tokenizer.decode(answer_tokens, skip_special_tokens=True),
            "confidence": (float(start_probs[row, start_idx]) + float(end_probs[row, end_idx])) / 2,
            "start_position": start_idx,
            "end_position": end_idx,
        })
    return answers


def length_batches(lengths: list[int], size: int, budget: int) -> list[list[int]]:
    """Indices into ``lengths`` grouped into forward passes: similar lengths together, shortest first.

    A pass holds at most ``size`` items, and at most ``budget`` once every item
    is padded to the pass's longest, so one long text neither pads a pass of
    short ones nor makes a huge one; an item over the budget goes alone.
    """
    batches: list[list[int]] = []
    for i in sorted(range(len(lengths)), key=lambda i: lengths[i]):
        batch = batches[-1] if batches else None
        # Sorted, so lengths[i] is the longest in the pass once added.
        if batch and len(batch) < size and (len(batch) + 1) * lengths[i] <= budget:
            batch.append(i)
        else:
            batches.append([i])
    return batches


def remote_code_allowed(model_id: str) -> bool:
    """Whether ``model_id``'s Hub repo may run its own Python here: TRUST_REMOTE_CODE is on and
    TRUST_REMOTE_CODE_MODELS lists it by name (a model file's pattern matching it is not enough)."""
    from core.config import Config

    return Config.TRUST_REMOTE_CODE and model_id in Config.TRUST_REMOTE_CODE_MODELS


def token_counts(features: dict[str, Any], n: int) -> list[int]:
    """Each of ``n`` inputs' tokens once truncated, from the attention mask of sentence-transformers' preprocess();
    0 each for a model without one (static embeddings)."""
    mask = features.get("attention_mask")
    return [int(c) for c in mask.sum(1).tolist()] if mask is not None else [0] * n


def to_device(features: dict[str, Any], device: Any) -> dict[str, Any]:
    """sentence-transformers' preprocess() output with its tensors moved to ``device``, as its batch_to_device() does.
    Written here so that predicting never imports sentence-transformers, which takes seconds: a model's load() has
    imported it already, but a test's stand-in for the model has not."""
    import torch

    return {key: value.to(device) if isinstance(value, torch.Tensor) else value for key, value in features.items()}


def text_streaming(tokenizer: Any, on_text: Callable[[str], Any] | None) -> dict[str, Any]:
    """generate() arguments that hand ``on_text`` each new piece of text as it is
    produced, and stop generating once it returns False. Empty without ``on_text``.

    ``on_text`` is called from the worker thread running generate().
    """
    if on_text is None:
        return {}
    import torch
    from transformers import StoppingCriteria, StoppingCriteriaList, TextStreamer

    class Streamer(TextStreamer):
        keep_going = True

        def on_finalized_text(self, text: str, stream_end: bool = False) -> None:
            if text and self.keep_going:
                self.keep_going = on_text(text) is not False

    class StopWhenAsked(StoppingCriteria):
        def __call__(self, input_ids, scores, **kwargs):
            return torch.full((input_ids.shape[0],), not streamer.keep_going, dtype=torch.bool, device=input_ids.device)

    streamer = Streamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    return {"streamer": streamer, "stopping_criteria": StoppingCriteriaList([StopWhenAsked()])}


def with_stop_strings(generate_kwargs: dict[str, Any], tokenizer: Any, stop: list[str] | None) -> dict[str, Any]:
    """``generate_kwargs`` (text_streaming()'s, say) plus a criterion that stops at any of ``stop``.

    The text may still end with the stop string itself; the route cuts it.
    Without ``stop`` the arguments are returned unchanged.
    """
    if not stop:
        return generate_kwargs
    from transformers import StoppingCriteriaList
    from transformers.generation import StopStringCriteria

    criteria = generate_kwargs.get("stopping_criteria")
    if criteria is None:
        criteria = generate_kwargs["stopping_criteria"] = StoppingCriteriaList()
    criteria.append(StopStringCriteria(tokenizer, list(stop)))
    return generate_kwargs


def fit_max_length(tokenizer: Any, model: Any) -> None:
    """Cap the tokenizer's length at the model's position embeddings: tokenizers sometimes report a larger
    (or sentinel) limit, and truncation relies on it."""
    positions = getattr(model.config, "max_position_embeddings", None)
    if positions:
        tokenizer.model_max_length = min(tokenizer.model_max_length, positions)


def generated_text(decoder: Any, sequence: Any, prompt_length: int) -> GeneratedText:
    """The text generate() added after the prompt, decoded by ``decoder`` (a tokenizer or processor), with counts."""
    new_tokens = sequence[prompt_length:]
    return GeneratedText(
        text=decoder.decode(new_tokens, skip_special_tokens=True).strip(),
        prompt_tokens=int(prompt_length),
        completion_tokens=int(new_tokens.shape[0]),
    )


@dataclass
class ModelInfo:
    """Information about a cached model"""
    model_id: str
    task: str
    device: str
    max_memory: dict | None = None
    torch_dtype: str = "auto"
    loaded_at: float | None = None
    last_used: float | None = None
    memory_usage: float | None = None


class NullMonitor:
    """Where the manager and cache report model events (loads, evictions, pins).

    This default records nothing; the app passes monitoring.Metrics, which has
    the same method. Requests go to the manager's sinks instead (models/events.py).
    """

    def record_event(self, kind: str, model_key: str, duration_ms: float | None = None,
                     detail: str | None = None) -> None:
        pass


async def _call(fn: Callable, *args, **kwargs) -> Any:
    """Await ``fn`` if it is async, else run it in a worker thread. Nothing can stop a thread, so a cancel waits for it
    to end before it goes on: the request holds the model's slot and its place in the cache while the model works."""
    if inspect.iscoroutinefunction(fn):
        return await fn(*args, **kwargs)
    # As asyncio.to_thread runs it, but awaiting the executor's future itself: no task around it, which would cost
    # each pass about 30 µs more.
    call = functools.partial(contextvars.copy_context().run, fn, *args, **kwargs)
    return await through_cancels(asyncio.get_running_loop().run_in_executor(None, call))


@functools.cache
def _streams(predict: Callable) -> bool:
    """Whether ``predict`` takes ``on_text`` (by name or through **kwargs)."""
    params = inspect.signature(predict).parameters.values()
    return any(p.name == "on_text" or p.kind is inspect.Parameter.VAR_KEYWORD for p in params)


class BaseModel(ABC):
    """Base class for every model.

    Subclasses write:

    - ``load()``: load weights onto ``self.device`` (``self.dtype`` is the
      requested torch dtype). Every attribute it sets is dropped on unload.
    - ``predict(request)``: answer one request. ``request`` is the task's
      input model and the return value must fit its output model (see
      models/contracts.py; a dict with the same fields is fine). Name ``on_text``
      to stream generated text.
    - ``predict_batch(requests)``: optional. Answer several requests at once
      (in padded forward passes, say), one result per request, in order.
      Without it, a batch runs ``predict()`` on each request in turn.
    - ``unload()``: optional extra cleanup.

    Each may be a plain blocking method (run in a worker thread) or ``async``.
    The manager drives the model through ``start()``, ``run()``,
    ``run_batch()`` and ``stop()``.
    """

    # Tasks this class is registered for; set by @register.
    tasks: tuple[str, ...] = ()
    # Requests one loaded instance runs at once; more wait their turn.
    max_concurrency = 1
    # What /models/status shows: "in-process", or "server" for a model
    # served by another process (models/servers).
    kind = "in-process"
    # Which of a model server's backends answers, e.g. "ollama: qwen3.5:4b"
    # (see models/servers/model.py); None for a model with only one way to run.
    backend: str | None = None
    # The server elsewhere that answers it, by its provider's name or its URL's host, e.g. "ollama" or "gpu-box:8000";
    # None when it runs on this machine, in this process or in one of its own (a server this service started).
    upstream: str | None = None
    # Whether that server is another toolkit, which says in each reply which of its backends answered: ``backend``
    # then goes on to that one, "gpu-box: qwen3:8b → ollama: qwen3:8b".
    peer = False
    # Whether its weights go to ``self.device``. False for a model that runs on the CPU whatever the device (rules, a
    # predictor in a process of its own): the cache counts it in RAM.
    on_device = True
    # Whether dtype "auto" means float16 on MPS. Text generators set it:
    # producing tokens is bound by reading the weights, so half-size weights
    # are up to twice as fast. Scoring and embedding models stay float32.
    half_on_mps = False
    # The settings of a model server entry's in-process backend (revision, max_length; see
    # models/servers/entries.py) this class reads from self.options. An entry giving one it does not read is refused.
    load_settings: tuple[str, ...] = ()
    # The Hub commit its weights were loaded from, once loaded (``start``); None for a model that loads none from
    # the Hub cache (a local path, a model server's, one with no files).
    revision: str | None = None

    def __init__(
        self,
        model_id: str,
        task: str | None = None,
        device: str = "cpu",
        options: dict[str, Any] | None = None,
    ):
        self.model_id = model_id
        self.task = task or (self.tasks[0] if self.tasks else "")
        self.device = device
        # Load options from the client, e.g. torch_dtype and max_memory, and the load_settings of the model server
        # entry's in-process backend that runs this model.
        self.options = dict(options or {})
        self._loaded = False
        self._before_load: dict[str, Any] = {}

    # ------------------------------------------------- written by subclasses
    @abstractmethod
    def load(self) -> None:
        """Load the model. Attributes set here are dropped again on unload."""

    @abstractmethod
    def predict(self, request: Any) -> Any:
        """Answer one request: the task's input model in, its output model (or a dict) out."""

    def predict_batch(self, requests: list[Any]) -> list[Any]:
        """Optional: answer ``requests`` together, one result each, in order (see ``run_batch()``)."""
        raise NotImplementedError

    # The field of the task's input whose entries a forward pass counts one by one (an embedding's "texts"), for a
    # model that takes several in one request; None: a request is one.
    items_field: str | None = None

    def items_in(self, request: Any) -> int:
        """How many items ``request`` holds, as a forward pass counts them: what the batcher fills a batch by
        (models/batching.py), so a bulk request does not count as one."""
        if self.items_field is None:
            return 1
        value = request.get(self.items_field) if isinstance(request, dict) else getattr(request, self.items_field, None)
        return len(value) if isinstance(value, list) else 1

    @property
    def batches(self) -> bool:
        """Whether single requests arriving together should share one predict_batch() call (models/batching.py):
        when the class has one. A class whose predict_batch() gains nothing for some task says so here."""
        return type(self).predict_batch is not BaseModel.predict_batch

    def unload(self) -> None:
        """Optional cleanup, run before the attributes load() set are dropped."""

    # --------------------------------------------------------------- helpers
    @property
    def dtype(self) -> Any:
        """The requested torch dtype ("auto" resolves per device). Imports torch."""
        return resolve_torch_dtype(self.options.get("torch_dtype"), self.device, self.half_on_mps)

    @property
    def memory_device(self) -> str:
        """The device whose memory it takes."""
        return self.device if self.on_device else "cpu"

    def load_pretrained(self, auto_class: Any, trust_remote_code: bool = False) -> Any:
        """``auto_class.from_pretrained`` for this model, from its ``weights_source``, on its device, in eval mode.

        On CUDA accelerate places the weights (within the load's ``max_memory``).
        Elsewhere they load on the CPU and then move: not device_map on MPS,
        because Transformers loads weights from several threads and concurrent
        MPS use crashes the process (see models/device.py).
        """
        kwargs: dict[str, Any] = {"dtype": self.dtype, "trust_remote_code": trust_remote_code}
        if devices.is_cuda(self.device):
            kwargs["device_map"] = "auto"
            if self.options.get("max_memory"):
                kwargs["max_memory"] = self.options["max_memory"]
        model = auto_class.from_pretrained(self.weights_source(self.model_id), **kwargs)
        if not devices.is_cuda(self.device):
            model = model.to(self.device)
        return model.eval()

    def load_sentence_transformers(self, cls: Any) -> Any:
        """``cls`` (sentence-transformers' SentenceTransformer or CrossEncoder) for this model, loaded as
        load_pretrained() loads, at the revision its model server entry gives, in eval mode. Its repo's own code
        runs only if TRUST_REMOTE_CODE_MODELS lists it; ValueError naming that setting when the model needs it.

        The entry's max_length only shortens what the model reads: sentence-transformers caps the model's own
        length at its position embeddings, and a longer one would let a long text past them, an error on its batch
        rather than a cut."""
        model_kwargs: dict[str, Any] = {"dtype": self.dtype}
        device: str | None = self.device
        if devices.is_cuda(self.device):
            model_kwargs["device_map"] = "auto"
            device = None  # accelerate places the weights
            if self.options.get("max_memory"):
                model_kwargs["max_memory"] = self.options["max_memory"]
        trusted = remote_code_allowed(self.model_id)
        try:
            model = cls(self.model_id, device=device, model_kwargs=model_kwargs, revision=self.options.get("revision"),
                        trust_remote_code=trusted)
        except ValueError as e:
            if trusted or "trust_remote_code" not in str(e):
                raise
            raise ValueError(f"{self.model_id} needs its repo's own code to load; add it to TRUST_REMOTE_CODE_MODELS "
                             "to allow it") from e
        if self.options.get("max_length"):
            model.max_seq_length = min(self.options["max_length"], model.max_seq_length or self.options["max_length"])
        return model.eval()

    @property
    def is_loaded(self) -> bool:
        return self._loaded

    @property
    def alive(self) -> bool:
        """False once the model can no longer answer (its server died); the cache then drops it."""
        return True

    @classmethod
    def weights_source(cls, model_id: str) -> str | None:
        """The Hub ID or local path this model loads its files from, or None if it loads none here."""
        return model_id

    @classmethod
    def prompts(cls, model_id: str, revision: str | None = None) -> dict[str, str]:
        """The texts this model wants put before what it embeds, by name ("query", "document", ...): an embedding
        model's own (at ``revision`` of its Hub repo), which a /db vector field made without its prompts takes. Most
        models have none."""
        return {}

    @classmethod
    def listed(cls, task: str) -> Iterable["ModelCard"]:
        """Model IDs this class lists for ``task`` besides those it registers (``ids``): ones that come and go, such
        as the models jobs here trained. Asked on every listing, so it must be quick; most classes list none."""
        return ()

    @classmethod
    def operator_chose(cls, model_id: str) -> bool:
        """Whether the operator chose ``model_id`` here (a model server entry lists it, a job here trained it), so
        clients may use it whatever ALLOWED_MODELS says. Most classes serve IDs anyone can name: no."""
        return False

    @classmethod
    async def resolve(cls, model_id: str, task: str, device: str, options: dict[str, Any]) -> "Resolved":
        """What the cache loads for ``model_id`` and ``task``, and the memory it will need: an instance of this class.
        A model server entry's chooses its backend here and hands over what runs it (models/servers/model.py)."""
        return await Resolved.of(cls(model_id, task, device, options))

    async def estimate_bytes(self) -> int | None:
        """Memory this model will need once loaded, asked before loading so the cache can make room.

        The default reads the safetensors headers of its ``weights_source``
        (a local path, the Hub cache, or the Hub) and sizes them in
        ``self.dtype``. None means unknown: the cache then counts what
        loading took.
        """
        from .memory import element_size, estimate_bytes

        # From the dtype's name, as torch's itemsize would be: sizing a model imports no torch.
        size = element_size(dtype_name(self.options.get("torch_dtype"), self.device, self.half_on_mps))
        source = self.weights_source(self.model_id)
        return await asyncio.to_thread(estimate_bytes, source, size) if source else None

    def get_model_info(self) -> ModelInfo:
        return ModelInfo(
            model_id=self.model_id,
            task=self.task,
            device=self.memory_device,
            max_memory=self.options.get("max_memory"),
            torch_dtype=str(self.options.get("torch_dtype") or "auto"),
        )

    # ------------------------------------------------ called by the manager
    async def start(self) -> None:
        """Run load(). If it fails, or is cancelled (the request it loads for went away: a client gone, an eval run
        stopped), undo whatever it got done and re-raise, so no model server it started is left running for nobody."""
        before = dict(vars(self))
        load = self._on_device(self.load)
        loading = asyncio.ensure_future(self._load_and_find_revision(load))
        try:
            await asyncio.shield(loading)
        except BaseException:
            if inspect.iscoroutinefunction(load):
                loading.cancel()  # a load that awaits stops here; one in a thread cannot, and runs to its end
            await to_its_end(self._undo(loading, before))
            raise
        self._before_load = before
        self._loaded = True

    async def _load_and_find_revision(self, load: Callable) -> None:
        await _call(load)
        self.revision = await asyncio.to_thread(self.find_revision)

    def find_revision(self) -> str | None:
        """The Hub commit of the weights load() read (blocking, after it): its weights source's, at the revision its
        options ask for; None for a model that reads none from the Hub cache."""
        source = self.weights_source(self.model_id)
        if not source:
            return None
        from .hub import commit_of

        return commit_of(source, self.options.get("revision"))

    async def _undo(self, loading: "asyncio.Future[None]", before: dict[str, Any]) -> None:
        """Once ``loading`` has ended, however it ended, undo what it got done."""
        with contextlib.suppress(BaseException):
            await loading
        await self._teardown(before)

    async def run(self, request: Any, on_text: Callable[[str], Any] | None = None) -> Any:
        """Run predict() on ``request`` and return its result, checked against the task's contract.

        ``request`` must be the task's input model already (the manager
        validates requests before a model is loaded; see
        ``TaskContract.parse_input``). A result that breaks the contract
        raises ContractViolation. Tasks without a contract pass both through.
        ``on_text`` reaches predict() only if it names it.
        """
        if not self._loaded:
            raise RuntimeError(f"Model {self.model_id} is not loaded")
        contract = task_contract(self.task)
        if contract is not None and not isinstance(request, contract.input):
            raise TypeError(f"{self.task} requests must be parsed into {contract.input.__name__} before run()")
        kwargs = {"on_text": on_text} if on_text is not None and _streams(type(self).predict) else {}
        result = await _call(self._on_device(self.predict), request, **kwargs)
        return contract.parse_output(result) if contract is not None else result

    async def run_batch(self, requests: list[Any]) -> list[Any]:
        """run() for several requests: one predict_batch() call if the class has one, else predict() on each in turn.

        The results come back in request order, each checked against the
        task's contract; predict_batch() returning a different number of
        results than it got requests is a ContractViolation.
        """
        if not self._loaded:
            raise RuntimeError(f"Model {self.model_id} is not loaded")
        contract = task_contract(self.task)
        if contract is not None and not all(isinstance(request, contract.input) for request in requests):
            raise TypeError(f"{self.task} requests must be parsed into {contract.input.__name__} before run_batch()")
        if type(self).predict_batch is BaseModel.predict_batch:
            results = [await _call(self._on_device(self.predict), request) for request in requests]
        else:
            results = list(await _call(self._on_device(self.predict_batch), list(requests)))
            if len(results) != len(requests):
                raise ContractViolation(
                    f"{type(self).__name__}.predict_batch() returned {len(results)} results for {len(requests)} requests"
                )
        return [contract.parse_output(result) for result in results] if contract is not None else results

    async def stop(self) -> None:
        """Run unload() and drop everything load() created."""
        if self._loaded:
            await self._teardown(self._before_load)

    async def _teardown(self, before: dict[str, Any]) -> None:
        try:
            await _call(self._on_device(self.unload))
        except Exception:
            logger.exception("unload() failed for %s", self.model_id)
        # Put the instance back the way it was before load(): attributes it
        # created are deleted and ones it replaced get their old value back.
        # That drops every reference to the weights, so memory can be freed.
        current = vars(self)
        for name in [n for n in current if n not in before]:
            delattr(self, name)
        for name, value in before.items():
            if current.get(name, _MISSING) is not value:
                setattr(self, name, value)
        # The release empties torch's MPS cache, whichever device this model's memory was on: done beside another
        # model's work on the Apple GPU it aborts the process, so it takes the turn by the service's device.
        await _call(self._on_device(devices.release, self.device))

    def _on_device(self, fn: Callable, device: str | None = None) -> Callable:
        """``fn``, made to wait for other models' work when it runs on MPS: by default where the model's memory is
        (``memory_device``; a model that runs on the CPU whatever the device uses no GPU), else on ``device``."""
        if (device or self.memory_device) != "mps" or inspect.iscoroutinefunction(fn):
            return fn
        return functools.partial(devices.one_at_a_time, fn)


@dataclass
class Resolved:
    """What the cache loads for a model ID (``BaseModel.resolve``), before it makes room: the model that runs it, the
    ID clients ask for it by, which a model server entry's in-process backend runs under another, and the memory it
    will need (None: unknown, so the cache counts what loading took)."""

    model: BaseModel
    model_id: str
    estimate: int | None

    @classmethod
    async def of(cls, model: BaseModel) -> "Resolved":
        """``model`` under its own ID, sized by its estimate."""
        return cls(model, model.model_id, await model.estimate_bytes())

    async def start(self) -> None:
        """Load the model (``BaseModel.start``)."""
        await self.model.start()
