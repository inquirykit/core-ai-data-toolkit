"""
/queue: every kind of background work on the one task queue (tasks/runner.py), in one list: jobs, eval runs and
judging, webhook deliveries, bucket copies, imports into tables, vector fills, backups and workflow runs, each a
task of its kind.

A kind's own routes say more of its tasks (a job's log and files, a run's scores, a workflow run's counts); here they
are the one record (Task). All of it needs the admin key.
"""


from typing import Any

from fastapi import APIRouter, Query, Response
from pydantic import Field

from core.bodies import NoExtra
from core.errors import Refused
from tasks.runner import public
from tasks.webhooks import Endpoint
from . import audit, deps
from . import responses
from .settings import SecretRequest, save_secret

router = APIRouter(prefix="/queue", tags=["queue"], dependencies=deps.ADMIN)


@router.get("", **responses.answering(responses.Queue))
async def list_tasks(
    tasks: deps.Tasks,
    kind: str | None = Query(None, max_length=32, description="Only tasks of this kind (job, run, workflow...)"),
    status: list[responses.TaskStatus] | None = Query(None),
    ref: str | None = Query(None, max_length=500, description="Only tasks working on this (a run's id, a bucket)"),
    limit: int = Query(50, ge=1, le=500),
    cursor: deps.Cursor = None,
):
    """The tasks of every kind, newest first, a page at a time; ``status`` given more than once takes any of them
    (``?status=queued&status=running``: the work not done yet). Ended ones are kept as their kind says (a job until
    it is deleted, a webhook delivery for days)."""
    rows, after = await tasks.page(limit, cursor, kind=kind, statuses=status or (), ref=ref)
    return responses.page("tasks", [public(row) for row in rows], after)


@router.get("/schedules", **responses.answering(responses.Schedules))
async def list_schedules(scheduler: deps.Schedules):
    """Every schedule of every kind, with its next and last run and the last task's status: a job's, an eval run's
    (``job`` is its dataset), a workflow's trigger (``job`` is the workflow) and the backup's. Each is changed where it
    is made: /jobs/schedules, /admin/evals/schedules, its workflow, /admin/backups/schedule."""
    return {"schedules": await scheduler.list()}


@router.post("/{id}/cancel", **responses.answering(responses.Task))
async def cancel_task(tasks: deps.Tasks, id: str):
    """Cancel a queued task, or stop a running one and wait for it to end; one that ended is left as it is. A kind's
    own cancel may do more (an eval run's stops its judging too). A webhook delivery under way is let finish, and a
    bucket's copy is asked for again at the next upload or hourly check while its files wait."""
    return public(await tasks.cancel(id))


# ---------------------------------------------------------------- webhooks
class WebhookTest(NoExtra):
    url: str | None = Field(None, min_length=1, max_length=2000, description="A URL to try")
    endpoint: str | None = Field(None, max_length=64, description="Or a saved endpoint, signed with its own secret")


@router.get("/webhooks", **responses.answering(responses.Webhooks))
async def webhooks(hooks: deps.Webhooks):
    """Where events go and how: WEBHOOK_URLS (told of every event), whether WEBHOOK_SECRET is set, the endpoints saved
    here with the events each is told of, the event names, and the latest deliveries with how each went (those still
    retried are queued, with the last try's error), each delivery a task of its own."""
    return {**await hooks.describe(), "deliveries": await hooks.deliveries()}


@router.put("/webhooks/endpoints/{name}", **responses.answering(responses.WebhookEndpoint))
async def put_endpoint(hooks: deps.Webhooks, name: str, endpoint: Endpoint) -> dict[str, Any]:
    """Create or replace an endpoint: a URL told of the events it names (every one when none), sent ``{event, time,
    data}`` or its own ``body`` template filled from it (``{"text": "{event}: {data.name}"}`` for Slack). 400 for an
    event the service never sends, a template placeholder other than {event}, {time}, {data} and {data.<field>}, a URL
    that is not a public address (unless WEBHOOK_ALLOW_PRIVATE), and a ``secret`` that names a setting of the
    service, a provider's key or a variable its child processes get."""
    if endpoint.name != name:
        raise Refused(f"The body names {endpoint.name!r}, the path {name!r}")
    return await hooks.save_endpoint(endpoint)


@router.delete("/webhooks/endpoints/{name}", status_code=204, response_class=Response)
async def delete_endpoint(hooks: deps.Webhooks, name: str):
    """Delete an endpoint. Its deliveries still queued go out; its secret's variable stays saved."""
    await hooks.delete_endpoint(name)


@router.put("/webhooks/endpoints/{name}/secret", **responses.answering(responses.SecretSaved))
async def put_endpoint_secret(hooks: deps.Webhooks, keys: deps.Keys, name: str, body: SecretRequest) -> dict[str, Any]:
    """Save the endpoint's signing secret, encrypted, in the variable its ``secret`` names; it takes effect at once.
    400 when it names none, or a setting, a provider's key or a variable child processes get; 503 without a master
    key (SECRETS_MASTER_KEY)."""
    variable = (await hooks.get_endpoint(name)).get("secret")
    if not variable:
        raise Refused(f"{name} names no secret: give it one first")
    value = body.value.strip()
    await save_secret(keys, variable, value)
    return {"secret": variable, "secret_set": bool(value)}


@router.post("/webhooks/test", **responses.answering(responses.WebhookTestResult))
@audit.reads
async def test_webhook(hooks: deps.Webhooks, body: WebhookTest):
    """Send a ``test`` event now, to a URL or a saved endpoint (in its body template's shape, ``data.message`` its
    text), and report what it answered. A URL that is not one of WEBHOOK_URLS, and an endpoint, must be a public
    address unless WEBHOOK_ALLOW_PRIVATE (400)."""
    if (body.url is None) == (body.endpoint is None):
        raise Refused("Give url or endpoint")
    if body.endpoint is not None:
        return await hooks.test_endpoint(body.endpoint)
    assert body.url is not None
    await hooks.check_url(body.url)
    return await hooks.test(body.url)
