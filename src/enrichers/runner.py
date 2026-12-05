"""
Runs enrichers: renders the request, sends it, maps the reply, caches it.

Every enricher that takes the value's type runs at once (up to
``max_concurrency``), each with its own timeout, so one slow source does not
hold the others. Per enricher there is a request counter for its
``rate_limit`` and a cooldown set by a 429 from the source; lookups of one
value at once (a workflow's page of rows) share one request. A request goes
only to a public address: the host is resolved first and private, loopback
and link-local addresses are refused (ENRICH_ALLOW_PRIVATE lifts that for
sources on the local network), because the request templates are editable.
"""

import asyncio
import collections
import copy
import dataclasses
import json
import logging
import os
import re
import time
from typing import Any, Literal, get_args
from urllib.parse import quote, urljoin

import httpx

from core.errors import NotFound, Refused
from core.net import check_public
from .cache import ResultCache
from .classify import classify, normalise
from .spec import PLACEHOLDERS, EnricherSpec, EntityType, apply_filters, map_outputs, parse_rate
from .store import EnricherStore, Entry

logger = logging.getLogger(__name__)

# A result's status, as the API declares it too (api/responses/enrichers.py). workflows/nodes.py, which cannot import
# this, groups them by hand: tests/test_vocabularies.py ties the two.
Status = Literal["ok", "not_found", "error", "no_key", "disabled", "not_allowed", "rate_limited"]
OK, NOT_FOUND, ERROR, NO_KEY, DISABLED, NOT_ALLOWED, RATE_LIMITED = get_args(Status)
MAX_REPLY_BYTES = 1_000_000
MAX_REDIRECTS = 5
MAX_TEXT_RAW = 65536
DEFAULT_COOLDOWN_S = 60
USER_AGENT = "ai-toolkit-enrichers/1.0"
# What every request carries, the spec's headers added to it; all that goes on to another host a source redirects to.
HEADERS = {"User-Agent": USER_AGENT, "Accept": "application/json"}
# The placeholders of a request template (enrichers/spec.py), found in one pass.
PLACEHOLDER = re.compile("|".join(map(re.escape, PLACEHOLDERS)))


def _result(enricher: EnricherSpec, status: str, **fields) -> dict[str, Any]:
    out = {
        "enricher": enricher.name, "status": status, "outputs": {}, "raw": None, "cached": False,
        "observed_at": None, "expires_at": None, "ms": None, "http_status": None, "error": None,
        "terms": enricher.terms, "attribution": enricher.attribution,
    }
    out.update(fields)
    return out


class RateState:
    """One enricher's request times within its window, and its cooldown after a 429."""

    def __init__(self):
        self.times: collections.deque[float] = collections.deque()
        self.cooldown_until: float | None = None

    def prune(self, period_s: float) -> None:
        cutoff = time.time() - period_s
        while self.times and self.times[0] < cutoff:
            self.times.popleft()


@dataclasses.dataclass
class Asking:
    """A lookup under way and how many callers wait for it."""

    task: asyncio.Task[dict[str, Any]]
    waiting: int = 0


class EnrichService:
    def __init__(
        self,
        store: EnricherStore,
        cache: ResultCache,
        terms_allowed: list[str],
        allow_private: bool = False,
        max_concurrency: int = 8,
    ):
        self.store = store
        self.cache = cache
        self.terms_allowed = list(terms_allowed)
        self.allow_private = allow_private
        self._semaphore = asyncio.Semaphore(max_concurrency)
        self._rates: dict[str, RateState] = collections.defaultdict(RateState)
        # The lookups under way, by (enricher, type, value): a lookup of one of these awaits it rather than send its own.
        self._asking: dict[tuple[str, str, str], Asking] = {}
        self._client: httpx.AsyncClient | None = None

    # ------------------------------------------------------------------ describing
    def state(self, spec: EnricherSpec) -> dict[str, Any]:
        rate = self._rates.get(spec.name)
        limit = parse_rate(spec.rate_limit) if spec.rate_limit else None
        if rate is not None and limit is not None:
            rate.prune(limit[1])
        cooldown = rate.cooldown_until if rate is not None else None
        if cooldown is not None and cooldown <= time.time():
            cooldown = None
        return {
            "requests_in_window": len(rate.times) if rate is not None else 0,
            "limit": limit[0] if limit else None,
            "cooldown_until": cooldown,
        }

    def describe(self, entry: Entry) -> dict[str, Any]:
        spec = entry.spec
        return {
            **spec.model_dump(mode="json"),
            "builtin": entry.builtin,
            "overridden": entry.overridden,
            "secret_set": entry.secret_set,
            "allowed": spec.terms in self.terms_allowed,
            "usable": entry.usable(self.terms_allowed),
            "state": self.state(spec),
        }

    # ------------------------------------------------------------------ editing
    async def get(self, name: str) -> Entry:
        entry = await self.store.get(name)
        if entry is None:
            raise NotFound(f"No enricher named {name!r}")
        return entry

    async def save(self, spec: EnricherSpec) -> Entry:
        """Create or replace an enricher; its cached results no longer describe it, so they go."""
        entry = await self.store.save(spec)
        await self.cache.forget(spec.name)
        return entry

    async def delete(self, name: str) -> None:
        """Remove an enricher, or a built-in's saved changes (it comes back as shipped), and its cached results."""
        entry = await self.get(name)
        if entry.builtin and not entry.overridden:
            raise Refused("A built-in enricher cannot be deleted; disable it instead")
        await self.store.delete(name)
        await self.cache.forget(name)

    async def check_names(self, names: list[str]) -> None:
        """NotFound, naming it, for a name no enricher has."""
        _check_names(await self.store.all(), names)

    async def test(self, name: str, value: str, type_: EntityType | None) -> dict[str, Any]:
        """Run one enricher on a value now (no cache, even when disabled), with the request it sent, its key masked."""
        entry = await self.get(name)
        type_, value = self.resolve_value(value, type_)
        if type_ not in entry.spec.inputs:
            raise Refused(f"{name} takes {', '.join(t.value for t in entry.spec.inputs)}, and {value!r} is {type_.value}")
        sent = self.masked_request(entry.spec, type_, value)
        result = await self.run_one(entry, type_, value, force=True)
        return {"value": value, "type": type_.value, "result": result, "request": sent}

    # ------------------------------------------------------------------ running
    def resolve_value(self, value: str, type_: EntityType | None) -> tuple[EntityType, str]:
        if type_ is None:
            return classify(value)
        return type_, normalise(value, type_)

    async def enrich(
        self,
        value: str,
        type_: EntityType | None = None,
        names: list[str] | None = None,
        refresh: bool = False,
    ) -> dict[str, Any]:
        """Run every enricher taking the value's type (or the ones named: NotFound for a name no enricher has) and
        merge their outputs."""
        type_, value = self.resolve_value(value, type_)
        known = await self.store.all()
        entries = [e for e in known.values() if type_ in e.spec.inputs]
        if names is not None:
            _check_names(known, names)
            wanted = set(names)
            entries = [e for e in entries if e.name in wanted]
        results = await asyncio.gather(*(self.run_one(e, type_, value, refresh=refresh) for e in entries))
        merged: dict[str, Any] = {}
        sources: dict[str, str] = {}
        for r in results:
            if r["status"] != OK:
                continue
            for name, found in r["outputs"].items():
                if found is not None and found != "" and found != [] and name not in merged:
                    merged[name] = found
                    sources[name] = r["enricher"]
        return {"value": value, "type": type_.value, "results": list(results), "merged": merged, "sources": sources}

    async def run_one(
        self, entry: Entry, type_: EntityType, value: str, *, refresh: bool = False, force: bool = False
    ) -> dict[str, Any]:
        """One enricher's result for the value; ``force`` runs it even when disabled or not allowed, uncached."""
        spec = entry.spec
        if not force:
            if not spec.enabled:
                return _result(spec, DISABLED)
            if spec.terms not in self.terms_allowed:
                return _result(spec, NOT_ALLOWED, error=f"terms {spec.terms!r} are not in ENRICHER_TERMS")
        if entry.needs_key() and not entry.secret_set:
            return _result(spec, NO_KEY, error=f"{spec.secret} is not set")
        if not force and not refresh:
            cached = await self.cache.get(spec.name, type_.value, value)
            if cached is not None:
                return _result(spec, cached["status"], cached=True, **{k: v for k, v in cached.items() if k != "status"})
        if force:
            return await self._ask(spec, type_, value, force=True)
        # One request for every lookup of the value at once (a page of rows): each would miss the cache and count
        # against the rate limit. Shielded, so a caller that gives up does not cancel it for the others; stopped when
        # the last of them gives up (a page cancelled, a capture's timeout), so it holds no slot for nobody.
        key = (spec.name, type_.value, value)
        asking = self._asking.get(key)
        first = asking is None
        if first:
            asking = self._asking[key] = Asking(asyncio.ensure_future(self._ask(spec, type_, value)))
        asking.waiting += 1
        try:
            result = await asyncio.shield(asking.task)
        finally:
            asking.waiting -= 1
            if not asking.waiting:
                asking.task.cancel()
                if self._asking.get(key) is asking:
                    del self._asking[key]
        return result if first else copy.deepcopy(result)

    async def _ask(self, spec: EnricherSpec, type_: EntityType, value: str, force: bool = False) -> dict[str, Any]:
        """The source's answer for the value, now, cached unless ``force``."""
        blocked = self._rate_limited(spec)
        if blocked is not None:
            return _result(spec, RATE_LIMITED, error=blocked)
        started = time.monotonic()
        try:
            async with self._semaphore:
                result = await self._run_http(spec, type_, value)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # a source failing must not fail the lookup
            logger.warning("Enricher %s failed on %s: %s", spec.name, value, e)
            result = _result(spec, ERROR, error=_describe_error(e))
        result["ms"] = int((time.monotonic() - started) * 1000)
        if result["status"] in (OK, NOT_FOUND) and not force:
            now = time.time()
            result["observed_at"] = now
            result["expires_at"] = now + spec.ttl_s
            await self.cache.put(spec.name, type_.value, value, result, spec.ttl_s)
        return result

    def _rate_limited(self, spec: EnricherSpec) -> str | None:
        """Count a request against the enricher's limit; the reason when it may not run now."""
        rate = self._rates[spec.name]
        now = time.time()
        if rate.cooldown_until is not None:
            if rate.cooldown_until > now:
                return f"the source asked to slow down; trying again after {int(rate.cooldown_until - now)}s"
            rate.cooldown_until = None
        if spec.rate_limit:
            count, period = parse_rate(spec.rate_limit)
            rate.prune(period)
            if len(rate.times) >= count:
                wait = int(rate.times[0] + period - now) + 1
                return f"rate limit {spec.rate_limit} reached; next request in {wait}s"
        rate.times.append(now)
        return None

    # ------------------------------------------------------------------ HTTP
    def render(self, spec: EnricherSpec, type_: EntityType, value: str) -> dict[str, Any]:
        """The request as it would be sent: method, url, headers, params and body."""
        r = spec.request
        assert r is not None
        value = apply_filters(value, spec.value_filters)
        secret = (spec.secret and os.environ.get(spec.secret)) or ""

        def fill(template: str, encode: bool) -> str:
            # In one pass, so what goes in is never read again: a value of "{secret}" is that text, not the key. In the
            # URL each is percent-encoded, so the source reads it as it is: a key's + not as a space, its / not as a
            # path's.
            filled = {"{value}": quote(value, safe="") if encode else value,
                      "{secret}": quote(secret, safe="") if encode else secret, "{type}": type_.value}
            return PLACEHOLDER.sub(lambda m: filled[m.group(0)], template)

        params = {k: fill(v, False) for k, v in r.query.items()}
        params = {k: v for k, v in params.items() if v != ""}
        headers = dict(HEADERS)
        headers.update({k: fill(v, False) for k, v in r.headers.items()})
        headers = {k: v for k, v in headers.items() if v != ""}
        body = None
        if r.body is not None:
            body = {k: (fill(v, False) if isinstance(v, str) else v) for k, v in r.body.items()}
            body = {k: v for k, v in body.items() if v != ""}
        return {"method": r.method, "url": fill(r.url, True), "headers": headers, "params": params, "body": body,
                "body_format": r.body_format}

    def masked_request(self, spec: EnricherSpec, type_: EntityType, value: str) -> dict[str, Any]:
        """``render()`` with the secret replaced by ``***``, as written and as the URL encodes it, for showing in the
        dashboard."""
        rendered = self.render(spec, type_, value)
        secret = (spec.secret and os.environ.get(spec.secret)) or ""
        # As written (a header), as the template's URL holds it (quote()) and as the params encode it (a space as +).
        encoded = {secret, quote(secret, safe=""), str(httpx.QueryParams({"": secret}))[1:]}
        forms = sorted(encoded, key=len, reverse=True) if secret else []

        def mask(text: str) -> str:
            for form in forms:
                text = text.replace(form, "***")
            return text

        return {
            "method": rendered["method"],
            "url": mask(_full_url(rendered)),
            "headers": {k: mask(v) for k, v in rendered["headers"].items()},
        }

    def client(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(follow_redirects=False)
        return self._client

    async def _run_http(self, spec: EnricherSpec, type_: EntityType, value: str) -> dict[str, Any]:
        rendered = self.render(spec, type_, value)
        url = _full_url(rendered)
        method, headers, body = rendered["method"], rendered["headers"], rendered["body"]
        timeout = httpx.Timeout(spec.timeout)
        for _ in range(MAX_REDIRECTS + 1):
            await check_public(url, self.allow_private)
            kwargs: dict[str, Any] = {"headers": headers, "timeout": timeout}
            if body is not None and method == "POST":
                if rendered["body_format"] == "form":
                    kwargs["data"] = body
                else:
                    kwargs["json"] = body
            async with self.client().stream(method, url, **kwargs) as response:
                if response.is_redirect and "location" in response.headers:
                    after = urljoin(url, response.headers["location"])
                    if not _same_site(url, after):
                        # The spec's headers and body may hold its key, which is for the host it names, not for one
                        # the source sends the request on to: that one gets what any request carries.
                        headers, body = dict(HEADERS), None
                    url = after
                    if response.status_code == 303 or (response.status_code in (301, 302) and method == "POST"):
                        method, body = "GET", None
                    continue
                content = await self._read(response)
                return self._interpret(spec, response, content)
        return _result(spec, ERROR, error="too many redirects")

    async def _read(self, response: httpx.Response) -> bytes:
        chunks: list[bytes] = []
        size = 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > MAX_REPLY_BYTES:
                raise ValueError(f"reply longer than {MAX_REPLY_BYTES} bytes")
            chunks.append(chunk)
        return b"".join(chunks)

    def _interpret(self, spec: EnricherSpec, response: httpx.Response, content: bytes) -> dict[str, Any]:
        status = response.status_code
        reply: Any
        try:
            reply = json.loads(content) if content else None
        except ValueError:
            text = content.decode(response.encoding or "utf-8", errors="replace")
            reply = text[:MAX_TEXT_RAW]
        if status == 404:
            return _result(spec, NOT_FOUND, raw=reply, http_status=status)
        if status == 429:
            retry = response.headers.get("retry-after")
            cooldown = float(retry) if retry and retry.isdigit() else DEFAULT_COOLDOWN_S
            self._rates[spec.name].cooldown_until = time.time() + cooldown
            return _result(spec, RATE_LIMITED, raw=reply, http_status=status,
                           error=f"the source answered 429; pausing for {int(cooldown)}s")
        if status >= 400:
            detail = reply if isinstance(reply, str) else json.dumps(reply)
            return _result(spec, ERROR, raw=reply, http_status=status, error=f"HTTP {status}: {detail[:300]}")
        return _result(spec, OK, outputs=map_outputs(spec.outputs, reply), raw=reply, http_status=status)

    async def close(self) -> None:
        for asking in self._asking.values():
            asking.task.cancel()
        self._asking.clear()
        if self._client is not None:
            await self._client.aclose()
            self._client = None
        self.cache.close()


def _full_url(rendered: dict[str, Any]) -> str:
    """A rendered request's URL with its params after the query its template holds, which is left as written: parsed
    and encoded again, its + would become a space's, and a key written there another text."""
    url = httpx.URL(rendered["url"])
    if not rendered["params"]:
        return str(url)
    params = str(httpx.QueryParams(rendered["params"])).encode()
    return str(url.copy_with(query=url.query + b"&" + params if url.query else params))


def _check_names(known: dict[str, Entry], names: list[str]) -> None:
    for name in names:
        if name not in known:
            raise NotFound(f"No enricher named {name!r}")


def _same_site(before: str, after: str) -> bool:
    """Whether a redirect from ``before`` to ``after`` stays with the same host: its scheme and port, or the same host
    moved up from http to https on their default ports."""
    a, b = httpx.URL(before), httpx.URL(after)
    if a.host != b.host:
        return False
    return (a.scheme, a.port) == (b.scheme, b.port) or (a.scheme, b.scheme, a.port, b.port) == ("http", "https", None, None)


def _describe_error(e: Exception) -> str:
    if isinstance(e, (asyncio.TimeoutError, httpx.TimeoutException)):
        return "the source did not answer in time"
    if isinstance(e, ValueError):
        return str(e)[:300]
    return f"{type(e).__name__}: {e}"[:300]
