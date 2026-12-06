"""
What the model manager tells the rest of the service about each request.

Every request it serves, or fails to, becomes one RequestEvent, handed to each
of its sinks: callables the app gives it (the metrics, which count it and hand
it to the request log, monitoring/store.py). The manager knows nothing of who
listens, so adding one (a log, an exporter) is one more sink; a sink that
fails is logged and never fails the request. Model events (loads, evictions)
go to the manager's monitor instead.

``request_context`` carries how the current request is tagged: where it came
from (``source``), whether its inputs and outputs stay out of the traces
(``skip``), and how urgent it is for the model cache (``priority``). It is set
in one of three places, one for each way work reaches the models:

- a client's request: the ``Requests`` middleware (api/app.py), from
  X-Trace-Tag, X-Session-Id and X-Priority; traced, and high unless it says;
- a task's run: the task runner, through ``background`` (create_app() hands it
  over), as its kind's source and at the task's priority; not traced;
- work a route does for its caller as something else, a workflow's dry run or
  invoke: ``on_behalf``, from the caller's context.

A request made with none set is a ``RequestContext()``: low and not traced, so
work that forgot its context gives way to the work someone waits on. None of
the service's own does: tests/conftest.py fails a test whose app answers one.
"""

import asyncio
import contextlib
import contextvars
from dataclasses import dataclass, field
from typing import Any, Literal
from collections.abc import Callable, Iterator

from core.priorities import LOW



@dataclass
class RequestContext:
    """How the current request is tagged; ``skip`` keeps its inputs and outputs out of the traces. Its defaults are
    those of a request nobody tagged: low, and not traced (the module's docstring)."""

    tags: list[str] = field(default_factory=list)
    session: str | None = None
    skip: bool = True
    priority: int = LOW
    # Where it came from, as the request log keeps it: "api" (an app, by a client key or none), "admin" (the admin's
    # key: the playground, /admin), "data" (a /db table embedding its rows or reranking a search), "workflow" or "eval"
    # (their runs); None for anything else (preloading, a test).
    source: str | None = None
    # The only models the request's client key may use (access/grants.py; api/deps.py's model_allowed holds it to
    # them); None for any the allow-list lets through. A workflow's own context has none: its models are the admin's.
    models: list[str] | None = None
    # The id of the client key that sent it (access/keys.py), which the request log keeps; None for any other caller.
    key: str | None = None
    # Set when the request's client leaves before its answer (api/app.py hears it, for the routes that wait for a
    # model): a request still waiting for a slot or a batch stops waiting (``unless_left``); a load or an answer under
    # way goes on to its end, and the request waits for it, holding the model. None where nobody can leave (a task's
    # requests, a test).
    left: asyncio.Event | None = None
    # The trace of the first input of the first model call the request made (the manager sets it), which api/app.py
    # answers a model route with as X-Trace-Id while traces are kept, so a client can give feedback on it.
    trace_id: str | None = None


request_context: contextvars.ContextVar[RequestContext | None] = contextvars.ContextVar("request_context", default=None)


def background(source: str, priority: int) -> None:
    """Tag the current asyncio task's model requests, and those of the work it starts, as ``source``'s (as the
    request log keeps it) at ``priority``, not traced: what the task runner does before a task's run."""
    request_context.set(RequestContext(priority=priority, source=source))


@contextlib.contextmanager
def on_behalf(source: str) -> Iterator[None]:
    """Within it, the current request's model requests are ``source``'s work for its caller (a workflow's dry run or
    invoke): at the caller's priority and naming its key, but not traced, not held to its key's models (they are
    those of the admin who saved ``source``'s spec), and not stopped when the caller leaves, since a request that
    stopped would be a row's error. The caller's context is back after."""
    calling = request_context.get()
    token = request_context.set(RequestContext(priority=calling.priority if calling is not None else LOW,
                                               source=source, key=calling.key if calling is not None else None))
    try:
        yield
    finally:
        request_context.reset(token)


class ClientLeft(Exception):
    """The request's client left while it waited for the model: it gave up its place (a batch already running when it
    left was waited for, and may have answered it, unread)."""


def check_left() -> None:
    """ClientLeft if the current request's client has left: what a request checks before it takes the model, a slot
    being free or not."""
    context = request_context.get()
    if context is not None and context.left is not None and context.left.is_set():
        raise ClientLeft("The client left before the model answered")


async def unless_left(future: asyncio.Future[Any]) -> Any:
    """``future``'s result (a slot handed over, a batch's answer), unless the current request's client leaves first:
    the future is cancelled then, as a cancel of the wait would, and ClientLeft raised."""
    context = request_context.get()
    left = context.left if context is not None else None
    if left is None:
        return await future
    if not left.is_set():
        leaving = asyncio.ensure_future(left.wait())
        try:
            await asyncio.wait({future, leaving}, return_when=asyncio.FIRST_COMPLETED)
        except asyncio.CancelledError:
            future.cancel()
            raise
        finally:
            leaving.cancel()
        if future.done():
            return future.result()
    future.cancel()
    raise ClientLeft("The client left before the model answered")


@dataclass
class Call:
    """One input of a request, its output (None when the request failed) and the id of its trace."""

    trace_id: str
    input: Any
    output: Any = None


# How a request went: "ok"; "client_error" for one the client got wrong (a ValueError, errors.Refused...); else
# "error". The request log counts each (monitoring/store.py), and the API declares it (api/responses/common.py).
RequestStatus = Literal["ok", "client_error", "error"]
# Where a model is in the cache (models/cache.py's state).
ModelState = Literal["loaded", "loading", "unloaded"]
# What happened to a model, as the model events record it: loaded, failed to load, evicted for room, unloaded (by hand,
# or idle), pinned or unpinned; and the cache's limits changed.
ModelEventKind = Literal["load", "load_failed", "evict", "unload", "pin", "unpin", "limits"]


@dataclass
class RequestEvent:
    model_id: str
    task: str
    status: RequestStatus
    duration_ms: float
    # Whether the model had to be loaded first
    cold: bool
    # One per input: a batch is one request with several
    calls: list[Call]
    # The backend of a model server entry that answered; None for other models
    backend: str | None = None
    # The failure's type name, and the type with its message
    error: str | None = None
    error_message: str | None = None
    # Counted by generation results; other tasks have none
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    context: RequestContext = field(default_factory=RequestContext)
    # What the model worked through, as a forward pass counts it (BaseModel.items_in): an embedding's texts and a
    # reranker's documents each, and each input of a batch; None for a request that failed
    items: int | None = None


Sink = Callable[[RequestEvent], None]
