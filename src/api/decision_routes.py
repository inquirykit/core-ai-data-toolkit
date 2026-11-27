"""
Perplexity-compatible decision route, so clients of Perplexity's Decisions
API (https://docs.perplexity.ai/docs/decisions/quickstart) can run the same
requests against local decision models.

POST /v1/decisions takes a state and named noul / choice / score questions
and returns probabilities instead of text. The decision task's contract
(models/contracts.py) is in the same format, so the route only splits an
image out of the state. Differences from Perplexity:

- models are the toolkit's (vega-*, StrandsAgents/strands-decider-*), not pplx-decider-*;
- validation errors are FastAPI's 422 {"detail": ...}, like every other route;
- an image state is one image with no text parts;
- an answer may carry the model's own fields (vegaml's abstain, prediction_set and unbound).
"""

import json
from typing import Any

from fastapi import APIRouter
from pydantic import BaseModel, Field

from core.config import Config
from core.errors import Refused, ServiceError, TooLarge
from models import contracts
from . import deps

router = APIRouter(prefix="/v1", dependencies=deps.CLIENT)

DECISION_TASK = "decision"
# The formats every decision model reads.
IMAGE_FORMATS = ("png", "jpeg", "webp")


class DecisionRequest(BaseModel):
    # Perplexity rejects unknown top-level fields; so do we.
    model_config = {"extra": "forbid", "protected_namespaces": ()}

    model: str = Field(..., min_length=1, max_length=256)
    state: str | dict[str, Any] | list[Any]
    questions: dict[str, contracts.DecisionQuestion] = Field(..., min_length=1, max_length=128)


def _is_content_parts(state: Any) -> bool:
    return (
        isinstance(state, list)
        and bool(state)
        and all(isinstance(p, dict) and p.get("type") in ("text", "image_url") for p in state)
    )


def _image_base64(part: dict[str, Any]) -> str:
    """The checked base64 of an image part; the decision input (models/contracts.py) decodes it."""
    url = (part.get("image_url") or {}).get("url") or ""
    try:
        return contracts.image_data_url(url, IMAGE_FORMATS)
    except ServiceError:
        raise  # MediaTooLarge: 413
    except ValueError as e:
        raise Refused(str(e)) from None


def split_state(state: Any) -> tuple[Any, str | None]:
    """Return (state for the model, base64 image or None), the image checked to decode."""
    if not _is_content_parts(state):
        return state, None
    images = [p for p in state if p["type"] == "image_url"]
    texts = [str(p.get("text", "")) for p in state if p["type"] == "text"]
    if not images:
        return "\n".join(texts), None
    if len(images) > 1 or texts:
        raise Refused("An image state must be a single image with no text parts")
    return None, _image_base64(images[0])


@router.post("/decisions")
async def decisions(manager: deps.Manager, request: DecisionRequest):
    """Typed decisions in the request and response format of Perplexity's Decisions API, served by a decision model
    (vegaml with ``uv sync --extra vega``, Strands Decider with ``--extra strands``): a state and up to 128 named
    questions in, each answer with its probabilities out. A state longer than MAX_INPUT_CHARS is 413."""
    state, image = split_state(request.state)
    if image is None:
        text = state if isinstance(state, str) else json.dumps(state, ensure_ascii=False)
        if len(text) > Config.MAX_INPUT_CHARS:
            raise TooLarge("state is longer than MAX_INPUT_CHARS")

    questions = {name: q.model_dump() for name, q in request.questions.items()}
    output = await manager.run_inference(request.model, DECISION_TASK, {"state": state, "image": image, "questions": questions})

    result = output["result"]
    return {
        "model": request.model,
        "answers": result.answers,
        "usage": {"input_tokens": result.n_tokens, "output_tokens": 0},
    }
