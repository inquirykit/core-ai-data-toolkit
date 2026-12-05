"""Enrichers: specs, value classification, the store, the cache, the runner and the routes.

Sources are faked with httpx.MockTransport, so nothing leaves the machine.
"""

import asyncio
import json
import os
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from enrichers import EnricherSpec, EnrichService, EnricherStore, EntityType, ResultCache, classify
from enrichers.spec import apply_filters, map_outputs, parse_rate, parse_ttl
from enrichers.store import Entry
from api.settings import check_secret_name
from core.errors import Refused
from tests.waits import until_async


def spec(name="geo", **changes):
    base = {
        "name": name,
        "inputs": ["ipv4"],
        "ttl": "1h",
        "request": {"url": "https://geo.test/{value}"},
        "outputs": {"country": "country.code", "asn": "asn"},
    }
    base.update(changes)
    return EnricherSpec.model_validate(base)


# ----------------------------------------------------------------- specs and values
def test_spec_parses_ttl_and_rate():
    assert parse_ttl("90s") == 90 and parse_ttl("24h") == 86400 and parse_ttl("7d") == 7 * 86400
    assert parse_rate("1000/day") == (1000, 86400) and parse_rate("45/min") == (45, 60)
    assert spec(ttl="15m").ttl_s == 900


@pytest.mark.parametrize(
    "changes, complaint",
    [
        ({"name": "Bad Name"}, "name"),
        ({"ttl": "soon"}, "ttl"),
        ({"rate_limit": "lots"}, "rate_limit"),
        ({"request": {"url": "ftp://x"}}, "url"),
        ({"request": {"url": "https://x", "body": {"a": "b"}}}, "POST"),
        ({"outputs": {"ok": "[invalid"}}, "JMESPath"),
        ({"request": {"url": "https://x/{secret}"}}, "secret"),
        ({"request": None}, "request"),
        ({"inputs": []}, "inputs"),
    ],
)
def test_spec_rejects(changes, complaint):
    with pytest.raises(ValueError) as e:
        spec(**changes)
    assert complaint in str(e.value)


def test_classify_values():
    assert classify("8.8.8.8") == (EntityType.IPV4, "8.8.8.8")
    assert classify("1.2.3[.]4") == (EntityType.IPV4, "1.2.3.4")
    assert classify("2001:db8::1") == (EntityType.IPV6, "2001:db8::1")
    assert classify("10.0.0.0/8") == (EntityType.CIDR, "10.0.0.0/8")
    assert classify("as15169") == (EntityType.ASN, "AS15169")
    assert classify("Example.COM.") == (EntityType.DOMAIN, "example.com")
    assert classify("hxxps://evil[.]example/x") == (EntityType.URL, "https://evil.example/x")
    assert classify("Bob@Example.com") == (EntityType.EMAIL, "bob@example.com")
    assert classify("cve-2024-3094") == (EntityType.CVE, "CVE-2024-3094")
    assert classify("D41D8CD98F00B204E9800998ECF8427E") == (EntityType.MD5, "d41d8cd98f00b204e9800998ecf8427e")
    assert classify("a" * 40)[0] == EntityType.SHA1 and classify("0" * 64)[0] == EntityType.SHA256
    assert classify("1A1zP1eP5QGefi2DMPTfTL5SLmv7DivfNa")[0] == EntityType.CRYPTO_WALLET
    assert classify("0x" + "a" * 40)[0] == EntityType.CRYPTO_WALLET
    assert classify("+1 (415) 555-0100") == (EntityType.PHONE, "+14155550100")
    assert classify("Apple Inc") == (EntityType.GENERIC, "Apple Inc")


# ----------------------------------------------------------------- store
def test_store_overrides_and_restores_builtins(own_db):
    store = EnricherStore(own_db, check_secret=check_secret_name)
    assert {"ipwhois", "cve", "hashlookup"} <= set(run(store.all()))
    entry = run(store.get("ipwhois"))
    assert entry.builtin and not entry.overridden
    changed = entry.spec.model_copy(update={"enabled": False, "ttl": "2d"})
    saved = run(store.save(changed))
    assert saved.builtin and saved.overridden and not saved.spec.enabled
    # Kept in the database: a store opened later (the service restarted) has it.
    assert run(EnricherStore(own_db, check_secret=check_secret_name).get("ipwhois")).spec.ttl == "2d"
    assert run(store.delete("ipwhois")) and run(store.get("ipwhois")).spec.enabled
    # The operator's own enrichers are not built-in; one saved that no longer fits the spec is skipped, not fatal.
    run(store.save(spec("mine")))
    assert not run(store.get("mine")).builtin
    run(store._run(store._save, "", "broken", {"name": "broken", "inputs": ["nonsense"]}))
    assert "mine" in run(EnricherStore(own_db, check_secret=check_secret_name).all()) and "broken" not in run(EnricherStore(own_db, check_secret=check_secret_name).all())


def test_reverse_ptr_filter():
    assert apply_filters("1.2.3.4", ["reverse_ptr"]) == "4.3.2.1.in-addr.arpa"
    assert apply_filters("2001:db8::1", ["reverse_ptr"]).endswith(".8.b.d.0.1.0.0.2.ip6.arpa")
    assert apply_filters(" Ada@Example.com ", ["strip", "lower", "md5"]) == "3e3417d7ef77d5932a6734b916515ed5"


def test_entry_usability(monkeypatch):
    keyed = spec(secret="GEO_KEY", request={"url": "https://geo.test/{value}", "headers": {"Key": "{secret}"}})
    monkeypatch.delenv("GEO_KEY", raising=False)
    assert Entry(keyed, True, False).needs_key() and not Entry(keyed, True, False).usable(["open"])
    monkeypatch.setenv("GEO_KEY", "k")
    assert Entry(keyed, True, False).usable(["open"])
    assert not Entry(spec(terms="non_commercial"), True, False).usable(["open"])
    optional = keyed.model_copy(update={"secret_optional": True})
    monkeypatch.delenv("GEO_KEY")
    assert Entry(optional, True, False).usable(["open"])


# ----------------------------------------------------------------- cache
REPLIES = ["plain text", [1, "two", {"three": 3}], {"nested": {"deep": [None, 1.5]}}, {"@context": "https://schema.org", "@type": "Thing"},
           {"id": 2 ** 64}]


@pytest.fixture
def cache(own_db):
    from db.tables import TableStore

    store = ResultCache(own_db, TableStore(own_db))
    yield store
    store.close()


def test_cache_keeps_a_reply_as_it_came(cache):
    """Text, lists, JSON-LD (a top-level @type) and big integers: kept as they came."""
    for n, raw in enumerate(REPLIES):
        asyncio.run(cache.put("geo", "ipv4", f"10.0.0.{n}", {"status": "ok", "outputs": {"n": n}, "raw": raw}, ttl_s=60))
    assert [asyncio.run(cache.get("geo", "ipv4", f"10.0.0.{n}"))["raw"] for n in range(len(REPLIES))] == REPLIES


def test_cache_expires(cache):
    result = {"status": "ok", "outputs": {"a": 1}, "raw": {"a": 1}, "http_status": 200}
    asyncio.run(cache.put("geo", "ipv4", "1.1.1.1", result, ttl_s=60))
    hit = asyncio.run(cache.get("geo", "ipv4", "1.1.1.1"))
    assert hit["outputs"] == {"a": 1} and hit["expires_at"] > time.time()
    asyncio.run(cache.put("geo", "ipv4", "2.2.2.2", result, ttl_s=0))
    assert asyncio.run(cache.get("geo", "ipv4", "2.2.2.2")) is None
    assert asyncio.run(cache.forget("geo")) == 2


# ----------------------------------------------------------------- runner
class FakeSource:
    """An httpx transport standing in for every source; records what it was asked."""

    def __init__(self):
        self.requests = []
        self.status = 200
        self.reply = {"country": {"code": "NL"}, "asn": 1136}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path.endswith("/redirect"):
            return httpx.Response(302, headers={"location": "https://geo.test/after"})
        if request.url.path.endswith("/moved"):
            return httpx.Response(307, headers={"location": "https://other.test/after"})
        if request.url.path.endswith("/missing"):
            return httpx.Response(404, json={"error": "no such thing"})
        if request.url.path.endswith("/busy"):
            return httpx.Response(429, headers={"retry-after": "30"})
        if request.url.path.endswith("/text"):
            return httpx.Response(200, text="plain words")
        return httpx.Response(self.status, json=self.reply)


@pytest.fixture
def service(own_db, cache):
    store = EnricherStore(own_db, check_secret=check_secret_name)
    svc = EnrichService(store, cache, ["open", "attribution"], allow_private=True)
    source = FakeSource()
    svc._client = httpx.AsyncClient(transport=httpx.MockTransport(source))
    svc.source = source
    return svc


def run(coro):
    return asyncio.run(coro)


def test_runner_maps_and_caches(service):
    entry = Entry(spec(), False, False)
    first = run(service.run_one(entry, EntityType.IPV4, "1.1.1.1"))
    assert first["status"] == "ok" and first["outputs"] == {"country": "NL", "asn": 1136}
    assert first["raw"]["asn"] == 1136 and not first["cached"] and first["http_status"] == 200
    assert str(service.source.requests[0].url) == "https://geo.test/1.1.1.1"
    second = run(service.run_one(entry, EntityType.IPV4, "1.1.1.1"))
    assert second["cached"] and len(service.source.requests) == 1
    third = run(service.run_one(entry, EntityType.IPV4, "1.1.1.1", refresh=True))
    assert not third["cached"] and len(service.source.requests) == 2


def test_runner_renders_placeholders(service, monkeypatch):
    monkeypatch.setenv("GEO_KEY", "s3cret")
    s = spec(
        secret="GEO_KEY",
        value_filters=["upper"],
        inputs=["ipv4", "md5"],
        request={
            "method": "POST",
            "url": "https://geo.test/{type}/{value}",
            "query": {"token": "{secret}", "empty": ""},
            "headers": {"X-Key": "{secret}"},
            "body": {"q": "{value}", "fixed": 1},
        },
    )
    run(service.run_one(Entry(s, False, False), EntityType.MD5, "abc def"))
    sent = service.source.requests[-1]
    assert str(sent.url) == "https://geo.test/md5/ABC%20DEF?token=s3cret"
    assert sent.headers["x-key"] == "s3cret" and json.loads(sent.content) == {"q": "ABC DEF", "fixed": 1}
    masked = service.masked_request(s, EntityType.MD5, "abc def")
    assert "s3cret" not in json.dumps(masked) and "***" in masked["url"]


def test_a_key_shown_is_masked_however_the_request_encodes_it(service, monkeypatch):
    key = "a+b/c=d e&f"
    monkeypatch.setenv("GEO_KEY", key)
    s = spec(secret="GEO_KEY", request={"url": "https://geo.test/{value}", "query": {"token": "{secret}"},
                                        "headers": {"X-Key": "{secret}"}})
    masked = service.masked_request(s, EntityType.IPV4, "1.1.1.1")
    # In the query string the key is percent-encoded (a%2Bb%2Fc%3Dd+e%26f): that is masked too.
    assert masked["url"] == "https://geo.test/1.1.1.1?token=***" and masked["headers"]["X-Key"] == "***"
    # And in the path, encoded as the path is (p%C3%A4$$%20word).
    monkeypatch.setenv("GEO_KEY", "pä$$ word")
    in_path = spec(secret="GEO_KEY", request={"url": "https://geo.test/{secret}/{value}"})
    assert service.masked_request(in_path, EntityType.IPV4, "1.1.1.1")["url"] == "https://geo.test/***/1.1.1.1"


def test_a_query_written_in_the_url_is_sent_beside_the_specs_params(service, monkeypatch):
    monkeypatch.setenv("GEO_KEY", "s3cret")
    s = spec(secret="GEO_KEY", request={"url": "https://geo.test/{value}?token={secret}&fmt=json",
                                        "query": {"lang": "en"}})
    run(service.run_one(Entry(s, False, False), EntityType.IPV4, "1.1.1.1"))
    assert str(service.source.requests[-1].url) == "https://geo.test/1.1.1.1?token=s3cret&fmt=json&lang=en"
    shown = service.masked_request(s, EntityType.IPV4, "1.1.1.1")["url"]
    assert shown == "https://geo.test/1.1.1.1?token=***&fmt=json&lang=en"


def test_a_key_in_the_url_is_sent_encoded_so_the_source_reads_it_as_it_is(service, monkeypatch):
    """A base64 key's + would be a space to the source, its / a new path segment."""
    monkeypatch.setenv("GEO_KEY", "s3+cr/et=")
    s = spec(secret="GEO_KEY", request={"url": "https://geo.test/{secret}/{value}?k={secret}", "query": {"q": "x"}})
    run(service.run_one(Entry(s, False, False), EntityType.IPV4, "1.1.1.1"))
    sent = service.source.requests[-1].url
    assert sent.raw_path.decode().startswith("/s3%2Bcr%2Fet%3D/1.1.1.1?") and sent.params["k"] == "s3+cr/et="
    shown = service.masked_request(s, EntityType.IPV4, "1.1.1.1")["url"]
    assert shown == "https://geo.test/***/1.1.1.1?k=***&q=x"


def test_a_value_naming_a_placeholder_is_sent_as_written_never_as_the_key(service, monkeypatch):
    monkeypatch.setenv("GEO_KEY", "s3cret")
    s = spec(secret="GEO_KEY", inputs=["ipv4"], request={
        "method": "POST", "url": "https://geo.test/{value}", "query": {"q": "{value}", "token": "{secret}"},
        "headers": {"X-Key": "{secret}", "X-Asked": "{value}"}, "body": {"q": "{value}"},
    })
    rendered = service.render(s, EntityType.IPV4, "{secret} {type}")
    # The value is filled in once and never read again: the key goes only where the template puts it.
    assert rendered["params"] == {"q": "{secret} {type}", "token": "s3cret"}
    assert rendered["headers"]["X-Asked"] == "{secret} {type}" and rendered["body"] == {"q": "{secret} {type}"}
    assert "s3cret" not in rendered["url"]


def test_runner_statuses(service, monkeypatch):
    def one(**changes):
        return run(service.run_one(Entry(spec(**changes), False, False), EntityType.IPV4, "1.1.1.1"))

    assert one(request={"url": "https://geo.test/missing"})["status"] == "not_found"
    busy = one(name="busy", request={"url": "https://geo.test/busy"})
    assert busy["status"] == "rate_limited" and "429" in busy["error"]
    # The cooldown the 429 set holds the next request back without sending it.
    again = one(name="busy", request={"url": "https://geo.test/busy"})
    assert again["status"] == "rate_limited" and "slow down" in again["error"]
    assert service.state(spec(name="busy"))["cooldown_until"] > time.time()
    text = one(name="text", request={"url": "https://geo.test/text"})
    assert text["status"] == "ok" and text["raw"] == "plain words" and text["outputs"] == {"country": None, "asn": None}
    assert one(name="off", enabled=False)["status"] == "disabled"
    assert one(name="nc", terms="non_commercial")["status"] == "not_allowed"
    monkeypatch.delenv("GEO_KEY", raising=False)
    keyed = one(name="keyed", secret="GEO_KEY", request={"url": "https://geo.test/x", "headers": {"K": "{secret}"}})
    assert keyed["status"] == "no_key"
    followed = one(name="redir", request={"url": "https://geo.test/redirect"})
    assert followed["status"] == "ok" and str(service.source.requests[-1].url) == "https://geo.test/after"


def test_a_redirect_to_another_host_carries_none_of_the_specs_headers_or_body(service, monkeypatch):
    monkeypatch.setenv("GEO_KEY", "s3cret")
    s = spec(secret="GEO_KEY", request={"method": "POST", "url": "https://geo.test/moved",
                                        "headers": {"X-Api-Key": "{secret}"}, "body": {"key": "{secret}"}})
    assert run(service.run_one(Entry(s, False, False), EntityType.IPV4, "1.1.1.1"))["status"] == "ok"
    first, after = service.source.requests[-2:]
    assert first.headers["x-api-key"] == "s3cret" and b"s3cret" in first.content
    # A 307 keeps the method: the other host gets what any request carries, not the key.
    assert after.url.host == "other.test" and after.method == "POST"
    assert "x-api-key" not in after.headers and after.content == b"" and after.headers["user-agent"]


def test_runner_rate_limit(service):
    entry = Entry(spec(rate_limit="2/min"), False, False)
    for i in range(2):
        assert run(service.run_one(entry, EntityType.IPV4, f"1.1.1.{i}"))["status"] == "ok"
    third = run(service.run_one(entry, EntityType.IPV4, "1.1.1.9"))
    assert third["status"] == "rate_limited" and "2/min" in third["error"]
    assert service.state(entry.spec) == {"requests_in_window": 2, "limit": 2, "cooldown_until": None}


@pytest.mark.parametrize("first, location, kept", [
    ("http://geo.test/x", "https://geo.test/x", True),  # the same host, upgraded to https
    ("https://geo.test/x", "https://geo.test:443/y", True),
    ("https://geo.test/x", "/y", True),
    ("https://geo.test/x", "http://geo.test/x", False),  # down to http: the key would go in the clear
    ("http://geo.test:8080/x", "https://geo.test/x", False),
    ("https://geo.test/x", "https://www.geo.test/y", False),
])
def test_what_a_redirect_keeps_the_key_for(service, monkeypatch, first, location, kept):
    monkeypatch.setenv("GEO_KEY", "s3cret")
    seen = []

    def source(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(301, headers={"location": location})
        return httpx.Response(200, json={})

    service._client = httpx.AsyncClient(transport=httpx.MockTransport(source))
    s = spec(secret="GEO_KEY", request={"url": first, "headers": {"X-Api-Key": "{secret}"}})
    assert run(service.run_one(Entry(s, False, False), EntityType.IPV4, "1.1.1.1"))["status"] == "ok"
    assert ("x-api-key" in seen[-1].headers) is kept


def test_lookups_of_one_value_at_once_share_one_request(service):
    """A workflow's Enrich node asks for a page's rows at once: rows of one value wait for one request, not each its
    own against the rate limit."""
    asked = []

    async def slow(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        await asyncio.sleep(0.1)
        return httpx.Response(200, json={"country": {"code": "NL"}, "asn": 1136})

    service._client = httpx.AsyncClient(transport=httpx.MockTransport(slow))
    entry = Entry(spec(rate_limit="5/min"), False, False)

    async def lookups():
        return await asyncio.gather(*(service.run_one(entry, EntityType.IPV4, "1.1.1.1") for _ in range(20)))

    results = run(lookups())
    assert len(asked) == 1 and {r["status"] for r in results} == {"ok"}
    # Each caller has its own result to change.
    results[0]["outputs"]["country"] = "changed"
    assert results[1]["outputs"]["country"] == "NL"


def test_a_shared_lookup_nobody_waits_for_any_more_is_stopped(service):
    """Callers that give up (a cancelled workflow page, an evidence capture's timeout) stop the lookups they shared:
    no request goes out after, the slots are free, and the next lookup of the value asks again."""
    asked = []

    async def never(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        await asyncio.sleep(3600)
        return httpx.Response(200, json={})

    service._client = httpx.AsyncClient(transport=httpx.MockTransport(never))
    entry = Entry(spec(), False, False)
    slots = service._semaphore._value

    async def go():
        page = asyncio.gather(*(service.run_one(entry, EntityType.IPV4, f"1.1.1.{i}") for i in range(3 * slots)))
        await until_async(lambda: len(asked) == slots, what="the first lookups to be sent")
        page.cancel()
        with pytest.raises(asyncio.CancelledError):
            await page
        await asyncio.sleep(0.05)
        assert len(asked) == slots and service._semaphore._value == slots and not service._asking
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(service.run_one(entry, EntityType.IPV4, "1.1.1.0"), 0.05)
        assert asked[-1] == "/1.1.1.0" and len(asked) == slots + 1
        # One left going when the service stops is stopped too.
        going = asyncio.ensure_future(service.run_one(entry, EntityType.IPV4, "2.2.2.2"))
        await until_async(lambda: asked[-1] == "/2.2.2.2", what="the lookup to be sent")
        await service.close()
        with pytest.raises(asyncio.CancelledError):
            await going

    run(go())


def test_runner_refuses_private_hosts(own_db, cache):
    svc = EnrichService(EnricherStore(own_db, check_secret=check_secret_name), cache, ["open"], allow_private=False)
    entry = Entry(spec(request={"url": "http://127.0.0.1:9/x"}), False, False)
    result = run(svc.run_one(entry, EntityType.IPV4, "1.1.1.1"))
    assert result["status"] == "error" and "not a public address" in result["error"]
    run(svc.close())


def test_enrich_merges_sources(service):
    run(service.store.save(spec("a", outputs={"country": "country.code"})))
    run(service.store.save(spec("b", outputs={"country": "'XX'", "asn": "asn"})))
    run(service.store.save(spec("other", inputs=["domain"])))
    read, store_all = [], service.store.all
    service.store.all = lambda: read.append(1) or store_all()
    out = run(service.enrich("1.1.1[.]1", names=["a", "b"]))
    assert len(read) == 1  # the names checked against the enrichers it read
    assert out["type"] == "ipv4" and out["value"] == "1.1.1.1"
    assert [r["enricher"] for r in out["results"]] == ["a", "b"]
    assert out["merged"] == {"country": "NL", "asn": 1136} and out["sources"] == {"country": "a", "asn": "b"}


def test_reverse_dns_is_a_request_like_the_others(service):
    spec = run(service.store.get("ptr")).spec
    sent = service.render(spec, EntityType.IPV4, "1.1.1.1")
    assert sent["url"] == "https://cloudflare-dns.com/dns-query"
    assert sent["params"] == {"name": "1.1.1.1.in-addr.arpa", "type": "PTR"}
    reply = {"Status": 0, "Answer": [{"name": "1.1.1.1.in-addr.arpa", "type": 12, "data": "one.one.one.one."}]}
    assert map_outputs(spec.outputs, reply) == {"hostname": "one.one.one.one.", "names": ["one.one.one.one."], "status": 0}


# ----------------------------------------------------------------- routes
@pytest.fixture
def client():
    from api import app as app_module

    with TestClient(app_module.app) as c:
        service = app_module.app.state.enrichers
        source = FakeSource()
        service._client = httpx.AsyncClient(transport=httpx.MockTransport(source))
        service.allow_private = True
        c.source = source
        yield c
        for name in ("geo", "mine"):
            c.portal.call(service.store.delete, name)
        c.portal.call(service.cache.forget)


def test_routes_list_and_edit(client):
    listing = client.get("/enrichers").json()
    names = {e["name"]: e for e in listing["enrichers"]}
    assert "ipwhois" in names and names["ipwhois"]["builtin"] and names["ipwhois"]["usable"]
    assert names["abuseipdb"]["secret_set"] is False and names["abuseipdb"]["usable"] is False
    assert names["ptr"]["builtin"] and "ipv4" in listing["types"]

    body = spec("geo").model_dump(mode="json")
    saved = client.put("/enrichers/geo", json=body)
    assert saved.status_code == 200 and saved.json()["builtin"] is False
    assert client.put("/enrichers/other", json=body).status_code == 400
    assert client.put("/enrichers/geo", json={**body, "ttl": "never"}).status_code == 422
    assert client.put("/enrichers/geo", json={**body, "kind": "local"}).status_code == 422

    assert client.get("/enrichers/geo").json()["name"] == "geo"
    assert client.delete("/enrichers/ipwhois").status_code == 400  # unchanged built-in
    changed = client.put("/enrichers/ipwhois", json=_spec_only({**names["ipwhois"], "enabled": False}))
    assert changed.status_code == 200 and changed.json()["overridden"] and not changed.json()["enabled"]
    assert client.delete("/enrichers/ipwhois").status_code == 204
    assert client.get("/enrichers/ipwhois").json()["enabled"] is True
    assert client.delete("/enrichers/geo").status_code == 204
    assert client.get("/enrichers/geo").status_code == 404


def test_a_key_named_from_the_dashboard_stays_out_of_child_processes(client):
    """An enricher saved while the service runs names its key; jobs and model servers started after do not get it."""
    from core import procs

    variable = "TK_TEST_ENRICHER_KEY"
    try:
        assert client.put("/enrichers/mine", json=spec("mine", secret=variable).model_dump(mode="json")).status_code == 200
        assert client.put("/enrichers/mine/secret", json={"value": "s3cret"}).status_code == 200
        assert os.environ.get(variable) == "s3cret"
        assert variable not in procs.child_env() and variable not in procs.python_env(False)
    finally:
        os.environ.pop(variable, None)


@pytest.mark.parametrize("variable", ["ADMIN_API_KEY", "WEBHOOK_SECRET", "SECRETS_MASTER_KEY", "PROVIDER_CLOUD_API_KEY"])
def test_an_enricher_cannot_name_a_setting_or_a_providers_key(client, variable):
    """Saving its key would change the setting, and its request would carry the value to the enricher's own URL."""
    body = spec("mine", secret=variable, request={"url": "https://geo.test/{value}", "headers": {"K": "{secret}"}})
    r = client.put("/enrichers/mine", json=body.model_dump(mode="json"))
    assert r.status_code == 400 and variable in r.json()["detail"]
    assert client.get("/enrichers/mine").status_code == 404


@pytest.mark.parametrize("variable", ["HTTP_PROXY", "SSL_CERT_FILE", "PATH", "MODEL_SERVERS_ALLOW_COMMANDS", "HF_TOKEN"])
def test_a_secrets_name_says_it_is_a_key(own_db, variable):
    """Saved, HTTP_PROXY would send every provider's key on a plain http:// URL through a proxy of the admin's choosing.
    One stored before the check is held to it too: it is skipped."""
    with pytest.raises(ValueError, match="secret"):
        spec(secret=variable)
    store = EnricherStore(own_db, check_secret=check_secret_name)
    run(store._run(store._save, "", "mine", {**spec("mine").model_dump(mode="json"), "secret": variable}))
    assert "mine" not in run(EnricherStore(own_db, check_secret=check_secret_name).all())


@pytest.mark.parametrize("variable", ["ADMIN_API_KEY", "PROVIDER_OPENAI_API_KEY"])
def test_saving_a_key_checks_the_name_the_enricher_holds(client, variable):
    """An enricher saved before the check names a setting or a provider's key: its key route must not set it."""
    from api import app as app_module

    store = app_module.app.state.enrichers.store
    client.portal.call(store._put, spec("mine").model_copy(update={"secret": variable}))
    before = os.environ.get(variable)
    r = client.put("/enrichers/mine/secret", json={"value": "the-new-key"})
    assert r.status_code == 400 and variable in r.json()["detail"]
    assert os.environ.get(variable) == before


def _spec_only(info):
    return {k: v for k, v in info.items() if k not in ("builtin", "overridden", "secret_set", "allowed", "usable", "state")}


def test_routes_enrich_and_test(client, monkeypatch):
    body = spec("geo").model_dump(mode="json")
    assert client.put("/enrichers/geo", json=body).status_code == 200
    out = client.post("/enrich", json={"value": "9.9.9.9", "enrichers": ["geo"]}).json()
    assert out["type"] == "ipv4" and out["results"][0]["outputs"]["country"] == "NL" and out["merged"]["asn"] == 1136
    assert client.post("/enrich", json={"value": "9.9.9.9", "enrichers": ["nope"]}).status_code == 404
    assert client.post("/enrich", json={"value": "9.9.9.9", "type": "domain", "enrichers": ["geo"]}).json()["results"] == []

    tested = client.post("/enrichers/geo/test", json={"value": "9.9.9.9"}).json()
    assert tested["result"]["status"] == "ok" and tested["request"]["url"] == "https://geo.test/9.9.9.9"
    assert tested["result"]["cached"] is False
    assert client.post("/enrichers/geo/test", json={"value": "example.com"}).status_code == 400

    # Keys go to the settings file and take effect at once.
    assert client.put("/enrichers/geo/secret", json={"value": "k"}).status_code == 400  # names no secret
    keyed = {**body, "secret": "GEO_TEST_KEY", "request": {"url": "https://geo.test/{value}", "headers": {"Key": "{secret}"}}}
    monkeypatch.delenv("GEO_TEST_KEY", raising=False)
    assert client.put("/enrichers/geo", json=keyed).json()["usable"] is False
    assert client.put("/enrichers/geo/secret", json={"value": "abc"}).json() == {"secret": "GEO_TEST_KEY", "secret_set": True}
    from core import envfile
    from core.config import Config

    assert not envfile.holds(Config.ENV_FILE, "GEO_TEST_KEY") and os.environ["GEO_TEST_KEY"] == "abc"
    assert client.get("/enrichers/geo").json()["usable"] is True
    assert client.put("/enrichers/geo/secret", json={"value": ""}).json()["secret_set"] is False
    assert client.delete("/enrichers/cache").status_code == 204


def test_the_stores_refuse_a_secret_no_admin_may_name_whoever_saves(own_db):
    from buckets.remotes import RemoteSpec, Remotes
    from tasks.webhooks import Endpoint, Endpoints

    with pytest.raises(Refused, match="ADMIN_API_KEY"):
        run(EnricherStore(own_db, check_secret=check_secret_name).save(spec("mine", secret="ADMIN_API_KEY")))
    with pytest.raises(Refused, match="LD_PRELOAD"):
        run(Endpoints(own_db, check_secret=check_secret_name).save(
            Endpoint(name="hook", url="https://hooks.test/x", secret="LD_PRELOAD")))
    remotes = Remotes(own_db, namings=None, check_secret=check_secret_name)  # type: ignore[arg-type]
    with pytest.raises(Refused, match="WEBHOOK_SECRET"):
        run(remotes.put(RemoteSpec(name="r2", scheme="s3", options={"bucket": "b"},
                                   secrets={"secret_access_key": "WEBHOOK_SECRET"})))
