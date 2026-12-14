"""Workflows (workflows/): specs checked on save, dry runs, runs a page at a time, error outputs, triggers."""

import asyncio
import contextlib
import functools
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants
from api import app as app_module
from workflows import nodes as workflow_nodes, runner as workflow_runner
from core.config import Config
from core.errors import Refused, Unavailable
from core.priorities import HIGH, LOW
from models import servers
from models.servers.entries import parse_entry
from tests.fakes import FakeModel, registered
from tests.waits import until
from tasks.webhooks import RETRIES
from workflows.nodes import chunks
from workflows.spec import Graph, WorkflowSpec

TICKETS = [
    {"id": "1", "body": "great service", "domain": "a.example"},
    {"id": "2", "body": "bad", "domain": "b.example"},
    {"id": "3", "body": "fine thanks", "domain": "c.example"},
    {"id": "4", "body": "spam offer", "domain": "d.example"},
    {"id": "5", "body": "lovely", "domain": "e.example"},
]


class Classifier(FakeModel):
    """Labels spam as SPAM, the rest as POSITIVE; a text that is only "bad" it cannot do."""

    async def predict(self, request):
        self.calls["predict"] += 1
        if request.text == "bad":
            raise RuntimeError("cannot read this one")
        label = "SPAM" if "spam" in request.text else "POSITIVE"
        return {"label": label, "confidence": 0.9, "scores": {label: 0.9}}


@pytest.fixture
def client():
    with registered(Classifier, task="text-classification", fallback=True), TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def tickets(client):
    """A workspace with a tickets table, made afresh."""
    client.delete("/db/wf?confirm=wf")
    assert client.post("/db", json={"name": "wf"}).status_code == 201
    for row in TICKETS:
        assert client.put(f"/db/wf/tickets/{row['id']}", json=row).status_code == 201
    yield "wf"
    client.delete("/db/wf?confirm=wf")


def spec(nodes, edges, **more):
    return {"name": more.pop("name", "Tag tickets"), "nodes": nodes, "edges": edges, **more}


def read(**more):
    return {"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "tickets", **more}}


CLASSIFY = {"id": "B", "type": "task", "settings": {"task": "text-classification", "model": "test/classifier",
                                                    "inputs": {"text": "body"}}}


def write(id, table, **more):
    return {"id": id, "type": "table.write", "settings": {"workspace": "wf", "table": table, **more}}


def edge(source, target, output="out"):
    return {"source": source, "output": output, "target": target}


# ------------------------------------------------------------------- the spec
def test_the_palette_lists_every_node_type_with_its_settings_schema(client):
    nodes = {n["type"]: n for n in client.get("/workflows/nodes").json()["nodes"]}
    assert set(nodes) == {"table.read", "task", "file", "split", "explode", "gather", "search", "enrich", "if",
                          "switch", "set", "merge", "sql", "script", "table.write", "table.delete", "notify",
                          "dataset.add"}
    assert nodes["if"]["outputs"] == ["true", "false", "error"] and nodes["switch"]["outputs"] is None
    assert nodes["table.write"]["outputs"] == nodes["table.delete"]["outputs"] == ["out", "error"]
    assert nodes["table.read"]["source"] and "workspace" in nodes["table.read"]["settings"]["properties"]
    # What a result holds, where its settings do not decide it, for the editor's panel.
    assert nodes["split"]["gives"] == ["id", "parent", "index", "of", "start", "text"] and nodes["search"]["gives"] == ["results"]
    assert nodes["task"]["gives"] is None and nodes["enrich"]["gives"] is None and nodes["if"]["gives"] is None


@pytest.mark.parametrize("nodes, edges, detail", [
    ([read(), CLASSIFY], [edge("A", "B"), edge("B", "A")], "no edge goes into it"),
    ([read(), {**read(), "id": "Z"}], [], "one table"),
    ([read(), CLASSIFY], [edge("A", "B", "nope")], "no output 'nope'"),
    ([read(), CLASSIFY, write("C", "out")], [edge("A", "B")], "Nothing leads to 'C'"),
    ([read(), {"id": "B", "type": "if", "settings": {"condition": "body =="}}], [edge("A", "B")], "not a JMESPath"),
    # A call JMESPath cannot make would fail on the first row: a function it does not have, or too few arguments.
    ([read(), {"id": "B", "type": "set", "settings": {"fields": {"x": "{a: [lower(body)]}"}}}], [edge("A", "B")],
     "Node 'B': 'lower' is not a JMESPath function"),
    ([read(), {"id": "B", "type": "if", "settings": {"condition": "contains(body)"}}], [edge("A", "B")],
     "Node 'B': contains() takes 2 arguments, not 1"),
    ([read(), {"id": "B", "type": "if", "settings": {"condition": "merge()"}}], [edge("A", "B")],
     "Node 'B': merge() takes at least 1 argument, not 0"),
    ([read(), {"id": "B", "type": "set", "settings": {"fields": {"x": "body"}}},
      {"id": "C", "type": "set", "settings": {"fields": {"y": "body"}}}],
     [edge("A", "B"), edge("B", "C"), edge("C", "B")], "circle"),
    ([read(), {**CLASSIFY, "settings": {**CLASSIFY["settings"], "task": "no-such-task"}}], [edge("A", "B")], "no task"),
    ([read(), {**CLASSIFY, "settings": {**CLASSIFY["settings"], "inputs": {"txt": "body"}}}], [edge("A", "B")],
     "takes no txt"),
    ([read(), {"id": "B", "type": "if", "settings": {}}], [edge("A", "B")], "condition"),
    # A write the table store would refuse whole: a bad name, a workspace the service keeps.
    ([read(), write("K", "Bad Name!")], [edge("A", "K")], "Node 'K': Bad table name"),
    ([read(), {"id": "K", "type": "table.write", "settings": {"workspace": "enrichers", "table": "results"}}],
     [edge("A", "K")], "Node 'K': 'enrichers' is read-only here"),
    ([read(), {"id": "D", "type": "table.delete", "settings": {"workspace": "enrichers", "table": "results"}}],
     [edge("A", "D")], "Node 'D': 'enrichers' is read-only here"),
    ([read(only_new=True), write("K", "tickets")], [edge("A", "K")], "a filter that leaves out the rows done, such as label: null"),
    # A write of every field would write a file's content: by any way from the File node's out, a SQL's among them.
    ([read(), {"id": "F", "type": "file", "settings": {"workspace": "wf", "bucket": "media"}},
      {"id": "Q", "type": "sql", "settings": {"workspace": "wf", "query": "SELECT * FROM rows"}}, write("K", "texts")],
     [edge("A", "F"), edge("F", "Q"), edge("Q", "K")], "Node 'K' writes every field of its rows, and 'F' puts a "
                                                       "file's content on them: give 'K' the fields to write"),
    ([read(), {"id": "Q", "type": "sql", "settings": {"workspace": "wf", "query": "DELETE FROM tickets"}}],
     [edge("A", "Q")], "Node 'Q': The SQL is a DELETE"),
    ([read(), {**CLASSIFY, "settings": {**CLASSIFY["settings"], "task": "question-answering",
                                        "inputs": {"question": "body"}}}], [edge("A", "B")], "needs context"),
    # A result read where it is not there: off another way, or a field the task does not give.
    ([read(), CLASSIFY, {"id": "I", "type": "if", "settings": {"condition": "B.label == 'SPAM'"}}],
     [edge("A", "B"), edge("A", "I")], "result of 'B', which is on no way to 'I'"),
    ([read(), CLASSIFY, {"id": "I", "type": "if", "settings": {"condition": "B.lable == 'SPAM' || body"}}],
     [edge("A", "B"), edge("B", "I")], "reads B.lable, but 'B' gives label, confidence"),
])
def test_a_spec_that_cannot_run_is_refused_saying_why(client, tickets, nodes, edges, detail):
    r = client.post("/workflows", json=spec(nodes, edges))
    assert r.status_code == 400, r.text
    assert detail in r.json()["detail"]


def test_a_task_node_may_leave_out_what_its_models_defaults_give(client, tickets):
    qa = {**CLASSIFY, "settings": {"task": "question-answering", "model": "faq", "inputs": {"question": "body"}}}
    with registered(FakeModel, task="question-answering", ids=["org/qa"]), servers.restored():
        servers.register_specs({"faq": parse_entry("faq", {"task": "question-answering", "same": "org/qa",
                                                           "defaults": {"context": "The office opens at nine."}})})
        r = client.post("/workflows", json=spec([read(), qa], [edge("A", "B")]))
        assert r.status_code == 201, r.text


def test_a_model_taken_out_of_the_allow_list_ends_a_run_saying_so_and_is_not_tried_again(client, tickets, monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(Classifier, "predict", _held(gate))
    body = spec([read(), CLASSIFY, write("K", "refused")], [edge("A", "B"), edge("B", "K")], page_size=1)
    workflow = client.post("/workflows", json=body).json()
    tasks = client.app.state.tasks
    run = client.portal.call(functools.partial(tasks.submit, "workflow", ref=workflow["id"], params={}, retries=2,
                                               retry_delay_s=1))
    until(lambda: client.get(f"/workflows/runs/{run['id']}").json()["status"] == "running")
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["allowed/model"])
    gate.set()
    done = finished(client, run["id"])
    assert done["status"] == "failed" and "refused" in done["error"], done
    assert client.portal.call(tasks.lookup, run["id"])["retried"] == 0


def test_a_run_a_busy_model_stopped_is_tried_again_from_its_last_page(client, tickets, monkeypatch):
    calls = []

    async def busy_once(self, request):
        calls.append(request.text)
        if len(calls) == 3:
            raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}

    monkeypatch.setattr(Classifier, "predict", busy_once)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 1)
    body = spec([read(), CLASSIFY, write("K", "busy")], [edge("A", "B"), edge("B", "K")], page_size=1)
    workflow = client.post("/workflows", json=body).json()
    run = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    done = finished(client, run["id"])
    assert done["status"] == "succeeded", done
    # Tried again (one call more than the tickets), and its pages after gave it its retries back.
    assert client.portal.call(client.app.state.tasks.lookup, run["id"])["retried"] == 0
    assert len(calls) == len(TICKETS) + 1  # the pages before the busy one are not asked again
    assert len(client.get("/db/wf/busy").json()["rows"]) == len(TICKETS)


def test_a_run_asked_for_while_one_waits_for_its_retry_goes_now_with_the_spec_as_saved(client, tickets, monkeypatch):
    """A Run asked for while the last one waits for its retry is that run, but it forgets the spec it started with: it
    starts at once, with the workflow as saved now (here, without the busy model), not an hour later with the one
    that met it."""
    workflow, waiting = _waiting_for_its_retry(client, monkeypatch)
    fixed = {"id": "S", "type": "set", "settings": {"fields": {"n": "`1`"}}}
    edges = [edge("A", "S"), edge("S", "K")]
    saved = client.put(f"/workflows/{workflow['id']}", json=spec([read(), fixed, write("K", "fixed")], edges))
    assert saved.status_code == 200, saved.text
    again = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    done = finished(client, again["id"])
    assert again["id"] == waiting["id"] and done["status"] == "succeeded", done
    assert done["spec"]["nodes"][1]["settings"]["fields"]["n"] == "`1`"
    assert len(client.get("/db/wf/fixed").json()["rows"]) == len(TICKETS)


def _waiting_for_its_retry(client, monkeypatch, **more):
    """A run that did two pages, then met a busy model: queued for its retry in an hour. The workflow, and its run's
    task as it waits."""
    calls = []

    async def busy_from_the_third(self, request):
        calls.append(request.text)
        if len(calls) >= 3:
            raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}

    monkeypatch.setattr(Classifier, "predict", busy_from_the_third)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 3600)
    body = spec([read(), CLASSIFY, write("K", "busy")], [edge("A", "B"), edge("B", "K")], page_size=1, **more)
    workflow = client.post("/workflows", json=body).json()
    run = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    tasks = client.app.state.tasks
    waiting = until(lambda: (t := client.portal.call(tasks.lookup, run["id"]))["retried"] == 1 and t,
                    what="its retry to be queued")
    return workflow, waiting


def test_a_run_refused_for_another_webhook_leaves_the_one_that_waits_as_it_was(client, tickets, monkeypatch):
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", True)
    workflow, waiting = _waiting_for_its_retry(client, monkeypatch)
    refused = client.post(f"/workflows/{workflow['id']}/run",
                          json={"webhook_url": "http://127.0.0.1:9/a", "priority": "high"})
    after = client.portal.call(client.app.state.tasks.lookup, waiting["id"])
    assert refused.status_code == 409, refused.text
    assert ((after["state"], after["priority"], after["not_before"])
            == (waiting["state"], waiting["priority"], waiting["not_before"]))
    client.delete(f"/workflows/{workflow['id']}")


def test_a_trigger_due_while_a_run_waits_for_its_retry_leaves_it_to_its_time(client, tickets, monkeypatch):
    """Only a Run someone asks for starts a waiting retry now: a trigger's tick would otherwise spend a retry at each
    tick, whatever the wait the busy model was given."""
    workflow, waiting = _waiting_for_its_retry(client, monkeypatch, trigger={"interval_s": 60})
    scheduler = client.app.state.workflows.scheduler
    schedule = next(s for s in client.portal.call(scheduler.store.schedules) if s["job"] == workflow["id"])
    client.portal.call(scheduler.store.mark_schedule_run, schedule["id"], 0, None, time.time() - 1)  # due now
    client.portal.call(scheduler.tick)
    after = client.portal.call(client.app.state.tasks.lookup, waiting["id"])
    assert (after["status"], after["retried"], after["not_before"]) == ("queued", 1, waiting["not_before"])
    client.delete(f"/workflows/{workflow['id']}")


def test_a_page_cut_short_is_done_again_when_the_run_marks_its_rows_in_the_table_it_reads(client, tickets, monkeypatch):
    """Every row read, the ones not done yet marked done in the table read and classified: a busy model cuts the first
    page short. The marks go last in the page, so its rows are read again, and every row is classified."""
    calls = []

    async def busy_once(self, request):
        calls.append(request.text)
        if len(calls) == 1:
            raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}

    monkeypatch.setattr(Classifier, "predict", busy_once)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 1)
    todo = {"id": "I", "type": "if", "settings": {"condition": "!done"}}
    mark = {"id": "S", "type": "set", "settings": {"fields": {"done": "`true`"}}}
    body = spec([read(), todo, mark, write("M", "tickets", fields={"done": "done"}), CLASSIFY,
                 write("K", "labels", fields={"label": "B.label"})],
                [edge("A", "I"), edge("I", "S", "true"), edge("S", "M"), edge("S", "B"), edge("B", "K")], page_size=2)
    workflow = client.post("/workflows", json=body).json()
    done = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert done["status"] == "succeeded" and done["rows"] == len(TICKETS), done
    assert sorted(r["id"] for r in client.get("/db/wf/labels").json()["rows"]) == [t["id"] for t in TICKETS]
    assert all(r["done"] for r in client.get("/db/wf/tickets").json()["rows"])


def test_a_model_that_cannot_load_stops_the_run_rather_than_fail_each_row(client, tickets, monkeypatch):
    """A load that fails (the Hub out of reach) is no row's fault: the run stops and is tried again, rather than send
    every row the error way and read past them."""
    loads = []

    async def load(self):
        loads.append(self.model_id)
        if len(loads) == 1:
            raise OSError("We couldn't connect to 'https://huggingface.co' to load this file")
        self.weights = object()

    monkeypatch.setattr(Classifier, "load", load)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 1)
    body = spec([read(only_new=True), CLASSIFY, write("K", "tagged"), write("F", "failed")],
                [edge("A", "B"), edge("B", "K"), edge("B", "F", "error")])
    workflow = client.post("/workflows", json=body).json()
    run = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    done = finished(client, run["id"])
    assert done["status"] == "succeeded", done
    assert client.portal.call(client.app.state.tasks.lookup, run["id"])["retried"] == 0  # tried again, and went on
    # Only the row the model cannot do went the error way.
    assert [r["id"] for r in client.get("/db/wf/failed").json()["rows"]] == ["2"]
    assert len(client.get("/db/wf/tagged").json()["rows"]) == len(TICKETS) - 1


def test_a_model_outside_the_allow_list_and_a_missing_workspace_are_refused(client, tickets, monkeypatch):
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["allowed/model"])
    for path in ("/workflows", "/workflows/dry-run"):
        body = spec([read(), CLASSIFY], [edge("A", "B")])
        r = client.post(path, json=body if path == "/workflows" else {"spec": body})
        assert r.status_code == 403 and "ALLOWED_MODELS" in r.json()["detail"]
    monkeypatch.setattr(Config, "ALLOWED_MODELS", [])
    missing = {**read(), "settings": {"workspace": "nowhere", "table": "t"}}
    assert client.post("/workflows", json=spec([missing], [])).status_code == 404


def test_a_table_read_not_there_yet_is_saved_and_invoked_but_a_run_or_a_dry_run_of_it_fails(client, tickets):
    """Another workflow may make the table, and an invoke never reads it: only what reads it asks for it, rather than
    succeed on no rows."""
    body = spec([read(table="no_such_table"), CLASSIFY], [edge("A", "B")], invokable=True)
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    assert client.put(f"/workflows/{made.json()['id']}", json={**body, "name": "Renamed"}).status_code == 200
    invoked = client.post(f"/workflows/{made.json()['id']}/invoke", json={"rows": [{"body": "spam offer"}]})
    assert invoked.status_code == 200 and invoked.json()["rows"][0]["B"]["label"] == "SPAM"
    r = client.post("/workflows/dry-run", json={"spec": body})
    assert r.status_code == 404 and "Node 'A': no table 'no_such_table'" in r.json()["detail"]
    run = finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])
    assert run["status"] == "failed" and "Node 'A': no table 'no_such_table'" in run["error"], run
    # It keeps the spec it would have run, as any run does.
    assert run["spec"]["nodes"][0]["settings"]["table"] == "no_such_table"


def test_an_enricher_that_is_not_there_is_refused_naming_the_node(client, tickets):
    enrich = {"id": "E", "type": "enrich", "settings": {"value": "domain", "enrichers": ["ptr", "no_such_enricher"]}}
    r = client.post("/workflows", json=spec([read(), enrich], [edge("A", "E")]))
    assert r.status_code == 404 and "Node 'E'" in r.json()["detail"] and "no_such_enricher" in r.json()["detail"]
    assert client.post("/workflows/dry-run", json={"spec": spec([read(), enrich], [edge("A", "E")])}).status_code == 404


# ------------------------------------------------------------------ dry runs
def test_a_dry_run_shows_rows_along_each_edge_and_writes_nothing(client, tickets):
    body = spec([read(), CLASSIFY,
                 {"id": "S", "type": "switch", "settings": {"cases": ["B.label == 'SPAM'"]}},
                 write("T", "trash"), write("K", "kept", fields={"text": "body", "label": "B.label"}),
                 write("F", "failed")],
                [edge("A", "B"), edge("B", "S"), edge("B", "F", "error"), edge("S", "T", "0"), edge("S", "K", "default")])
    r = client.post("/workflows/dry-run", json={"spec": body, "limit": 10})
    assert r.status_code == 200, r.text
    out = r.json()
    along = {(e["source"], e["output"], e["target"]): e["rows"] for e in out["edges"]}
    assert out["rows"] == 5
    assert along == {("A", "out", "B"): 5, ("B", "out", "S"): 4, ("B", "error", "F"): 1, ("S", "0", "T"): 1,
                     ("S", "default", "K"): 3}
    assert out["nodes"]["B"]["failed"] == 1 and "cannot read this one" in out["nodes"]["B"]["error"]
    assert out["nodes"]["K"]["written"] == 3
    # The rows as they left the classifier carry its result under its id.
    assert out["nodes"]["B"]["samples"][0]["B"]["label"] == "POSITIVE"
    # Nothing was written.
    assert client.get("/db/wf/kept").status_code == 404 or client.get("/db/wf/kept").json()["rows"] == []


# ---------------------------------------------------------------------- runs
def finished(client, run_id):
    return until(lambda: (r := client.get(f"/workflows/runs/{run_id}").json())["status"] in
                 ("succeeded", "failed", "cancelled") and r, what=f"run {run_id} to finish")


def test_a_run_goes_a_page_at_a_time_writes_by_id_and_failed_rows_take_their_way(client, tickets):
    body = spec([read(), CLASSIFY, write("K", "tagged", fields={"text": "body", "label": "B.label"}),
                 write("F", "failed", fields={"why": "_error.message"})],
                [edge("A", "B"), edge("B", "K"), edge("B", "F", "error")], page_size=2)
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    workflow = made.json()
    run = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    done = finished(client, run["id"])
    assert done["status"] == "succeeded", done
    assert done["rows"] == 5 and done["pages"] == 3
    along = {(e["source"], e["output"], e["target"]): e["rows"] for e in done["edges"]}
    assert along[("B", "out", "K")] == 4 and along[("B", "error", "F")] == 1
    tagged = {r["id"]: r for r in client.get("/db/wf/tagged").json()["rows"]}
    assert tagged["4"]["label"] == "SPAM"
    assert tagged["1"] == {"id": "1", "text": "great service", "label": "POSITIVE", "_run": run["id"]}
    assert "cannot read this one" in client.get("/db/wf/failed/2").json()["why"]
    # The run is the workflow's, newest first, and so are its requests in the request log.
    assert [r["id"] for r in client.get(f"/workflows/{workflow['id']}/runs").json()["runs"]] == [run["id"]]
    client.app.state.monitoring.flush()
    assert "workflow" in {r["source"] for r in client.get("/admin/requests?limit=20").json()["requests"]}


def test_a_run_that_ends_is_posted_to_the_webhooks(client, tickets, monkeypatch):
    sent = []

    async def send(event, data, extra_urls=()):
        sent.append((event, data["id"], data["status"]))

    monkeypatch.setattr(client.app.state.tasks, "announce", send)
    workflow = client.post("/workflows", json=spec([read(), write("K", "posted")], [edge("A", "K")])).json()
    run = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    assert finished(client, run["id"])["status"] == "succeeded"
    until(lambda: sent, what="the run's event")
    assert sent == [("workflow.finished", run["id"], "succeeded")]
    assert "workflow.finished" in client.get("/queue/webhooks").json()["events"]
    client.delete(f"/workflows/{workflow['id']}")


def test_a_row_a_node_cannot_do_with_no_error_edge_fails_the_run_at_its_last_page(client, tickets):
    body = spec([read(), CLASSIFY, write("K", "tagged2")], [edge("A", "B"), edge("B", "K")], page_size=1)
    workflow = client.post("/workflows", json=body).json()
    done = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert done["status"] == "failed" and "Node 'B'" in done["error"] and "cannot read this one" in done["error"]
    # The first page was written before the second failed.
    assert [r["id"] for r in client.get("/db/wf/tagged2").json()["rows"]] == ["1"]


def test_a_row_the_table_refuses_takes_the_writes_error_way_and_the_others_are_written(client, tickets):
    """A unique value taken, a field of the wrong type: the row's, not the page's. With only_new, a page that failed
    whole for one such row would fail every run after."""
    assert client.put("/db/wf/tickets/6", json={"body": "great service", "domain": "a.example"}).status_code == 201
    assert client.put("/db/wf/uniq/_schema", json={"fields": [{"name": "body", "type": "string", "unique": True}]}
                      ).status_code == 200
    body = spec([read(only_new=True), write("K", "uniq", fields={"body": "body"}),
                 write("F", "refused", fields={"why": "_error.message"})],
                [edge("A", "K"), edge("K", "F", "error")], page_size=10)
    workflow = client.post("/workflows", json=body).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded", run
    assert run["nodes"]["K"]["written"] == 5 and run["nodes"]["K"]["failed"] == 1
    assert sorted(r["id"] for r in client.get("/db/wf/uniq").json()["rows"]) == ["1", "2", "3", "4", "5"]
    assert "great service" in client.get("/db/wf/refused/6").json()["why"]
    # With no way for them, the run fails, saying why, once the rows the table takes are written.
    assert client.put("/db/wf/typed/_schema", json={"fields": [{"name": "n", "type": "integer"}]}).status_code == 200
    typed = spec([read(), {"id": "S", "type": "set", "settings": {"fields": {"n": "id == '2' && 'two' || to_number(id)"}}},
                  write("K", "typed", fields={"n": "n"})], [edge("A", "S"), edge("S", "K")], name="Typed")
    workflow = client.post("/workflows", json=typed).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["status"] == "failed" and "Node 'K'" in run["error"], run
    assert sorted(r["id"] for r in client.get("/db/wf/typed").json()["rows"]) == ["1", "3", "4", "5", "6"]


def test_a_row_that_comes_two_ways_to_a_write_is_written_and_counted_once(client, tickets):
    marks = [{"id": id, "type": "set", "settings": {"fields": {id: "`true`"}}} for id in ("B", "C")]
    body = spec([read(), *marks, write("K", "counted")], [edge("A", "B"), edge("A", "C"), edge("B", "K"),
                                                          edge("C", "K")])
    workflow = client.post("/workflows", json=body).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["nodes"]["K"]["rows_in"] == 2 * len(TICKETS) and run["nodes"]["K"]["written"] == len(TICKETS), run
    assert client.get("/db/wf/counted/1").json()["B"] is True and client.get("/db/wf/counted/1").json()["C"] is True


def test_a_write_into_the_table_read_goes_last_and_the_nodes_after_its_error_way_after_it():
    from workflows.spec import Graph, WorkflowSpec

    body = spec([read(), write("K", "tickets"), write("F", "refused"), write("O", "other")],
                [edge("A", "K"), edge("K", "F", "error"), edge("A", "O")])
    assert Graph(WorkflowSpec.model_validate(body)).order == ["A", "O", "K", "F"]
    # Every write into it before what follows any of them: else the second would be written after a node that may
    # fail the page.
    body = spec([read(), write("W1", "tickets"), {**CLASSIFY, "id": "X"},
                 {"id": "T", "type": "set", "settings": {"fields": {"b": "'x'"}}}, write("W2", "tickets"),
                 write("E", "errors")],
                [edge("A", "W1"), edge("W1", "X", "error"), edge("X", "E"), edge("A", "T"), edge("T", "W2")])
    assert Graph(WorkflowSpec.model_validate(body)).order == ["A", "T", "W1", "W2", "X", "E"]


def delete(node, table, **more):
    return {"id": node, "type": "table.delete", "settings": {"workspace": "wf", "table": table, **more}}


SPAM = {"id": "I", "type": "if", "settings": {"condition": "contains(body, 'spam')"}}


def test_a_move_writes_the_rows_and_deletes_from_the_table_read_only_those_written(client, tickets):
    """A Table write's out gives the rows it wrote, not those the table refused; a Table delete after it takes them
    out of the table read. A delete gives no row of the table read a new write number (none refers to the trash),
    so reading only new rows is not refused."""
    assert client.put("/db/wf/tickets/6", json={"body": "spam offer", "domain": "f.example"}).status_code == 201
    assert client.put("/db/wf/trash/_schema", json={"fields": [{"name": "body", "type": "string", "unique": True}]}
                      ).status_code == 200
    body = spec([read(only_new=True), SPAM, write("T", "trash", fields={"body": "body"}), delete("D", "tickets"),
                 write("F", "refused", fields={"why": "_error.message"})],
                [edge("A", "I"), edge("I", "T", "true"), edge("T", "D"), edge("T", "F", "error")])
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    tickets_now = lambda: sorted(r["id"] for r in client.get("/db/wf/tickets").json()["rows"])
    # A dry run deletes nothing (and a unique value taken only a write finds).
    dry = client.post("/workflows/dry-run", json={"spec": body}).json()
    assert dry["nodes"]["D"]["rows_out"] == 2 and tickets_now() == ["1", "2", "3", "4", "5", "6"]
    assert "deleted" not in dry["nodes"]["D"]
    run = finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded", run
    assert run["nodes"]["T"]["rows_out"] == 1 and run["nodes"]["D"]["rows_out"] == 1, run["nodes"]
    assert run["nodes"]["D"]["deleted"] == 1
    assert [r["id"] for r in client.get("/db/wf/trash").json()["rows"]] == ["4"]
    # The row the trash refused stays where it was, and takes the write's error way.
    assert tickets_now() == ["1", "2", "3", "5", "6"]
    assert "spam offer" in client.get("/db/wf/refused/6").json()["why"]


def test_an_invoke_deletes_nothing_and_a_row_with_no_id_takes_the_deletes_error_way(client, tickets):
    body = spec([read(), delete("D", "tickets", id="ticket")], [edge("A", "D")], invokable=True)
    workflow = client.post("/workflows", json=body).json()
    out = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": [{"ticket": "1"}, {"x": 1}]}).json()
    assert out["nodes"]["D"]["rows_out"] == 1 and out["nodes"]["D"]["failed"] == 1, out["nodes"]
    assert "ticket is empty on this row" in out["rows"][1]["_error"]["message"]
    assert client.get("/db/wf/tickets/1").status_code == 200


def test_a_delete_from_the_table_read_goes_last_and_may_get_a_row_two_ways():
    marks = [{"id": id, "type": "set", "settings": {"fields": {id: "`true`"}}} for id in ("S", "T")]
    body = spec([read(), delete("D", "tickets"), write("O", "other")], [edge("A", "D"), edge("A", "O")])
    assert Graph(WorkflowSpec.model_validate(body)).order == ["A", "O", "D"]
    # It deletes a row once by its id, however many ways it came.
    body = spec([read(), *marks, delete("D", "tickets"), write("O", "other")],
                [edge("A", "S"), edge("A", "T"), edge("S", "D"), edge("T", "D"), edge("A", "O")])
    assert Graph(WorkflowSpec.model_validate(body)).order == ["A", "S", "T", "O", "D"]


@pytest.mark.parametrize("node", [write("M", "tickets"), delete("M", "tickets")])
def test_no_node_follows_the_out_of_a_write_or_a_delete_into_the_table_read(node):
    """Rows written there are past what the run reads, rows deleted gone: a page cut short after a node that follows
    one (a busy model) would be done again without them."""
    body = spec([read(), node, CLASSIFY], [edge("A", "M"), edge("M", "B")])
    with pytest.raises(Refused, match="Node 'M' .* tickets, the table read: .* do that work before 'M'"):
        Graph(WorkflowSpec.model_validate(body))
    # Its error way takes the rows it did not write or delete, which the page done again reads again.
    Graph(WorkflowSpec.model_validate(spec([read(), node, CLASSIFY], [edge("A", "M"), edge("M", "B", "error")])))


@pytest.mark.parametrize("on_delete, does", [("unset", "changes"), ("cascade", "deletes")])
def test_a_delete_reaching_the_table_read_by_its_refs_is_refused(client, tickets, on_delete, does):
    """Comments refer to tickets: a delete of tickets unsets their ref, which gives them a new write number, or
    deletes them, while the run reads them."""
    ref = {"name": "ticket", "type": "ref", "to": "tickets", "on_delete": on_delete}
    assert client.put("/db/wf/comments/_schema", json={"fields": [ref]}).status_code == 200
    body = spec([read(table="comments"), delete("D", "tickets", id="ticket")], [edge("A", "D")])
    r = client.post("/workflows", json=body)
    assert r.status_code == 400 and f"Node 'D': a delete from tickets {does} rows of comments" in r.json()["detail"], r.text
    # Deleting from the table read itself, ordered last, is no loss: the comments are not read.
    r = client.post("/workflows", json=spec([read(), delete("D", "tickets")], [edge("A", "D")]))
    assert r.status_code == 201, r.text


def notify(node, **more):
    return {"id": node, "type": "notify", "settings": {"fields": {"ticket": "id", "body": "body"}, **more}}


URGENT = {"id": "I", "type": "if", "settings": {"condition": "contains(['2', '4'], id)"}}


@pytest.fixture
def endpoints(client, monkeypatch):
    """Saved endpoints for the rows a Notify node sends, and what was POSTed to them: slack hears workflow.row in its
    own shape, soc every event, ops only workflow.finished. The first try of a row's message at each URL is answered
    500."""
    import tasks.store

    hooks = client.app.state.webhooks
    monkeypatch.setattr(hooks, "urls", [])
    monkeypatch.setattr(hooks, "allow_private", True)
    monkeypatch.setattr(tasks.store, "retry_delay", lambda row: 0.1)
    posted, tried = [], set()

    async def post(url, body, headers):
        sent = json.loads(body)
        if url not in tried and "workflow.finished" not in body.decode():
            tried.add(url)
            return {"ok": False, "status": 500, "error": "HTTP 500"}, False
        posted.append((url.split("/")[2], sent))
        return {"ok": True, "status": 200, "error": None}, False

    monkeypatch.setattr(hooks, "_post", post)
    saved = {"slack": {"events": ["workflow.row"], "body": {"text": "Urgent ticket {data.fields.ticket}: {data.fields.body}"}},
             "soc": {"events": []}, "ops": {"events": ["workflow.finished"]}}
    for name, more in saved.items():
        r = client.put(f"/queue/webhooks/endpoints/{name}", json={"name": name, "url": f"http://{name}.test/hook", **more})
        assert r.status_code == 200, r.text
    yield posted
    for name in saved:
        client.delete(f"/queue/webhooks/endpoints/{name}")


def test_a_notify_node_queues_each_row_for_the_endpoints_that_hear_it_on_a_run_only(client, tickets, endpoints):
    """Each row through a Notify node is a workflow.row event, a webhook delivery to each endpoint that hears it (of
    those the node names, when it names some), retried by the webhooks' own rules; a dry run and an invoke send
    nothing."""
    for named, detail in ((["nope"], "no webhook endpoint named 'nope'"), (["ops"], "'ops' does not hear workflow.row")):
        r = client.post("/workflows", json=spec([read(), notify("N", endpoints=named)], [edge("A", "N")]))
        assert r.status_code in (400, 404) and detail in r.json()["detail"], r.text
    body = spec([read(), URGENT, notify("N", endpoints=["slack"]), notify("M", fields={"ticket": "id"})],
                [edge("A", "I"), edge("I", "N", "true"), edge("N", "M")], invokable=True)
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    dry = client.post("/workflows/dry-run", json={"spec": body}).json()
    out = client.post(f"/workflows/{made.json()['id']}/invoke", json={"rows": [{"id": "2", "body": "bad"}]}).json()
    assert dry["nodes"]["N"]["rows_out"] == 2 and out["nodes"]["N"]["rows_out"] == 1
    run = finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded" and run["nodes"]["M"]["rows_out"] == 2, run
    # The first try at each URL failed, and was tried again by the webhooks' rules, not the run's.
    rows = lambda: [(h, b) for h, b in endpoints if b.get("event") != "workflow.finished"]
    until(lambda: len(rows()) == 6, what=lambda: f"the rows' deliveries: {endpoints}")
    # N names slack: only it hears N's rows, in its own shape. M names none: every endpoint that hears workflow.row.
    texts = sorted(b["text"] for h, b in rows() if h == "slack.test")
    assert texts == ["Urgent ticket 2: ", "Urgent ticket 2: bad", "Urgent ticket 4: ", "Urgent ticket 4: spam offer"]
    told = [b for h, b in rows() if h == "soc.test"]
    assert {b["event"] for b in told} == {"workflow.row"} and len(rows()) == 6
    deliveries = [d for d in client.get("/queue/webhooks").json()["deliveries"] if d["event"] == "workflow.row"]
    assert sorted(d["retried"] for d in deliveries) == [0, 0, 0, 0, 1, 1] and deliveries[0]["retries"] == RETRIES
    assert sorted(b["data"]["fields"]["ticket"] for b in told) == ["2", "4"]
    assert {(b["data"]["workflow"], b["data"]["run"], b["data"]["node"]) for b in told} == {("Tag tickets", run["id"], "M")}
    client.delete(f"/workflows/{made.json()['id']}")


def row_deliveries(client, run_id):
    """The deliveries of a run's workflow.row events, as the task table holds them."""
    tasks = client.portal.call(functools.partial(client.app.state.tasks.list, 200, kind="webhook"))
    return [t for t in tasks if t["params"]["event"] == "workflow.row"
            and (t["params"]["about"] == run_id or run_id in t["params"]["body"])]


def test_a_notify_node_sends_only_once_its_page_is_done(client, tickets, endpoints):
    """A page that fails, at a node after the Notify or at the Notify itself (a row its fields fail on, with no error
    edge), sends none of its messages: the next run does the page again."""
    assert client.put("/db/wf/tickets/6", json={"id": "6"}).status_code == 201
    for body in (spec([read(), notify("N", endpoints=["soc"], fields={"t": "id"}), CLASSIFY], [edge("A", "N"), edge("N", "B")]),
                 spec([read(), notify("N", endpoints=["soc"], fields={"n": "length(body)", "t": "id"})], [edge("A", "N")])):
        made = client.post("/workflows", json=body)
        assert made.status_code == 201, made.text
        run = finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])
        assert run["status"] == "failed", run
        assert row_deliveries(client, run["id"]) == []
        client.delete(f"/workflows/{made.json()['id']}")


def test_a_page_done_again_sends_its_messages_with_the_same_ids_at_low_priority(client, tickets, endpoints):
    from workflows.nodes import Scope

    runner = client.app.state.workflows
    graph = client.portal.call(runner.check, WorkflowSpec.model_validate(
        spec([read(), notify("N", endpoints=["soc"])], [edge("A", "N")])))
    page = lambda: client.portal.call(functools.partial(runner._page, graph, [{"id": "1", "body": "x", "_row": "1"}],
                                                        write=True, run="r-again", scope=Scope(), totals={}))
    page()
    page()
    sent = row_deliveries(client, "r-again")
    assert len(sent) == 2 and sent[0]["params"]["message_id"] == sent[1]["params"]["message_id"]
    assert {t["priority"] for t in sent} == {"low"}
    # An endpoint the node names that is gone by then fails the node, sending nothing.
    assert client.delete("/queue/webhooks/endpoints/soc").status_code == 204
    with pytest.raises(workflow_nodes.NodeFailed, match="soc"):
        page()
    assert len(row_deliveries(client, "r-again")) == 2


def ids_by_ticket(client, run_id):
    """Each ticket's message id in a run's deliveries to soc."""
    return {json.loads(t["params"]["body"])["data"]["fields"]["ticket"]: t["params"]["message_id"]
            for t in row_deliveries(client, run_id) if t["params"]["endpoint"] == "soc"}


def test_a_notify_sends_one_message_per_version_of_a_row(client, tickets, endpoints):
    """A message's id is the workflow's, the node's, the row's key and its write number: a later run that sends an
    unchanged row sends it under the same id, which a receiver drops; an edited row is a new message."""
    made = client.post("/workflows", json=spec([read(), notify("N", endpoints=["soc"])], [edge("A", "N")])).json()
    runs = [finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])["id"]]
    assert client.put("/db/wf/tickets/2", json={"body": "bad, again"}).status_code == 200
    runs.append(finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])["id"])
    first, second = (ids_by_ticket(client, run) for run in runs)
    assert len(first) == len(second) == 5 and len(set(first.values())) == 5
    assert {t for t in first if first[t] == second[t]} == {"1", "3", "4", "5"}
    client.delete(f"/workflows/{made['id']}")


def test_a_page_a_write_into_the_table_read_failed_sends_its_unwritten_rows_again_under_their_ids(
        client, tickets, endpoints):
    assert client.put("/db/wf/tickets/_schema", json={"fields": [{"name": "score", "type": "integer"}]}
                      ).status_code == 200
    body = spec([read(filters={"seen": None}), notify("N", endpoints=["soc"]),
                 write("K", "tickets", fields={"seen": "`true`", "score": "id == '2' && 'x' || `1`"})],
                [edge("A", "N"), edge("N", "K")])
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    runs = [finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"]) for _ in "12"]
    assert [r["status"] for r in runs] == ["failed", "failed"], runs
    first, second = (ids_by_ticket(client, run["id"]) for run in runs)
    assert len(first) == 5 and second == {"2": first["2"]}
    client.delete(f"/workflows/{made.json()['id']}")


def test_a_notify_after_a_node_that_makes_rows_needs_a_key(client, tickets):
    group = {"id": "Q", "type": "sql", "settings": {"workspace": "wf", "query": "SELECT domain, count(*) AS n FROM rows GROUP BY domain"}}
    r = client.post("/workflows", json=spec([read(), group, notify("N", fields={"n": "n"})], [edge("A", "Q"), edge("Q", "N")]))
    assert r.status_code == 400 and "give key" in r.json()["detail"], r.text
    r = client.post("/workflows", json=spec([read(), group, notify("N", fields={"n": "n"}, key="domain")],
                                            [edge("A", "Q"), edge("Q", "N")]))
    assert r.status_code == 201, r.text
    client.delete(f"/workflows/{r.json()['id']}")


def test_a_notify_goes_before_a_write_into_the_table_read_on_the_same_error_way():
    body = spec([read(), write("W1", "tickets"), write("W2", "tickets"), notify("N")],
                [edge("A", "W1"), edge("W1", "W2", "error"), edge("W1", "N", "error")])
    assert Graph(WorkflowSpec.model_validate(body)).order == ["A", "W1", "N", "W2"]


def test_a_notify_sends_before_a_write_into_the_table_read_which_could_take_its_rows_out_of_a_redo(
        client, tickets, endpoints, monkeypatch):
    """A write into the table read goes last in its page, and a row it wrote is not read again: messages held until
    after it would be lost if the page were cut short there, so they go before it (a redo sends the same ids)."""
    tables = client.app.state.workflows.tables
    real = tables.put_fitting

    async def put_fitting(workspace, table, rows, **more):
        if table == "tickets":
            raise ValueError("the write was cut short")
        return await real(workspace, table, rows, **more)

    monkeypatch.setattr(tables, "put_fitting", put_fitting)
    body = spec([read(), notify("N", endpoints=["soc"]), write("K", "tickets", fields={"seen": "`true`"})],
                [edge("A", "N"), edge("N", "K")])
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    run = finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])
    assert run["status"] == "failed" and "cut short" in run["error"], run
    assert len(row_deliveries(client, run["id"])) == 5
    client.delete(f"/workflows/{made.json()['id']}")


def test_a_run_sends_at_most_notify_rows_messages_then_fails_the_node(client, tickets, endpoints, monkeypatch):
    monkeypatch.setattr(workflow_nodes, "NOTIFY_ROWS", 3)
    made = client.post("/workflows", json=spec([read(), notify("N")], [edge("A", "N")], page_size=2)).json()
    run = finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])
    assert run["status"] == "failed" and "at most 3" in run["error"], run
    # The first page's went; the second's would have passed the cap, so none of it did.
    assert run["nodes"]["N"]["sent"] == 2 and len(row_deliveries(client, run["id"])) == 4  # two endpoints each
    client.delete(f"/workflows/{made['id']}")


def test_a_notify_nobody_hears_counts_nothing_sent_and_uses_none_of_its_cap(client, tickets, monkeypatch):
    monkeypatch.setattr(client.app.state.webhooks, "urls", [])
    monkeypatch.setattr(workflow_nodes, "NOTIFY_ROWS", 3)
    made = client.post("/workflows", json=spec([read(), notify("N")], [edge("A", "N")], page_size=2)).json()
    run = finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded" and run["nodes"]["N"]["sent"] == 0, run
    client.delete(f"/workflows/{made['id']}")


def test_a_notify_row_too_large_to_send_takes_its_error_way_and_field_names_are_a_templates(client, tickets, monkeypatch):
    monkeypatch.setattr(workflow_nodes, "NOTIFY_BYTES", 40)
    body = spec([read(), notify("N")], [edge("A", "N")], invokable=True)
    made = client.post("/workflows", json=body).json()
    out = client.post(f"/workflows/{made['id']}/invoke", json={"rows": [{"id": "1", "body": "x" * 50},
                                                                        {"id": "2", "body": "short"}]}).json()
    assert out["nodes"]["N"]["rows_out"] == 1 and "more than 40" in out["rows"][0]["_error"]["message"], out
    client.delete(f"/workflows/{made['id']}")
    r = client.post("/workflows", json=spec([read(), notify("N", fields={"a b": "id"})], [edge("A", "N")]))
    assert r.status_code in (400, 422), r.text


@pytest.fixture
def dataset(client):
    """An eval dataset for a Dataset add node, made afresh; yields its id."""
    made = client.post("/admin/datasets", json={"name": "unsure"})
    assert made.status_code == 200, made.text
    yield made.json()["id"]
    client.delete(f"/admin/datasets/{made.json()['id']}")


def add(node, **more):
    return {"id": node, "type": "dataset.add", "settings": {"dataset": "unsure", "input": {"text": "body"}, **more}}


def examples(client, dataset):
    return client.get(f"/admin/datasets/{dataset}/examples").json()["examples"]


def test_a_dataset_add_node_adds_the_rows_as_examples_to_label_on_a_run_only_and_once(client, tickets, dataset):
    """The rows a model was unsure of, or could not do, go into the dataset as examples to label, its answer the
    suggestion; a dry run
    and an invoke add none, and a second run, reading the rows again, adds none twice."""
    for node, detail in ((add("D", dataset="nope"), "No dataset named 'nope'"),
                         (add("D", task="text-classification", input={"txt": "body"}), "takes no txt"),
                         (add("D", suggestion="B.label"), "'B.label' is no Task node on a way to it")):
        r = client.post("/workflows", json=spec([read(), CLASSIFY, node], [edge("A", "B"), edge("B", "D")]))
        assert r.status_code in (400, 404) and detail in r.json()["detail"], r.text
    unsure = {"id": "I", "type": "if", "settings": {"condition": "B.confidence < `0.95` && id != '5'"}}
    body = spec([read(), CLASSIFY, unsure, add("D", suggestion="B", task="text-classification")],
                [edge("A", "B"), edge("B", "I"), edge("I", "D", "true"), edge("B", "D", "error")], invokable=True)
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    dry = client.post("/workflows/dry-run", json={"spec": body}).json()
    out = client.post(f"/workflows/{made.json()['id']}/invoke", json={"rows": [{"id": "1", "body": "fine"}]}).json()
    assert dry["nodes"]["D"]["rows_out"] == 4 and out["nodes"]["D"]["rows_out"] == 1 and examples(client, dataset) == []
    for _ in range(2):
        run = finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])
        assert run["status"] == "succeeded", run["error"]
    added = examples(client, dataset)
    assert sorted(e["input"]["text"] for e in added) == ["bad", "fine thanks", "great service", "spam offer"]
    assert {(e["task"], e["reference"]) for e in added} == {("text-classification", None)}
    # What it was told to take, and none of the run's own fields (_row, _seq).
    assert {tuple(e["input"]) for e in added} == {("text",)} and not any("_seq" in (e["source_output"] or {})
                                                                         for e in added)
    assert sorted(e["source_model_id"] or "" for e in added) == ["", "test/classifier", "test/classifier",
                                                                 "test/classifier"]
    # The model's answer is each one's suggestion, the least sure first; the row it could not do has none.
    queue = client.get(f"/admin/datasets/{dataset}/to-label").json()
    assert queue["left"] == 4 and [e["suggestion"] and e["suggestion"]["confidence"] for e in queue["examples"]] == [
        0.9, 0.9, 0.9, None]
    client.delete(f"/workflows/{made.json()['id']}")


def test_a_page_done_again_after_a_busy_model_adds_its_examples_once(client, tickets, dataset, monkeypatch):
    """The first page's rows are added, then its classifier is busy: the run is tried again from that page, which
    adds the same rows again, as the same examples."""
    calls = []

    async def busy_once(self, request):
        calls.append(request.text)
        if len(calls) == 1:
            raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}

    monkeypatch.setattr(Classifier, "predict", busy_once)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 1)
    runner, looked = client.app.state.workflows, []
    find = runner.find_dataset
    monkeypatch.setattr(runner, "find_dataset", lambda name: looked.append(name) or find(name))
    body = spec([read(), add("D"), CLASSIFY], [edge("A", "D"), edge("D", "B")], page_size=2)
    made = client.post("/workflows", json=body).json()
    run = finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded" and len(calls) > len(TICKETS), run  # a page asked again
    # Looked up on save and at the run's checks (three), then for its pages once an attempt (two), not once a page.
    assert len(looked) == 5, looked
    assert sorted(e["input"]["text"] for e in examples(client, dataset)) == sorted(t["body"] for t in TICKETS)
    client.delete(f"/workflows/{made['id']}")


def test_a_dataset_add_after_rows_a_node_made_needs_a_key(client, tickets, dataset):
    """A SQL node's rows (a page-mode Script's too) that keep no _row have only their place in the page as one, the
    same on every page: a Dataset add after one is refused without a key, and adds every row with one."""
    sql = lambda query: {"id": "Q", "type": "sql", "settings": {"workspace": "wf", "query": query}}
    refused = client.post("/workflows", json=spec([read(), sql("SELECT body FROM rows"), add("D")],
                                                  [edge("A", "Q"), edge("Q", "D")]))
    assert refused.status_code == 400 and "'Q'" in refused.json()["detail"] and "key" in refused.json()["detail"]
    made = client.post("/workflows", json=spec([read(), sql("SELECT _row, body FROM rows"), add("D", key="_row")],
                                               [edge("A", "Q"), edge("Q", "D")], page_size=2))
    assert made.status_code == 201, made.text
    assert finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])["status"] == "succeeded"
    assert len(examples(client, dataset)) == len(TICKETS)
    client.delete(f"/workflows/{made.json()['id']}")


def test_a_dataset_adds_examples_by_the_workflow_and_table_not_by_name(client, tickets, dataset):
    """Two workflows of one name each add their rows, and a renamed one adds none again; one pointed at another table
    adds that table's rows, though their ids are those it added."""
    for row in TICKETS:
        assert client.put(f"/db/wf/mails/{row['id']}", json={"id": row["id"], "body": "mail"}).status_code == 201
    run = lambda id: finished(client, client.post(f"/workflows/{id}/run", json={}).json()["id"])
    one = client.post("/workflows", json=spec([read(), add("D")], [edge("A", "D")])).json()
    two = client.post("/workflows", json=spec([read(), add("D")], [edge("A", "D")])).json()
    run(one["id"]), run(two["id"])
    assert len(examples(client, dataset)) == 2 * len(TICKETS)
    renamed = client.put(f"/workflows/{one['id']}", json=spec([read(), add("D")], [edge("A", "D")], name="Renamed"))
    assert renamed.status_code == 200 and run(one["id"])["nodes"]["D"]["written"] == 0
    moved = client.put(f"/workflows/{one['id']}", json=spec([read(table="mails"), add("D")], [edge("A", "D")]))
    assert moved.status_code == 200 and run(one["id"])["nodes"]["D"]["written"] == len(TICKETS)
    for workflow in (one, two):
        client.delete(f"/workflows/{workflow['id']}")


def test_a_row_without_the_tasks_input_or_too_large_goes_to_a_dataset_adds_error_output(client, tickets, dataset):
    assert client.put("/db/wf/tickets/8", json={"id": "8", "note": "no body"}).status_code == 201
    assert client.put("/db/wf/tickets/9", json={"id": "9", "body": "x" * 65 * 1024}).status_code == 201
    body = spec([read(), add("D", task="text-classification"), write("F", "unfit", fields={"why": "_error.message"})],
                [edge("A", "D"), edge("D", "F", "error")])
    made = client.post("/workflows", json=body).json()
    run = finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded" and run["nodes"]["D"]["written"] == len(TICKETS), run
    why = {r["id"]: r["why"] for r in client.get("/db/wf/unfit").json()["rows"]}
    assert why.keys() == {"8", "9"} and "text" in why["8"] and "KiB" in why["9"], why
    client.delete(f"/workflows/{made['id']}")


def test_a_run_stamps_the_rows_it_writes_and_keeps_its_spec_and_model_revisions(client, tickets, monkeypatch):
    from models import hub
    commit = "0123456789abcdef0123456789abcdef01234567"
    monkeypatch.setattr(hub, "commit_of", lambda repo_id, revision=None: commit)
    client.delete("/models/clear")  # loaded afresh, so its revision is read
    body = spec([read(), CLASSIFY, write("K", "stamped", fields={"label": "B.label"}),
                 write("U", "unstamped", fields={"label": "B.label"}, stamp=False), write("F", "failed3")],
                [edge("A", "B"), edge("B", "K"), edge("B", "U"), edge("B", "F", "error")])
    workflow = client.post("/workflows", json=body).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert client.get("/db/wf/stamped/1").json() == {"id": "1", "label": "POSITIVE", "_run": run["id"]}
    assert client.get("/db/wf/unstamped/1").json() == {"id": "1", "label": "POSITIVE"}
    # The run a row names says what made it: the spec as it ran, and the commit of the model's weights.
    assert run["spec"]["nodes"][1]["settings"]["model"] == "test/classifier"
    assert run["nodes"]["B"]["revisions"] == {"test/classifier": [commit]}
    # A dry run writes nothing, so stamps nothing; it says the revisions too.
    out = client.post("/workflows/dry-run", json={"spec": body}).json()
    assert out["nodes"]["B"]["revisions"] == {"test/classifier": [commit]} and "_run" not in out["nodes"]["B"]["samples"][0]
    client.delete("/models/clear")


def test_a_write_into_its_own_table_keeps_the_fields_it_does_not_set_and_the_vector(client, tickets):
    """A Table write merges into the row of its id: a run that tags its rows in place keeps the rest of each, the
    vector among them, which a run reads the rows without."""
    made = client.post("/db/wf", json={"name": "points", "fields": [
        {"name": "label", "type": "string"}, {"name": "v", "type": "vector", "dimensions": 3}]})
    assert made.status_code == 201, made.text
    assert client.put("/db/wf/points/a", json={"label": "x", "v": [1, 0, 0]}).status_code == 201
    body = spec([{"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "points"}},
                 {"id": "S", "type": "set", "settings": {"fields": {"tag": "'seen'"}}},
                 write("K", "points", fields={"tag": "tag"}), write("W", "points")],
                [edge("A", "S"), edge("S", "K"), edge("S", "W")])
    workflow = client.post("/workflows", json=body).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded", run
    row = client.get("/db/wf/points/a").json()
    assert row["label"] == "x" and row["tag"] == "seen" and row["v"] == pytest.approx([1, 0, 0])


def test_only_new_reads_what_came_since_the_last_run_and_reset_reads_all_again(client, tickets):
    body = spec([read(only_new=True), {"id": "S", "type": "set", "settings": {"fields": {"seen": "`true`"}}},
                 write("K", "seen")], [edge("A", "S"), edge("S", "K")])
    workflow = client.post("/workflows", json=body).json()
    start = lambda: finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert start()["rows"] == 5
    assert client.put("/db/wf/tickets/6", json={"id": "6", "body": "new one"}).status_code == 201
    assert start()["rows"] == 1
    assert start()["rows"] == 0
    assert client.post(f"/workflows/{workflow['id']}/reset").json()["last_read"] == 0
    assert start()["rows"] == 6


def test_a_filter_on_the_read_tags_its_own_table_reading_only_the_rows_not_done(client, tickets, monkeypatch):
    """Table read's filters are a /db list's, applied in its read: a workflow labelling its own table reads only the
    rows with no label, so the next run reads none. A run a busy model stopped goes on from its last page, still
    filtered; a dry run reads as a run does; an invoke takes every row it is given."""
    calls = []

    async def busy_once(self, request):
        calls.append(request.text)
        if len(calls) == 3:
            raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}

    monkeypatch.setattr(Classifier, "predict", busy_once)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 1)
    assert client.put("/db/wf/tickets/2", json={"body": "bad", "label": "DONE"}).status_code == 200
    seen = {"id": "S", "type": "set", "settings": {"fields": {"seen": "`true`"}}}
    preview = client.post("/workflows/dry-run", json={"spec": spec([read(filters={"label": None}), seen],
                                                                   [edge("A", "S")])})
    assert preview.json()["rows"] == len(TICKETS) - 1, preview.text
    body = spec([read(filters={"label": None}), CLASSIFY, write("K", "tickets", fields={"label": "B.label"})],
                [edge("A", "B"), edge("B", "K")], page_size=1, invokable=True)
    made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    start = lambda: finished(client, client.post(f"/workflows/{made.json()['id']}/run", json={}).json()["id"])
    done = start()
    assert done["status"] == "succeeded" and done["rows"] == len(TICKETS) - 1, done
    assert len(calls) == len(TICKETS)  # the four not done, and the busy one again
    assert client.get("/db/wf/tickets/_count", params={"label": "POSITIVE"}).json()["count"] == len(TICKETS) - 1
    assert start()["rows"] == 0 and len(calls) == len(TICKETS)
    invoked = client.post(f"/workflows/{made.json()['id']}/invoke", json={"rows": [{"body": "hi", "label": "DONE"}]})
    assert [row["B"]["label"] for row in invoked.json()["rows"]] == ["POSITIVE"], invoked.text


@pytest.mark.parametrize("filters, detail", [
    ({"x:in": "a"}, "Filter x:in: a list of 1 to"),
    ({"x:in": []}, "Filter x:in: a list of 1 to"),
    ({"x": ["a", "b"]}, "Filter x: its value is a text"),
    ({"score:gt": True}, "Filter score:gt: compare a number or a text"),
    ({"label:gt": None}, "Filter label:gt: compare a number or a text"),
    ({"x": float("nan")}, "Filter x: its value is a text"),
    ({"id:gt": 5}, "Filter id=5: the field is string"),
    # Against the table read, as it is when saved: n is an integer there.
    ({"n": "x"}, 'Filter n="x": the field is integer'),
])
def test_a_filter_every_read_would_refuse_is_refused_on_save_naming_the_node(client, tickets, filters, detail):
    assert client.put("/db/wf/tickets/_schema", json={"fields": [{"name": "n", "type": "integer"}]}).status_code == 200
    body = spec([read(filters=filters), {"id": "S", "type": "set", "settings": {"fields": {"x": "`1`"}}}],
                [edge("A", "S")])
    # Sent as Python's json writes it, which writes a NaN as NaN, a token the service's parser takes.
    r = client.post("/workflows", content=json.dumps(body), headers={"content-type": "application/json"})
    assert r.status_code == 400, r.text
    assert r.json()["detail"].startswith("Node 'A': ") and detail in r.json()["detail"], r.text


def test_only_new_with_a_filter_reads_the_new_rows_it_selects(client, tickets):
    seen = {"id": "S", "type": "set", "settings": {"fields": {"seen": "`true`"}}}
    body = spec([read(only_new=True, filters={"domain:ne": "b.example"}), seen, write("K", "seen")],
                [edge("A", "S"), edge("S", "K")])
    workflow = client.post("/workflows", json=body).json()
    start = lambda: finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert start()["rows"] == len(TICKETS) - 1
    assert client.put("/db/wf/tickets/6", json={"body": "new", "domain": "b.example"}).status_code == 201
    assert client.put("/db/wf/tickets/7", json={"body": "newer", "domain": "z.example"}).status_code == 201
    assert start()["rows"] == 1
    assert start()["rows"] == 0


def _held(gate, asked=None):
    """A classifier's answer once ``gate`` is set: a run waits on its first page until the test lets it go. ``asked``
    is set as the classifier is asked: the run has read its workflow, which it does after it shows as running."""
    async def predict(self, request):
        if asked is not None:
            asked.set()
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}
    return predict


def test_a_run_that_ends_leaves_a_change_of_table_or_a_reset_made_while_it_ran(client, tickets, monkeypatch):
    for i in range(3):
        assert client.put(f"/db/wf/other/{i}", json={"body": f"other {i}"}).status_code == 201
    assert client.put("/db/wf/tickets/9", json={"body": "the newest"}).status_code == 201
    gate, asked = threading.Event(), threading.Event()
    monkeypatch.setattr(Classifier, "predict", _held(gate, asked))
    body = spec([read(only_new=True), CLASSIFY, write("K", "seen")], [edge("A", "B"), edge("B", "K")], page_size=1)
    workflow = client.post("/workflows", json=body).json()
    start = lambda: client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    going = start()
    assert asked.wait(10), "the run never reached its first page"
    other = {**body, "nodes": [read(only_new=True, table="other"), *body["nodes"][1:]]}
    assert client.put(f"/workflows/{workflow['id']}", json=other).json()["last_read"] == 0
    gate.set()
    assert finished(client, going["id"])["status"] == "succeeded"
    assert finished(client, start()["id"])["rows"] == 3
    assert client.put("/db/wf/other/3", json={"body": "other 3"}).status_code == 201
    gate.clear()
    asked.clear()
    going = start()
    assert asked.wait(10), "the run never reached its first page"
    assert client.post(f"/workflows/{workflow['id']}/reset").json()["last_read"] == 0
    gate.set()
    assert finished(client, going["id"])["status"] == "succeeded"
    assert finished(client, start()["id"])["rows"] == 4
    # Saved with only another name while a run goes: the run still says how far it read.
    assert client.put("/db/wf/other/4", json={"body": "other 4"}).status_code == 201
    gate.clear()
    asked.clear()
    going = start()
    assert asked.wait(10), "the run never reached its first page"
    assert client.put(f"/workflows/{workflow['id']}", json={**other, "name": "Renamed"}).status_code == 200
    gate.set()
    assert finished(client, going["id"])["status"] == "succeeded"
    assert finished(client, start()["id"])["rows"] == 0


def test_a_run_that_fails_keeps_how_far_its_pages_read_so_the_next_does_not_redo_them(client, tickets):
    # Written again, the row the classifier cannot do is the last read: on the third page of two rows.
    assert client.put("/db/wf/tickets/2", json={"id": "2", "body": "bad"}).status_code == 200
    body = spec([read(only_new=True), CLASSIFY, write("K", "seen")], [edge("A", "B"), edge("B", "K")], page_size=2)
    workflow = client.post("/workflows", json=body).json()
    calls = lambda: sum(m.calls["predict"] for m in Classifier.instances)
    for asked in (5, 1):
        before = calls()
        run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
        assert run["status"] == "failed" and calls() - before == asked, run


async def _slowly(self, request):
    """A classifier's answer, a tenth of a second late: a run of the five tickets a page at a time takes half a second."""
    await asyncio.sleep(0.1)
    return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}


def test_a_run_waiting_takes_the_workflow_as_saved_when_it_starts(client, tickets, monkeypatch):
    """Asking for a run while one waits gives that one: it runs what is saved by the time it starts, not what was
    saved when it was first asked for."""
    monkeypatch.setattr(Classifier, "predict", _slowly)
    v1 = spec([read(), CLASSIFY, write("K", "v1")], [edge("A", "B"), edge("B", "K")], page_size=1)
    workflow = client.post("/workflows", json=v1).json()
    going = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    until(lambda: client.get(f"/workflows/runs/{going['id']}").json()["status"] == "running")
    waiting = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    assert waiting["status"] == "queued"
    v2 = {**v1, "nodes": [read(), CLASSIFY, write("K", "v2")]}
    assert client.put(f"/workflows/{workflow['id']}", json=v2).status_code == 200
    assert client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"] == waiting["id"]
    done = finished(client, waiting["id"])
    assert done["status"] == "succeeded" and done["spec"]["nodes"][2]["settings"]["table"] == "v2", done
    assert len(client.get("/db/wf/v2").json()["rows"]) == len(TICKETS)
    assert finished(client, going["id"])["spec"]["nodes"][2]["settings"]["table"] == "v1"


def test_a_run_takes_a_webhook_url_and_a_run_waiting_keeps_its_own(client, tickets, monkeypatch):
    monkeypatch.setattr(Classifier, "predict", _slowly)
    monkeypatch.setattr(client.app.state.webhooks, "allow_private", True)  # its webhook_urls are this host's
    workflow = client.post("/workflows", json=spec([read(), CLASSIFY, write("K", "hooked")],
                                                   [edge("A", "B"), edge("B", "K")], page_size=1)).json()
    start = lambda hook=None: client.post(f"/workflows/{workflow['id']}/run", json={"webhook_url": hook} if hook else {})
    going = start("http://127.0.0.1:9/a").json()
    assert client.portal.call(client.app.state.tasks.lookup, going["id"])["webhook_url"] == "http://127.0.0.1:9/a"
    until(lambda: client.get(f"/workflows/runs/{going['id']}").json()["status"] == "running")
    waiting = start("http://127.0.0.1:9/b").json()
    assert start("http://127.0.0.1:9/b").json()["id"] == start().json()["id"] == waiting["id"]
    assert start("http://127.0.0.1:9/c").status_code == 409
    assert finished(client, waiting["id"])["status"] == "succeeded"


def test_deleting_a_workflow_cancels_its_run_waiting_and_its_run_going(client, tickets, monkeypatch):
    """One run may wait while one runs: both go with the workflow, and their tasks (which hold what they stored)."""
    monkeypatch.setattr(Classifier, "predict", _slowly)
    workflow = client.post("/workflows", json=spec([read(), CLASSIFY, write("K", "slow")], [edge("A", "B"),
                                                                                          edge("B", "K")],
                                                   page_size=1)).json()
    going = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    until(lambda: client.get(f"/workflows/runs/{going['id']}").json()["status"] == "running")
    waiting = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    assert waiting["id"] != going["id"] and waiting["status"] == "queued"
    assert client.delete(f"/workflows/{workflow['id']}").status_code == 204
    # The running one has ended (a cancel waits for it), and the runs went with the workflow.
    assert client.app.state.tasks.running_on("workflow", workflow["id"]) is None
    assert [client.get(f"/workflows/runs/{run['id']}").status_code for run in (going, waiting)] == [404, 404]
    assert client.portal.call(client.app.state.tasks.lookup, going["id"]) is None


def test_a_finished_run_is_kept_workflow_run_days(client, tickets):
    """Each run is a task, which holds its progress, a trigger every minute half a million a year: they go once
    older than WORKFLOW_RUN_DAYS, in the task runner's hourly prune."""
    workflow = client.post("/workflows", json=spec([read(), write("K", "kept")], [edge("A", "K")])).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["rows"] > 0
    keep_s = Config.WORKFLOW_RUN_DAYS * 86400
    assert client.app.state.tasks.kinds["workflow"].keep_s == keep_s
    store = client.app.state.tasks.store
    assert client.portal.call(store.prune, "workflow", time.time() - keep_s) == 0
    assert client.portal.call(store.prune, "workflow", time.time() + 60) >= 1
    assert client.get(f"/workflows/runs/{run['id']}").status_code == 404


def test_a_workflow_changed_to_read_another_table_reads_it_all(client, tickets):
    """How far runs read is a write number of the table they read: of no meaning to another one."""
    for i in range(3):
        assert client.put(f"/db/wf/other/{i}", json={"body": f"other {i}"}).status_code == 201
    assert client.put("/db/wf/tickets/9", json={"body": "the newest"}).status_code == 201
    body = spec([read(only_new=True), write("K", "seen")], [edge("A", "K")])
    workflow = client.post("/workflows", json=body).json()
    assert finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])["rows"] == 6
    other = {**body, "nodes": [read(only_new=True, table="other"), body["nodes"][1]]}
    assert client.put(f"/workflows/{workflow['id']}", json=other).json()["last_read"] == 0
    assert finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])["rows"] == 3


def test_only_new_waits_for_a_write_under_way_so_its_rows_are_not_passed(client, tickets):
    """A write takes its rows' numbers as it starts, and may commit after a later write: a run that read up to the
    later one would pass its rows for good. A run reads how far to go once no write to its table is under way."""
    tables = app_module.app.state.tables
    started, release = threading.Event(), threading.Event()

    def slow_write():
        with tables._writing("wf", ["tickets"]) as db:
            tables._put(db, "wf", "tickets", [{"id": "late", "body": "late"}])
            started.set()
            release.wait(5)

    workflow = client.post("/workflows", json=spec([read(only_new=True), write("K", "seen")], [edge("A", "K")])).json()
    writer = threading.Thread(target=slow_write)
    writer.start()
    assert started.wait(5)
    assert client.put("/db/wf/tickets/early", json={"body": "early"}).status_code == 201
    threading.Timer(0.5, release.set).start()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    writer.join(5)
    assert run["status"] == "succeeded" and run["rows"] == len(TICKETS) + 2, run
    assert "late" in {r["id"] for r in client.get("/db/wf/seen?_limit=100").json()["rows"]}


def test_a_lookup_that_could_not_be_made_is_the_rows_error_not_an_empty_answer(client, tickets, monkeypatch):
    # By domain: what each enricher answered for it.
    answers = {
        "a.example": [{"enricher": "dns", "status": "ok", "outputs": {"ip": "1.2.3.4"}}],
        "b.example": [{"enricher": "dns", "status": "not_found", "outputs": {}}],
        "c.example": [{"enricher": "dns", "status": "ok", "outputs": {"ip": "5.6.7.8"}},
                      {"enricher": "vt", "status": "rate_limited", "error": "2/min"}],
        "d.example": [{"enricher": "vt", "status": "no_key", "error": "VT_KEY is not set"}],
        "e.example": [{"enricher": "vt", "status": "disabled"}],
    }

    async def enrich(value, names=None):
        results = answers[value]
        merged = {k: v for r in results if r["status"] == "ok" for k, v in r["outputs"].items()}
        return {"value": value, "results": results, "merged": merged}

    monkeypatch.setattr(client.app.state.workflows, "enrich", enrich)
    body = spec([read(), {"id": "E", "type": "enrich", "settings": {"value": "domain"}}, write("K", "found"),
                 write("F", "failed")], [edge("A", "E"), edge("E", "K"), edge("E", "F", "error")])
    out = client.post("/workflows/dry-run", json={"spec": body}).json()
    # Found, and found nothing, go on; a rate limit, even beside an answer, a missing key, and no enricher asked fail.
    assert out["nodes"]["E"]["rows_out"] == 2 and out["nodes"]["E"]["failed"] == 3
    assert "vt: 2/min" in out["nodes"]["E"]["error"]


def test_branches_of_one_row_are_merged_by_row(client, tickets):
    body = spec([read(), {"id": "L", "type": "set", "settings": {"fields": {"short": "length(body) < `6`"}}},
                 {"id": "R", "type": "set", "settings": {"fields": {"loud": "contains(body, 'great')"}}},
                 {"id": "M", "type": "merge"}, write("K", "both")],
                [edge("A", "L"), edge("A", "R"), edge("L", "M"), edge("R", "M"), edge("M", "K")])
    out = client.post("/workflows/dry-run", json={"spec": body}).json()
    assert out["nodes"]["M"]["rows_in"] == 10 and out["nodes"]["M"]["rows_out"] == 5
    merged = out["nodes"]["M"]["samples"][0]
    # Each way's own field, on its own copy of the row: both, once merged.
    assert merged["short"] is False and merged["loud"] is True


def two_ways(edges):
    """The nodes the ``edges`` name, of: sets S and T, IFs I and J, a Merge M, an Explode E and its Gather G, the
    classifier B, and Table writes K (of two fields) and W (of every field)."""
    named = {e[end] for e in edges for end in ("source", "target")}
    pool = [read(), *[{"id": id, "type": "set", "settings": {"fields": {id: "`true`"}}} for id in ("S", "T")],
            *[{"id": id, "type": "if", "settings": {"condition": "length(body) < `6`"}} for id in ("I", "J")],
            {"id": "M", "type": "merge"}, {"id": "E", "type": "explode", "settings": {"list": "lines"}},
            {"id": "G", "type": "gather", "settings": {"explode": "E", "fields": {"item": "E.item"}}}, CLASSIFY,
            write("K", "both", fields={"S": "S", "T": "T"}), write("W", "both")]
    return spec([n for n in pool if n["id"] in named], edges)


@pytest.mark.parametrize("edges, node", [
    ([edge("A", "S"), edge("A", "T"), edge("S", "B"), edge("T", "B")], "B"),  # a diamond
    ([edge("A", "S"), edge("S", "B"), edge("A", "B")], "B"),  # a way round and a short cut
    ([edge("A", "S"), edge("A", "T"), edge("S", "M"), edge("T", "M"), edge("M", "B"), edge("S", "B")], "B"),  # past M
    # One output's rows taken two ways, though IFs after send each copy one of theirs.
    ([edge("A", "I"), edge("A", "J"), edge("I", "B", "true"), edge("J", "B", "false")], "B"),
    # A write of named fields would write each way's, null where it set none, over the other's.
    ([edge("A", "S"), edge("A", "T"), edge("S", "K"), edge("T", "K")], "K"),
    # A write of every field writes a row once, but gives on each copy it wrote: done twice after it.
    ([edge("A", "S"), edge("A", "T"), edge("S", "W"), edge("T", "W"), edge("W", "B")], "B"),
])
def test_a_node_a_row_reaches_by_two_ways_is_refused_saying_to_merge_them_first(client, tickets, edges, node):
    r = client.post("/workflows", json=two_ways(edges))
    assert r.status_code == 400 and f"Node {node!r} would get a row of 'A' by two ways" in r.json()["detail"], r.text
    assert "put a Merge before it" in r.json()["detail"]


@pytest.mark.parametrize("edges", [
    # A Merge, or a Gather, on one way only: the IF's true and false ways still take different rows.
    [edge("A", "I"), edge("A", "T"), edge("I", "M", "true"), edge("M", "B"), edge("I", "B", "false")],
    [edge("A", "I"), edge("A", "T"), edge("I", "E", "true"), edge("E", "G"), edge("G", "B"), edge("I", "B", "false")],
    # A Gather puts an item that came two ways back into one, a write of every field a row by its id.
    [edge("A", "E"), edge("E", "S"), edge("E", "T"), edge("S", "G"), edge("T", "G")],
    [edge("A", "S"), edge("A", "T"), edge("S", "W"), edge("T", "W")],
])
def test_ways_that_take_different_rows_or_meet_where_they_are_put_back_together_are_saved(client, tickets, edges):
    r = client.post("/workflows", json=two_ways(edges))
    assert r.status_code == 201, r.text


def test_the_ways_of_an_if_meet_again_and_each_row_is_done_once(client, tickets):
    # An IF's true and false ways take different rows, so the classifier after both asks once a row.
    body = spec([read(), {"id": "I", "type": "if", "settings": {"condition": "length(body) < `6`"}},
                 {"id": "S", "type": "set", "settings": {"fields": {"short": "`true`"}}}, CLASSIFY],
                [edge("A", "I"), edge("I", "S", "true"), edge("S", "B"), edge("I", "B", "false")])
    assert client.post("/workflows", json=body).status_code == 201
    out = client.post("/workflows/dry-run", json={"spec": body}).json()
    assert out["nodes"]["B"]["rows_in"] == len(TICKETS), out["nodes"]


# ----------------------------------------------------------------------- SQL
def test_a_sql_node_joins_the_rows_with_a_table_filters_and_reshapes_them(client, tickets):
    for domain, owner in (("a.example", "ann"), ("d.example", "dan")):
        assert client.put(f"/db/wf/owners/{domain}", json={"id": domain, "owner": owner}).status_code == 201
    # A field the table does not declare is in its _rest; a result of a node before is JSON.
    query = ("SELECT r.id, r._row, r.B->>'label' AS label, o._rest->>'owner' AS owner FROM rows r "
             "JOIN owners o ON o.id = r.domain ORDER BY r.id")
    body = spec([read(), CLASSIFY, {"id": "Q", "type": "sql", "settings": {"workspace": "wf", "query": query}},
                 write("K", "owned")], [edge("A", "B"), edge("B", "Q"), edge("Q", "K")])
    out = client.post("/workflows/dry-run", json={"spec": body}).json()
    # The classifier's rows (but the one it failed), the two with an owner left, as the SQL made them.
    assert out["nodes"]["Q"]["rows_in"] == 4 and out["nodes"]["Q"]["rows_out"] == 2
    assert [{k: r[k] for k in ("id", "label", "owner")} for r in out["nodes"]["Q"]["samples"]] == [
        {"id": "1", "label": "POSITIVE", "owner": "ann"}, {"id": "4", "label": "SPAM", "owner": "dan"}]
    workflow = client.post("/workflows", json={**body, "edges": [*body["edges"], edge("B", "F", "error")],
                                               "nodes": [*body["nodes"], write("F", "unowned_failed")]}).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded"
    assert client.get("/db/wf/owned/4").json() == {"id": "4", "label": "SPAM", "owner": "dan", "_run": run["id"]}
    # A count is a row the SQL made: it comes back from an invoke after the rows given.
    count = {"id": "C", "type": "sql", "settings": {"workspace": "wf", "query": "SELECT count(*) AS n FROM rows"}}
    counted = client.post("/workflows", json=spec([read(), count], [edge("A", "C")], name="Count",
                                                  invokable=True)).json()
    rows = client.post(f"/workflows/{counted['id']}/invoke", json={"rows": [{"x": 1}, {"x": 2}]}).json()["rows"]
    assert rows == [{"x": 1}, {"x": 2}, {"n": 2}]


# --------------------------------------------------------------------- files
class Listener(FakeModel):
    """Hears how many bytes of audio it was given."""

    async def predict(self, request):
        return {"text": f"heard {len(request.audio)} bytes of {request.filename}", "language": "en"}


class Looker(FakeModel):
    """Says what the chat's image was."""

    async def predict(self, request):
        url = request.messages[0].content[1].image_url.url
        return {"text": f"saw {url.split(';')[0]}"}


@pytest.fixture
def media(client, tickets):
    """A bucket of the wf workspace with a page, a recording and an image."""
    assert client.post("/db/wf", json={"name": "media", "bucket": True}).status_code == 201
    files = {"page.html": ("text/html", b"<html><head><title>x</title></head><body><p>spam offer</p></body></html>"),
             "call.wav": ("audio/wav", b"RIFF" + bytes(96)), "cat.png": ("image/png", b"\x89PNG" + bytes(28))}
    for name, (kind, data) in files.items():
        r = client.post("/db/wf/media/_files", params={"name": name}, content=data, headers={"Content-Type": kind})
        assert r.status_code == 201, r.text
    return "media"


def media_read():
    return {"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "media"}}


def only(kind):
    return {"id": "I", "type": "if", "settings": {"condition": f"starts_with(content_type, '{kind}')"}}


def read_file(encoding, **more):
    return {"id": "F", "type": "file", "settings": {"workspace": "wf", "bucket": "media", "encoding": encoding, **more}}


def test_a_file_node_takes_a_buckets_files_to_a_model_as_text_audio_or_an_image(client, media):
    def dry(kind, *nodes):
        ids = ["A", "I", *(n["id"] for n in nodes)]
        edges = [edge(a, b, "true" if a == "I" else "out") for a, b in zip(ids, ids[1:])]
        r = client.post("/workflows/dry-run", json={"spec": spec([media_read(), only(kind), *nodes], edges)})
        assert r.status_code == 200, r.text
        return r.json()["nodes"]

    # A page's visible text, to a text task.
    out = dry("text/", read_file("text"), {**CLASSIFY, "settings": {**CLASSIFY["settings"], "inputs": {"text": "F.content"}}})
    assert out["F"]["samples"][0]["F"] == {"content": "spam offer", "name": "page.html", "content_type": "text/html",
                                           "size": 72}
    assert out["B"]["samples"][0]["B"]["label"] == "SPAM"
    # A recording, as base64, to speech-to-text.
    with registered(Listener, task="speech-to-text", match="stt:*"):
        hear = {"id": "S", "type": "task", "settings": {"task": "speech-to-text", "model": "stt:m",
                                                        "inputs": {"audio": "F.content", "filename": "F.name"}}}
        out = dry("audio/", read_file("base64"), hear)
    assert out["S"]["samples"][0]["S"]["text"] == "heard 100 bytes of call.wav"
    # An image, as a data URL, in a vision-language chat.
    with registered(Looker, task="vision-language", match="vlm:*"):
        chat = ("[{role: 'user', content: [{type: 'text', text: 'What is it?'}, "
                "{type: 'image_url', image_url: {url: F.content}}]}]")
        look = {"id": "V", "type": "task", "settings": {"task": "vision-language", "model": "vlm:m",
                                                        "inputs": {"text": "'What is it?'", "messages": chat}}}
        out = dry("image/", read_file("data_url"), look)
    assert out["V"]["samples"][0]["V"]["text"] == "saw data:image/png"


def test_the_nodes_that_only_compute_run_off_the_event_loop(client, tickets, monkeypatch):
    on_loop, real = [], workflow_nodes.search

    def watched(expression, row):
        with contextlib.suppress(RuntimeError):
            asyncio.get_running_loop()
            on_loop.append(expression)
        return real(expression, row)

    monkeypatch.setattr(workflow_nodes, "search", watched)
    nodes = [read(), {"id": "I", "type": "if", "settings": {"condition": "id != 'none'"}},
             {"id": "S", "type": "set", "settings": {"fields": {"seen": "id"}}}, write("K", "seen")]
    r = client.post("/workflows/dry-run", json={"spec": spec(nodes, [edge("A", "I", "out"), edge("I", "S", "true"),
                                                                   edge("S", "K")])})
    assert r.status_code == 200 and r.json()["nodes"]["K"]["rows_in"] == 5, r.text
    assert on_loop == []


def test_a_file_node_reads_a_few_files_at_once(client, media, monkeypatch):
    reading, most, real = [0], [0], client.app.state.workflows.read_file

    async def counted(*args):
        reading[0] += 1
        most[0] = max(most[0], reading[0])
        await asyncio.sleep(0.05)
        try:
            return await real(*args)
        finally:
            reading[0] -= 1

    monkeypatch.setattr(workflow_nodes, "FILE_READS", 2)
    monkeypatch.setattr(client.app.state.workflows, "read_file", counted)
    r = client.post("/workflows/dry-run", json={"spec": spec([media_read(), read_file("base64")], [edge("A", "F")])})
    assert r.json()["nodes"]["F"]["rows_out"] == 3 and most[0] == 2


FILE = {"id": "F", "type": "file", "settings": {"workspace": "wf", "bucket": "media"}}
ON_CONTENT = {**CLASSIFY, "settings": {**CLASSIFY["settings"], "inputs": {"text": "F.content"}}}


def split(text):
    return {"id": "S", "type": "split", "settings": {"text": text}}


@pytest.mark.parametrize("nodes, edges, refused", [
    # Any way from the File node's out output keeps its content: a task's error output, a Merge, a Split of another
    # field, a Split's error output (the row it could not cut, whole).
    ([read(), FILE, ON_CONTENT, write("K", "t")], [edge("A", "F"), edge("F", "B"), edge("B", "K", "error")], True),
    ([read(), FILE, {"id": "M", "type": "merge", "settings": {}}, write("K", "t")],
     [edge("A", "F"), edge("A", "M"), edge("F", "M"), edge("M", "K")], True),
    ([read(), FILE, split("body"), write("K", "t")], [edge("A", "F"), edge("F", "S"), edge("S", "K")], True),
    ([read(), FILE, split("F.content"), write("K", "t")], [edge("A", "F"), edge("F", "S"), edge("S", "K", "error")],
     True),
    # A Split of the content leaves it out of its chunks; the error output's rows hold none; a way beside the File
    # node's does not take its rows.
    ([read(), FILE, split("F.content"), write("K", "t")], [edge("A", "F"), edge("F", "S"), edge("S", "K")], False),
    ([read(), FILE, write("K", "t")], [edge("A", "F"), edge("F", "K", "error")], False),
    ([read(), FILE, write("W", "t", fields={"name": "F.name"}), write("K", "t")],
     [edge("A", "F"), edge("F", "W"), edge("A", "K")], False),
])
def test_a_write_of_every_field_is_refused_where_a_files_content_reaches_it(nodes, edges, refused):
    def graph():
        return Graph(WorkflowSpec.model_validate(spec(nodes, edges)))

    if refused:
        with pytest.raises(Refused, match="Node 'K' writes every field of its rows, and 'F' puts"):
            graph()
    else:
        graph()


def test_a_queued_run_of_a_spec_a_check_now_refuses_fails_keeping_its_spec(client, media, monkeypatch):
    """Saved before the check, it fails as a run whose node a check refuses does, not as an error of its own."""
    body = spec([media_read(), read_file("text"), write("K", "texts")], [edge("A", "F"), edge("F", "K")])
    with monkeypatch.context() as m:
        m.setattr(Graph, "_check_file_content", lambda self, file: None)
        made = client.post("/workflows", json=body)
    assert made.status_code == 201, made.text
    # Queued as a trigger queues it: the run route checks the spec first.
    queued = client.portal.call(functools.partial(client.app.state.tasks.submit, "workflow", ref=made.json()["id"],
                                                  params={}))
    run = finished(client, queued["id"])
    assert run["status"] == "failed" and "give 'K' the fields to write" in run["error"], run
    assert run["spec"]["nodes"][2]["id"] == "K"


def test_a_file_it_cannot_read_takes_the_error_way(client, media):
    # Its error output's rows hold no content: a write of every field may take them.
    nodes = [media_read(), read_file("text", max_bytes=80), write("K", "texts", fields={"text": "F.content"}),
             write("E", "unread")]
    edges = [edge("A", "F"), edge("F", "K"), edge("F", "E", "error")]
    out = client.post("/workflows/dry-run", json={"spec": spec(nodes, edges)}).json()["nodes"]["F"]
    # The page fits, the recording is too large, the image is not text.
    assert out["rows_out"] == 1 and out["failed"] == 2
    missing = client.post("/workflows/dry-run", json={"spec": spec(
        [read(), {**read_file("text"), "settings": {**read_file("text")["settings"], "file": "id"}},
         write("E", "unread")], [edge("A", "F"), edge("F", "E", "error")])}).json()["nodes"]["F"]
    assert missing["failed"] == 5 and "file id" in missing["error"]
    r = client.post("/workflows", json=spec([read(), {**read_file("text"), "settings": {
        **read_file("text")["settings"], "bucket": "tickets"}}], [edge("A", "F")]))
    assert r.status_code == 400 and "Node 'F'" in r.json()["detail"]


def test_a_file_node_reads_a_pdfs_text_and_sends_a_locked_one_the_error_way(client, media):
    from tests.test_file_text import encrypted, pdf

    for name, data in (("report.pdf", pdf("Quarterly numbers")), ("locked.pdf", encrypted(pdf("x"), "pw", "pw"))):
        r = client.post("/db/wf/media/_files", params={"name": name}, content=data,
                        headers={"Content-Type": "application/pdf"})
        assert r.status_code == 201, r.text
    nodes = [media_read(), only("application/pdf"), read_file("text"), write("E", "unread")]
    edges = [edge("A", "I"), edge("I", "F", "true"), edge("F", "E", "error")]
    out = client.post("/workflows/dry-run", json={"spec": spec(nodes, edges)}).json()["nodes"]["F"]
    assert [s["F"]["content"] for s in out["samples"] if "F" in s] == ["Quarterly numbers"]
    assert out["failed"] == 1 and "locked.pdf is encrypted with a password" in out["error"]


def test_a_text_is_cut_at_paragraph_sentence_and_word_ends_within_the_size_with_its_overlap():
    text = "First paragraph here.\n\nThe second one says more. It has two sentences.\n\nEnd."
    # A paragraph's end in a chunk's second half, else a sentence's.
    assert chunks(text, 40, 0, "paragraph", 100) == [
        (0, "First paragraph here."), (23, "The second one says more."), (49, "It has two sentences.\n\nEnd.")]
    assert chunks(text, 60, 0, "paragraph", 100) == [
        (0, "First paragraph here.\n\nThe second one says more."), (49, "It has two sentences.\n\nEnd.")]
    # The next chunk repeats the overlap's words before it.
    assert chunks(text, 60, 12, "sentence", 100) == [
        (0, "First paragraph here.\n\nThe second one says more."), (38, "says more. It has two sentences.\n\nEnd.")]
    # With no break there, a word's end; with none at all, the size.
    assert chunks("aaaa bbbb cccc dddd", 12, 0, "word", 100) == [(0, "aaaa bbbb"), (10, "cccc dddd")]
    assert chunks("x" * 25, 10, 0, "paragraph", 100) == [(0, "x" * 10), (10, "x" * 10), (20, "x" * 5)]
    # One past the most, so a caller knows there were more.
    assert len(chunks("x" * 1000, 10, 4, "word", 3)) == 4


def test_a_split_makes_a_row_of_each_chunk_and_a_rerun_writes_them_in_place(client, tickets):
    long = " ".join(f"Sentence number {i}." for i in range(30))
    for row in ({"id": "d1", "text": long, "lang": "en"}, {"id": "d2", "text": "Short one.", "lang": "fr"},
                {"id": "d3", "text": "   ", "lang": "en"}, {"id": "d4", "lang": "en"}):
        assert client.put(f"/db/wf/texts/{row['id']}", json=row).status_code == 201
    split = {"id": "S", "type": "split", "settings": {"text": "text", "size": 100, "overlap": 20, "boundary": "sentence"}}
    nodes = [{"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "texts"}}, split,
             {"id": "K", "type": "table.write", "settings": {"workspace": "wf", "table": "chunks", "id": "S.id", "fields": {
                 "doc": "id", "lang": "lang", "n": "S.index", "text": "S.text"}}},
             write("E", "unsplit", fields={"why": "_error.message"})]
    edges = [edge("A", "S"), edge("S", "K"), edge("S", "E", "error")]
    out = client.post("/workflows/dry-run", json={"spec": spec(nodes, edges)}).json()
    made = out["nodes"]["S"]
    assert made["rows_in"] == 4 and made["failed"] == 2 and made["rows_out"] == out["nodes"]["K"]["written"]
    first = made["samples"][0]
    assert first["id"] == "d1" and first["lang"] == "en" and first["S"]["id"] == "d1#S#0" and first["_row"] == "d1#S#0"
    assert first["S"]["parent"] == "d1" and first["S"]["of"] > 1  # what a Gather puts it back by
    assert first["S"]["index"] == 0 and first["S"]["start"] == 0 and len(first["S"]["text"]) <= 100
    assert "text" not in first  # the text it was cut from, which it holds a part of

    workflow = client.post("/workflows", json=spec(nodes, edges)).json()
    for _ in range(2):
        run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
        assert run["status"] == "succeeded", run["error"]
        rows = client.get("/db/wf/chunks", params={"_limit": 100}).json()["rows"]
        # The same chunks, written again in place: as many after the second run as after the first.
        assert len(rows) == made["rows_out"]
    assert {r["id"] for r in rows if r["doc"] == "d2"} == {"d2#S#0"}
    whys = sorted(r["why"] for r in client.get("/db/wf/unsplit").json()["rows"])
    assert "is empty on this row" in whys[0] and "is not a text" in whys[1]


def test_a_splits_chunks_are_not_written_over_each_other_by_their_rows_id(client, tickets):
    """A Split's chunks keep their row's id: written by it, each would be written over the one before. Other rows of
    one id are merged: a row that came two ways, or many rows kept as one."""
    assert client.put("/db/wf/tickets/9", json={"body": " ".join(f"Sentence number {i}." for i in range(30))}).status_code == 201
    split = {"id": "S", "type": "split", "settings": {"text": "body", "size": 100, "overlap": 20}}
    by_row = spec([read(), split, write("K", "chunks", fields={"text": "S.text"})], [edge("A", "S"), edge("S", "K")])
    out = client.post("/workflows/dry-run", json={"spec": by_row}).json()
    assert out["nodes"]["K"]["failed"] == out["nodes"]["K"]["rows_in"] - len(TICKETS) - 1 > 0, out["nodes"]["K"]
    assert "another item of 'S' has the id '9'" in out["nodes"]["K"]["error"]
    workflow = client.post("/workflows", json=by_row).json()
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["status"] == "failed" and "S.id" in run["error"], run
    by_chunk = {**by_row, "nodes": [read(), split, write("K", "by_chunk", fields={"text": "S.text"})]}
    by_chunk["nodes"][2]["settings"]["id"] = "S.id"
    assert client.put(f"/workflows/{workflow['id']}", json=by_chunk).status_code == 200
    run = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert run["status"] == "succeeded" and len(client.get("/db/wf/by_chunk?_limit=100").json()["rows"]) == \
        out["nodes"]["K"]["rows_in"], run
    # A row that comes two ways, and many rows written by one id, are merged.
    marks = [{"id": id, "type": "set", "settings": {"fields": {id: "`true`"}}} for id in ("B", "C")]
    two_ways = spec([read(), *marks, write("K", "two_ways")], [edge("A", "B"), edge("A", "C"), edge("B", "K"),
                                                              edge("C", "K")])
    one_id = spec([read(), write("K", "one_id")], [edge("A", "K")])
    one_id["nodes"][1]["settings"]["id"] = "'all'"
    for body, table, rows in ((two_ways, "two_ways", len(TICKETS) + 1), (one_id, "one_id", 1)):
        made = client.post("/workflows", json=body).json()
        run = finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])
        assert run["status"] == "succeeded" and len(client.get(f"/db/wf/{table}").json()["rows"]) == rows, run


def test_a_split_breaks_at_a_blank_line_as_windows_ends_lines_too():
    # The blank line, not the later line end, ends the first chunk (a break is looked for in a chunk's second half).
    text = "A first paragraph that runs on for a while.\r\n\r\nNext one\r\nline two goes on and on for some time after."
    assert [c for _, c in chunks(text, 70, 0, "paragraph", 10)] == [
        "A first paragraph that runs on for a while.", "Next one\r\nline two goes on and on for some time after."]


def test_a_split_refuses_an_overlap_too_long_and_a_text_of_too_many_chunks(client, tickets):
    split = {"id": "S", "type": "split", "settings": {"text": "body", "size": 100, "overlap": 50}}
    r = client.post("/workflows", json=spec([read(), split], [edge("A", "S")]))
    assert r.status_code == 400 and "less than half the size" in r.text
    computed = {"id": "S", "type": "split", "settings": {"text": "join(' ', [body, body])"}}
    r = client.post("/workflows", json=spec([read(), computed], [edge("A", "S")]))
    assert r.status_code in (400, 422) and "is no field" in r.text and "Set node" in r.text
    split["settings"] = {"text": "body", "size": 50, "overlap": 0, "max_chunks": 1}
    assert client.put("/db/wf/tickets/9", json={"body": "word " * 30}).status_code == 201
    out = client.post("/workflows/dry-run", json={"spec": spec([read(), split, write("E", "e")],
                                                                [edge("A", "S"), edge("S", "E", "error")])}).json()
    assert out["nodes"]["S"]["failed"] == 1 and "more than 1 chunks" in out["nodes"]["S"]["error"]


# Each invoice's lines exploded, each line classified, its labels gathered back on the invoice.
INVOICES = [{"id": "i1", "lines": [{"text": "lovely"}, {"text": "bad"}, {"text": "spam offer"}]},
            {"id": "i2", "lines": [{"text": "great"}]}, {"id": "i3", "lines": []}, {"id": "i4", "lines": "x"},
            {"id": "i5", "lines": [{"text": "bad"}]}]
EXPLODE = {"id": "E", "type": "explode", "settings": {"list": "lines"}}
LABEL = {"id": "C", "type": "task", "settings": {"task": "text-classification", "model": "test/classifier",
                                                 "inputs": {"text": "E.item.text"}}}
GATHER = {"id": "G", "type": "gather", "settings": {"explode": "E", "fields": {"text": "E.item.text",
                                                                               "label": "C.label"}}}


@pytest.fixture
def invoices(client, tickets):
    for row in INVOICES:
        assert client.put(f"/db/wf/invoices/{row['id']}", json=row).status_code == 201
    return {"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "invoices"}}


def write_by(id, table, **more):
    """A Table write K, by ``id``."""
    node = write("K", table, **more)
    node["settings"]["id"] = id
    return node


def test_an_explode_and_a_gather_take_a_rows_list_through_the_nodes_and_back_in_order(client, invoices):
    # The spam line goes the IF's true way, the others through a Set: the gather has them out of order.
    nodes = [invoices, EXPLODE, LABEL, {"id": "I", "type": "if", "settings": {"condition": "C.label == 'SPAM'"}},
             {"id": "S", "type": "set", "settings": {"fields": {"seen": "`true`"}}}, GATHER]
    edges = [edge("A", "E"), edge("E", "C"), edge("C", "I"), edge("I", "G", "true"), edge("I", "S", "false"),
             edge("S", "G")]
    out = client.post("/workflows/dry-run", json={"spec": spec(nodes, edges)}).json()
    counts = {id: (n["rows_in"], n["rows_out"], n["failed"]) for id, n in out["nodes"].items()}
    # 3 + 1 + 1 lines; an empty list and a text are the explode's errors; the two "bad" lines the classifier's.
    assert counts["E"] == (5, 5, 2) and counts["C"] == (5, 3, 2) and counts["G"] == (3, 2, 0), counts
    assert "lines is empty" in out["nodes"]["E"]["error"]
    item = out["nodes"]["E"]["samples"][0]
    assert item["E"] == {"id": "i1#E#0", "parent": "i1", "item": {"text": "lovely"}, "index": 0, "of": 3}
    assert item["_row"] == "i1#E#0" and item["id"] == "i1" and "lines" not in item
    i1, i2 = out["nodes"]["G"]["samples"]  # i5's one line failed: no row
    assert i1["G"] == {"items": [{"text": "lovely", "label": "POSITIVE"}, {"text": "spam offer", "label": "SPAM"}],
                       "got": 2, "of": 3}
    assert i1["_row"] == i1["id"] == "i1" and "E" not in i1 and "lines" not in i1
    assert i2["G"] == {"items": [{"text": "great", "label": "POSITIVE"}], "got": 1, "of": 1}

    # An invoke answers the gathered row in its parent's place, and each item after, its parent's in E.parent.
    workflow = client.post("/workflows", json=spec(nodes, edges, invokable=True)).json()
    answer = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": INVOICES[:2]}).json()["rows"]
    assert answer[0]["G"]["got"] == 2 and answer[1]["G"]["items"][0]["label"] == "POSITIVE"
    assert [r["E"]["parent"] for r in answer[2:]] == [0, 0, 0, 1] and not [r for r in answer if "_row" in r]


def test_a_gather_takes_an_item_once_however_it_came_and_leaves_out_its_error(client, invoices):
    # Each item comes twice, by two Sets, and the classifier's failed ones by its error way.
    marks = [{"id": id, "type": "set", "settings": {"fields": {id: "`true`"}}} for id in ("S", "T")]
    edges = [edge("A", "E"), edge("E", "C"), edge("C", "S"), edge("C", "T"), edge("S", "G"), edge("T", "G"),
             edge("C", "G", "error")]
    out = client.post("/workflows/dry-run", json={"spec": spec([invoices, EXPLODE, LABEL, *marks, GATHER], edges)})
    gathered = {row["id"]: row for row in out.json()["nodes"]["G"]["samples"]}
    i1, i5 = gathered["i1"], gathered["i5"]
    assert (i1["G"]["got"], i1["G"]["of"], i1["S"], i1["T"]) == (3, 3, True, True), i1
    assert [item["label"] for item in i1["G"]["items"]] == ["POSITIVE", None, "SPAM"]
    # i5's one item failed: its row says how many came, not the item's error.
    assert i5["G"]["got"] == 1 and "_error" not in i5 and "_error" not in i1, i5


def test_a_gather_names_an_explode_on_its_way_and_sends_other_rows_its_error_way(client, invoices):
    for named, why in (("C", "'C' is no Explode or Split"), ("Z", "'Z' is no Explode or Split")):
        gather = {**GATHER, "settings": {**GATHER["settings"], "explode": named}}
        r = client.post("/workflows", json=spec([invoices, EXPLODE, LABEL, gather],
                                                [edge("A", "E"), edge("E", "C"), edge("C", "G")]))
        assert r.status_code == 400 and why in r.json()["detail"], r.text
    gather = {**GATHER, "settings": {"explode": "E", "fields": {"text": "E.item.text"}}}
    out = client.post("/workflows/dry-run", json={"spec": spec([invoices, EXPLODE, gather], [
        edge("A", "E"), edge("E", "G"), edge("A", "G")])}).json()["nodes"]["G"]
    assert (out["rows_out"], out["failed"]) == (3, 5) and "no item of 'E'" in out["error"], out
    # A result a Set made over the explode's, whose parent, id or index cannot place it, is no item either.
    for value in ("{parent: `[1]`, id: `1`}", "{parent: 'x', id: `[1]`}", "{parent: E.parent, id: E.id, index: 'z'}"):
        over = {"id": "S", "type": "set", "settings": {"fields": {"E": value}}}
        r = client.post("/workflows/dry-run", json={"spec": spec([invoices, EXPLODE, over, gather],
                                                                [edge("A", "E"), edge("E", "S"), edge("S", "G")])})
        assert r.status_code == 200 and r.json()["nodes"]["G"]["failed"] == 5, (value, r.text)


def test_items_of_items_are_gathered_back_a_level_at_a_time(client, tickets):
    for row in ({"id": "o1", "boxes": [{"parts": ["a", "b"]}, {"parts": ["c"]}], "note": "Word " * 60},
                {"id": "o2", "boxes": [{"parts": ["d"]}], "note": "Short."}):
        assert client.put(f"/db/wf/orders/{row['id']}", json=row).status_code == 201
    orders = {"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "orders"}}
    nodes = [orders, {"id": "E", "type": "explode", "settings": {"list": "boxes"}},
             {"id": "F", "type": "explode", "settings": {"list": "E.item.parts"}},
             {"id": "H", "type": "gather", "settings": {"explode": "F", "fields": {"part": "F.item"}}},
             {"id": "G", "type": "gather", "settings": {"explode": "E", "fields": {"parts": "H.items[*].part"}}}]
    out = client.post("/workflows/dry-run", json={"spec": spec(nodes, [edge("A", "E"), edge("E", "F"),
                                                                      edge("F", "H"), edge("H", "G")])}).json()
    assert out["nodes"]["F"]["samples"][0]["F"]["id"] == "o1#E#0#F#0"
    o1, o2 = out["nodes"]["G"]["samples"]
    assert o1["G"] == {"items": [{"parts": ["a", "b"]}, {"parts": ["c"]}], "got": 2, "of": 2}
    assert o2["G"]["items"] == [{"parts": ["d"]}] and o1["_row"] == "o1"
    # A chunk is split again, as an item is exploded again.
    split = [orders, {"id": "S", "type": "split", "settings": {"text": "note", "size": 100, "overlap": 0}},
             {"id": "T", "type": "split", "settings": {"text": "S.text", "size": 50, "overlap": 0}}]
    out = client.post("/workflows/dry-run", json={"spec": spec(split, [edge("A", "S"), edge("S", "T")])}).json()
    assert out["nodes"]["T"]["failed"] == 0 and out["nodes"]["T"]["rows_out"] > out["nodes"]["S"]["rows_out"]
    assert out["nodes"]["T"]["samples"][0]["T"]["id"] == "o1#S#0#T#0"
    # A Gather of the outer level over inner items not gathered yet would keep one of each box's parts.
    skipping = [*nodes[:3], {**nodes[4], "settings": {"explode": "E", "fields": {"part": "F.item"}}}]
    r = client.post("/workflows/dry-run", json={"spec": spec(skipping, [edge("A", "E"), edge("E", "F"),
                                                                       edge("F", "G")])})
    assert r.status_code == 400 and "gather 'F' first" in r.json()["detail"], r.text


def test_two_explodes_of_one_row_make_items_of_their_own(client, tickets):
    assert client.put("/db/wf/two/p", json={"lines": ["a", "b"], "tags": ["x", "y", "z"]}).status_code == 201
    nodes = [{"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "two"}},
             {"id": "E", "type": "explode", "settings": {"list": "lines"}},
             {"id": "F", "type": "explode", "settings": {"list": "tags"}}, {"id": "M", "type": "merge"},
             write_by("_row", "two_items")]
    edges = [edge("A", "E"), edge("A", "F"), edge("E", "M"), edge("F", "M"), edge("M", "K")]
    out = client.post("/workflows/dry-run", json={"spec": spec(nodes, edges)}).json()
    assert out["nodes"]["M"]["rows_out"] == 5 and out["nodes"]["K"]["written"] == 5, out["nodes"]


def test_an_explode_refuses_too_long_a_list_and_a_page_of_too_many(client, invoices, monkeypatch):
    out = client.post("/workflows/dry-run", json={"spec": spec(
        [invoices, {**EXPLODE, "settings": {"list": "lines", "max_items": 2}}], [edge("A", "E")])}).json()
    assert out["nodes"]["E"]["failed"] == 3 and "more than 2 items" in out["nodes"]["E"]["error"]
    monkeypatch.setattr(workflow_nodes, "SPLIT_ROWS", 3)
    r = client.post("/workflows/dry-run", json={"spec": spec([invoices, EXPLODE], [edge("A", "E")])})
    assert r.status_code == 400 and "more than 3 rows" in r.json()["detail"], r.text


def test_a_table_write_refuses_items_of_one_node_under_one_id_whatever_their_parents(client, invoices):
    by_all = write_by("'all'", "lines", fields={"text": "E.item.text"})
    out = client.post("/workflows/dry-run", json={"spec": spec([invoices, EXPLODE, by_all],
                                                               [edge("A", "E"), edge("E", "K")])}).json()
    assert (out["nodes"]["K"]["failed"], out["nodes"]["K"]["written"]) == (4, 1), out["nodes"]["K"]
    assert "another item of 'E' has the id 'all'" in out["nodes"]["K"]["error"] and "E.id" in out["nodes"]["K"]["error"]
    split = {"id": "S", "type": "split", "settings": {"text": "body", "size": 100, "overlap": 0}}
    out = client.post("/workflows/dry-run", json={"spec": spec([read(), split, {**by_all, "settings": {
        **by_all["settings"], "fields": {}}}], [edge("A", "S"), edge("S", "K")])}).json()
    assert out["nodes"]["K"]["failed"] == len(TICKETS) - 1, out["nodes"]["K"]
    # The row itself first under its id, then its items; and the items of two nodes under one id.
    with_rows = spec([invoices, EXPLODE, write_by("id", "lines")], [edge("A", "K"), edge("A", "E"), edge("E", "K")])
    out = client.post("/workflows/dry-run", json={"spec": with_rows}).json()["nodes"]["K"]
    assert (out["failed"], out["written"]) == (2, 5), out  # i1's second and third lines
    assert client.put("/db/wf/invoices/i2", json={**INVOICES[1], "tags": ["x", "y"]}).status_code == 200
    tags = {"id": "T", "type": "explode", "settings": {"list": "tags"}}
    two = spec([invoices, EXPLODE, tags, write_by("id", "lines")],
               [edge("A", "E"), edge("A", "T"), edge("E", "K"), edge("T", "K")])
    out = client.post("/workflows/dry-run", json={"spec": two}).json()["nodes"]["K"]
    assert out["failed"] == 2 + 1, out  # i1's second and third lines, i2's second tag
    # A SQL node that keeps the explode's result but not _row: still refused by it, and written by E.id.
    sql = {"id": "Q", "type": "sql", "settings": {"workspace": "wf", "query": "SELECT id, E FROM rows"}}
    for id, failed, written in (("id", 2, 3), ("E.id", 0, 5)):
        body = spec([invoices, EXPLODE, sql, write_by(id, "lines", fields={"text": "E.item.text"})],
                    [edge("A", "E"), edge("E", "Q"), edge("Q", "K")])
        out = client.post("/workflows/dry-run", json={"spec": body}).json()["nodes"]["K"]
        assert (out["failed"], out["written"]) == (failed, written), out


class Embedder(FakeModel):
    """Embeds by which topics a text mentions (tests/test_vectors.py's keyword_vector), so nearness is predictable."""

    async def predict(self, request):
        from tests.test_vectors import keyword_vector

        return {"embeddings": [keyword_vector(t) for t in request.texts], "tokens": len(request.texts)}


class ShortFirst(FakeModel):
    """A reranker that likes short documents best: 1 / (1 + its length)."""

    async def predict(self, request):
        scores = [1 / (1 + len(d)) for d in request.documents]
        order = sorted(range(len(scores)), key=lambda i: -scores[i])
        return {"results": [{"index": i, "score": scores[i]} for i in order], "tokens": 0}


@pytest.fixture
def kb(client, tickets):
    """A table of the wf workspace with a vector field its model embeds, and a table of questions."""
    with registered(Embedder, task="embedding", match="kwf:*"), registered(ShortFirst, task="rerank", match="rr:*"):
        r = client.post("/db/wf", json={"name": "kb", "fields": [
            {"name": "text", "type": "string", "fulltext": True}, {"name": "lang", "type": "string", "indexed": True},
            {"name": "v", "type": "vector", "model": "kwf:embed", "from": "text"}]})
        assert r.status_code == 201, r.text
        rows = [{"id": "c1", "text": "A cat sleeps", "lang": "en"}, {"id": "c2", "text": "Cats and kittens", "lang": "fr"},
                {"id": "s1", "text": "Stock markets fell", "lang": "en"}, {"id": "d1", "text": "A dog barks", "lang": "en"}]
        assert client.put("/db/wf/kb/_bulk", json={"rows": rows}).status_code == 204
        for row in ({"id": "q1", "q": "my cat", "lang": "en"}, {"id": "q2", "q": "stocks", "lang": "en"}, {"id": "q3"}):
            assert client.put(f"/db/wf/questions/{row['id']}", json=row).status_code == 201
        yield "kb"
    client.delete("/models/clear")  # the fakes loaded go, so another module loads its own


def ask(**settings):
    return {"id": "S", "type": "search", "settings": {"workspace": "wf", "table": "kb", "text": "q", **settings}}


def asked(client, *nodes):
    questions = {"id": "A", "type": "table.read", "settings": {"workspace": "wf", "table": "questions"}}
    ids = ["A", *(n["id"] for n in nodes)]
    body = spec([questions, *nodes, write("E", "unasked")],
                [*(edge(a, b) for a, b in zip(ids, ids[1:])), edge("S", "E", "error")])
    r = client.post("/workflows/dry-run", json={"spec": body})
    assert r.status_code == 200, r.text
    return r.json()["nodes"]["S"]


def test_a_search_node_finds_the_rows_nearest_each_rows_text_within_its_filters(client, kb):
    out = asked(client, ask(k=2, filters={"lang": "lang"}, fields=["text"]))
    found = {s["id"]: s["S"]["results"] for s in out["samples"] if "S" in s}
    # The nearest English rows, each with its id and the fields asked for, nearest first.
    assert [hit["row"] for hit in found["q1"]] == [{"id": "c1", "text": "A cat sleeps"},
                                                   {"id": "d1", "text": "A dog barks"}]
    assert found["q1"][0]["distance"] == pytest.approx(0, abs=1e-6)
    assert found["q2"][0]["row"]["id"] == "s1"
    # A row without a text takes the error way.
    assert out["failed"] == 1 and "q is not a text" in out["error"]
    # Without the filter, the French row is near too; every field but the vector comes back.
    near = {s["id"]: s["S"]["results"] for s in asked(client, ask(k=2))["samples"] if "S" in s}["q1"]
    assert [hit["row"]["id"] for hit in near] == ["c1", "c2"] and "v" not in near[0]["row"]
    assert near[0]["row"]["lang"] == "en"


def test_a_search_nodes_filter_takes_a_rows_text_as_text(client, kb):
    # "123" and "null" are texts on the row, not a number and nothing.
    assert client.put("/db/wf/kb/n1", json={"text": "my cat counts", "lang": "null", "code": "123"}).status_code == 201
    for settings in ({"code": "'123'"}, {"lang": "'null'"}):
        found = {s["id"]: s["S"]["results"] for s in asked(client, ask(k=5, filters=settings))["samples"] if "S" in s}
        assert [hit["row"]["id"] for hit in found["q1"]] == ["n1"], settings
    # A list is no value a field is matched with: the row fails, saying why.
    errors = {s["id"]: s["_error"]["message"] for s in asked(client, ask(k=5, filters={"lang": '`["en"]`'}))["samples"]}
    assert errors["q1"] == "TableError: Filter lang: its value is a text, a number, true, false or null"


def test_a_search_node_reranks_what_it_found(client, kb):
    out = asked(client, ask(k=1, rerank="rr:short"))
    # The reranker likes the shortest text best, of four times k rows found.
    [hit] = {s["id"]: s["S"]["results"] for s in out["samples"] if "S" in s}["q1"]
    assert hit["row"]["id"] == "d1" and hit["score"] == pytest.approx(1 / 12)


def test_a_search_node_on_a_table_it_cannot_search_or_with_a_model_not_allowed_is_refused(client, kb, monkeypatch):
    for settings, status, detail in (({"table": "nowhere"}, 404, "No table 'nowhere'"),
                                     ({"table": "questions"}, 400, "has no vector field"),
                                     ({"hybrid": True, "table": "kb"}, None, None)):
        r = client.post("/workflows", json=spec([read(), ask(**settings)], [edge("A", "S")]))
        if status is None:
            assert r.status_code == 201, r.text  # kb's text is full-text, so hybrid can rank its words
            continue
        assert r.status_code == status and r.json()["detail"].startswith("Node 'S': ") and detail in r.text
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["kwf:embed"])
    r = client.post("/workflows", json=spec([read(), ask(rerank="rr:short")], [edge("A", "S")]))
    assert r.status_code == 403 and "ALLOWED_MODELS" in r.text


def test_a_sql_that_fails_says_which_node(client, tickets):
    bad = {"id": "Q", "type": "sql", "settings": {"workspace": "wf", "query": "SELECT nope FROM rows"}}
    r = client.post("/workflows/dry-run", json={"spec": spec([read(), bad], [edge("A", "Q")])})
    assert r.status_code == 400 and r.json()["detail"].startswith("Node 'Q': ") and "nope" in r.json()["detail"]


# ------------------------------------------------------------------- invoke
def test_an_invoke_answers_each_row_with_its_results_and_writes_nothing(client, tickets, monkeypatch):
    body = spec([read(), CLASSIFY, {"id": "I", "type": "if", "settings": {"condition": "B.label == 'SPAM'"}},
                 {"id": "S", "type": "set", "settings": {"fields": {"flag": "`true`"}}}, write("K", "invoked")],
                [edge("A", "B"), edge("B", "I"), edge("I", "S", "true"), edge("S", "K"), edge("I", "K", "false")],
                invokable=True)
    workflow = client.post("/workflows", json=body).json()
    rows = [{"body": "spam offer"}, {"body": "bad"}, {"body": "lovely", "id": "x"}]
    r = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": rows})
    assert r.status_code == 200, r.text
    out = r.json()
    # In the order given, each with what it got on its way; a row a node failed says so, and the rest go on.
    spam, bad, lovely = out["rows"]
    assert spam["B"]["label"] == "SPAM" and spam["flag"] is True
    # An error nobody expected is named by its type to a client, as any answer of the service is: its text, which
    # may hold a path or a key, stays in the log. DEBUG gives the text, as it does for any answer.
    assert bad["_error"]["message"] == "The node could not do this row (RuntimeError)" and "B" not in bad
    assert lovely == {"body": "lovely", "id": "x", "B": lovely["B"]} and lovely["B"]["label"] == "POSITIVE"
    assert out["nodes"]["K"]["written"] == 1 and out["nodes"]["K"]["failed"] == 1  # the row with no id
    assert client.get("/db/wf/invoked").status_code == 404 or client.get("/db/wf/invoked").json()["rows"] == []
    assert client.post("/workflows/0000000000/invoke", json={"rows": rows}).status_code == 404
    monkeypatch.setattr(client.app.state.workflows, "debug", True)
    debugged = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": rows}).json()["rows"][1]
    assert "cannot read this one" in debugged["_error"]["message"]


def test_a_dry_run_and_an_invoke_ask_the_models_at_their_callers_priority(client, tickets):
    """Someone waits for them: their requests go at the request's X-Priority, high unless it says, and leave no
    traces (models/events.py's on_behalf)."""
    body = spec([read(), CLASSIFY], [edge("A", "B")], invokable=True)
    workflow = client.post("/workflows", json=body).json()
    seen = []
    sinks = client.app.state.manager.sinks
    sinks.append(lambda event: seen.append((event.context.priority, event.context.source, event.context.skip)))
    try:
        r = client.post("/workflows/dry-run", json={"spec": body, "limit": 1}, headers={"X-Priority": "low"})
        assert r.status_code == 200, r.text
        r = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": [{"body": "lovely"}]})
        assert r.status_code == 200, r.text
    finally:
        sinks.pop()
    assert seen == [(LOW, "workflow", True), (HIGH, "workflow", True)]


def test_a_key_held_to_other_models_invokes_a_workflow_with_the_admins(client, tickets, own_db, monkeypatch):
    """A key's models (access/grants.py) hold its own requests; an invokable workflow's nodes run the models the admin
    chose for it."""
    body = spec([read(), CLASSIFY], [edge("A", "B")], invokable=True)
    workflow = client.post("/workflows", json=body).json()
    keys = ClientKeys(own_db)
    monkeypatch.setattr(client.app.state, "client_keys", keys)
    key, token = keys._make("worker", grants=Grants(models=["someone/else"]))
    r = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": [{"body": "lovely"}]},
                    headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200, r.text
    assert r.json()["rows"][0]["B"]["label"] == "POSITIVE"
    # Its requests still name the key they ran for.
    client.app.state.monitoring.flush()
    rows = client.get("/admin/requests", params={"key_id": key.id}).json()["requests"]
    assert [(r["source"], r["model_id"]) for r in rows] == [("workflow", "test/classifier")]


def test_only_a_workflow_made_invokable_takes_a_client_key(client, tickets, monkeypatch):
    """Its SQL nodes read as the admin: a workflow over the service's own tables, which /db opens to the admin key
    only, would hand them to any client. So an invoke takes only a workflow the admin opened to it."""
    secret = {"id": "Q", "type": "sql", "settings": {"workspace": "evals", "query": "SELECT * FROM datasets"}}
    assert client.post("/admin/datasets", json={"name": "private"}).status_code == 200
    body = spec([read(), secret], [edge("A", "Q")])
    closed = client.post("/workflows", json=body).json()
    monkeypatch.setattr(Config, "API_KEY", "client-key")
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    as_client, as_admin = {"Authorization": "Bearer client-key"}, {"Authorization": "Bearer admin-key"}
    assert client.get("/db/evals/datasets", headers=as_client).status_code == 401
    r = client.post(f"/workflows/{closed['id']}/invoke", json={"rows": [{"x": 1}]}, headers=as_client)
    assert r.status_code == 403 and "not invokable" in r.json()["detail"] and "private" not in r.text
    # The admin's choice: once made invokable, it is a call as any other.
    opened = client.post("/workflows", json={**body, "invokable": True}, headers=as_admin).json()
    r = client.post(f"/workflows/{opened['id']}/invoke", json={"rows": [{"x": 1}]}, headers=as_client)
    assert r.status_code == 200 and "private" in r.text


# ------------------------------------------------------------------ triggers
def test_a_trigger_its_schedule_would_refuse_is_refused_before_anything_is_saved(client, tickets):
    """A trigger is a Cadence (tasks/schedule.py tests the rule): refused as the body is read, on a new workflow and
    on a change."""
    name, trigger = "Trigger that never matches", {"cron": "0 0 30 2 *"}
    r = client.post("/workflows", json=spec([read(), write("K", "x")], [edge("A", "K")], name=name, trigger=trigger))
    assert r.status_code == 422 and "never matches" in r.text, r.text
    assert name not in {w["name"] for w in client.get("/workflows").json()["workflows"]}
    hourly = spec([read(), write("K", "x")], [edge("A", "K")], name=f"{name}, hourly", trigger={"interval_s": 3600})
    made = client.post("/workflows", json=hourly).json()
    r = client.put(f"/workflows/{made['id']}", json={**hourly, "trigger": trigger})
    assert r.status_code == 422 and "never matches" in r.text, r.text
    assert client.get(f"/workflows/{made['id']}").json()["trigger"] == {"cron": None, "interval_s": 3600}
    client.delete(f"/workflows/{made['id']}")


def trigger_of(client, workflow_id):
    """The schedule a workflow's trigger keeps, or None."""
    schedules = client.portal.call(client.app.state.workflows.scheduler.list, "workflow")
    return next((s for s in schedules if s["job"] == workflow_id), None)


def test_saving_a_workflow_leaves_its_next_run_where_it_was(client, tickets):
    body = spec([read(), write("K", "x")], [edge("A", "K")], trigger={"interval_s": 3600})
    made = client.post("/workflows", json=body).json()
    due = trigger_of(client, made["id"])["next_run"]
    moved = {**body, "nodes": [{**body["nodes"][0], "ui": {"x": 40, "y": 40}}, body["nodes"][1]]}
    assert client.put(f"/workflows/{made['id']}", json=moved).status_code == 200
    assert trigger_of(client, made["id"])["next_run"] == due
    client.delete(f"/workflows/{made['id']}")


def test_a_trigger_is_a_schedule_of_its_own_kind_kept_with_the_workflow(client, tickets):
    body = spec([read(), write("K", "copied")], [edge("A", "K")], trigger={"interval_s": 3600})
    workflow = client.post("/workflows", json=body).json()
    scheduler = client.app.state.workflows.scheduler
    schedule_id = trigger_of(client, workflow["id"])["id"]
    # Not a job's: the Jobs section neither lists it nor edits it.
    assert schedule_id not in [s["id"] for s in client.get("/jobs/schedules").json()["schedules"]]
    assert client.get(f"/jobs/schedules/{schedule_id}").status_code == 404
    # Due: the tick starts a run.
    client.portal.call(client.app.state.tasks.store.mark_schedule_run, schedule_id, 0, None, 1.0)
    [task] = client.portal.call(scheduler.tick)
    assert task["kind"] == "workflow" and task["ref"] == workflow["id"]
    assert finished(client, task["id"])["status"] == "succeeded"
    # Without a trigger, its schedule goes; and so does the workflow, with a 404 after.
    assert client.put(f"/workflows/{workflow['id']}", json={**body, "trigger": None}).status_code == 200
    assert trigger_of(client, workflow["id"]) is None
    assert client.delete(f"/workflows/{workflow['id']}").status_code == 204
    assert client.get(f"/workflows/{workflow['id']}").status_code == 404


def test_a_trigger_reading_only_new_rows_queues_no_run_while_nothing_is_new(client, tickets):
    body = spec([read(only_new=True), write("K", "seen")], [edge("A", "K")], trigger={"interval_s": 3600})
    workflow = client.post("/workflows", json=body).json()
    scheduler, store = client.app.state.workflows.scheduler, client.app.state.tasks.store
    schedule_id = trigger_of(client, workflow["id"])["id"]

    def tick():
        client.portal.call(store.mark_schedule_run, schedule_id, 0, None, 1.0)
        return client.portal.call(scheduler.tick)

    [task] = tick()
    assert finished(client, task["id"])["rows"] == len(TICKETS)
    assert tick() == []
    assert client.put("/db/wf/tickets/6", json={"body": "new one"}).status_code == 201
    [task] = tick()
    assert finished(client, task["id"])["rows"] == 1
    # Asked for, a run goes, new rows or not.
    assert finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])["rows"] == 0
    client.delete(f"/workflows/{workflow['id']}")


def test_workflows_page_by_name_with_a_cursor(client, tickets):
    made = [client.post("/workflows", json={**spec([read(), write("K", "paged")], [edge("A", "K")]),
                                            "name": f"zz paged {i}"}).json() for i in range(3)]
    names = []
    cursor = None
    while True:
        page = client.get("/workflows", params={"limit": 2, **({"cursor": cursor} if cursor else {})}).json()
        names += [w["name"] for w in page["workflows"]]
        cursor = page.get("next")
        if not cursor:
            break
    assert [n for n in names if n.startswith("zz paged")] == ["zz paged 0", "zz paged 1", "zz paged 2"]
    for w in made:
        assert client.delete(f"/workflows/{w['id']}").status_code == 204


def test_a_trigger_too_long_for_a_schedule_is_refused_before_anything_is_saved(client, tickets):
    """A cron the schedule could not hold: refused as the body is read (422), never saved without its schedule."""
    name = "Trigger too long"
    every_minute = ",".join(str(m) for m in range(60)) + " * * * *"
    r = client.post("/workflows", json=spec([read(), write("K", "x")], [edge("A", "K")], name=name,
                                            trigger={"cron": every_minute}))
    assert r.status_code == 422 and len(every_minute) > 120
    assert name not in {w["name"] for w in client.get("/workflows").json()["workflows"]}


def test_a_row_an_expression_fails_on_goes_to_the_error_output_and_unwired_fails_the_run(client, tickets):
    """length() of a field a row lacks: IF, Switch and Set send that row, as it came, to their error output with
    _error, and the other rows go on; an invoke's client reads why. With no edge from there a run fails at the node,
    not tried again on its retries, which would meet the same row, and a dry run shows the row failed."""
    assert client.put("/db/wf/tickets/9", json={"domain": "nobody.example", "a": "old"}).status_code == 201  # no body
    for node, way in (({"id": "I", "type": "if", "settings": {"condition": "length(body) > `3`"}}, "true"),
                      ({"id": "I", "type": "switch", "settings": {"cases": ["length(body) > `3`"]}}, "default"),
                      ({"id": "I", "type": "set", "settings": {"fields": {"a": "`1`", "size": "length(body)"}}}, "out")):
        wired = spec([read(), node, write("F", "bad", fields={"why": "_error.message", "a": "a"})],
                     [edge("A", "I"), edge("I", "F", "error")], name=f"bad rows {node['type']}", invokable=True)
        out = client.post("/workflows/dry-run", json={"spec": wired}).json()["nodes"]["I"]
        assert (out["rows_out"], out["failed"]) == (len(TICKETS), 1), (node["type"], out)
        assert out["error"].startswith("JMESPathTypeError"), out
        made = client.post("/workflows", json=wired).json()
        run = finished(client, client.post(f"/workflows/{made['id']}/run", json={}).json()["id"])
        assert run["status"] == "succeeded", run["error"]
        bad = client.get("/db/wf/bad/9").json()
        assert "JMESPathTypeError" in bad["why"] and bad["a"] == "old", (node["type"], bad)
        [row] = client.post(f"/workflows/{made['id']}/invoke", json={"rows": [{"id": "x"}]}).json()["rows"]
        assert row["_error"]["message"].startswith("JMESPathTypeError: In function length()"), row
        unwired = spec([read(), node, write("K", "long")], [edge("A", "I"), edge("I", "K", way)],
                       name=f"unwired {node['type']}")
        assert client.post("/workflows/dry-run", json={"spec": unwired}).json()["nodes"]["I"]["failed"] == 1
        run = finished(client, client.post(f"/workflows/{client.post('/workflows', json=unwired).json()['id']}/run",
                                           json={}).json()["id"])
        assert run["status"] == "failed" and "Node 'I': JMESPathTypeError" in run["error"], run
        client.delete(f"/workflows/{made['id']}")


def test_an_expression_wrong_whatever_the_row_fails_its_node_not_the_row(client, tickets):
    """A slice step of 0 is no row's fault, though only a row with a list meets it: the node fails, naming it."""
    assert client.put("/db/wf/tickets/9", json={"tags": ["a"]}).status_code == 201
    body = spec([read(), {"id": "I", "type": "if", "settings": {"condition": "tags[::0]"}}, write("F", "bad")],
                [edge("A", "I"), edge("I", "F", "error")])
    dry = client.post("/workflows/dry-run", json={"spec": body})
    assert dry.status_code == 400 and dry.json()["detail"].startswith("Node 'I': ValueError"), dry.text


def test_a_table_write_to_a_strict_table_is_checked_as_it_is_saved_and_in_a_dry_run(client, tickets):
    """A strict table has no _run, the stamp a run writes: the save is refused. With the stamp off, a dry run tells
    of the rows the table would refuse, as the run would meet them."""
    r = client.post("/db/wf", json={"name": "strict_out", "strict": True,
                                    "fields": [{"name": "label", "type": "string"}]})
    assert r.status_code == 201, r.text
    stamped = spec([read(), write("K", "strict_out", fields={"label": "body"})], [edge("A", "K")])
    saved = client.post("/workflows", json=stamped)
    assert saved.status_code == 400 and "_run" in saved.json()["detail"], saved.text
    whole = spec([read(), write("K", "strict_out", stamp=False)], [edge("A", "K")])
    node = client.post("/workflows/dry-run", json={"spec": whole}).json()["nodes"]["K"]
    assert node["written"] == 0 and node["failed"] == node["rows_in"] > 0 and "strict" in node["error"]
    fitting = spec([read(), write("K", "strict_out", fields={"label": "body"}, stamp=False)], [edge("A", "K")])
    node = client.post("/workflows/dry-run", json={"spec": fitting}).json()["nodes"]["K"]
    assert node["written"] == node["rows_in"] > 0 and node["failed"] == 0
    # An invoke writes nothing, so it checks nothing: its rows go back to its client as they are.
    invoked = client.post("/workflows", json={**whole, "name": "Invoked", "invokable": True}).json()
    answer = client.post(f"/workflows/{invoked['id']}/invoke", json={"rows": [{"id": "x", "body": "hello"}]}).json()
    assert answer["rows"] == [{"id": "x", "body": "hello"}] and answer["nodes"]["K"]["failed"] == 0


def test_a_dry_run_into_a_table_not_there_yet_checks_its_rows_as_the_first_write_would(client, tickets):
    """A new table takes any field, but not any id: an id with a / is refused by the run, and by its dry run."""
    slashed = write("K", "new_out")
    slashed["settings"]["id"] = "join('/', [domain, id])"
    body = spec([read(), slashed], [edge("A", "K")])
    node = client.post("/workflows/dry-run", json={"spec": body}).json()["nodes"]["K"]
    assert node["written"] == 0 and node["failed"] == node["rows_in"] > 0 and "id" in node["error"]


def test_a_set_node_cannot_set_the_workflows_own_fields(client, tickets):
    body = spec([read(), {"id": "S", "type": "set", "settings": {"fields": {"_row": "body"}}}], [edge("A", "S")])
    r = client.post("/workflows", json=body)
    assert r.status_code == 400 and "_row" in r.json()["detail"], r.text
