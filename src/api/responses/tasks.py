"""/queue: the tasks of every kind on the one queue of background work (tasks/runner.py), as the jobs, a bucket's copy
and the queue's own routes show them, and the webhooks finished jobs and eval runs are posted to."""

from typing import Any

from core.priorities import Priority
from tasks.runner import Status
from .common import Json, Out


TaskStatus = Status


class Task(Out):
    id: str
    # job, run, judge, webhook, copy, import, workflow or vectors: each kind with its own limit
    kind: str
    # What it works on: an eval run's id, a bucket or a table (workspace/name), a webhook's URL, a workflow's id
    ref: str | None
    # A job's name from GET /jobs/types, for the kind job
    job: str | None
    # The model it needs, when it needs one: tasks on loaded models go first
    model_id: str | None
    status: TaskStatus
    priority: Priority
    params: Json
    # 0..1, or null while unknown
    progress: float | None
    message: str | None
    # What it gave once it succeeded (a copy's: {remote, copied, deleted, skipped}, the files copied, the copies deleted
    # at the remote, the files skipped as their bytes are not on disk; and {with}, the copy that did its work)
    result: Any
    error: str | None
    created: float
    started: float | None
    finished: float | None
    # The schedule that started it, when one did
    schedule_id: str | None
    webhook_url: str | None
    # Times it is queued again after failing, and the seconds before the first retry (doubled for each next)
    retries: int
    retry_delay_s: float
    # Seconds a run may take, null for no limit
    timeout_s: float | None
    # Retries in a row, since the last checkpoint of work done; a queued retry waits until not_before
    retried: int
    not_before: float | None


class Queue(Out):
    tasks: list[Task]
    next: str | None = None


class WebhookDelivery(Out):
    """One delivery of an event to one URL (tasks/webhooks.py): a task, retried with backoff."""
    id: str
    event: str | None
    # The job's or run's id the event tells of
    about: str | None
    url: str | None
    # The saved endpoint it went to; null for WEBHOOK_URLS' and a task's own webhook_url
    endpoint: str | None = None
    status: TaskStatus
    # The last try's failure: still retried while queued
    error: str | None
    retried: int
    retries: int
    # When a queued retry is tried
    not_before: float | None
    created: float
    finished: float | None


class WebhookEndpoint(Out):
    """A URL saved in /admin, told of the events it names (tasks/webhooks.py)."""
    name: str
    url: str
    # The events it is told of; empty: every one
    events: list[str]
    # The variable holding its signing secret; null: WEBHOOK_SECRET signs
    secret: str | None
    # Whether that variable is set (a delivery waits while it is not)
    secret_set: bool
    # What is POSTed in place of {event, time, data}, its strings' placeholders filled; null: {event, time, data}
    body: dict[str, Any] | None = None
    description: str
    created: float
    updated: float


class Webhooks(Out):
    # WEBHOOK_URLS: told of every event
    urls: list[str]
    secret_set: bool
    # The events an endpoint may name, and "test"
    events: list[str]
    endpoints: list[WebhookEndpoint]
    # WEBHOOK_ALLOW_PRIVATE: endpoints may be on the local network
    allow_private: bool
    # The latest deliveries, newest first
    deliveries: list[WebhookDelivery]


class WebhookTestResult(Out):
    ok: bool
    status: int | None
    error: str | None
