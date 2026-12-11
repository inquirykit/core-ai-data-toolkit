"""
The native endpoints: /inference (one input or a batch) runs a model; /tasks
and /models/* list, load, pin, unload and estimate models, and delete their
downloaded weights.

``POST /inference`` takes ``{model_id, task, input}`` and returns the task's
result; ``POST /inference/batch`` takes ``{model_id, task, inputs}`` and
returns ``results``, one per input. These shapes come from the task contracts
in models/contracts.py: there is one request and one response variant per task,
chosen by ``task``, so the OpenAPI docs show exactly what each task takes and
returns. A task without a contract gets the untyped variant, whose input and
result are anything.
"""

import asyncio
import logging
from typing import Annotated, Any, Literal, Union

from fastapi import APIRouter, Query
from pydantic import BaseModel, ConfigDict, Discriminator, Field, Tag, create_model

from core.config import Config
from core.errors import Unavailable
from models import ModelManager, registry, contracts
from . import deps, responses

UNTYPED = "untyped"

ModelId = Field(..., min_length=1, max_length=256)
Inputs = Field(..., min_length=1, max_length=Config.MAX_BATCH_INPUTS, description="Run together; results come back in this order")


class UntypedInferenceRequest(BaseModel):
    """A task without a contract: ``input`` reaches the model as sent."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    model_id: str = ModelId
    task: str = Field(..., min_length=1, max_length=64)
    input: Any


class UntypedBatchInferenceRequest(BaseModel):
    """A task without a contract: each of ``inputs`` reaches the model as sent."""

    model_config = ConfigDict(extra="forbid", protected_namespaces=())

    model_id: str = ModelId
    task: str = Field(..., min_length=1, max_length=64)
    inputs: list[Any] = Inputs


class InferenceResponse[T](BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    task: str
    result: T
    model_used: str
    processing_time: float
    cold_start: bool = Field(False, description="True when this request had to load the model first")
    backend: str | None = Field(None, description="Which backend of a model server answered, e.g. \"ollama: qwen3.5:4b\"")
    revision: str | None = Field(None, description="The Hub commit of the weights that answered; null when they "
                                                      "are not from the Hub cache")
    trace_id: str | None = Field(None, description="This request's trace (GET /admin/traces/{id}), when tracing is on")


class BatchInferenceResponse[T](BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    task: str
    results: list[T] = Field(..., description="One result per input, in the same order")
    model_used: str
    processing_time: float
    cold_start: bool = Field(False, description="True when this request had to load the model first")
    backend: str | None = Field(None, description="Which backend of a model server answered, e.g. \"ollama: qwen3.5:4b\"")
    revision: str | None = Field(None, description="The Hub commit of the weights that answered; null when they "
                                                      "are not from the Hub cache")
    trace_ids: list[str] = Field(
        default_factory=list, description="Each input's trace (GET /admin/traces/{id}), in order, when tracing is on"
    )


def _class_name(task: str) -> str:
    return "".join(part.capitalize() for part in task.replace("_", "-").split("-"))


def _has_defaults(model_id: str, task: str) -> bool:
    try:
        return bool(registry.request(model_id, task)[1])
    except (registry.UnsupportedModel, Unavailable):
        return False  # the manager says why, to a client allowed the model


def _by_task(variants: dict[str, type], untyped: type) -> Any:
    """A union of ``variants`` (task -> model) plus ``untyped``, picked by the ``task`` field."""

    def pick(value: Any) -> str:
        task = value.get("task") if isinstance(value, dict) else getattr(value, "task", None)
        # A task that is no string (a list, say) is nobody's: the untyped variant then refuses it as a 422.
        if not (isinstance(task, str) and task in variants):
            return UNTYPED
        model_id = value.get("model_id") if isinstance(value, dict) else getattr(value, "model_id", None)
        # A model with input defaults takes an input that leaves them out: the manager fills them in, then checks it.
        return UNTYPED if isinstance(model_id, str) and _has_defaults(model_id, task) else task

    members = [Annotated[model, Tag(task)] for task, model in variants.items()]
    members.append(Annotated[untyped, Tag(UNTYPED)])
    return Annotated[Union[tuple(members)], Discriminator(pick)]  # noqa: UP007 (a union of members known at run time)


def _request_variant(contract: contracts.TaskContract, batch: bool) -> type:
    inputs = {"inputs": (list[contract.input], Inputs)} if batch else {"input": (contract.input, ...)}
    return create_model(
        f"{_class_name(contract.name)}{'Batch' if batch else ''}InferenceRequest",
        __config__=ConfigDict(extra="forbid", protected_namespaces=()),
        __doc__=contract.description or None,
        model_id=(str, ModelId),
        task=(Literal[contract.name], ...),
        **inputs,
    )


def _response_variant(contract: contracts.TaskContract, batch: bool) -> type:
    return create_model(
        f"{_class_name(contract.name)}{'Batch' if batch else ''}InferenceResponse",
        __base__=(BatchInferenceResponse if batch else InferenceResponse)[contract.output],
        task=(Literal[contract.name], ...),
    )


def build_inference_models(batch: bool = False) -> tuple:
    """(request type, response type) from the task contracts defined so far; /inference/batch's with ``batch``."""
    # Model files may define their own tasks; import them first.
    registry.discover()
    defined = contracts.defined()
    # The untyped variants' task is any string but a contract's: in the schema too (``not``), so a typed body fits
    # exactly one member of the union and a client's validator agrees with ours.
    other_task = (str, Field(..., min_length=1, max_length=64, json_schema_extra={"not": {"enum": sorted(defined)}}))
    untyped_request = create_model(
        f"Untyped{'Batch' if batch else ''}InferenceRequest",
        __base__=UntypedBatchInferenceRequest if batch else UntypedInferenceRequest, task=other_task,
    )
    untyped_response = create_model(
        f"Untyped{'Batch' if batch else ''}InferenceResponse",
        __base__=(BatchInferenceResponse if batch else InferenceResponse)[Any], task=other_task,
    )
    request = _by_task({name: _request_variant(c, batch) for name, c in defined.items()}, untyped_request)
    response = _by_task({name: _response_variant(c, batch) for name, c in defined.items()}, untyped_response)
    return request, response


InferenceRequest, InferenceResult = build_inference_models()
BatchInferenceRequest, BatchInferenceResult = build_inference_models(batch=True)


class ModelLoadRequest(BaseModel):
    model_config = ConfigDict(protected_namespaces=())

    model_id: str = Field(..., min_length=1, max_length=256)
    task: str = Field(..., min_length=1, max_length=64)
    torch_dtype: str | None = Field("auto", pattern=r"^(auto|float16|bfloat16|float32)$")
    max_memory: dict[str, Any] | None = None
    pin: bool = Field(False, description="Keep it loaded: never evicted, only unloaded explicitly")


class PinRequest(BaseModel):
    pinned: bool = Field(..., description="true: never evict it; false: let the cache evict it again")


logger = logging.getLogger(__name__)

router = APIRouter(dependencies=deps.CLIENT)
# This module's routes that only the admin's key opens.
admin_router = APIRouter(dependencies=deps.ADMIN)


async def _infer(manager: ModelManager, model_id: str, task: str, request: Any) -> dict[str, Any]:
    """Run ``request`` and wrap the result in the inference response."""
    output = await manager.run_inference(model_id, task, request)
    return {"task": task, **output}


@router.post("/inference", response_model=InferenceResult)
async def run_inference(manager: deps.Manager, request: InferenceRequest):
    """Run a model. ``input`` and ``result`` follow the task's contract (see GET /tasks). A model server entry's
    ``defaults`` fill in the input fields it leaves out, so a request to such a model may lack fields the contract
    requires."""
    return await _infer(manager, request.model_id, request.task, request.input)


@router.post("/inference/batch", response_model=BatchInferenceResult)
async def run_batch_inference(manager: deps.Manager, request: BatchInferenceRequest):
    """Run a model on several inputs at once. Each of ``inputs`` and ``results`` follows the task's contract, in the
    same order. Models that can run several to a forward pass (the generic classifiers and question-answering
    models) do; others answer them one by one."""
    output = await manager.run_batch(request.model_id, request.task, request.inputs)
    return {"task": request.task, **output}


@router.get("/tasks", **responses.answering(responses.Tasks))
async def list_tasks():
    """Every task with the JSON Schema of its input and result (null for a task without a contract), its category,
    label and the task it is a variant of

    ``limits`` are the caps the schemas cannot show (media sizes are checked
    by validators), so clients can check a file before sending it.
    """
    names = contracts.ordered(set(registry.known_tasks()) | set(contracts.defined()))
    return {
        "tasks": {name: contracts.describe(name) for name in names},
        "limits": {
            "max_input_chars": Config.MAX_INPUT_CHARS,
            "max_generation_length": Config.MAX_GENERATION_LENGTH,
            "max_media_bytes": Config.MAX_MEDIA_BYTES,
            "max_media_parts": Config.MAX_MEDIA_PARTS,
            "max_audio_bytes": Config.MAX_AUDIO_BYTES,
            "max_embedding_inputs": Config.MAX_EMBEDDING_INPUTS,
        },
    }


@admin_router.post("/models/load", **responses.answering(responses.ModelMessage))
async def load_model(manager: deps.Manager, request: ModelLoadRequest):
    """Load a model into cache (``pin`` keeps it there until it is unloaded explicitly)"""
    await manager.load_model(
        request.model_id,
        request.task,
        pin=request.pin,
        torch_dtype=request.torch_dtype,
        max_memory=request.max_memory,
    )
    return {"message": f"Model {request.model_id} loaded successfully"}


@admin_router.delete("/models/clear", **responses.answering(responses.ModelMessage))
async def clear_all_models(manager: deps.Manager):
    """Clear all models from cache"""
    await manager.clear_all_models()
    return {"message": "All models cleared from cache"}


@admin_router.delete("/models/weights", **responses.answering(responses.ModelMessage))
async def delete_weights(
    manager: deps.Manager,
    model_id: str = Query(..., min_length=1, max_length=256),
    task: str = Query(..., min_length=1, max_length=64),
):
    """Delete from the local Hub cache the weights a model loads for a task, to free the disk; its next load downloads
    them again. 404 when the cache holds none, 400 when they are a folder of their own (a trained model's), 409 while
    a model reading them is loaded or loading."""
    freed = await manager.delete_weights(model_id, task)
    return {"message": f"Deleted {model_id}'s weights ({freed / 1024**3:.2f} GB)"}


@admin_router.delete("/models/{model_id:path}/{task}", **responses.answering(responses.ModelMessage))
async def unload_model(manager: deps.Manager, model_id: str, task: str):
    """Unload a specific model from cache (model_id may contain a slash); 404 if it is not loaded"""
    await manager.unload_model(model_id, task)
    return {"message": f"Model {model_id}:{task} unloaded successfully"}


@admin_router.put("/models/{model_id:path}/{task}/pin", **responses.answering(responses.ModelMessage))
async def pin_model(manager: deps.Manager, model_id: str, task: str, request: PinRequest):
    """Pin a loaded model so it is never evicted, or unpin it (model_id may contain a slash); 404 if it is not loaded"""
    manager.set_pinned(model_id, task, request.pinned)
    return {"message": f"Model {model_id}:{task} {'pinned' if request.pinned else 'unpinned'}"}


@admin_router.get("/models/status", **responses.answering(responses.CacheStatus))
async def get_models_status(manager: deps.Manager):
    """Cache contents, memory use, loads pending, and per model its queue and expected wait"""
    return manager.get_cache_status()


@router.get("/models/list", **responses.answering(responses.Catalog))
async def list_available_models(manager: deps.Manager):
    """List available models for different tasks (only those in ALLOWED_MODELS when it is set, and those the operator
    chose here: model servers' entries, models jobs here trained)."""
    return await asyncio.to_thread(manager.get_available_models, Config.ALLOWED_MODELS)


@router.get("/models/catalog", response_model=responses.ModelCatalog)
async def model_catalog(manager: deps.Manager):
    """Every task with its models, cards, status and what is on disk: what the model browser shows. Tasks come in the
    order they were defined, with their category and label; only ALLOWED_MODELS when it is set. What is on disk is read
    from the local Hub cache, or a model's folder of its own."""
    return {"tasks": await manager.get_catalog(Config.ALLOWED_MODELS)}


@admin_router.get("/models/estimate", response_model=responses.LoadPlan)
async def estimate_load(
    manager: deps.Manager,
    model_id: str = Query(..., min_length=1, max_length=256),
    task: str = Query(..., min_length=1, max_length=64),
    torch_dtype: str = Query("auto", pattern=r"^(auto|float16|bfloat16|float32)$"),
):
    """The memory loading a model would take and what the cache would unload for it; nothing is loaded"""
    return await manager.plan_load(model_id, task, torch_dtype=torch_dtype)


@router.get("/models/types", **responses.answering(responses.ModelTypes))
async def list_model_types(manager: deps.Manager):
    """Every registered model class with its task, IDs and patterns, and whether it is a fallback (serving any ID no
    other class claims)."""
    return {"model_types": manager.get_available_model_types()}
