"""
Webhooks: a POST to each configured URL when a task of a kind that names an
event (``Kind.event``) finishes, or another part of the service sends one of
the events it declared (``declare``: an alert firing, a row through a
workflow's Notify node, which may tell only the endpoints it names). The URLs are
``WEBHOOK_URLS``, told of every event; the endpoints an admin saved from
/admin (``Endpoints``, a spec each), told of the events each names (all when
it names none); and the ``webhook_url`` the task was submitted with.

A saved endpoint is the admin's, so it goes only to a public address
(core/net.py), checked when it is saved and again before each attempt, unless
WEBHOOK_ALLOW_PRIVATE lets it reach the local network. It may name the
variable holding a secret of its own (``secret``), which signs its deliveries
in place of WEBHOOK_SECRET; a delivery whose variable is not set waits, never
going out unsigned.

The body is ``{"event", "time", "data"}`` as JSON, ``time`` being when the
event happened, and ``X-Toolkit-Event`` names the event. A saved endpoint may
give a ``body`` of its own instead, a JSON object whose strings name parts of
that message (``{event}``, ``{data.name}``), for a receiver that wants its own
shape (Slack's ``{"text": ...}``, Discord's ``{"content": ...}``). Each
delivery carries the Standard Webhooks headers (https://www.standardwebhooks.com):

- ``webhook-id``, the same across the retries of one message, so a receiver can
  drop a duplicate;
- ``webhook-timestamp``, when this attempt was sent: receivers refuse a time
  far from their own clock, so each attempt is signed afresh;
- with a secret (``WEBHOOK_SECRET``, or the endpoint's own), ``webhook-signature``
  as ``v1,<base64 HMAC-SHA256 of "id.timestamp.body">``, which any Standard
  Webhooks library verifies given the secret as ``whsec_<base64 of the secret>``.

Each delivery to one URL is a task of the kind "webhook" (tasks/runner.py), a
row of the tasks table. So one still waiting when the service stops goes out at
the next start, and one the service stopped under is sent again then, with its
webhook-id. Only a 2xx answer delivers it. Any other answer, or none, is tried
again RETRIES times, the wait doubling from RETRY_DELAY_S up to an hour: about
four hours in all. 410 Gone is not tried again. Once a try at a URL times out,
one try at a time goes to it until it answers: its other deliveries fail at
once meanwhile, to be tried again later (but for a last retry, which is always
sent), so a URL that does not answer holds one of the CONCURRENCY slots, not
all. It is the URL, not its host: another URL of one server (an n8n's other
workflow) may answer while this one hangs.
Finished deliveries are kept KEEP_DAYS, then deleted (TaskRunner.prune);
GET /queue/webhooks lists the latest (``deliveries``).
"""

import base64
import collections
import hashlib
import hmac
import json
import logging
import os
import re
import time
import uuid
from typing import Any
from collections.abc import Callable, Collection, Iterable, Sequence

from pydantic import Field

from core.bodies import NoExtra
from core.priorities import Priority
from core.errors import NotFound, Refused
from core.net import check_public
from db import Database, on_pool
from db.specs import SpecStore

from .runner import Kind, TaskFailed, TaskRunner
from .store import FAILED

logger = logging.getLogger(__name__)

# The kind of task a delivery is.
KIND = "webhook"
# Times a delivery is tried again, and the wait before the first retry, doubling up to the task runner's limit of an
# hour: 30 s, then 1, 2, 4, 8, 16 and 32 minutes, then hourly; about four hours from the first try to the last.
RETRIES = 10
RETRY_DELAY_S = 30.0
# Deliveries under way at once.
CONCURRENCY = 4
# The longest one attempt may take: the client's timeout bounds each step of a request, not the whole of it.
ATTEMPT_TIMEOUT_S = 60.0
# Days a finished delivery is kept.
KEEP_DAYS = 7
# The latest deliveries GET /queue/webhooks lists, and what it shows of each besides its message.
DELIVERIES = 20
DELIVERY_FIELDS = ("status", "error", "retried", "retries", "not_before", "created", "finished")
# The event sent by hand to try a URL, which no endpoint names.
TEST = "test"
ENDPOINT = "tk_webhook_endpoint"
# A placeholder in a body template's strings: the message's event, time or data, or a field of the data by its dotted
# path ({data.state}, {data.value}). Text in braces that is not one is left as it is.
PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z0-9_-]+)*)\}")
ROOTS = ("event", "time", "data")
# The most characters a body template may have, as JSON, and the most objects and lists deep it may go.
TEMPLATE_MAX = 10_000
TEMPLATE_DEPTH = 16


class Endpoint(NoExtra):
    """A URL an admin saved in /admin, told of the events it names."""

    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$", description="Lowercase letters, digits, - and _")
    url: str = Field(..., pattern=r"^https?://", max_length=2000, description="Where each event is POSTed")
    events: list[str] = Field(default_factory=list, max_length=64,
                              description="The events it is told of (GET /queue/webhooks lists them); none: every one")
    secret: str | None = Field(None, pattern=r"^[A-Z_][A-Z0-9_]{0,127}$",
                               description="The environment variable holding its signing secret (set with PUT "
                                           "/queue/webhooks/endpoints/{name}/secret); none: WEBHOOK_SECRET signs")
    body: dict[str, Any] | None = Field(
        None, description="What is POSTed in place of {event, time, data}: a JSON object whose strings may name "
                          "{event}, {time}, {data} or a field of the data ({data.name}). A string that is one "
                          "placeholder becomes its value as it is; in other text an object is put as its JSON, "
                          "nothing as empty. None: {event, time, data}")
    description: str = Field("", max_length=500)


def depth(template: Any) -> int:
    """How many objects and lists deep a body template goes."""
    if isinstance(template, dict):
        return 1 + max(map(depth, template.values()), default=0)
    if isinstance(template, list):
        return 1 + max(map(depth, template), default=0)
    return 0


def placeholders(template: Any) -> list[str]:
    """The placeholders a body template's strings name, at any depth."""
    if isinstance(template, dict):
        return [name for value in template.values() for name in placeholders(value)]
    if isinstance(template, list):
        return [name for value in template for name in placeholders(value)]
    return PLACEHOLDER.findall(template) if isinstance(template, str) else []


def filled(template: Any, message: dict[str, Any]) -> Any:
    """``template`` with its strings' placeholders filled from ``message`` ({event, time, data}), in one pass so a
    value that holds braces is never read again: a string that is one placeholder becomes its value as it is (an
    object stays one), and in other text each is put as text, an object or a list as its JSON, nothing as empty."""
    if isinstance(template, dict):
        return {key: filled(value, message) for key, value in template.items()}
    if isinstance(template, list):
        return [filled(value, message) for value in template]
    if not isinstance(template, str):
        return template
    if whole := PLACEHOLDER.fullmatch(template):
        return _found(message, whole.group(1))

    def text(match: re.Match[str]) -> str:
        value = _found(message, match.group(1))
        return "" if value is None else value if isinstance(value, str) else json.dumps(value, default=str)
    return PLACEHOLDER.sub(text, template)


def _found(message: dict[str, Any], path: str) -> Any:
    """The part of the message a dotted path names; None for one it does not have."""
    value: Any = message
    for part in path.split("."):
        if not isinstance(value, dict):
            return None
        value = value.get(part)
    return value


class Endpoints(SpecStore):
    """The endpoints saved from /admin, by name (db/specs.py: the service's own, scope "")."""

    TABLE = ENDPOINT

    def __init__(self, database: Database, *, check_secret: Callable[[str], None]):
        super().__init__(database)
        # Refuses a variable an endpoint may not name as its secret (api/settings.py, check_secret_name).
        self.check_secret = check_secret

    @on_pool
    def list(self) -> list[dict[str, Any]]:
        return self._all("")

    async def get(self, name: str) -> dict[str, Any]:
        found = await self._run(self._find, "", name)
        if found is None:
            raise NotFound(f"No webhook endpoint {name!r}")
        return found

    @on_pool
    def save(self, endpoint: Endpoint) -> dict[str, Any]:
        if endpoint.secret:
            self.check_secret(endpoint.secret)
        return self._save("", endpoint.name, endpoint.model_dump())

    async def delete(self, name: str) -> None:
        if not await self._run(self._remove, "", name):
            raise NotFound(f"No webhook endpoint {name!r}")


class Webhooks:
    def __init__(self, urls: Iterable[str] = (), secret: str | None = None, timeout: float = 10.0, *,
                 tasks: TaskRunner, endpoints: Endpoints, allow_private: bool = False):
        self.urls: list[str] = [u.strip() for u in urls if u and u.strip()]
        self.secret = secret or None
        self.timeout = timeout
        self.endpoints = endpoints
        self.allow_private = allow_private
        # Events sent by other parts of the service than a kind's tasks ending (an alert firing).
        self.declared: list[str] = []
        self._client: Any | None = None  # httpx.AsyncClient, made on first use
        # URLs whose last try timed out, and the tries under way at each: one at a time goes to a slow one until it
        # answers.
        self._slow: set[str] = set()
        self._trying: collections.Counter[str] = collections.Counter()
        # Deliveries wait in the task table, so a restart does not lose one. A cancel lets a try under way end (no
        # stop): the client's timeout ends it soon enough.
        self.tasks = tasks
        tasks.add(Kind(KIND, run=self._attempt, concurrency=CONCURRENCY, finished=self._finished,
                       on_interrupt="resume", keep_s=KEEP_DAYS * 86400))
        # The events of the kinds that name one go out here when their tasks end.
        tasks.announce = self.send

    def declare(self, *events: str) -> None:
        """Name events this service sends besides its kinds' (an alert's), so endpoints may name them."""
        self.declared.extend(e for e in events if e not in self.declared)

    @property
    def events(self) -> list[str]:
        """Every event an endpoint may name: the kinds' and the declared ones."""
        return list(dict.fromkeys([*(kind.event for kind in self.tasks.kinds.values() if kind.event), *self.declared]))

    async def describe(self) -> dict[str, Any]:
        endpoints = await self.endpoints.list()
        return {"urls": list(self.urls), "secret_set": self.secret is not None, "events": [*self.events, TEST],
                "endpoints": [self.endpoint_info(e) for e in endpoints], "allow_private": self.allow_private}

    @staticmethod
    def endpoint_info(endpoint: dict[str, Any]) -> dict[str, Any]:
        """A saved endpoint as the API shows it: with whether its secret's variable is set."""
        secret = endpoint.get("secret")
        return {**endpoint, "secret_set": bool(secret and os.environ.get(secret))}

    async def save_endpoint(self, endpoint: Endpoint) -> dict[str, Any]:
        """Create or replace a saved endpoint, as the API shows it. Refused for an event this service never sends, a
        body template that is empty, names something other than the message's event, time and data, or is too long
        or deep, or, unless
        WEBHOOK_ALLOW_PRIVATE, a URL that is not a public address."""
        unknown = sorted(set(endpoint.events) - set(self.events))
        if unknown:
            raise Refused(f"No such event: {', '.join(unknown)} (the events are {', '.join(self.events)})")
        if endpoint.body is not None:
            if not endpoint.body:
                raise Refused("The body template is empty: leave it out to send {event, time, data}")
            if len(json.dumps(endpoint.body)) > TEMPLATE_MAX or depth(endpoint.body) > TEMPLATE_DEPTH:
                raise Refused(f"The body template is longer than {TEMPLATE_MAX} characters, or deeper than "
                              f"{TEMPLATE_DEPTH} objects and lists")
            wrong = sorted({f"{{{name}}}" for name in placeholders(endpoint.body) if name.split(".")[0] not in ROOTS})
            if wrong:
                raise Refused(f"The body template names {', '.join(wrong)}: a placeholder is {{event}}, {{time}}, "
                              f"{{data}} or a field of the data, such as {{data.name}}")
        await check_public(endpoint.url, self.allow_private)
        return self.endpoint_info(await self.endpoints.save(endpoint))

    async def delete_endpoint(self, name: str) -> None:
        """Delete a saved endpoint (NotFound for none). Its deliveries still queued go out."""
        await self.endpoints.delete(name)

    @staticmethod
    def body(event: str, data: Any, template: dict[str, Any] | None = None, at: float | None = None) -> bytes:
        """What is POSTed: ``{event, time, data}`` (``time`` ``at``, now without it), or ``template`` filled from it."""
        message = {"event": event, "time": time.time() if at is None else at, "data": data}
        return json.dumps(message if template is None else filled(template, message), default=str).encode()

    def headers(self, event: str, body: bytes, message_id: str | None = None, sent_at: int | None = None,
                secret: str | None = None) -> dict[str, str]:
        """The headers of one attempt: the message's id (new without one), the attempt's time (now without one), and
        the signature over them and the body, with ``secret`` (WEBHOOK_SECRET without one)."""
        message_id = message_id or f"msg_{uuid.uuid4().hex}"
        timestamp = str(sent_at if sent_at is not None else int(time.time()))
        headers = {
            "Content-Type": "application/json", "X-Toolkit-Event": event, "User-Agent": "ai-toolkit-webhook",
            "webhook-id": message_id, "webhook-timestamp": timestamp,
        }
        secret = secret or self.secret
        if secret:
            signed = hmac.new(secret.encode(), b".".join((message_id.encode(), timestamp.encode(), body)), hashlib.sha256)
            headers["webhook-signature"] = "v1," + base64.b64encode(signed.digest()).decode()
        return headers

    async def check_url(self, url: str | None) -> None:
        """Refused (400) for a URL the admin gave (a webhook_url, a test's) that is not public, unless it is one of
        WEBHOOK_URLS (the host's) or WEBHOOK_ALLOW_PRIVATE lets it: checked when it is given and at each try, since
        its name may resolve elsewhere since."""
        if url and url not in self.urls:
            await check_public(url, self.allow_private)

    async def hears(self, event: str, only: Collection[str] | None = None) -> bool:
        """Whether anyone is told of ``event``: WEBHOOK_URLS, or a saved endpoint that names it (or names none);
        with ``only``, one of the saved endpoints of these names."""
        endpoints = [e for e in await self.endpoints.list() if only is None or e["name"] in only]
        return (only is None and bool(self.urls)) or any(not e["events"] or event in e["events"] for e in endpoints)

    async def send(self, event: str, data: Any, extra_urls: Iterable[str | None] = ()) -> int:
        """Queue ``event`` for WEBHOOK_URLS, the saved endpoints that name it (or name none) and ``extra_urls``, a
        delivery each (one per URL); returns how many."""
        return await self.send_each(event, [data], extra_urls)

    async def send_each(self, event: str, items: Sequence[Any], extra_urls: Iterable[str | None] = (),
                        only: Collection[str] | None = None, ids: Sequence[str] | None = None,
                        priority: Priority = "normal") -> int:
        """``send`` of ``event`` once for each of ``items``, the data of each, in one write, at ``priority``; returns
        how many deliveries. ``only``: the saved endpoints of these names (that name the event or none) alone are
        told, not WEBHOOK_URLS (a workflow's Notify node's). ``ids``: each message's webhook-id, the same for a
        message sent again (a workflow's page done again), so a receiver drops the second; new ones without."""
        # A URL -> the saved endpoint it is (None: WEBHOOK_URLS' or the task's own, which are the host's or the admin's
        # for that one task). The host's win over an endpoint saved with the same URL.
        targets: dict[str, dict[str, Any] | None] = dict.fromkeys(self.urls if only is None else ())
        for endpoint in await self.endpoints.list():
            if (not endpoint["events"] or event in endpoint["events"]) and (only is None or endpoint["name"] in only):
                targets.setdefault(endpoint["url"], endpoint)
        for url in extra_urls:
            if url:
                targets.setdefault(url, None)
        if not targets:
            return 0
        at = time.time()
        asks = []
        for i, data in enumerate(items):
            message = {"event": event, "message_id": ids[i] if ids else f"msg_{uuid.uuid4().hex}",
                       # The job or run it tells of, for the list of deliveries (a workflow row's run).
                       "about": data.get("id", data.get("run")) if isinstance(data, dict) else None}
            for url, endpoint in targets.items():
                # An endpoint's name and its secret's variable, read again at each attempt (a key rotated meanwhile).
                mine = {"endpoint": endpoint["name"], "secret": endpoint.get("secret")} if endpoint else {}
                # Its body as it was when the event happened: a template changed later does not change it.
                body = self.body(event, data, endpoint.get("body") if endpoint else None, at).decode()
                asks.append({"ref": url, "params": {**message, "body": body, "url": url, **mine}, "retries": RETRIES,
                             "retry_delay_s": RETRY_DELAY_S, "timeout_s": ATTEMPT_TIMEOUT_S, "priority": priority})
        # One write for them all: an event to N receivers costs about what one to one does.
        if asks:
            await self.tasks.submit_many(KIND, asks)
        return len(asks)

    async def deliveries(self, limit: int = DELIVERIES) -> list[dict[str, Any]]:
        """The latest deliveries, newest first: what each told of, where to, and how it went."""
        rows = await self.tasks.list(limit, kind=KIND)
        return [{"id": row["id"], "event": row["params"].get("event"), "about": row["params"].get("about"),
                 "url": row["params"].get("url"), "endpoint": row["params"].get("endpoint"),
                 **{key: row[key] for key in DELIVERY_FIELDS}} for row in rows]

    def _secret_of(self, variable: str | None) -> str | None:
        """The secret a delivery is signed with: its endpoint's variable's (TaskFailed while it is not set, so it waits
        and is tried again), else WEBHOOK_SECRET."""
        if not variable:
            return self.secret
        value = os.environ.get(variable)
        if not value:
            raise TaskFailed(f"{variable}, the endpoint's secret, is not set: nothing goes out unsigned")
        return value

    async def _attempt(self, task: dict[str, Any]) -> dict[str, Any]:
        """One try at a delivery (its task's run): the status the receiver took it with, else TaskFailed, tried again
        later unless the receiver answered 410 Gone. A URL the admin gave (a saved endpoint's, a job's, a run's or a
        workflow run's ``webhook_url``) must be public, unless WEBHOOK_ALLOW_PRIVATE: checked at each try, since its
        name may resolve elsewhere since. WEBHOOK_URLS are the host's, and may be any."""
        p = task["params"]
        body = p["body"].encode()
        try:
            await self.check_url(p["url"])
        except ValueError as e:
            raise TaskFailed(str(e)) from None
        url = p["url"]
        # A last retry is sent whatever: a skip would end the delivery unsent.
        if url in self._slow and self._trying[url] and task["retried"] < task["retries"]:
            raise TaskFailed("Not tried: the URL did not answer a try in time, and another try at it is under way")
        headers = self.headers(p["event"], body, p["message_id"], secret=self._secret_of(p.get("secret")))
        self._trying[url] += 1
        try:
            outcome, timed_out = await self._post(url, body, headers)
        finally:
            self._trying[url] -= 1
            if not self._trying[url]:
                del self._trying[url]
        if timed_out:
            self._slow.add(url)
        elif outcome["status"] is not None:
            self._slow.discard(url)
        if not outcome["ok"]:
            raise TaskFailed(outcome["error"], retry=outcome["status"] != 410)
        return {"status": outcome["status"]}

    async def _finished(self, task: dict[str, Any]) -> None:
        """Log a delivery that failed for good."""
        if task["status"] == FAILED:
            p = task["params"]
            logger.warning("Webhook %s to %s failed after %d tries: %s", p["event"], p["url"], task["retried"] + 1,
                           task["error"])

    async def _post(self, url: str, body: bytes, headers: dict[str, str]) -> tuple[dict[str, Any], bool]:
        """One attempt: ``{ok, status, error}``, never raising, and whether it timed out. Only a 2xx is ok; a redirect
        is not followed."""
        import httpx

        if self._client is None:
            self._client = httpx.AsyncClient(timeout=self.timeout)
        try:
            response = await self._client.post(url, content=body, headers=headers)
        except Exception as e:  # connection errors, timeouts
            failed = {"ok": False, "status": None, "error": f"{type(e).__name__}: {str(e)[:200]}"}
            return failed, isinstance(e, httpx.TimeoutException)
        ok = 200 <= response.status_code < 300
        return {"ok": ok, "status": response.status_code, "error": None if ok else f"HTTP {response.status_code}"}, False

    async def test(self, url: str, secret: str | None = None, template: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send a ``test`` event once, now, signed with ``secret`` (WEBHOOK_SECRET without one) and in the shape of
        ``template`` when there is one, and report what the URL answered."""
        body = self.body(TEST, {"message": "Hello from the AI toolkit"}, template)
        return (await self._post(url, body, self.headers(TEST, body, secret=secret)))[0]

    async def test_endpoint(self, name: str) -> dict[str, Any]:
        """Send a ``test`` event to a saved endpoint now, as its deliveries go: to a public address unless
        WEBHOOK_ALLOW_PRIVATE, signed with its secret, in the shape of its body template."""
        endpoint = await self.get_endpoint(name)
        await check_public(endpoint["url"], self.allow_private)
        try:
            secret = self._secret_of(endpoint.get("secret"))
        except TaskFailed as e:
            return {"ok": False, "status": None, "error": str(e)}
        return await self.test(endpoint["url"], secret, endpoint.get("body"))

    async def get_endpoint(self, name: str) -> dict[str, Any]:
        return await self.endpoints.get(name)

    async def close(self) -> None:
        """Close the HTTP client. A delivery under way was stopped with the task runner; it goes out at the next start."""
        if self._client is not None:
            await self._client.aclose()
            self._client = None
