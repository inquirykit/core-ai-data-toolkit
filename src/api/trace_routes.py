"""
POST /traces/{trace_id}/feedback: what the client made of an answer.

A model route's reply names its trace in X-Trace-Id while traces are kept
(api/app.py). The client that sent the request (its client key, or the admin)
says how good the answer was, what it should have been, or both; the request
log filters by it (GET /admin/requests?feedback=), and a trace copied into an
eval dataset takes its correction, or its output when it was good, as the
reference (evals/store.py). Feedback goes when its trace does.
"""

import json
from typing import Any

from fastapi import APIRouter, Request
from pydantic import Field, field_validator, model_validator

from core.bodies import NoExtra
from core.errors import NotFound
from . import deps, responses

router = APIRouter(prefix="/traces", tags=["monitoring"], dependencies=deps.CLIENT)

# The largest correction kept, as JSON.
MAX_CORRECTION_CHARS = 64 * 1024


class Feedback(NoExtra):
    score: float | None = Field(None, ge=0, le=1, description="How right the answer was: 1 right, 0 wrong, or between")
    correction: Any = Field(None, description="The output it should have had, in the task's output shape (a label, a "
                                              "text, a result object)")
    comment: str | None = Field(None, max_length=2000)

    @field_validator("correction")
    @classmethod
    def not_too_long(cls, value: Any) -> Any:
        if value is not None and len(json.dumps(value)) > MAX_CORRECTION_CHARS:
            raise ValueError(f"at most {MAX_CORRECTION_CHARS} characters of JSON")
        return value

    @model_validator(mode="after")
    def something_given(self) -> "Feedback":
        if self.score is None and self.correction is None and not self.comment:
            raise ValueError("give a score, a correction or a comment")
        return self


@router.post("/{trace_id}/feedback", **responses.answering(responses.TraceFeedback))
async def give_feedback(request: Request, store: deps.Monitoring, trace_id: str, body: Feedback):
    """Say how good a request's answer was (``score``), what it should have been (``correction``), or why
    (``comment``), by the trace its reply named in X-Trace-Id; it replaces any feedback the trace had. A client key
    reaches only the traces of its own requests, and API_KEY those of requests no client key sent; 404 for another's,
    and for a trace not kept (TRACE_RETENTION_DAYS). The admin's key reaches every one."""
    if store is None or not store.tracing:
        raise NotFound("Traces are not kept: TRACE_RETENTION_DAYS or MONITORING_RETENTION_DAYS is 0")
    who = deps.caller(request)
    return await store.give_feedback(trace_id, body.model_dump(), key_id=who.key, own=who.level == "client")
