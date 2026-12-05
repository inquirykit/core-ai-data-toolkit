import asyncio
import json
import logging
import time
from collections import Counter

import pytest

from models import memory
from models.manager import ModelManager
from monitoring import LogBuffer, MonitoringStore, summarize
from monitoring.store import ACCURACY, HOUR, HOURS_KEPT_DAYS, REQUEST, latency_bucket, percentile
from tests.fakes import FakeModel, registered


@pytest.fixture
def store(own_db):
    s = MonitoringStore(own_db)
    yield s
    s.close()


def histogram(*values):
    return Counter(latency_bucket(v) for v in values)


def test_percentile_is_nearest_rank_within_the_accuracy():
    values = histogram(*range(1, 101))
    assert percentile(values, 50) == pytest.approx(50, rel=ACCURACY)
    assert percentile(values, 95) == pytest.approx(95, rel=ACCURACY)
    assert percentile(histogram(7.0), 95) == pytest.approx(7, rel=ACCURACY)
    assert percentile(histogram(0.0), 50) == pytest.approx(0, abs=0.01)
    assert percentile({}, 95) is None


def test_requests_and_events_are_written_and_summarized(store):
    for ms in (10, 20, 30, 40):
        store.record_request("gpt2", "text-generation", "ok", ms, cold=ms == 10)
    store.record_request("gpt2", "text-generation", "error", 50, cold=False, error="RuntimeError")
    store.record_request("vega-4b", "decision", "client_error", 5, cold=False, error="ValueError")
    store.record_event("load", "gpt2:text-generation", duration_ms=1234, detail="GPT2Model")
    store.record_event("evict", "gpt2:text-generation", detail="max_memory_gb")
    store.flush()

    now = time.time()
    summary = asyncio.run(store.summary(now - 60, now + 1))
    totals = summary["totals"]
    assert (totals["requests"], totals["ok"], totals["errors"], totals["client_errors"]) == (6, 4, 1, 1)
    assert totals["error_rate"] == pytest.approx(1 / 6)

    gpt2 = next(m for m in summary["models"] if m["model_key"] == "gpt2:text-generation")
    assert (gpt2["requests"], gpt2["errors"], gpt2["cold_starts"]) == (5, 1, 1)
    assert gpt2["p50_ms"] == pytest.approx(30, rel=ACCURACY) and gpt2["p95_ms"] == pytest.approx(50, rel=ACCURACY)
    assert sum(p["ok"] + p["error"] + p["client_error"] for p in summary["timeline"]) == 6

    events = asyncio.run(store.events())
    assert [e["kind"] for e in events] == ["evict", "load"]
    assert asyncio.run(store.events(after_id=events[1]["id"]))[0]["kind"] == "evict"
    assert asyncio.run(store.recent_requests(limit=1))[0]["model_id"] == "vega-4b"


def test_reads_filter_by_time_status_and_model(store):
    store.record_request("gpt2", "text-generation", "ok", 10, cold=False)
    store.record_request("vega-4b", "decision", "error", 20, cold=False, error="RuntimeError")
    store.record_event("load", "gpt2:text-generation", duration_ms=5)
    store.flush()
    now = time.time()
    assert [r["model_id"] for r in asyncio.run(store.recent_requests(status="error"))] == ["vega-4b"]
    assert [r["model_id"] for r in asyncio.run(store.recent_requests(model="GPT"))] == ["gpt2"]
    assert [r["model_id"] for r in asyncio.run(store.recent_requests(model="decision"))] == ["vega-4b"]
    # A filter's text is matched as written: LIKE's wildcards in it match only themselves.
    assert asyncio.run(store.recent_requests(model="gp_2")) == [] and asyncio.run(store.recent_requests(model="g%2")) == []
    assert len(asyncio.run(store.recent_requests(since=now - 60, until=now + 1))) == 2
    assert asyncio.run(store.recent_requests(until=now - 60)) == []
    assert asyncio.run(store.recent_requests(since=now + 60)) == []
    assert [e["kind"] for e in asyncio.run(store.events(since=now - 60))] == ["load"]
    assert asyncio.run(store.events(until=now - 60)) == []


def test_log_buffer_keeps_the_newest_lines():
    buffer = LogBuffer(capacity=3)
    log = logging.getLogger("tests.monitoring.buffer")
    log.propagate = False
    log.setLevel(logging.DEBUG)
    buffer.install("tests.monitoring.buffer", "tests.monitoring.buffer")  # twice: attached once
    assert log.handlers.count(buffer) == 1
    log.debug("one")
    log.info("two %s", "x")
    log.warning("three")
    log.error("four")
    try:
        raise ValueError("boom")
    except ValueError:
        log.exception("five")
    lines = buffer.lines()
    assert [l["message"].splitlines()[0] for l in lines] == ["three", "four", "five"]
    assert [l["id"] for l in lines] == [3, 4, 5] and len(buffer) == 3
    assert "ValueError: boom" in lines[-1]["message"]
    assert [l["message"] for l in buffer.lines(after_id=4)][0].startswith("five")
    assert [l["level"] for l in buffer.lines(level="error")] == ["ERROR", "ERROR"]
    assert [l["message"] for l in buffer.lines(limit=1)][0].startswith("five")
    assert buffer.lines(level="nope") == lines
    # A library's own level is shown at the standard one below it, so every line has one of the five.
    log.log(25, "between info and warning")
    log.log(60, "past critical")
    assert [l["level"] for l in buffer.lines()][-2:] == ["INFO", "CRITICAL"]
    log.removeHandler(buffer)


def test_a_requests_row_holds_its_metadata_and_its_traces_its_inputs(store):
    store.record_request("m", "t", "ok", 1, cold=False, tags=["a"], calls=[("t1", {"text": "hi"}, {"text": "yo"})])
    store.flush()
    rows = store._rows(store._db(), f"SELECT * FROM {REQUEST}")
    assert set(rows[0]) == {"id", "ts", "model_id", "task", "status", "duration_ms", "cold", "error", "trace_id",
                            "prompt_tokens", "completion_tokens", "tags", "session", "backend", "source", "key_id",
                            "inputs"}
    trace = asyncio.run(store.trace("t1"))
    assert trace["input"] == {"text": "hi"} and trace["output"] == {"text": "yo"} and trace["tags"] == ["a"]


def test_token_counts_are_summed(store):
    store.record_request("m", "text-generation", "ok", 10, cold=False, prompt_tokens=100, completion_tokens=20)
    store.record_request("m", "text-generation", "ok", 10, cold=False, prompt_tokens=50, completion_tokens=5)
    store.record_request("c", "text-classification", "ok", 1, cold=False)
    store.flush()
    now = time.time()
    summary = asyncio.run(store.summary(now - 60, now + 1))
    assert summary["totals"]["prompt_tokens"] == 150 and summary["totals"]["completion_tokens"] == 25
    by_key = {m["model_key"]: m for m in summary["models"]}
    assert by_key["m:text-generation"]["completion_tokens"] == 25
    assert by_key["c:text-classification"]["prompt_tokens"] == 0


def hours(store):
    return {(r["model_id"], r["ok"], r["error"]): r for r in store._select(f"SELECT * FROM {HOUR}")}


def test_each_batch_adds_up_in_the_hourly_summary(store):
    store.record_request("m", "t", "ok", 10, cold=True, prompt_tokens=3)
    store.record_request("c", "t", "ok", 1, cold=False)
    store.flush()
    store.record_request("m", "t", "error", 30, cold=False, prompt_tokens=4)
    store.flush()
    rows = hours(store)
    assert set(rows) == {("m", 1, 1), ("c", 1, 0)}
    m = rows["m", 1, 1]
    assert (m["cold_starts"], m["prompt_tokens"], m["hour"] % 3600) == (1, 7, 0)
    assert sum(json.loads(m["latency"]).values()) == 2


def test_a_long_range_is_summed_up_from_whole_hours(store):
    for ms in (10, 20, 30):
        store.record_request("m", "t", "ok", ms, cold=False)
    store.record_request("m", "t", "client_error", 5, cold=False)
    store.flush()
    now = time.time()
    summary = asyncio.run(store.summary(now - 86400, now + 1))
    assert summary["bucket_s"] == 3600 and summary["since"] % 3600 == 0 and len(summary["timeline"]) <= 60
    assert (summary["totals"]["requests"], summary["totals"]["client_errors"]) == (4, 1)
    assert summary["models"][0]["p50_ms"] == pytest.approx(10, rel=ACCURACY)
    assert sum(p["ok"] for p in summary["timeline"]) == 3
    week = asyncio.run(store.summary(now - 7 * 86400, now, buckets=60))
    assert week["bucket_s"] == 3 * 3600 and week["totals"]["requests"] == 4


def test_a_range_counts_its_requests_by_where_they_came_from_short_or_long(store):
    for source in ("api", "api", "workflow", None):
        store.record_request("m", "t", "ok", 10, cold=False, source=source)
    store.record_request("m", "t", "error", 10, cold=False, source="eval")
    store.flush()
    store.record_request("m", "t", "ok", 10, cold=False, source="workflow")
    store.flush()
    now = time.time()
    expected = {"api": 2, "workflow": 2, "eval": 1, "other": 1}
    # From the requests (an hour) and from the hourly summary (a day), alike.
    assert asyncio.run(store.summary(now - 3600, now + 1))["totals"]["sources"] == expected
    assert asyncio.run(store.summary(now - 86400, now + 1))["totals"]["sources"] == expected


def test_a_range_older_than_the_request_history_reads_its_hours(store):
    db = store._db()
    hour = (time.time() - 30 * 86400) // 3600 * 3600
    store._commit(db, lambda: store._insert(db, HOUR, {
        "hour": int(hour), "model_id": "m", "task": "t", "ok": 2, "client_error": 0, "error": 1, "cold_starts": 0,
        "prompt_tokens": 0, "completion_tokens": 0, "last_request": hour + 60, "latency": json.dumps({latency_bucket(40): 3}),
    }))
    summary = asyncio.run(store.summary(hour + 600, hour + 1200))
    assert (summary["totals"]["requests"], summary["totals"]["errors"]) == (3, 1)
    assert summary["totals"]["p95_ms"] == pytest.approx(40, rel=ACCURACY)
    assert asyncio.run(store.summary(hour - 7200, hour - 3600))["totals"]["requests"] == 0


def test_hours_are_kept_longer_than_requests(store):
    db = store._db()
    now = time.time()
    for days in (30, HOURS_KEPT_DAYS + 1):
        hour = int((now - days * 86400) // 3600 * 3600)
        store._commit(db, lambda hour=hour, days=days: store._insert(db, HOUR, {"hour": hour, "model_id": f"{days}d", "task": "t", "ok": 1,
                                                           "latency": "{}"}))
    asyncio.run(store.prune())
    assert [r["model_id"] for r in store._select(f"SELECT * FROM {HOUR}")] == ["30d"]


def test_old_rows_are_pruned(own_db):
    store = MonitoringStore(own_db, retention_days=1)
    db = store._db()
    old = {"id": 1, "ts": time.time() - 2 * 86400, "model_id": "old", "task": "t", "status": "ok", "duration_ms": 1.0,
           "cold": False}
    store._commit(db, lambda: store._insert(db, REQUEST, old))
    store.record_request("new", "t", "ok", 1, cold=False)
    store.flush()
    assert asyncio.run(store.prune()) == 1
    assert [r["model_id"] for r in asyncio.run(store.recent_requests())] == ["new"]
    store.close()


def test_a_closed_store_starts_writing_again(store):
    store.close()
    store.record_request("m", "t", "ok", 1, cold=False)
    store.flush()
    assert len(asyncio.run(store.recent_requests())) == 1


def test_a_full_queue_drops_instead_of_blocking(own_db):
    store = MonitoringStore(own_db, max_queue=1)
    store.close()  # nobody drains the queue now
    store.writer._ensure = lambda: None
    store.record_request("a", "t", "ok", 1, cold=False)
    store.record_request("b", "t", "ok", 1, cold=False)
    assert store.dropped == 1


def test_empty_summary_has_a_full_timeline():
    summary = summarize([], 0, 3600, buckets=60)
    assert summary["totals"]["requests"] == 0 and summary["totals"]["p95_ms"] is None
    assert len(summary["timeline"]) == 60 and summary["bucket_s"] == 60


class RecordingMonitor:
    """The manager's monitor (model events) and its sink (requests), keeping what each is handed."""

    def __init__(self):
        self.requests, self.events = [], []

    def record_event(self, **kw):
        self.events.append(kw)


def test_manager_and_cache_report_requests_and_model_events():
    class Failing(FakeModel):
        async def predict(self, *a, **k):
            raise RuntimeError("boom")

    async def scenario():
        monitor = RecordingMonitor()
        FakeModel.size_bytes = memory.GB  # room for one model
        mgr = ModelManager(device="cpu", max_memory_gb=1, monitor=monitor, sinks=[monitor.requests.append])
        await mgr.run_inference("a", "t", "hi")           # cold
        await mgr.run_inference("a", "t", "hi")           # warm
        with pytest.raises(ValueError):
            await mgr.run_inference("a", "nope", "hi")    # unsupported task: refused before it is recorded
        with pytest.raises(RuntimeError):
            await mgr.run_inference("b", "fail", "hi")    # loads b, evicting a
        await mgr.unload_model("b", "fail")
        return monitor

    with registered(FakeModel, task="t", fallback=True), registered(Failing, task="fail", fallback=True):
        monitor = asyncio.run(scenario())

    # A task the model does not serve is no request of it, as a model outside the allow-list is not: a name a client
    # makes up leaves no count behind.
    assert [(r.status, r.cold) for r in monitor.requests] == [("ok", True), ("ok", False), ("error", True)]
    assert monitor.requests[2].error_message == "RuntimeError: boom"
    assert [(e["kind"], e["model_key"], e.get("detail")) for e in monitor.events] == [
        ("load", "a:t", "FakeModel"),
        # Room is made before b loads, so a and b are never loaded together.
        ("evict", "a:t", "max_memory_gb"),
        ("load", "b:fail", "Failing"),
        ("unload", "b:fail", "manual"),
    ]


def test_an_input_that_cannot_be_stored_costs_only_its_own_trace(store):
    """A lone surrogate (a client's bad JSON escape) or an output nested past reason: the text is kept as well as it can
    be, and nothing else in the batch is lost."""
    store.record_request("m", "t", "client_error", 1, cold=False, calls=[("bad", {"text": "bad \ud800 text"}, None)],
                         message="ValueError: \udfff")
    deep = {"x": None}
    for _ in range(5000):
        deep = {"x": deep}
    store.record_request("m", "t", "ok", 1, cold=False, calls=[("deep", {"text": "deep"}, deep)])
    store.record_request("m", "t", "ok", 1, cold=False, calls=[("fine", {"text": "fine"}, {"text": "yes"})])
    store.flush()
    rows = asyncio.run(store.recent_requests(10))
    assert len(rows) == 3
    assert "bad" in asyncio.run(store.trace("bad"))["input"]["text"]
    assert asyncio.run(store.trace("fine"))["output"] == {"text": "yes"}


def test_a_search_names_the_input_that_matched(store):
    """A batch request found by a word of its second input opens that input."""
    store.record_request("m", "t", "ok", 1, cold=False, calls=[("first", {"text": "alpha"}, {"text": "a"}),
                                                                ("second", {"text": "zebraword"}, {"text": "z"})])
    store.flush()
    found = asyncio.run(store.recent_requests(10, q="zebraword"))
    assert [(r["trace_id"], "zebraword" in r["preview"]) for r in found] == [("second", True)]
    assert asyncio.run(store.recent_requests(10))[0]["trace_id"] == "first"


def test_a_search_finds_the_newest_requests_whose_words_match(store):
    for n in range(5):
        store.record_request("m", "t", "ok", 1, cold=False, calls=[(f"t{n}", {"text": f"Café, CRÈME no. {n}!"}, None)])
    store.record_request("m", "t", "ok", 1, cold=False, calls=[("other", {"text": "nothing here"}, None)])
    store.flush()
    found = asyncio.run(store.recent_requests(2, q="creme CAFE"))
    assert [r["trace_id"] for r in found] == ["t4", "t3"] and found[0]["preview"].startswith("Café, CRÈME no. 4")


def test_a_row_the_database_refuses_costs_only_itself_in_any_queued_store(own_db):
    """The audit log's writer too: a batch the database refuses goes again a row at a time."""
    from monitoring import AuditLog

    log = AuditLog(own_db, 30)
    for status in (200, 2 ** 40, 204):  # the middle one does not fit its INTEGER column
        log.writer.put(("tk_audit", {"id": log._next_id(), "ts": time.time(), "method": "POST", "route": "/x",
                                     "path": "/x", "status": status, "duration_ms": 1.0, "actor": "admin"}))
    log.flush()
    assert sorted(r["status"] for r in asyncio.run(log.entries())) == [200, 204]


def test_a_range_of_requests_is_tallied_by_the_database_as_python_would(store, own_db):
    # summary() tallies in SQL, a row per model, task and point; the hourly summary tallies each request in Python
    # (of_request). Both must count the same.
    import random

    from monitoring.store import of_request

    rng = random.Random(7)
    for _ in range(3000):
        store.record_request(rng.choice(["a", "b", "c"]), rng.choice(["t1", "t2"]),
                             rng.choice(["ok", "ok", "ok", "client_error", "error"]), rng.choice([0.0, 0.5, 3, 47.25, 900]) * rng.random(),
                             cold=rng.random() < 0.1, prompt_tokens=rng.choice([None, 5]), completion_tokens=rng.choice([None, 9]),
                             source=rng.choice([None, "api", "admin", "eval"]))
    store.flush()
    db = own_db.open()
    db.execute(f"UPDATE {REQUEST} SET ts = ts - hash(id) % 3600")  # spread over the last hour
    rows = db.rows(f"SELECT * FROM {REQUEST}")
    since, until = min(r["ts"] for r in rows) - 1, max(r["ts"] for r in rows) + 1
    for buckets in (1, 7, 60):
        assert asyncio.run(store.summary(since, until, buckets)) == summarize(map(of_request, rows), since, until, buckets)


def test_feedback_on_a_trace_never_written_holds_no_thread(store, monkeypatch):
    """Made-up trace ids while the writer is stuck: each feedback waits a bounded time for the writer, on the event
    loop, then is a 404; meanwhile the database's pool is free for every other store's reads, and the loop's default
    executor (uploads, bucket files, /metrics) for its other work."""
    import os
    import threading

    from core.errors import NotFound
    from monitoring import store as store_module

    monkeypatch.setattr(store_module, "FEEDBACK_WAIT_S", 0.5)
    release = threading.Event()
    write = store.writer.write
    monkeypatch.setattr(store.writer, "write", lambda items: (release.wait(10), write(items)))
    store.record_request("m", "text-classification", "ok", 3.0, False, calls=[("t1", {"text": "hi"}, {"label": "x"})])

    async def run():
        many = min(32, (os.cpu_count() or 1) + 4)  # the default executor's threads
        feedbacks = [asyncio.ensure_future(store.give_feedback(f"made-up-{i}", {"score": 1}, key_id="k", own=True))
                     for i in range(many)]
        await asyncio.sleep(0.1)
        await asyncio.wait_for(store.summary(time.time() - 60, time.time()), 2)
        await asyncio.wait_for(asyncio.to_thread(lambda: None), 0.3)
        outcomes = await asyncio.wait_for(asyncio.gather(*feedbacks, return_exceptions=True), 5)
        assert all(isinstance(o, NotFound) for o in outcomes), outcomes

    try:
        asyncio.run(run())
    finally:
        release.set()


def test_waits_for_the_writer_share_one_marker_and_do_not_poll(own_db, monkeypatch):
    """A burst of waits while the writer is stuck (made-up trace ids) queues one marker, not one each, so the markers
    take no row's place, and the waits sleep until the writer wakes them rather than polling the loop."""
    import threading

    store = MonitoringStore(own_db, max_queue=100)
    release = threading.Event()
    write = store.writer.write
    monkeypatch.setattr(store.writer, "write", lambda items: (release.wait(10), write(items)))
    store.record_request("m", "text-classification", "ok", 3.0, False)

    async def run():
        sleeps = 0
        sleep = asyncio.sleep

        async def counted(delay, *args):
            nonlocal sleeps
            sleeps += 1
            return await sleep(delay, *args)

        monkeypatch.setattr(asyncio, "sleep", counted)
        waits = [asyncio.ensure_future(store.written(5)) for _ in range(500)]
        await sleep(0.1)
        assert store.writer._queue.qsize() <= 2 and sleeps == 0  # the stuck row, unless taken, and one marker
        store.record_request("m", "text-classification", "ok", 3.0, False)
        assert store.dropped == 0
        release.set()
        assert all(await asyncio.gather(*waits))

    try:
        asyncio.run(run())
    finally:
        release.set()
        store.close()
