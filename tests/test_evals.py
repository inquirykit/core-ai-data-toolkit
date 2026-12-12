import asyncio
import hashlib
import json
import time

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from core.config import Config
from db.tables import encode_cursor
from evals import scoring
from models.capture import compact, compacted, input_text, output_text, text_of
from evals.scoring import METRICS, score_metric
from evals.store import EvalStore
from tasks.schedule import Scheduler
from models.families.generic.transformers_model import TransformersModel
from models.manager import ModelManager
from tests.fakes import FakeModel, registered, swapped
from tests.waits import until, until_async


def fake_judge(failing_on: str = ""):
    """A judge (a pydantic-ai FunctionModel) that scores every answer 0.75 and prefers the longer of two, and that
    fails on a prompt containing ``failing_on``. pydantic-ai is imported here, as the service does (evals/runner.py):
    at the top it would cost every test process 0.7 s of collection."""
    from pydantic_ai.messages import ModelResponse, ToolCallPart
    from pydantic_ai.models.function import FunctionModel

    def reply(messages, info):
        prompt = "".join(str(getattr(part, "content", "")) for m in messages for part in m.parts)
        if failing_on and failing_on in prompt:
            raise RuntimeError("the judge is down")
        tool = info.output_tools[0]
        if "<AnswerA>" in prompt:
            a = prompt.split("<AnswerA>")[1].split("</AnswerA>")[0]
            b = prompt.split("<AnswerB>")[1].split("</AnswerB>")[0]
            winner = "tie" if len(a) == len(b) else "A" if len(a) > len(b) else "B"
            return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args={"winner": winner, "reason": "longer is better"})])
        return ModelResponse(parts=[ToolCallPart(tool_name=tool.name, args={"reason": "fine", "pass": True, "score": 0.75})])

    return FunctionModel(reply)


class WordyFake(FakeModel):
    async def predict(self, request):
        return {"text": f"echo: {request.text}, and then some more words"}


class BrokenFake(FakeModel):
    async def predict(self, request):
        raise ValueError("the model refused this input")


@pytest.fixture(scope="module")
def client():
    with swapped(TransformersModel, FakeModel), registered(WordyFake, task="text-generation", match="wordy:*"), \
            registered(BrokenFake, task="text-generation", match="broken:*"), TestClient(app_module.app) as c:
        yield c


def flush(client):
    client.app.state.monitoring.flush()


def infer(client, text, model_id="ev/model", **headers):
    return client.post("/inference", headers=headers, json={"model_id": model_id, "task": "text-generation", "input": {"text": text}})


# ------------------------------------------------------------- pure parts
def test_compact_cuts_long_strings_and_keeps_only_media_hashes():
    doc = compact({"text": "x" * 20, "image": "data:image/png;base64," + "A" * 600, "raw": b"\x00" * 10,
                   "items": list(range(300)), "n": 1.5}, max_chars=10)
    assert doc["text"] == "xxxxxxxxxx… [10 more chars]"
    assert doc["image"]["$media"]["kind"] == "image/png" and doc["image"]["$media"]["bytes"] == 600
    assert doc["raw"]["$media"] == {"kind": "bytes", "bytes": 10, "sha256": compact(b"\x00" * 10)["$media"]["sha256"]}
    assert len(doc["items"]) == 257 and doc["items"][-1] == "… 44 more items"
    assert doc["n"] == 1.5
    # A vector is kept as how many numbers it had; a few numbers, or ids, are kept as they are.
    embedded = compact({"embeddings": [[0.1] * 767 + [1]] * 3, "box": [0.5, 1.5], "ids": list(range(40))})
    assert embedded["embeddings"] == [{"$numbers": 768}] * 3 and embedded["box"] == [0.5, 1.5]
    assert embedded["ids"] == list(range(40)) and compacted(embedded)
    # Under a vector's key too, whole numbers are ids; a float after them makes a vector (a sparse one's zeros).
    assert compact({"embedding": list(range(40))})["embedding"] == list(range(40))
    assert compact({"embedding": [0] * 40 + [0.5]})["embedding"] == {"$numbers": 41}
    # Only under a vector's key: a long completion's token_logprobs stay numbers.
    assert compact({"token_logprobs": [-0.5] * 40})["token_logprobs"] == [-0.5] * 40
    # Only a data URL is media: a long run of letters is text (a DNA sequence, a token), kept up to the budget.
    assert compact("ACGT" * 200, 5000) == "ACGT" * 200
    assert compact("word " * 200, 5000) == "word " * 200
    # What was cut is told apart from what was not.
    assert compacted(doc) and compacted({"a": [1, "… 3 more items"]}) and compacted("abc… [4 more chars]")
    assert not compacted({"text": "whole", "items": [1, 2, "… more"], "n": 1.5})


def test_text_helpers_pick_the_words_a_reader_wants():
    inp = {"messages": [{"role": "system", "content": "be brief"}, {"role": "user", "content": "hello there"}], "embedding": [0.1] * 5}
    assert input_text(inp) == "hello there"
    assert input_text({"text": "a prompt", "temperature": 0.7}) == "a prompt"
    assert "0.1" not in text_of(inp) and "be brief" in text_of(inp)
    assert text_of({"$media": {"kind": "bytes"}}) == ""
    assert output_text({"text": "the answer", "tool_calls": None}) == "the answer"
    assert output_text({"label": "POSITIVE"}) == "POSITIVE"
    assert output_text({"results": [1]}) == '{"results": [1]}'


def test_metrics_score_items_and_summaries_count_them():
    items = [
        {"id": "i1", "example_id": "e1", "status": "ok", "output": {"text": "Paris."}, "reference": "paris", "input": {"text": "q"}},
        {"id": "i2", "example_id": "e2", "status": "ok", "output": {"text": '{"a": 1}'}, "reference": None, "input": {"text": "q"}},
        {"id": "i3", "example_id": "e3", "status": "error", "output": None, "reference": "x", "input": {"text": "q"}},
    ]
    score = lambda metric: score_metric(items, METRICS[metric][1])
    by_value = lambda rows: [r["value"] for r in sorted(rows, key=lambda r: r["item_id"])]
    assert by_value(score("exact_match")) == [1.0, None, None]
    assert by_value(score("contains")) == [1.0, None, None]
    assert by_value(score("json_valid")) == [0.0, 1.0, None]
    failed = [r for r in score("exact_match") if r["item_id"] == "i3"][0]
    assert failed["rationale"] == "This model failed on this example" and failed["example_id"] == "e3"
    assert "bleu" not in METRICS


@pytest.fixture
def evals_store(own_db):
    return eval_store(own_db)


def _run_with(store, examples, items):
    """A run of a dataset of ``examples`` (each its input text and reference) with an item per ``items`` (each the
    example's index, its output and status): the run's id and its items' ids."""
    dataset = asyncio.run(store.create_dataset("d"))
    asyncio.run(store.add_examples(dataset["id"], [{"input": {"text": t}, "reference": r} for t, r in examples]))
    stored = asyncio.run(store.example_page(dataset["id"], 100, None))[0]
    run = asyncio.run(store.create_run(dataset["id"], {"model_id": "m"}))
    asyncio.run(store.add_items(run["id"], [{"example_id": stored[i]["id"], "output": output, "status": status,
                                             "duration_ms": 1.0, "cold": False} for i, output, status in items]))
    return run["id"], [i["id"] for i in asyncio.run(store.items(run["id"]))]


def test_a_runs_summary_is_counted_per_metric(evals_store):
    run_id, ids = _run_with(evals_store, [("a", "x"), ("b", "y"), ("c", "z")],
                            [(0, {"text": "x"}, "ok"), (1, {"text": "q"}, "ok"), (2, None, "error")])

    def scores(metric, values, **extra):
        return [{"item_id": i, "example_id": "e", "value": v, **extra} for i, v in zip(ids, values)]

    asyncio.run(evals_store.replace_scores(run_id, "exact_match", scores("exact_match", [1.0, 0.0, None])))
    asyncio.run(evals_store.replace_scores(run_id, "judge_vs_b", [
        {"item_id": ids[0], "example_id": "e", "value": 1.0, "label": "win", "against": "b"},
        {"item_id": ids[1], "example_id": "e", "value": 0.5, "label": "tie", "against": "b"}]))
    asyncio.run(evals_store.replace_scores(run_id, "wer", scores("wer", [0.25])))
    summary = scoring.summarize(asyncio.run(evals_store.score_counts(run_id)))
    assert list(summary) == ["exact_match", "judge_vs_b", "wer"]
    assert summary["exact_match"] == {"count": 3, "scored": 2, "mean": 0.5}
    assert summary["judge_vs_b"] == {"count": 2, "scored": 2, "mean": 0.75, "wins": 1, "ties": 1, "losses": 0}
    assert summary["wer"] == {"count": 1, "scored": 1, "mean": 0.25, "lower_is_better": True}
    # A page of items holds their scores only.
    assert {s["item_id"] for s in asyncio.run(evals_store.scores(run_id, ids[:1]))} == {ids[0]}
    assert asyncio.run(evals_store.scores(run_id, [])) == []


def test_word_error_rate_counts_the_words_to_change_per_reference_word():
    items = [
        # One word changed and one dropped, of four; case and punctuation do not count.
        {"id": "i1", "example_id": "e1", "status": "ok", "output": {"text": "The cat sat."}, "reference": "the dog sat down", "input": {}},
        {"id": "i2", "example_id": "e2", "status": "ok", "output": {"text": "Hello, world!"}, "reference": "hello world", "input": {}},
        # Words added: past 1.
        {"id": "i3", "example_id": "e3", "status": "ok", "output": {"text": "yes yes yes"}, "reference": "yes", "input": {}},
        {"id": "i4", "example_id": "e4", "status": "ok", "output": {"text": "anything"}, "reference": None, "input": {}},
    ]
    rows = {r["item_id"]: r["value"] for r in score_metric(items, METRICS["wer"][1])}
    assert rows == {"i1": 0.5, "i2": 0.0, "i3": 2.0, "i4": None}


def test_metrics_score_off_the_event_loop(client, monkeypatch):
    """A word error rate over long transcripts takes seconds of plain Python: not on the loop every request needs."""
    import threading

    from evals import scoring

    where = {}

    def recording(items, metric):
        where["scored"] = threading.get_ident()
        return []

    async def loop_thread():
        return threading.get_ident()

    async def one_item(run_id):
        yield [{"id": "i", "example_id": "e"}]

    runs = client.app.state.runs
    monkeypatch.setattr(scoring, "score_metric", recording)
    monkeypatch.setattr(runs.store, "every_item", one_item)
    monkeypatch.setattr(runs.store, "replace_scores", lambda *args: asyncio.sleep(0))
    client.portal.call(runs.score, "a-run", ["wer"])
    assert where["scored"] != client.portal.call(loop_thread)


def test_ranking_metrics_read_the_relevant_documents_from_the_reference():
    def ranked(order, reference):
        return {"id": "i", "example_id": "e", "status": "ok", "input": {"query": "q"}, "reference": reference,
                "output": {"results": [{"index": i, "score": 1.0 - n / 10} for n, i in enumerate(order)]}}

    def score(metric, item):
        return score_metric([item], METRICS[metric][1])[0]["value"]

    assert score("mrr", ranked([2, 0, 1], [0])) == 0.5
    assert score("mrr", ranked([2, 0, 1], {"relevant": [2, 1]})) == 1.0
    assert score("mrr", ranked([2, 1], [0])) == 0.0
    assert score("ndcg_at_10", ranked([0, 1, 2], [0, 1])) == 1.0
    # The one relevant document second: 1 / log2(3) of the best.
    assert score("ndcg_at_10", ranked([1, 0, 2], [0])) == pytest.approx(0.6309, abs=1e-4)
    # A document ranked twice counts once, at its first place.
    assert score("ndcg_at_10", ranked([0, 0, 0], [0])) == 1.0
    # No relevant documents named, or no ranking: no score.
    assert score("mrr", ranked([0], [])) is None
    assert score("ndcg_at_10", {**ranked([0], [0]), "output": {"text": "not a ranking"}}) is None


def test_classification_report_counts_labels_against_references(evals_store):
    examples = [("1", "positive"), ("2", "positive"), ("3", "positive"), ("4", {"label": "negative"}),
                ("5", "negative"), ("6", None), ("7", "positive"), ("8", "positive")]
    label = lambda predicted: {"label": predicted, "confidence": 0.9}
    run_id, _ = _run_with(evals_store, examples, [
        (0, label("POSITIVE"), "ok"), (1, label("POSITIVE"), "ok"), (2, label("NEGATIVE"), "ok"),
        (3, label("NEGATIVE"), "ok"), (4, label("POSITIVE"), "ok"), (5, label("NEGATIVE"), "ok"),
        (6, label("POSITIVE"), "error"), (7, {"text": "free text"}, "ok"),
    ])
    report = scoring.classification_report(asyncio.run(evals_store.label_pairs(run_id)))
    assert report["count"] == 5 and report["accuracy"] == 0.6
    # Labels match ignoring case, shown as first seen (the reference's spelling here).
    assert [label["label"] for label in report["labels"]] == ["negative", "positive"]
    negative, positive = report["labels"]
    assert positive == {"label": "positive", "precision": 2 / 3, "recall": 2 / 3, "f1": pytest.approx(2 / 3), "support": 3}
    assert negative["precision"] == 0.5 and negative["recall"] == 0.5 and negative["support"] == 2
    assert report["macro_f1"] == pytest.approx((2 / 3 + 0.5) / 2)
    # A row per reference label, a column per predicted one.
    assert report["confusion"] == [[1, 1], [1, 2]]
    assert scoring.classification_report([]) is None
    # Labels that are only punctuation are not one label.
    assert scoring.classification_report([("?", "!", 1)])["accuracy"] == 0


def _entities(*spans):
    return {"entities": [{"label": label, "text": "", "start": start, "end": end, "score": 0.9} for label, start, end in spans]}


def test_entity_f1_matches_each_entity_by_label_start_and_end():
    f1 = lambda output, reference: scoring.entity_f1("", None, {"output": output, "reference": reference})
    assert f1(_entities(("PER", 0, 3), ("LOC", 10, 15)), _entities(("per", 0, 3), ("LOC", 10, 15))) == 1.0
    # A span one character off is wrong, as is the right span with another label.
    assert f1(_entities(("PER", 0, 4), ("ORG", 10, 15)), _entities(("PER", 0, 3), ("LOC", 10, 15))) == 0.0
    assert f1(_entities(("PER", 0, 3)), _entities(("PER", 0, 3), ("LOC", 10, 15))) == pytest.approx(2 / 3)
    # A text with no entities, found to have none, is right; one found where there are none is wrong.
    assert f1(_entities(), _entities()) == 1.0
    assert f1(_entities(("PER", 0, 3)), _entities()) == 0.0
    # No reference, or no entities in either: not scored.
    assert f1(_entities(), None) is None and f1({"label": "x"}, _entities()) is None and f1(_entities(), "PER") is None


def test_entity_report_counts_entities_against_references(evals_store):
    examples = [("a", _entities(("PER", 0, 3), ("LOC", 10, 15))), ("b", _entities(("loc", 0, 5))), ("c", _entities()),
                ("d", "positive"), ("e", _entities(("PER", 0, 3))), ("f", None)]
    run_id, _ = _run_with(evals_store, examples, [
        (0, _entities(("PER", 0, 3), ("PER", 0, 3), ("LOC", 10, 14)), "ok"),  # said twice, counted once
        (1, _entities(("LOC", 0, 5), ("ORG", 6, 9)), "ok"),
        (2, _entities(), "ok"),
        (3, _entities(("PER", 0, 1)), "ok"),  # the reference is a label: not counted
        (4, _entities(("PER", 0, 3)), "error"),
        (5, _entities(("PER", 0, 3)), "ok"),  # no reference
    ])
    count, labels = asyncio.run(evals_store.entity_counts(run_id))
    report = scoring.entity_report(count, labels)
    assert report["count"] == 3
    # Found 4 (PER, LOC off by one, LOC, ORG), 2 right, of 3 in the references.
    assert (report["precision"], report["recall"]) == (0.5, pytest.approx(2 / 3))
    # Labels match ignoring case, spelled as the references spell them.
    by_label = {label["label"]: label for label in report["labels"]}
    assert list(by_label) == ["LOC", "ORG", "PER"]
    assert by_label["LOC"] == {"label": "LOC", "precision": 0.5, "recall": 0.5, "f1": 0.5, "support": 2}
    assert by_label["ORG"]["precision"] == 0.0 and by_label["ORG"]["support"] == 0
    assert by_label["PER"]["f1"] == 1.0
    assert scoring.entity_report(0, []) is None
    # Examples none of which has an entity, found or wanted, are all right, as entity_f1 scores each.
    assert scoring.entity_report(3, [])["f1"] == 1.0 and scoring.entity_f1("", None, {"output": {"entities": []},
                                                                                     "reference": {"entities": []}}) == 1.0


# ------------------------------------- traces (the request log's, monitoring/: datasets copy them)
def test_requests_are_traced_with_their_input_and_output(client):
    r = infer(client, "What is the capital of France?", **{"X-Trace-Tag": "playground, demo", "X-Session-Id": "sess-1"})
    assert r.status_code == 200, r.text
    assert r.json()["trace_id"]
    flush(client)
    body = client.get("/admin/requests?q=capital").json()
    assert body["capture"]["enabled"] is True and body["capture"]["retention_days"] == Config.TRACE_RETENTION_DAYS
    found = [row for row in body["requests"] if "capital of France" in (row["preview"] or "")]
    assert found, body
    head = found[0]
    assert head["trace_id"] == r.json()["trace_id"]
    assert head["model_id"] == "ev/model" and head["status"] == "ok" and head["tags"] == ["playground", "demo"]
    assert head["session"] == "sess-1" and "input" not in head
    trace = client.get(f"/admin/traces/{head['trace_id']}").json()
    assert trace["input"]["text"] == "What is the capital of France?"
    assert trace["output"]["text"] == "echo: What is the capital of France?"
    assert trace["duration_ms"] >= 0 and trace["input_chars"] > 0 and trace["tags"] == ["playground", "demo"]
    assert client.get("/admin/traces/nope").status_code == 404


def test_requests_filter_by_words_model_status_tag_and_session(client):
    assert infer(client, "okapi crossing rules", model_id="ev/other").status_code == 200
    # A request the model rejects: traced with its error.
    assert infer(client, "please fail", model_id="broken:x").status_code == 400
    flush(client)
    rows = client.get("/admin/requests?q=okapi").json()["requests"]
    assert len(rows) == 1 and rows[0]["model_id"] == "ev/other"
    assert all(r["model_id"] == "ev/other" for r in client.get("/admin/requests?model=EV/OTHER").json()["requests"])
    failed = client.get("/admin/requests?status=client_error&model=broken").json()["requests"]
    assert failed and failed[0]["error"] == "ValueError"
    trace = client.get(f"/admin/traces/{failed[0]['trace_id']}").json()
    assert trace["input"]["text"] == "please fail" and trace["error"] == "ValueError: the model refused this input"
    assert client.get("/admin/requests?tag=demo").json()["requests"][0]["tags"] == ["playground", "demo"]
    assert client.get("/admin/requests?session=sess-1&model=text-generation").json()["requests"]
    assert client.get("/admin/requests?session=sess-1&model=embedding").json()["requests"] == []
    assert client.get("/admin/requests?status=weird").status_code == 422


def test_request_rows_link_to_traces(client):
    r = infer(client, "linked request")
    flush(client)
    rows = client.get("/admin/requests?limit=5").json()["requests"]
    assert any(row["trace_id"] == r.json()["trace_id"] for row in rows)


def test_traces_past_the_retention_are_deleted_and_never_outlive_their_request(client):
    from monitoring.store import REQUEST

    store = client.app.state.monitoring
    old = {"id": 1, "ts": time.time() - 40 * 86400, "model_id": "m", "task": "t", "status": "ok", "duration_ms": 1.0,
           "cold": False, "error": None, "trace_id": "old-trace", "prompt_tokens": None, "completion_tokens": None,
           "tags": [], "session": None, "backend": None}
    store._write([(REQUEST, old, [("old-trace", {"text": "x"}, {"text": "y"})], None)])
    assert client.get("/admin/traces/old-trace").status_code == 200
    assert client.portal.call(store.prune) >= 2  # the request and its trace
    assert client.get("/admin/traces/old-trace").status_code == 404
    # Today's traces stay.
    assert client.get("/admin/requests?q=capital").json()["requests"]
    assert client.portal.call(store.prune) == 0


# ---------------------------------------------------------------- datasets
def test_datasets_gather_examples_from_traces_and_files(client):
    r = client.post("/admin/datasets", json={"name": "capitals", "description": "geography"})
    assert r.status_code == 200, r.text
    dataset = r.json()
    assert client.post("/admin/datasets", json={"name": "capitals"}).status_code == 400
    trace_id = client.get("/admin/requests?q=capital").json()["requests"][0]["trace_id"]
    long_text = "y" * (Config.TRACE_MAX_CHARS + 500)
    r = client.post(f"/admin/datasets/{dataset['id']}/examples", json={
        "examples": [{"input": {"text": "Capital of Spain?"}, "reference": "Madrid", "tags": ["easy"]},
                     {"input": {"text": long_text}, "reference": "whole"}],
        "trace_ids": [trace_id],
        "jsonl": '{"input": {"text": "Capital of Italy?"}, "reference": {"text": "Rome"}}\n\n',
    })
    assert r.status_code == 200, r.text
    assert r.json()["added"] == 4
    body = client.get(f"/admin/datasets/{dataset['id']}/examples").json()
    assert body["total"] == 4
    by_text = {e["input"]["text"]: e for e in body["examples"]}
    assert by_text["Capital of Spain?"]["reference"] == "Madrid" and by_text["Capital of Spain?"]["tags"] == ["easy"]
    assert by_text["Capital of Italy?"]["reference"] == {"text": "Rome"}
    # An example is kept as given, however long: a run sends it to the model whole.
    assert by_text[long_text]["reference"] == "whole"
    copied = by_text["What is the capital of France?"]
    assert copied["source_trace_id"] == trace_id and copied["source_model_id"] == "ev/model"
    assert copied["source_output"]["text"].startswith("echo:")
    assert client.get("/admin/datasets").json()["datasets"][0]["examples"] == 4
    # A trace whose input was cut when recorded is not copied: the example would not be what the client sent.
    infer(client, long_text, model_id="long/model")
    flush(client)
    cut = client.get("/admin/requests?model=long").json()["requests"][0]["trace_id"]
    r = client.post(f"/admin/datasets/{dataset['id']}/examples", json={"trace_ids": [cut]})
    assert r.status_code == 400 and "cut" in r.json()["detail"]
    assert client.delete(f"/admin/datasets/{dataset['id']}/examples/{by_text[long_text]['id']}").status_code == 200

    export = client.get(f"/admin/datasets/{dataset['id']}/export")
    assert export.status_code == 200 and export.headers["content-disposition"].endswith('capitals.jsonl"')
    lines = [json.loads(l) for l in export.text.splitlines()]
    assert len(lines) == 3 and all("input" in l for l in lines)
    other = client.post("/admin/datasets", json={"name": "copy"}).json()
    assert client.post(f"/admin/datasets/{other['id']}/examples", json={"jsonl": export.text}).json()["added"] == 3
    assert client.post(f"/admin/datasets/{other['id']}/examples", json={"jsonl": "not json"}).status_code == 400
    assert client.post(f"/admin/datasets/{other['id']}/examples", json={}).status_code == 400
    assert client.post(f"/admin/datasets/{other['id']}/examples", json={"trace_ids": ["nope"]}).status_code == 404
    # A refused add adds nothing, not the examples given beside the trace it could not find.
    given = {"examples": [{"input": {"text": "beside"}}]}
    assert client.post(f"/admin/datasets/{other['id']}/examples", json={**given, "trace_ids": ["nope"]}).status_code == 404
    assert client.post(f"/admin/datasets/{other['id']}/examples", json={**given, "trace_ids": [cut]}).status_code == 400
    assert client.get(f"/admin/datasets/{other['id']}/examples").json()["total"] == 3
    # A trace already copied is not copied again.
    assert client.post(f"/admin/datasets/{other['id']}/examples",
                       json={"trace_ids": [trace_id, trace_id]}).json()["added"] == 1
    assert client.post(f"/admin/datasets/{other['id']}/examples", json={"trace_ids": [trace_id]}).json()["added"] == 0
    assert client.get(f"/admin/datasets/{other['id']}/examples").json()["total"] == 4

    example_id = by_text["Capital of Spain?"]["id"]
    assert client.delete(f"/admin/datasets/{dataset['id']}/examples/{example_id}").status_code == 200
    assert client.get(f"/admin/datasets/{dataset['id']}/examples").json()["total"] == 2
    assert client.delete(f"/admin/datasets/{other['id']}").status_code == 200
    assert client.get(f"/admin/datasets/{other['id']}").status_code == 404


def test_examples_beside_traces_are_not_added_while_the_request_history_is_off(client, monkeypatch):
    dataset = client.post("/admin/datasets", json={"name": "history-off"}).json()
    monkeypatch.setattr(client.app.state, "monitoring", None)
    r = client.post(f"/admin/datasets/{dataset['id']}/examples",
                    json={"examples": [{"input": {"text": "beside"}}], "trace_ids": ["any"]})
    assert r.status_code == 404 and "off" in r.json()["detail"]
    assert client.get(f"/admin/datasets/{dataset['id']}/examples").json()["total"] == 0
    assert client.delete(f"/admin/datasets/{dataset['id']}").status_code == 200


# -------------------------------------------------------------------- runs
@pytest.fixture(scope="module")
def dataset(client):
    d = client.post("/admin/datasets", json={"name": "bench"}).json()
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": "one"}, "reference": "echo: one"},
        {"input": {"text": "two"}, "reference": "echo: TWO"},
        {"input": {"text": "three"}, "reference": "something else"},
    ]})
    return d


def finished(client, run_id):
    return until(lambda: (lambda r: r if r["status"] in ("succeeded", "failed", "cancelled") else None)(client.get(f"/admin/runs/{run_id}").json()))


def test_runs_execute_score_judge_and_compare(client, dataset, monkeypatch):
    from pydantic_ai.retries import RetryConfig
    from tenacity import stop_after_attempt

    from evals import judge as judging

    # The judge is a pydantic-ai model; here a function, in place of the endpoint. No waiting between its retries.
    monkeypatch.setattr(judging, "judge_model", lambda judge, local: fake_judge(failing_on="three"))
    monkeypatch.setattr(judging, "JUDGE_RETRY", RetryConfig(stop=stop_after_attempt(2), reraise=True))
    # Two examples a page, so the three are read, scored and judged over two.
    monkeypatch.setattr("evals.store.EXAMPLE_PAGE", 2)
    traced = lambda: [r for r in client.get("/admin/requests?model=wordy").json()["requests"] if r["trace_id"]]
    before = traced()
    a = client.post("/admin/runs", json={"dataset_id": dataset["id"], "model_id": "ev/model", "task": "text-generation", "name": "plain"})
    assert a.status_code == 200, a.text
    b = client.post("/admin/runs", json={"dataset_id": dataset["id"], "model_id": "wordy:big", "params": {"temperature": 0.5}})
    assert b.status_code == 200, b.text
    run_a, run_b = finished(client, a.json()["id"]), finished(client, b.json()["id"])
    assert (run_a["status"], run_a["total"], run_a["done"], run_a["failed"]) == ("succeeded", 3, 3, 0)
    assert run_b["status"] == "succeeded" and run_b["name"] == "wordy:big" and run_b["failed"] == 0
    # Its requests are the eval's in the request log.
    flush(client)
    assert "eval" in {r["source"] for r in client.get("/admin/requests?model=wordy:big").json()["requests"]}
    items = client.get(f"/admin/runs/{run_a['id']}/items").json()["items"]
    outputs = {i["input"]["text"]: i["output"]["text"] for i in items}
    assert outputs == {"one": "echo: one", "two": "echo: two", "three": "echo: three"}
    assert items[0]["reference"] == "echo: one" and items[0]["duration_ms"] >= 0
    # A page at a time, in the examples' order.
    first = client.get(f"/admin/runs/{run_a['id']}/items?limit=2").json()
    rest = client.get(f"/admin/runs/{run_a['id']}/items?limit=2&cursor={first['next']}").json()
    assert [i["id"] for i in first["items"] + rest["items"]] == [i["id"] for i in items] and "next" not in rest
    # The runner's own requests are counted, and leave no traces.
    flush(client)
    assert traced() == before and len(client.get("/admin/requests?model=wordy").json()["requests"]) >= 3

    r = client.post(f"/admin/runs/{run_a['id']}/score", json={"metrics": ["exact_match", "contains", "json_valid"]})
    assert r.status_code == 200, r.text
    summary = r.json()["summary"]
    assert summary["exact_match"] == {"count": 3, "scored": 3, "mean": pytest.approx(2 / 3)}
    assert summary["contains"]["mean"] == pytest.approx(2 / 3)
    assert summary["json_valid"]["mean"] == 0.0
    assert client.post(f"/admin/runs/{run_a['id']}/score", json={"metrics": ["bleu"]}).status_code == 422
    # Scoring again replaces, not duplicates.
    client.post(f"/admin/runs/{run_a['id']}/score", json={"metrics": ["exact_match"]})
    assert client.get(f"/admin/runs/{run_a['id']}").json()["summary"]["exact_match"]["count"] == 3

    assert client.post(f"/admin/runs/{run_a['id']}/judge", json={}).status_code == 400  # no JUDGE_MODEL
    # A judge call that keeps failing is that item's failure, not the run's: the others are scored.
    r = client.post(f"/admin/runs/{run_a['id']}/judge", json={"model": "judge:v1"})
    assert r.status_code == 202, r.text
    judged = until(lambda: (lambda r: r["summary"] if r["activity"] is None and "judge" in r["summary"] else None)(
        client.get(f"/admin/runs/{run_a['id']}").json()))
    assert judged["judge"] == {"count": 3, "scored": 2, "mean": 0.75}
    detail = client.get(f"/admin/runs/{run_a['id']}").json()
    assert detail["activity"] is None and "items" not in detail
    items = client.get(f"/admin/runs/{run_a['id']}/items").json()["items"]
    scores = {i["input"]["text"]: s for i in items for s in i["scores"] if s["metric"] == "judge"}
    assert scores["one"]["label"] == "pass" and scores["one"]["rationale"] == "fine" and scores["one"]["judge"] == "judge:v1"
    assert scores["three"]["value"] is None and scores["three"]["rationale"].startswith("The judge failed: RuntimeError")
    # With the judge back, judging again replaces the scores.
    monkeypatch.setattr(judging, "judge_model", lambda judge, local: fake_judge())
    client.post(f"/admin/runs/{run_a['id']}/judge", json={"model": "judge:v1"})
    until(lambda: client.get(f"/admin/runs/{run_a['id']}").json()["summary"].get("judge", {}).get("scored") == 3)

    r = client.post(f"/admin/runs/{run_a['id']}/judge", json={"model": "judge:v1", "against": run_b["id"]})
    assert r.status_code == 202, r.text
    metric = f"judge_vs_{run_b['id']}"
    pairwise = until(lambda: (lambda r: r["summary"].get(metric) if r["activity"] is None else None)(
        client.get(f"/admin/runs/{run_a['id']}").json()))
    # The wordy model's answers are longer, which this judge prefers, in either order.
    assert (pairwise["wins"], pairwise["ties"], pairwise["losses"]) == (0, 0, 3) and pairwise["mean"] == 0.0

    compare = client.get(f"/admin/runs/compare/{run_a['id']}/{run_b['id']}").json()
    assert len(compare["rows"]) == 3 and compare.get("next") is None
    assert compare["rows"][0]["a"]["output"]["text"] == "echo: one" and compare["rows"][0]["b"]["output"]["text"].startswith("echo: one, and")
    assert compare["a"]["summary"]["exact_match"]["mean"] == pytest.approx(2 / 3)
    # A page at a time, each row beside the other run's item of its example, with its scores.
    first = client.get(f"/admin/runs/compare/{run_a['id']}/{run_b['id']}", params={"limit": 2}).json()
    rest = client.get(f"/admin/runs/compare/{run_a['id']}/{run_b['id']}", params={"limit": 2, "cursor": first["next"]}).json()
    assert first["rows"] + rest["rows"] == compare["rows"] and rest.get("next") is None
    assert rest["rows"][0]["a"]["scores"] and rest["a"]["summary"] == compare["a"]["summary"]
    assert client.get("/admin/runs", params={"dataset_id": dataset["id"]}).json()["runs"][0]["id"] == run_b["id"]


def test_every_item_is_read_once_though_an_example_goes_meanwhile(evals_store, monkeypatch):
    """Work over all of a run's items (scoring, judging) reads a page at a time, each after the last one's place: an
    example deleted meanwhile does not make it skip another, and a score of an item gone meanwhile is not kept."""
    monkeypatch.setattr("evals.store.EXAMPLE_PAGE", 1)
    run_id, ids = _run_with(evals_store, [("a", "x"), ("b", "y"), ("c", "z")],
                            [(0, {"text": "x"}, "ok"), (1, {"text": "y"}, "ok"), (2, {"text": "z"}, "ok")])
    run = asyncio.run(evals_store.run(run_id))

    async def walk():
        read = []
        async for items in evals_store.every_item(run_id):
            if not read:  # the first page's example goes before the next is read
                await evals_store.delete_example(run["dataset_id"], items[0]["example_id"])
            read += items
        return read

    read = asyncio.run(walk())
    assert [i["input"]["text"] for i in read] == ["a", "b", "c"]
    asyncio.run(evals_store.replace_scores(run_id, "exact_match", score_metric(read, METRICS["exact_match"][1])))
    assert [c["count"] for c in asyncio.run(evals_store.score_counts(run_id))] == [2]


def test_a_runs_counts_are_its_items(evals_store):
    """How many a run answered and failed are counted from its items, so a stop between storing a page and counting
    it, or an example deleted, cannot leave them wrong."""
    run_id, ids = _run_with(evals_store, [("a", "x"), ("b", "y"), ("c", "z")],
                            [(0, {"text": "x"}, "ok"), (1, None, "error")])
    run = asyncio.run(evals_store.run(run_id))
    assert (run["done"], run["failed"]) == (2, 1) and "done" not in evals_store.TABLES["runs"].fields
    failed = asyncio.run(evals_store.items(run_id))[1]
    asyncio.run(evals_store.delete_example(run["dataset_id"], failed["example_id"]))
    listed = asyncio.run(evals_store.runs(run["dataset_id"]))[0]
    assert (listed["done"], listed["failed"]) == (1, 0)
    assert asyncio.run(evals_store.run_page(None, 10, None))[0][0]["done"] == 1


def test_a_classifier_run_reports_its_labels_against_the_references(client):
    d = client.post("/admin/datasets", json={"name": "sentiment"}).json()
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": "great"}, "reference": "positive"},
        {"input": {"text": "awful"}, "reference": "negative"},
        {"input": {"text": "no label yet"}},
    ]})
    # The fake classifier answers POSITIVE to everything.
    run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ev/cls", "task": "text-classification"}).json()
    detail = finished(client, run["id"])
    report = detail["classification"]
    assert report["count"] == 2 and report["accuracy"] == 0.5 and report["confusion"] == [[0, 1], [0, 1]]
    assert {label["label"]: label["recall"] for label in report["labels"]} == {"negative": 0.0, "positive": 1.0}
    compare = client.get(f"/admin/runs/compare/{run['id']}/{run['id']}").json()
    assert compare["a"]["classification"]["accuracy"] == 0.5
    # A run whose outputs are text has none.
    text = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ev/model", "task": "text-generation"}).json()
    assert finished(client, text["id"])["classification"] is None


def test_an_entity_run_reports_its_entities_and_passes_a_threshold_on_them(client):
    d = client.post("/admin/datasets", json={"name": "people"}).json()
    # The fake token classifier finds one MISC entity: the text's first character.
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": "Ada"}, "reference": _entities(("misc", 0, 1)), "task": "token-classification"},
        {"input": {"text": "Bob"}, "reference": _entities(("MISC", 0, 1), ("PER", 0, 3)), "task": "token-classification"},
    ]})
    with registered(FakeModel, task="token-classification", match="ner:*"):
        run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ner:fake", "task": "token-classification",
                                               "threshold": {"metric": "entity_micro_f1", "value": 0.8}}).json()
        detail = finished(client, run["id"])
    assert detail["classification"] is None
    report = detail["entities"]
    assert (report["count"], report["precision"], report["recall"]) == (2, 1.0, pytest.approx(2 / 3))
    assert {label["label"]: label["support"] for label in report["labels"]} == {"MISC": 2, "PER": 1}
    # The micro F1 is 0.8: just enough.
    assert (detail["passed"], detail["measured"]) == (True, pytest.approx(0.8))
    scored = client.post(f"/admin/runs/{run['id']}/score", json={"metrics": ["entity_f1"]}).json()
    assert scored["summary"]["entity_f1"]["mean"] == pytest.approx((1.0 + 2 / 3) / 2)
    assert client.get(f"/admin/runs/compare/{run['id']}/{run['id']}").json()["b"]["entities"]["count"] == 2
    assert client.get("/admin/datasets").json()["datasets"][0]["tasks"] == ["token-classification"]


def test_a_run_with_a_threshold_says_whether_it_passed(client, dataset):
    start = lambda model, threshold, **more: client.post("/admin/runs", json={
        "dataset_id": dataset["id"], "model_id": model, "task": "text-generation", "threshold": threshold, **more}).json()
    # The fake answers "echo: <text>": exact_match is 2/3, scored as the run ends.
    passed = finished(client, start("ev/model", {"metric": "exact_match", "value": 0.6})["id"])
    assert (passed["passed"], passed["measured"]) == (True, pytest.approx(2 / 3))
    assert passed["threshold"] == {"metric": "exact_match", "value": 0.6} and "exact_match" in passed["summary"]
    assert finished(client, start("ev/model", {"metric": "exact_match", "value": 0.7})["id"])["passed"] is False
    # Less is better for wer; a run with no classification report measures nothing for accuracy, and fails.
    assert finished(client, start("ev/model", {"metric": "wer", "value": 0.5})["id"])["passed"] is True
    none = finished(client, start("ev/model", {"metric": "accuracy", "value": 0})["id"])
    assert (none["passed"], none["measured"]) == (False, None)
    # A run with an example failed never passes.
    broken = finished(client, start("broken:m", {"metric": "json_valid", "value": 0})["id"])
    assert broken["failed"] == 3 and broken["passed"] is False
    assert client.post("/admin/runs", json={"dataset_id": dataset["id"], "model_id": "ev/model",
                                            "threshold": {"metric": "bleu", "value": 1}}).status_code == 422


def test_a_schedule_makes_runs_of_a_dataset_from_its_template(client, dataset):
    body = {"dataset_id": dataset["id"], "model_id": "ev/model", "task": "text-generation", "name": "nightly",
            "threshold": {"metric": "exact_match", "value": 0.5}, "interval_s": 3600, "split": "train"}
    made = client.post("/admin/evals/schedules", json=body)
    assert made.status_code == 201, made.text
    schedule = made.json()
    assert (schedule["kind"], schedule["job"], schedule["name"]) == ("run", dataset["id"], "nightly")
    listed = client.get(f"/admin/evals/schedules?dataset_id={dataset['id']}").json()["schedules"]
    assert [s["id"] for s in listed] == [schedule["id"]]
    # Run now, as when it comes due: a new run from the template, checked against its threshold.
    runs = client.app.state.runs
    task = client.portal.call(runs.scheduler.run, schedule["id"])
    run = finished(client, task["ref"])
    assert (run["name"], run["model_id"], run["passed"], run["schedule_id"]) == ("nightly", "ev/model", True, schedule["id"])
    assert run["split"] == "train"
    assert client.portal.call(runs.tasks.get, task["id"])["schedule_id"] == schedule["id"]

    assert client.post("/admin/evals/schedules", json={**body, "interval_s": None}).status_code == 422
    assert client.post("/admin/evals/schedules", json={**body, "dataset_id": "nope"}).status_code == 404
    assert client.delete(f"/admin/evals/schedules/{schedule['id']}").status_code == 204
    assert client.delete(f"/admin/evals/schedules/{schedule['id']}").status_code == 404
    assert client.get(f"/admin/runs/{run['id']}").status_code == 200


def test_a_schedule_keeps_its_newest_runs_and_makes_none_for_a_model_no_longer_allowed(client, dataset, monkeypatch):
    made = client.post("/admin/evals/schedules", json={"dataset_id": dataset["id"], "model_id": "ev/model",
                                                       "interval_s": 3600, "keep_last": 1}).json()
    runs = client.app.state.runs

    def made_runs():
        listed = client.get("/admin/runs", params={"dataset_id": dataset["id"]}).json()["runs"]
        return [r["id"] for r in listed if r.get("schedule_id") == made["id"]]

    first = finished(client, client.portal.call(runs.scheduler.run, made["id"])["ref"])
    second = finished(client, client.portal.call(runs.scheduler.run, made["id"])["ref"])
    # The first went as the second ended (tasks/schedule.py tests the rule).
    until(lambda: client.get(f"/admin/runs/{first['id']}").status_code == 404, what="the older run to go")
    assert made_runs() == [second["id"]]
    monkeypatch.setattr(runs.manager, "allowed", lambda model_id: False)
    with pytest.raises(Exception, match="not allowed"):
        client.portal.call(runs.scheduler.run, made["id"])
    assert made_runs() == [second["id"]]
    client.delete(f"/admin/evals/schedules/{made['id']}")


def test_deleting_a_dataset_deletes_its_schedules(client):
    d = client.post("/admin/datasets", json={"name": "scheduled"}).json()
    made = client.post("/admin/evals/schedules", json={"dataset_id": d["id"], "model_id": "ev/model", "cron": "0 3 * * *"})
    assert made.status_code == 201, made.text
    assert client.delete(f"/admin/datasets/{d['id']}").status_code == 200
    assert client.get(f"/admin/evals/schedules?dataset_id={d['id']}").json()["schedules"] == []
    assert client.delete(f"/admin/evals/schedules/{made.json()['id']}").status_code == 404


class UnsureFake(FakeModel):
    """A classifier whose confidence grows with the text's length."""

    async def predict(self, request):
        confidence = len(request.text) / 100
        return {"label": "positive", "confidence": confidence, "scores": {"positive": confidence, "negative": 1 - confidence}}


def test_labeling_goes_through_the_unlabeled_examples_least_confident_first(client):
    d = client.post("/admin/datasets", json={"name": "to label"}).json()
    assert d["labels"] == []
    r = client.patch(f"/admin/datasets/{d['id']}", json={"labels": ["positive", " negative ", "positive"]})
    assert r.status_code == 200, r.text
    assert r.json()["labels"] == ["positive", "negative"] and r.json()["name"] == "to label"
    assert client.patch(f"/admin/datasets/{d['id']}", json={"name": "renamed"}).status_code == 422
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": "a"}}, {"input": {"text": "bbbb"}}, {"input": {"text": "cc"}},
        {"input": {"text": "done already"}, "reference": "negative"},
    ]})
    queue = lambda **q: client.get(f"/admin/datasets/{d['id']}/to-label", params=q).json()
    texts = lambda page: [e["input"]["text"] for e in page["examples"]]
    # With no run and no traced answers there is nothing to suggest: oldest first.
    first = queue()
    assert texts(first) == ["a", "bbbb", "cc"] and first["left"] == 3 and first["examples"][0]["suggestion"] is None

    with registered(UnsureFake, task="text-classification", match="unsure:*"):
        run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "unsure:x", "task": "text-classification"}).json()
        finished(client, run["id"])
    page = queue(run_id=run["id"])
    assert texts(page) == ["a", "cc", "bbbb"] and page["examples"][0]["suggestion"]["confidence"] == 0.01

    a = page["examples"][0]
    r = client.patch(f"/admin/datasets/{d['id']}/examples/{a['id']}", json={"reference": "negative"})
    assert r.status_code == 200, r.text
    assert r.json()["reference"] == "negative" and r.json()["input"] == {"text": "a"}
    # Passing over "cc" leaves it at the front: the next one is after it.
    after = queue(run_id=run["id"], skip=1)
    assert texts(after) == ["bbbb"] and after["left"] == 2
    # A reference taken away puts the example back.
    r = client.patch(f"/admin/datasets/{d['id']}/examples/{a['id']}", json={"reference": None})
    assert r.json()["reference"] is None and queue()["left"] == 3
    assert client.patch(f"/admin/datasets/{d['id']}/examples/{a['id']}", json={}).status_code == 422
    assert client.patch(f"/admin/datasets/{d['id']}/examples/nope", json={"reference": "x"}).status_code == 404
    other = client.post("/admin/datasets", json={"name": "not labeled here"}).json()
    assert client.get(f"/admin/datasets/{other['id']}/to-label", params={"run_id": run["id"]}).status_code == 400


def test_a_datasets_labeled_examples_become_the_classifier_jobs_training_file(client):
    d = client.post("/admin/datasets", json={"name": "for training/v1"}).json()
    assert client.post(f"/admin/datasets/{d['id']}/training-file").status_code == 400  # nothing labeled
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": "great"}, "reference": "positive"},
        {"input": {"text": "awful"}, "reference": {"label": " negative "}},
        {"input": {"text": "fine"}, "reference": "Positive"},
        {"input": {"text": "not yet"}},
        {"input": {"question": "q", "context": "c"}, "reference": "no text"},
    ]})
    r = client.post(f"/admin/datasets/{d['id']}/training-file")
    assert r.status_code == 200, r.text
    # Named by the dataset's id; labels that differ only in case are one.
    assert r.json() == {"path": f"evals/{d['id']}.jsonl", "rows": 3, "labels": {"negative": 1, "positive": 2},
                        "job": "text-classifier"}
    written = client.app.state.jobs.data_dir / r.json()["path"]
    rows = [json.loads(line) for line in written.read_text().splitlines()]
    assert rows == [{"text": "great", "label": "positive"}, {"text": "awful", "label": "negative"}, {"text": "fine", "label": "positive"}]
    # It is a file the job takes.
    r = client.post("/jobs", json={"job": "text-classifier", "params": {"train_file": r.json()["path"], "epochs": 0}})
    assert r.status_code == 400 and "epochs" in r.text


def test_a_datasets_labeled_entities_round_trip_and_become_the_token_jobs_training_file(client):
    d = client.post("/admin/datasets", json={"name": "entities/v1"}).json()
    text = "Ada Lovelace met Babbage in London"
    traced = {"entities": [{"label": "PER", "text": "Ada Lovelace", "start": 0, "end": 12, "score": 0.98}]}
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        # A trace's output, as the model answered it, is a reference unchanged.
        {"input": {"text": text}, "reference": traced, "task": "token-classification"},
        {"input": {"text": "nobody here"}, "task": "token-classification"},
        {"input": {"text": "great"}, "reference": "positive"},
    ]})
    examples = client.get(f"/admin/datasets/{d['id']}/examples").json()["examples"]
    unlabeled = next(e for e in examples if e["input"]["text"] == "nobody here")
    # Labeled with no entities: what the labeler saves for a text that has none.
    assert client.patch(f"/admin/datasets/{d['id']}/examples/{unlabeled['id']}", json={"reference": {"entities": []}}).status_code == 200
    first = next(e for e in examples if e["input"]["text"] == text)
    spans = {"entities": [{"label": "PER", "text": "Ada Lovelace", "start": 0, "end": 12},
                          {"label": "per", "text": "Babbage", "start": 17, "end": 24},
                          {"label": "LOC", "text": "London", "start": 28, "end": 34},
                          {"label": "LOC", "text": "past the end", "start": 30, "end": 99}]}
    r = client.patch(f"/admin/datasets/{d['id']}/examples/{first['id']}", json={"reference": spans})
    assert r.json()["reference"] == spans
    # The export takes the spans along, and gives them back.
    exported = client.get(f"/admin/datasets/{d['id']}/export").text
    copy = client.post("/admin/datasets", json={"name": "entities/copy"}).json()
    client.post(f"/admin/datasets/{copy['id']}/examples", json={"jsonl": exported})
    copied = {e["input"]["text"]: e["reference"] for e in client.get(f"/admin/datasets/{copy['id']}/examples").json()["examples"]}
    assert copied[text] == spans

    r = client.post(f"/admin/datasets/{d['id']}/training-file", params={"task": "token-classification"})
    assert r.status_code == 200, r.text
    # Labels that differ only in case are one; an entity past its text is left out; the label example is not one.
    assert r.json() == {"path": f"evals/{d['id']}.entities.jsonl", "rows": 2, "labels": {"LOC": 1, "PER": 2},
                        "job": "token-classifier"}
    rows = [json.loads(line) for line in (client.app.state.jobs.data_dir / r.json()["path"]).read_text().splitlines()]
    assert rows == [{"text": text, "entities": [{"label": "PER", "start": 0, "end": 12}, {"label": "PER", "start": 17, "end": 24},
                                                {"label": "LOC", "start": 28, "end": 34}]},
                    {"text": "nobody here", "entities": []}]
    # The classifier's file leaves the entities out.
    assert client.post(f"/admin/datasets/{d['id']}/training-file").json()["labels"] == {"positive": 1}
    r = client.post("/jobs", json={"job": "token-classifier", "params": {"train_file": r.json()["path"], "epochs": 0}})
    assert r.status_code == 400 and "epochs" in r.text


def test_suggestions_are_accepted_in_bulk_above_a_confidence(client):
    d = client.post("/admin/datasets", json={"name": "bulk", "description": ""}).json()
    client.patch(f"/admin/datasets/{d['id']}", json={"labels": ["Positive", "negative"]})
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": "a"}}, {"input": {"text": "bbbb"}}, {"input": {"text": "cc"}},
        {"input": {"text": "done already"}, "reference": "negative"},
    ]})
    accept = lambda **body: client.post(f"/admin/datasets/{d['id']}/to-label/accept", json=body)
    # Nothing suggests a label yet.
    assert accept().json() == {"accepted": 0}
    with registered(UnsureFake, task="text-classification", match="unsure:*"):
        run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "unsure:x", "task": "text-classification",
                                               "split": "all"}).json()
        finished(client, run["id"])
    # Only bbbb's suggestion is 0.03 sure or more; the label is spelled as the dataset's choice.
    r = accept(run_id=run["id"], min_confidence=0.03)
    assert r.status_code == 200, r.text
    assert r.json() == {"accepted": 1}
    references = lambda: {e["input"]["text"]: e.get("reference") for e in
                          client.get(f"/admin/datasets/{d['id']}/examples").json()["examples"]}
    assert references() == {"a": None, "bbbb": "Positive", "cc": None, "done already": "negative"}
    assert accept(run_id=run["id"]).json() == {"accepted": 2}
    assert references() == {"a": "Positive", "bbbb": "Positive", "cc": "Positive", "done already": "negative"}
    # A label that is none of the choices is left to label by hand.
    client.patch(f"/admin/datasets/{d['id']}", json={"labels": ["negative", "neutral"]})
    a = next(e for e in client.get(f"/admin/datasets/{d['id']}/examples").json()["examples"] if e["input"]["text"] == "a")
    client.patch(f"/admin/datasets/{d['id']}/examples/{a['id']}", json={"reference": None})
    assert accept(run_id=run["id"]).json() == {"accepted": 0}
    other = client.post("/admin/datasets", json={"name": "bulk/other"}).json()
    assert client.post(f"/admin/datasets/{other['id']}/to-label/accept", json={"run_id": run["id"]}).status_code == 400
    assert accept(min_confidence=2).status_code == 422


def test_suggestions_accepted_of_the_train_side_leave_the_test_side_unlabeled(client):
    d = client.post("/admin/datasets", json={"name": "bulk split"}).json()
    client.patch(f"/admin/datasets/{d['id']}", json={"labels": ["Positive", "negative"], "test_share": 0.5})
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [{"input": {"text": f"t{n}"}} for n in range(40)]})
    with registered(UnsureFake, task="text-classification", match="unsure:*"):
        run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "unsure:x", "task": "text-classification",
                                               "split": "all"}).json()
        finished(client, run["id"])
    r = client.post(f"/admin/datasets/{d['id']}/to-label/accept", json={"run_id": run["id"], "split": "train"})
    examples = client.get(f"/admin/datasets/{d['id']}/examples").json()["examples"]
    train = [e for e in examples if e["split"] == "train"]
    assert 0 < len(train) < 40 and r.json() == {"accepted": len(train)}
    assert all(e.get("reference") for e in train)
    assert not any(e.get("reference") for e in examples if e["split"] == "test")


def test_a_texts_entities_are_accepted_as_the_labeler_saves_them(client):
    d = client.post("/admin/datasets", json={"name": "bulk entities"}).json()
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": "Ada"}, "task": "token-classification"}]})
    # The fake token classifier finds one MISC entity, 0.9 sure: the text's first character.
    with registered(FakeModel, task="token-classification", match="ner:*"):
        run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ner:fake", "task": "token-classification"}).json()
        finished(client, run["id"])
    accept = lambda **body: client.post(f"/admin/datasets/{d['id']}/to-label/accept", json=body).json()
    assert accept(run_id=run["id"], min_confidence=0.95) == {"accepted": 0}
    assert accept(run_id=run["id"], min_confidence=0.9) == {"accepted": 1}
    example = client.get(f"/admin/datasets/{d['id']}/examples").json()["examples"][0]
    assert example["reference"] == {"entities": [{"label": "MISC", "start": 0, "end": 1, "text": "A"}]}


def test_a_test_share_holds_examples_out_of_training_and_runs_answer_its_side(client):
    d = client.post("/admin/datasets", json={"name": "split"}).json()
    assert (d["test_share"], d["test_examples"]) == (0, 0)
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [
        {"input": {"text": f"text {n}"}, "reference": "positive" if n % 2 else "negative"} for n in range(60)]})
    examples = lambda: client.get(f"/admin/datasets/{d['id']}/examples").json()["examples"]
    assert all("split" not in e for e in examples())
    # No split: the training file takes every labeled example, and a run (test by default) answers every one.
    assert client.post(f"/admin/datasets/{d['id']}/training-file").json()["rows"] == 60
    run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ev/cls", "task": "text-classification"}).json()
    assert finished(client, run["id"])["total"] == 60 and run["split"] == "test"

    assert client.patch(f"/admin/datasets/{d['id']}", json={}).status_code == 400
    assert client.patch(f"/admin/datasets/{d['id']}", json={"test_share": 0.6}).status_code == 422
    r = client.patch(f"/admin/datasets/{d['id']}", json={"test_share": 0.25})
    assert r.status_code == 200, r.text
    held = r.json()["test_examples"]
    assert r.json()["test_share"] == 0.25 and 0 < held < 60 and r.json()["labels"] == []
    sides = {e["id"]: e["split"] for e in examples()}
    assert sum(side == "test" for side in sides.values()) == held
    # Each side is its id's md5 under the share, so it is the same in any version.
    md5 = lambda i: int.from_bytes(hashlib.md5(i.encode()).digest(), "little") % 10000
    assert sides == {i: "test" if md5(i) < 2500 else "train" for i in sides}
    assert all("split_hash" not in e for e in examples())
    # A larger share keeps the test examples it had: each example's side comes from its id.
    client.patch(f"/admin/datasets/{d['id']}", json={"test_share": 0.5})
    assert all(e["split"] == "test" for e in examples() if sides[e["id"]] == "test")
    client.patch(f"/admin/datasets/{d['id']}", json={"test_share": 0.25})
    assert {e["id"]: e["split"] for e in examples()} == sides

    trained = client.post(f"/admin/datasets/{d['id']}/training-file").json()
    assert trained["rows"] == 60 - held
    written = client.app.state.jobs.data_dir / trained["path"]
    test_texts = {e["input"]["text"] for e in examples() if e["split"] == "test"}
    assert not test_texts & {json.loads(line)["text"] for line in written.read_text().splitlines()}
    for split, total in (("test", held), ("train", 60 - held), ("all", 60)):
        run = client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ev/cls", "task": "text-classification",
                                               "split": split}).json()
        detail = finished(client, run["id"])
        assert (detail["total"], detail["done"], detail["split"]) == (total, total, split)
        assert detail["classification"]["count"] == total


def test_an_export_takes_any_text_and_any_name_and_imports_back(client):
    """JSON Lines are split at newlines only: a text may hold the other line breaks (U+2028, U+0085), which a JSON
    string carries raw. A header is ASCII, so a name's other letters become _ in the file's name."""
    d = client.post("/admin/datasets", json={"name": "pröbe"}).json()
    text = "one\u2028two\u0085three\rfour"
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [{"input": {"text": text}}]})
    export = client.get(f"/admin/datasets/{d['id']}/export")
    assert export.status_code == 200 and export.headers["content-disposition"].endswith('"pr_be.jsonl"')
    copy = client.post("/admin/datasets", json={"name": "copy"}).json()
    assert client.post(f"/admin/datasets/{copy['id']}/examples", json={"jsonl": export.text}).json()["added"] == 1
    examples = client.get(f"/admin/datasets/{copy['id']}/examples").json()["examples"]
    assert [e["input"]["text"] for e in examples] == [text]


def test_runs_cancel_delete_and_validate(client, dataset):
    r = client.post("/admin/runs", json={"dataset_id": dataset["id"], "model_id": "ev/model"})
    run_id = r.json()["id"]
    client.post(f"/admin/runs/{run_id}/cancel")
    assert finished(client, run_id)["status"] in ("cancelled", "succeeded")
    assert client.delete(f"/admin/runs/{run_id}").status_code == 200
    assert client.get(f"/admin/runs/{run_id}").status_code == 404
    assert client.post("/admin/runs", json={"dataset_id": "nope", "model_id": "ev/model"}).status_code == 404
    assert client.post(f"/admin/runs/{run_id}/judge", json={"model": "judge:v1"}).status_code == 404
    other = client.post("/admin/datasets", json={"name": "elsewhere"}).json()
    client.post(f"/admin/datasets/{other['id']}/examples", json={"examples": [{"input": {"text": "hi"}}]})
    a = client.get("/admin/runs").json()["runs"][0]["id"]
    far = client.post("/admin/runs", json={"dataset_id": other["id"], "model_id": "ev/model"}).json()
    finished(client, far["id"])
    assert client.get(f"/admin/runs/compare/{a}/{far['id']}").status_code == 400
    metrics = client.get("/admin/evals/metrics").json()
    assert {m["name"] for m in metrics["metrics"]} == {"exact_match", "contains", "json_valid", "wer", "mrr", "ndcg_at_10",
                                                      "entity_f1"}
    assert metrics["judge"]["model"] == "" and "rubric" in metrics["judge"]
    # Only a run that stopped short resumes.
    assert client.post(f"/admin/runs/{far['id']}/resume").status_code == 400
    # Deleting a dataset takes its runs with it.
    assert client.delete(f"/admin/datasets/{other['id']}").status_code == 200
    assert client.get(f"/admin/runs/{far['id']}").status_code == 404


def test_eval_routes_need_the_admin_key(client, monkeypatch):
    monkeypatch.setattr(Config, "API_KEY", "client-key")
    monkeypatch.setattr(Config, "ADMIN_API_KEY", "admin-key")
    for path in ("/admin/datasets", "/admin/runs", "/admin/evals/metrics"):
        assert client.get(path).status_code == 401
        assert client.get(path, headers={"X-API-Key": "client-key"}).status_code == 401
        assert client.get(path, headers={"X-API-Key": "admin-key"}).status_code == 200


def task_runner(own_db):
    """The task queue runs wait in (tasks/runner.py), on a database of its own."""
    from tasks.store import TaskStore
    from tasks.runner import TaskRunner
    from db.tables import TableStore

    return TaskRunner(TaskStore(own_db, TableStore(own_db)))


async def run_is(tasks, *statuses, run_id):
    """Whether the run's newest task is in one of ``statuses``: the run's status (RunExecutor.with_status)."""
    task = await tasks.find("run", run_id)
    return task is not None and task["status"] in statuses


def eval_store(db):
    """An eval store on ``db``, as create_app() makes one."""
    from db.graph import GraphStore

    return EvalStore(db, GraphStore(db))


async def a_run(store, n=3):
    """A run of model "m" on task "t" over a dataset of ``n`` examples, q0 to q{n-1} oldest first, as POST
    /admin/runs creates it before it is queued."""
    dataset = await store.create_dataset("d")
    await store.add_examples(dataset["id"], [{"input": {"text": f"q{i}"}} for i in range(n)])
    return await store.create_run(dataset["id"], {"model_id": "m", "task": "t"})


async def answers(store, run_id):
    """The run's items as (their example's text, status), in the examples' order."""
    return [(i["input"]["text"], i["status"]) for i in await store.items(run_id)]


async def run_to_the_end(runner, tasks, run_id, until=("succeeded", "cancelled", "failed")):
    """Queue the run (again) and run the task queue until it ends: the run as it ended."""
    await runner.submit(run_id)
    await tasks.start()
    await until_async(lambda: run_is(tasks, *until, run_id=run_id), 10, f"run {run_id} never ended")
    await tasks.stop()
    return await runner.run(run_id)


def test_a_run_cancelled_while_queued_is_reported_once(own_db):
    from evals.runner import RunExecutor

    class Hooks:
        sent = []

        async def send(self, event, data, extra_urls=()):
            self.sent.append((event, data["status"]))

    async def scenario():
        hooks = Hooks()
        store = eval_store(own_db)
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=None, tasks=tasks, scheduler=Scheduler(tasks))
        tasks.announce = hooks.send  # as tasks/webhooks.py sets it
        run = await a_run(store)
        await runner.submit(run["id"])  # the task runner is not started, so it stays queued
        await runner.cancel(run["id"])
        return hooks.sent, (await runner.run(run["id"]))["status"]

    sent, status = asyncio.run(scenario())
    assert sent == [("run.finished", "cancelled")] and status == "cancelled"


def test_one_trace_added_by_several_at_once_is_copied_once(own_db):
    trace = {"id": "t1", "input": {"text": "hi"}, "task": "text-generation", "tags": [], "model_id": "m",
             "status": "ok", "output": {"text": "yo"}, "feedback": None}

    async def scenario():
        store = eval_store(own_db)
        dataset = await store.create_dataset("d")
        added = await asyncio.gather(*[store.add_examples(dataset["id"], [], [trace]) for _ in range(4)])
        return sorted(added), (await store.dataset(dataset["id"]))["examples"]

    assert asyncio.run(scenario()) == ([0, 0, 0, 1], 1)


def test_a_resumed_run_skips_the_examples_it_answered(own_db):
    from evals.runner import RunExecutor

    class Manager:
        width = ModelManager.width  # the real gate, over this fake's parallelism

        def __init__(self):
            self.asked = []

        def parallelism(self, model_id, task):
            return 32

        async def run_inference(self, model_id, task, request):
            self.asked.append(request["text"])
            return {"result": {"text": "ok"}}

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store)
        # A run that stopped short with one example answered already, which POST /admin/runs/{id}/resume queues.
        first = (await store.example_page(run["dataset_id"], 1, None))[0][0]
        await store.add_items(run["id"], [{"example_id": first["id"], "output": {"text": "ok"}, "status": "ok",
                                           "duration_ms": 1.0, "cold": False}])
        manager, tasks = Manager(), task_runner(own_db)
        runner = RunExecutor(store, manager=manager, tasks=tasks, scheduler=Scheduler(tasks))
        return manager.asked, await run_to_the_end(runner, tasks, run["id"])

    asked, run = asyncio.run(scenario())
    assert asked == ["q1", "q2"] and (run["status"], run["done"], run["total"]) == ("succeeded", 3, 3)


def test_a_run_answers_the_side_of_the_share_it_was_made_with(own_db):
    """A run resumed after its dataset's share changed answers the side it was made for, not the side now; a side
    with no examples fails the run."""
    from evals.runner import RunExecutor

    class Manager:
        width = ModelManager.width

        def parallelism(self, model_id, task):
            return 32

        async def run_inference(self, model_id, task, request):
            return {"result": {"text": "ok"}}

    async def scenario():
        store = eval_store(own_db)
        dataset = await store.create_dataset("d")
        await store.add_examples(dataset["id"], [{"input": {"text": f"q{i}"}} for i in range(100)])
        await store.update_dataset(dataset["id"], test_share=0.5)
        test = (await store.dataset(dataset["id"]))["test_examples"]
        run = await store.create_run(dataset["id"], {"model_id": "m", "task": "t", "split": "test"})
        await store.update_dataset(dataset["id"], test_share=0.1)
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=Manager(), tasks=tasks, scheduler=Scheduler(tasks))
        ended = await run_to_the_end(runner, tasks, run["id"])
        empty = await store.create_dataset("empty")
        await store.add_examples(empty["id"], [{"input": {"text": "only"}}])
        await store.update_dataset(empty["id"], test_share=0.0001)
        side = "train" if (await store.dataset(empty["id"]))["test_examples"] else "test"
        none = await store.create_run(empty["id"], {"model_id": "m", "task": "t", "split": side})
        return test, ended, await run_to_the_end(runner, tasks, none["id"])

    test, ended, none = asyncio.run(scenario())
    assert (ended["status"], ended["total"], ended["done"], ended["test_share"]) == ("succeeded", test, test, 0.5)
    assert none["status"] == "failed" and "holds no examples" in none["error"]


def test_a_run_answers_every_example_though_one_goes_meanwhile(own_db, monkeypatch):
    """An example deleted while a run goes does not make it skip another: the run reads its dataset a page at a time,
    each after the last one's place, not from an offset (8 examples read 4 at a time used to skip q4)."""
    from evals.runner import RunExecutor

    monkeypatch.setattr("evals.store.EXAMPLE_PAGE", 4)
    monkeypatch.setattr("evals.runner.RUN_PAGE", 2)
    store = eval_store(own_db)

    class Manager:
        width = ModelManager.width  # the real gate, over this fake's parallelism
        going = None  # (dataset, example): deleted as the run asks its first example

        def parallelism(self, model_id, task):
            return 32

        async def run_inference(self, model_id, task, request):
            if self.going is not None:
                going, self.going = self.going, None
                await store.delete_example(*going)
            return {"result": {"text": "ok"}}

    async def scenario():
        run = await a_run(store, 8)
        manager, tasks = Manager(), task_runner(own_db)
        manager.going = (run["dataset_id"], (await store.example_page(run["dataset_id"], 1, None))[0][0]["id"])
        runner = RunExecutor(store, manager=manager, tasks=tasks, scheduler=Scheduler(tasks))
        return await run_to_the_end(runner, tasks, run["id"]), await answers(store, run["id"])

    run, items = asyncio.run(scenario())
    assert run["status"] == "succeeded" and items == [(f"q{i}", "ok") for i in range(1, 8)]
    assert (run["done"], run["total"]) == (7, 8)


async def finished_run(self, run_id):
    """A run that finished, as RunExecutor.run would find it: only such a run is judged."""
    return {"id": run_id, "dataset_id": "d", "status": "succeeded", "done": 3, "total": 3}


def test_a_judge_queued_before_a_restart_runs_after_it(own_db, monkeypatch):
    """A judge is a model ID, asked through this service's own /v1: its task holds all it needs and nothing is kept in
    memory, so one queued when the service stopped runs when it is back; one that fails says why in the run's
    judge_error, and leaves it no activity: nothing more will happen to it."""
    from evals.runner import RunExecutor
    from evals.scoring import Judge

    seen = []

    async def judging(self, task, judge, local):
        seen.append((task["ref"], judge.model, task["model_id"]))
        return "RuntimeError: the judge's server is down"

    monkeypatch.setattr(RunExecutor, "_judge", judging)
    monkeypatch.setattr(RunExecutor, "run", finished_run)

    def executor(tasks):
        runner = RunExecutor(store=None, manager=None, tasks=tasks, scheduler=Scheduler(tasks))
        runner.local_client = lambda priority: None
        return runner

    async def scenario():
        await executor(task_runner(own_db)).judge("r1", Judge(model="judge:v1"))
        # The service stopped before it ran; the next one runs it.
        again = task_runner(own_db)
        runner = executor(again)
        queued = await again.find("judge", "r1")
        await again.start()
        await until_status(again, queued["id"], "failed")
        await again.stop()
        return (await runner.with_status([{"id": "r1", "done": 3, "total": 3}]))[0]

    run = asyncio.run(scenario())
    assert seen == [("r1", "judge:v1", "judge:v1")]
    assert run["activity"] is None and "server is down" in run["judge_error"]


def test_cancelling_a_judge_stops_its_scoring(own_db, monkeypatch):
    from evals.runner import RunExecutor
    from evals.scoring import Judge

    async def judging(self, task, judge, local):
        await asyncio.sleep(30)

    monkeypatch.setattr(RunExecutor, "_judge", judging)
    monkeypatch.setattr(RunExecutor, "run", finished_run)

    async def scenario():
        tasks = task_runner(own_db)
        runner = RunExecutor(store=None, manager=None, tasks=tasks, scheduler=Scheduler(tasks))
        runner.local_client = lambda priority: None
        await tasks.start()
        await runner.judge("r1", Judge(model="local/judge"), priority="low")
        task = await tasks.find("judge", "r1")
        await until_status(tasks, task["id"], "running")
        run = {"id": "r1", "done": 3, "total": 3}
        judging = (await runner.with_status([run]))[0]
        started = time.monotonic()
        await runner.cancel("r1")
        took = time.monotonic() - started
        await tasks.stop()
        return await tasks.get(task["id"]), took, judging, (await runner.with_status([run]))[0]

    task, took, judging, after = asyncio.run(scenario())
    assert task["status"] == "cancelled" and task["priority"] == "low" and task["model_id"] == "local/judge"
    assert judging["activity"] == {"kind": "judging", "done": 0, "total": 3}
    assert took < 5 and after["activity"] is None and after["judge_error"] is None


async def answered_run(store, n=3):
    """A run over ``n`` examples, q0 to q{n-1}, each answered "ok": a run to judge."""
    run = await a_run(store, n)
    examples = (await store.example_page(run["dataset_id"], n, None))[0]
    await store.add_items(run["id"], [{"example_id": e["id"], "output": {"text": "ok"}, "status": "ok",
                                       "duration_ms": 1.0, "cold": False} for e in examples])
    return run


def judged_by(asked, stall_on=None, fail_on=None, value=1.0):
    """judge.score_items as a judge that scores every item ``value``, noting each item's text in ``asked``: it waits
    for ever on ``stall_on`` and raises on ``fail_on``."""
    async def score_items(items, evaluator, *, others=None, concurrency=None, retry=None, progress=None):
        rows = []
        for item in items:
            text = item["input"]["text"]
            if text == stall_on:
                await asyncio.sleep(60)
            if text == fail_on:
                raise RuntimeError("the judge's server went away")
            asked.append(text)
            rows.append({"item_id": item["id"], "example_id": item["example_id"], "value": value, "label": "pass",
                         "rationale": "fine"})
        return rows
    return score_items


async def judge_values(store, run_id):
    """How many of the run's judge scores have each value."""
    values = [s["value"] for s in await store.scores(run_id) if s["metric"] == "judge"]
    return {v: values.count(v) for v in set(values)}


def rejudged(own_db, monkeypatch, stop, n=40, at=35):
    """A run of ``n`` items judged once (every score 0.0), then judged again (1.0) until item ``at`` stops the second
    judging (``stop``: "fail" there, "cancel" it, or "restart" the service, which finishes it): its task, the run as it
    is then, the scores' values, and the items the restarted judging asked."""
    from evals import judge as judging
    from evals.runner import RunExecutor
    from evals.scoring import Judge

    monkeypatch.setattr(judging, "judge_model", lambda judge, local: None)
    monkeypatch.setattr(RunExecutor, "run", finished_run)

    def executor(store, tasks):
        runner = RunExecutor(store, manager=None, tasks=tasks, scheduler=Scheduler(tasks))
        runner.local_client = lambda priority: None
        return runner

    async def scenario():
        store = eval_store(own_db)
        run = await answered_run(store, n)
        tasks = task_runner(own_db)
        runner = executor(store, tasks)
        await tasks.start()
        monkeypatch.setattr(judging, "score_items", judged_by([], value=0.0))
        await runner.judge(run["id"], Judge(model="j"))
        await until_status(tasks, (await tasks.find("judge", run["id"]))["id"], "succeeded")
        asked, after = [], []
        stopping = {"fail_on": f"q{at}"} if stop == "fail" else {"stall_on": f"q{at}"}
        monkeypatch.setattr(judging, "score_items", judged_by(asked, value=1.0, **stopping))
        await runner.judge(run["id"], Judge(model="other"))
        task = await tasks.find("judge", run["id"])
        if stop == "fail":
            await until_status(tasks, task["id"], "failed")
        else:
            await until_async(lambda: len(asked) == at, 4, lambda: f"judged {len(asked)}")
            if stop == "cancel":
                await runner.cancel(run["id"])
        await tasks.stop()
        if stop == "restart":
            monkeypatch.setattr(judging, "score_items", judged_by(after, value=1.0))
            tasks = task_runner(own_db)
            runner = executor(store, tasks)
            await tasks.start()
            await until_status(tasks, task["id"], "succeeded")
            await tasks.stop()
        shown = (await runner.with_status([{"id": run["id"], "done": n, "total": n}]))[0]
        return await tasks.get(task["id"]), shown, await judge_values(store, run["id"]), after

    return asyncio.run(scenario())


def test_a_judging_that_fails_keeps_what_it_judged_and_the_earlier_scores_of_the_rest(own_db, monkeypatch):
    """Scores are replaced a chunk at a time (JUDGE_CHUNK), so a late error loses no judge call it wrote, and the
    items it did not get to keep their earlier scores; the run says the judging stopped short."""
    from evals.runner import JUDGE_CHUNK

    task, run, values, _ = rejudged(own_db, monkeypatch, "fail")
    assert values == {1.0: JUDGE_CHUNK, 0.0: 40 - JUDGE_CHUNK}
    assert "went away" in task["error"]
    assert f"judged {JUDGE_CHUNK} of 40 items" in run["judge_error"] and "went away" in run["judge_error"]


def test_a_cancelled_judging_keeps_what_it_judged_and_says_so(own_db, monkeypatch):
    from evals.runner import JUDGE_CHUNK

    task, run, values, _ = rejudged(own_db, monkeypatch, "cancel")
    assert task["status"] == "cancelled"
    assert values == {1.0: JUDGE_CHUNK, 0.0: 40 - JUDGE_CHUNK}
    assert run["activity"] is None and run["judge_error"] is None
    assert f"judged {JUDGE_CHUNK} of 40 items" in run["judge_stopped"]


def test_a_judging_the_service_stopped_under_goes_on_from_the_items_it_judged(own_db, monkeypatch):
    """Only the items this judging scored are skipped, not those an earlier judging did."""
    from evals.runner import JUDGE_CHUNK

    task, run, values, asked_again = rejudged(own_db, monkeypatch, "restart")
    assert asked_again == [f"q{i}" for i in range(JUDGE_CHUNK, 40)]
    assert values == {1.0: 40}
    assert run["judge_error"] is None


async def until_status(tasks, id, status, timeout=10.0):
    async def reached():
        return (await tasks.get(id))["status"] == status
    await until_async(reached, timeout, f"task {id} never became {status}")


def test_a_run_the_service_stopped_under_goes_on_by_itself(own_db):
    from evals.runner import RunExecutor

    class Manager:
        width = ModelManager.width  # the real gate, over this fake's parallelism

        def parallelism(self, model_id, task):
            return 32

        def __init__(self, stall_on=None):
            self.stall_on = stall_on
            self.answered = []

        async def run_inference(self, model_id, task, request):
            if request["text"] == self.stall_on:
                await asyncio.sleep(30)
            self.answered.append(request["text"])
            return {"result": {"text": "ok"}}

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store)
        # The first service answers q0 and q2 (a page goes at once), then stops while it works on q1.
        tasks = task_runner(own_db)
        first = Manager(stall_on="q1")
        runner = RunExecutor(store, manager=first, tasks=tasks, scheduler=Scheduler(tasks))
        await runner.submit(run["id"])
        await tasks.start()
        await until_async(lambda: len(first.answered) == 2, 4, lambda: f"answered {first.answered}")
        await tasks.stop()
        stopped, items = (await runner.run(run["id"]))["status"], await answers(store, run["id"])
        # The next one goes on from there.
        tasks = task_runner(own_db)
        second = Manager()
        RunExecutor(store, manager=second, tasks=tasks, scheduler=Scheduler(tasks))
        await tasks.start()
        await until_async(lambda: run_is(tasks, "succeeded", run_id=run["id"]), 4, "the run never went on")
        await tasks.stop()
        return stopped, items, second.answered, await store.run(run["id"])

    stopped, items, asked_again, run = asyncio.run(scenario())
    # The answers in when it stopped were kept; only the one in flight was asked again.
    assert stopped == "queued" and items == [("q0", "ok"), ("q2", "ok")]
    assert asked_again == ["q1"]
    assert run["done"] == 3


def test_a_run_sends_its_examples_a_page_at_a_time_so_they_share_forward_passes(own_db):
    from evals.runner import RunExecutor
    from models.manager import ModelManager
    from tests.test_batching import BatchingModel

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 64)
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=ModelManager(device="cpu", batch_wait_s=0.005), tasks=tasks, scheduler=Scheduler(tasks))
        return await run_to_the_end(runner, tasks, run["id"]), await answers(store, run["id"])

    BatchingModel.batch_calls.clear()
    with registered(BatchingModel, task="t", fallback=True):
        run, items = asyncio.run(scenario())
    assert run["status"] == "succeeded" and run["done"] == 64
    # Each with its own answer; one at a time would have been 64 passes.
    assert items == [(f"q{i}", "ok") for i in range(64)]
    assert BatchingModel.batch_calls["requests"] == 64 and BatchingModel.batch_calls["calls"] <= 4


def test_cancelling_a_run_drops_the_requests_of_its_page_still_waiting(own_db):
    from evals.runner import RunExecutor

    class Manager:
        width = ModelManager.width  # the real gate, over this fake's parallelism

        def parallelism(self, model_id, task):
            return 32

        async def run_inference(self, model_id, task, request):
            if request["text"] != "q0":
                await asyncio.sleep(30)
            return {"result": {"text": "ok"}}

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 5)
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=Manager(), tasks=tasks, scheduler=Scheduler(tasks))
        await runner.submit(run["id"])
        await tasks.start()
        await until_async(lambda: run_is(tasks, "running", run_id=run["id"]), 5, "the run never started")
        await asyncio.sleep(0.05)  # q0 is answered; the rest wait
        started = time.monotonic()
        await runner.cancel(run["id"])
        took = time.monotonic() - started
        await tasks.stop()
        return await runner.run(run["id"]), await answers(store, run["id"]), took

    run, items, took = asyncio.run(scenario())
    assert run["status"] == "cancelled" and took < 5
    assert items == [("q0", "ok")]


def test_a_model_that_answers_one_at_a_time_gets_the_run_one_at_a_time(own_db):
    """So a live request for it waits behind one of the run's requests, not a page of them."""
    from evals.runner import RunExecutor
    from models.manager import ModelManager

    waiting = []

    class OneAtATime(FakeModel):
        predict_delay = 0.005

        async def predict(self, request):
            waiting.append(manager.cache.entries["m:t"].inflight)
            return await super().predict(request)

    manager = ModelManager(device="cpu", batch_wait_s=0.005)

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 40)
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=manager, tasks=tasks, scheduler=Scheduler(tasks))
        return await run_to_the_end(runner, tasks, run["id"])

    with registered(OneAtATime, task="t", fallback=True):
        run = asyncio.run(scenario())
    assert run["status"] == "succeeded" and run["done"] == 40
    assert max(waiting) == 1


def test_a_run_the_service_has_no_room_for_stops_keeping_its_answers_and_is_tried_again(own_db):
    """No room for the model is the service's, not the example's: no error item that a resume would skip. The run
    is queued again for a retry, as a workflow's is (ON_BUSY), and goes on from what it answered."""
    from evals.runner import RunExecutor
    from models.cache import CapacityError
    from tasks.runner import ON_BUSY

    class Manager:
        width = ModelManager.width  # the real gate, over this fake's parallelism

        busy = True

        def parallelism(self, model_id, task):
            return 32

        async def run_inference(self, model_id, task, request):
            if self.busy and request["text"] == "q2":
                raise CapacityError("No room for another model (max_memory_gb) and every loaded model is busy")
            return {"result": {"text": "ok"}}

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 5)
        manager = Manager()
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=manager, tasks=tasks, scheduler=Scheduler(tasks))
        await runner.submit(run["id"])
        await tasks.start()

        async def waiting():
            task = await tasks.find("run", run["id"])
            return task if task["status"] == "queued" and task["retried"] == 1 else None

        task = await until_async(waiting, 10, "the run was never queued for its retry")
        await tasks.stop()
        kept = await answers(store, run["id"])
        # A resume brings its retry forward: the answers kept are skipped, the refused one is asked again. One asked
        # again before it starts (here nothing starts it: as when its kind is full) finds it on its way.
        manager.busy = False
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=manager, tasks=tasks, scheduler=Scheduler(tasks))
        await runner.resume(run["id"])
        await runner.resume(run["id"])
        await tasks.start()
        await until_async(lambda: run_is(tasks, "succeeded", run_id=run["id"]), 10, "the retry never succeeded")
        await tasks.stop()
        return task, kept, await runner.run(run["id"]), await answers(store, run["id"])

    task, kept, resumed, items = asyncio.run(scenario())
    assert task["retries"] == ON_BUSY["retries"] and "tried again by itself, or now by a resume" in task["error"]
    assert kept == [("q0", "ok"), ("q1", "ok"), ("q3", "ok"), ("q4", "ok")]
    assert resumed["status"] == "succeeded" and items == [(f"q{i}", "ok") for i in range(5)]


def test_a_run_a_busy_model_stops_at_every_page_ends_while_each_try_answers_one(own_db, monkeypatch):
    """A rate limit that lets a page through between refusals: each try answers a page and checkpoints it, which gives
    the run its retries back, so it gets to the end with more tries than ON_BUSY's retries."""
    from evals import runner as runner_module
    from evals.runner import RunExecutor
    from models.cache import CapacityError
    from tasks import store as tasks_store
    from tasks.runner import ON_BUSY

    monkeypatch.setattr(runner_module, "RUN_PAGE", 2)
    monkeypatch.setattr(tasks_store, "retry_delay", lambda row: 0.01)

    class Manager:
        width = ModelManager.width

        def __init__(self):
            self.asked = set()

        def parallelism(self, model_id, task):
            return 2

        async def run_inference(self, model_id, task, request):
            if request["text"] not in self.asked:  # each example refused the first time it is asked
                self.asked.add(request["text"])
                raise CapacityError("busy")
            return {"result": {"text": "ok"}}

    pages = ON_BUSY["retries"] + 1

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 2 * pages)
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=Manager(), tasks=tasks, scheduler=Scheduler(tasks))
        await runner.submit(run["id"])
        await tasks.start()
        await until_async(lambda: run_is(tasks, "succeeded", "failed", run_id=run["id"]), 10, "the run never ended")
        await tasks.stop()
        return await runner.run(run["id"]), await answers(store, run["id"])

    ended, items = asyncio.run(scenario())
    assert ended["status"] == "succeeded" and len(items) == 2 * pages


def test_a_run_of_an_empty_dataset_fails_and_is_not_tried_again(own_db):
    """As a run of an empty side does: a run that answered nothing measured nothing."""
    from evals.runner import RunExecutor

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 0)
        tasks = task_runner(own_db)
        ended = await run_to_the_end(RunExecutor(store, manager=None, tasks=tasks, scheduler=Scheduler(tasks)), tasks,
                                     run["id"])
        return ended, await tasks.find("run", run["id"])

    run, task = asyncio.run(scenario())
    assert run["status"] == "failed" and "holds no examples" in run["error"]
    assert task["retried"] == 0


def test_a_page_widens_once_an_answer_has_loaded_the_model(own_db):
    """The first example fails before the model loads (a bad input): the second loads it, and the rest go together."""
    from evals.runner import RunExecutor

    class Manager:
        width = ModelManager.width  # the real gate, over this fake's parallelism

        loaded = False
        running = most = 0

        def parallelism(self, model_id, task):
            return 8 if self.loaded else None

        async def run_inference(self, model_id, task, request):
            if request["text"] == "q0":
                raise ValueError("a bad input, refused before anything loads")
            self.loaded = True
            self.running += 1
            self.most = max(self.most, self.running)
            await asyncio.sleep(0.01)
            self.running -= 1
            return {"result": {"text": "ok"}}

    manager = Manager()

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 20)
        tasks = task_runner(own_db)
        ended = await run_to_the_end(RunExecutor(store, manager=manager, tasks=tasks, scheduler=Scheduler(tasks)), tasks, run["id"])
        return ended, await answers(store, run["id"])

    run, items = asyncio.run(scenario())
    assert run["status"] == "succeeded" and items[0] == ("q0", "error") and len(items) == 20 and run["failed"] == 1
    assert manager.most > 1


def test_resumes_at_once_queue_one_task_and_a_run_never_queued_resumes(own_db):
    """However many resumes come at once, the run has one task waiting or running, which a cancel reaches; and a run
    whose task was never made (the service stopped between the two) is cancelled, so it can be resumed."""
    from evals.runner import RunExecutor

    async def scenario():
        store = eval_store(own_db)
        first = await a_run(store)
        r1, r2 = first["id"], (await store.create_run(first["dataset_id"], {"model_id": "m", "task": "t"}))["id"]
        tasks = task_runner(own_db)
        runner = RunExecutor(store, manager=None, tasks=tasks, scheduler=Scheduler(tasks))
        never = (await runner.run(r2))["status"]
        await runner.submit(r1)
        await runner.cancel(r1)
        resumed = await asyncio.gather(*(runner.resume(r1) for _ in range(4)), return_exceptions=True)
        waiting = await tasks.list(10, kind="run", ref=r1, statuses=["queued"])
        await runner.cancel(r1)
        return never, resumed, waiting, (await runner.run(r1))["status"], await runner.resume(r2)

    never, resumed, waiting, after_cancel, again = asyncio.run(scenario())
    assert never == "cancelled" and again["status"] == "queued"
    assert sum(1 for r in resumed if isinstance(r, dict)) == 1 and len(waiting) == 1
    assert all("resumes" in str(r) for r in resumed if not isinstance(r, dict))
    assert after_cancel == "cancelled"


RUN = {"id": "r1", "done": 4, "total": 10}


def task(status, progress=None, error=None, state=None):
    return {"status": status, "started": 1.0, "finished": 2.0 if status in ("succeeded", "failed", "cancelled")
            else None, "error": error, "progress": progress, "state": state}


SHORT = {"judged": 2, "of": 4}


@pytest.mark.parametrize("run_task, judge, status, activity, judge_error, judge_stopped", [
    # Never queued (the service stopped between its row and its task): cancelled, so it resumes.
    (None, None, "cancelled", None, None, None),
    (task("queued"), None, "queued", {"kind": "queued", "done": 4, "total": 10}, None, None),
    (task("running"), None, "running", {"kind": "running", "done": 4, "total": 10}, None, None),
    (task("succeeded"), None, "succeeded", None, None, None),
    (task("failed", error="down"), None, "failed", None, None, None),
    (task("cancelled"), None, "cancelled", None, None, None),
    # Being judged, it has succeeded: every item it answered is judged, the judge's share done of them.
    (task("succeeded"), task("queued"), "succeeded", {"kind": "judging", "done": 0, "total": 4}, None, None),
    (task("succeeded"), task("running", progress=0.5), "succeeded", {"kind": "judging", "done": 2, "total": 4}, None, None),
    # Judged, or its judging stopped: nothing more will happen; a judging that failed says why.
    (task("succeeded"), task("succeeded", progress=1.0), "succeeded", None, None, None),
    (task("succeeded"), task("cancelled"), "succeeded", None, None, None),
    (task("succeeded"), task("failed", error="no judge"), "succeeded", None, "no judge", None),
    # A run queued or running says so, whatever its judge task (the run's own activity wins).
    (task("queued"), task("running", progress=0.5), "queued", {"kind": "queued", "done": 4, "total": 10}, None, None),
    (task("running"), task("queued"), "running", {"kind": "running", "done": 4, "total": 10}, None, None),
    # A run that failed, with a judging that failed: nothing more will happen; both say why.
    (task("failed", error="down"), task("failed", error="no judge"), "failed", None, "no judge", None),
    # A judging that stopped short says how far it got: one that failed in its error, one cancelled on its own.
    (task("succeeded"), task("failed", error="no judge", state=SHORT), "succeeded", None,
     "no judge (judged 2 of 4 items; the others keep their earlier scores)", None),
    (task("succeeded"), task("cancelled", state=SHORT), "succeeded", None, None,
     "judged 2 of 4 items; the others keep their earlier scores"),
    # A state of another shape says nothing.
    (task("succeeded"), task("cancelled", state={"started": True}), "succeeded", None, None, None),
    (task("succeeded"), task("failed", error="no judge", state=[1]), "succeeded", None, "no judge", None),
])
def test_what_a_run_is_comes_from_its_row_and_its_two_tasks(run_task, judge, status, activity, judge_error,
                                                            judge_stopped):
    from evals.runner import state

    run = state(RUN, run_task, judge)
    assert (run["status"], run["activity"], run["judge_error"], run["judge_stopped"]) == \
        (status, activity, judge_error, judge_stopped)
    assert run["error"] == (run_task or {}).get("error") and run["done"] == 4


def answering_executor(own_db):
    """A run executor over a store and a task queue of their own whose model answers every example "ok"."""
    from evals.runner import RunExecutor

    class Manager:
        width = ModelManager.width

        def parallelism(self, model_id, task):
            return 32

        async def run_inference(self, model_id, task, request):
            return {"result": {"text": "ok"}}

    store, tasks = eval_store(own_db), task_runner(own_db)
    runner = RunExecutor(store, manager=Manager(), tasks=tasks, scheduler=Scheduler(tasks))
    runner.local_client = lambda priority: None
    return store, tasks, runner


def test_a_resume_while_a_run_is_made_waits_and_queues_nothing(own_db):
    """A new run is its row, then its task: in between it reads as cancelled. A resume then waits for the run to be
    made, and finds it queued, so the new run has one task, not two."""
    from evals.runner import RunTemplate

    store, tasks, runner = answering_executor(own_db)

    class Watched(asyncio.Lock):
        """The runner's lock, saying when someone waits for it."""

        def __init__(self):
            super().__init__()
            self.waited = asyncio.Event()

        async def acquire(self):
            if self.locked():
                self.waited.set()
            return await super().acquire()

    async def scenario():
        dataset = (await a_run(store))["dataset_id"]
        runner._queueing = Watched()
        held, at_gap = asyncio.Event(), asyncio.Event()
        create_run = store.create_run

        async def held_create_run(*args, **kwargs):  # the run's row is made; its task is not yet
            run = await create_run(*args, **kwargs)
            at_gap.set()
            await held.wait()
            return run

        store.create_run = held_create_run
        creating = asyncio.create_task(runner.create(dataset, RunTemplate(model_id="m", task="t")))
        await at_gap.wait()
        new = (await store.runs(dataset))[0]["id"]
        resuming = asyncio.create_task(runner.resume(new))
        # Until the resume has either queued its task (as nothing held it back) or waits for the run to be made.
        waiting = asyncio.create_task(runner._queueing.waited.wait())
        await asyncio.wait({resuming, waiting}, return_when=asyncio.FIRST_COMPLETED)
        waiting.cancel()
        held.set()
        await creating
        resumed = await asyncio.gather(resuming, return_exceptions=True)
        return resumed[0], await tasks.list(10, kind="run", ref=new)

    resumed, queued = asyncio.run(scenario())
    assert len(queued) == 1
    assert "this one is queued" in str(resumed)


def test_a_run_made_as_its_dataset_is_deleted_leaves_no_task(own_db):
    """A run made after the dataset's delete has listed its runs goes with the dataset, and so does its task: none is
    left of a run that is gone, to fail later for want of it."""
    from evals.runner import RunTemplate

    store, tasks, runner = answering_executor(own_db)

    async def scenario():
        dataset = (await a_run(store))["dataset_id"]
        listed, made = asyncio.Event(), asyncio.Event()
        runs = store.runs

        async def held_runs(*args, **kwargs):
            store.runs = runs  # only the delete's first listing is held
            out = await runs(*args, **kwargs)
            listed.set()
            await made.wait()
            return out

        store.runs = held_runs
        deleting = asyncio.create_task(runner.delete_dataset(dataset))
        await listed.wait()
        run = await runner.create(dataset, RunTemplate(model_id="m", task="t"))
        made.set()
        await deleting
        return await tasks.list(10, kind="run", ref=run["id"])

    assert asyncio.run(scenario()) == []


def test_judges_asked_for_at_once_queue_one(own_db):
    """However many judges of a run are asked for at once, one is queued; the others are told it is being judged."""
    from evals.scoring import Judge

    store, tasks, runner = answering_executor(own_db)

    async def scenario():
        run = await a_run(store)
        assert (await run_to_the_end(runner, tasks, run["id"]))["status"] == "succeeded"
        await tasks.stop()
        asked = await asyncio.gather(*(runner.judge(run["id"], Judge(model="j")) for _ in range(4)),
                                     return_exceptions=True)
        return asked, await tasks.list(10, kind="judge", ref=run["id"])

    asked, judges = asyncio.run(scenario())
    assert len(judges) == 1 and sum(1 for a in asked if a is None) == 1
    assert all("being judged already" in str(a) for a in asked if a is not None)


def test_a_resume_racing_a_delete_leaves_no_task_of_the_run(own_db):
    """A resume that queues a task as the run is deleted does not leave that task behind, of a run that is gone."""
    store, tasks, runner = answering_executor(own_db)

    async def scenario():
        dataset = (await a_run(store))["dataset_id"]
        left = 0
        for _ in range(40):
            run = await store.create_run(dataset, {"model_id": "m", "task": "t"})
            await asyncio.gather(runner.resume(run["id"]), runner.delete(run["id"]), return_exceptions=True)
            left += len(await tasks.list(10, kind="run", ref=run["id"]))
        return left

    assert asyncio.run(scenario()) == 0


def test_a_run_whose_model_is_no_longer_allowed_stops(own_db):
    """A model taken out of ALLOWED_MODELS while the run goes refuses each request (Forbidden): that is the run's, as
    for a workflow, not an error of every example after it."""
    from core.errors import Forbidden
    from evals.runner import RunExecutor

    class Manager:
        width = ModelManager.width

        def parallelism(self, model_id, task):
            return 32

        async def run_inference(self, model_id, task, request):
            if request["text"] == "q2":
                raise Forbidden("model_id is not in ALLOWED_MODELS")
            return {"result": {"text": "ok"}}

    async def scenario():
        store = eval_store(own_db)
        run = await a_run(store, 5)
        tasks = task_runner(own_db)
        ended = await run_to_the_end(RunExecutor(store, manager=Manager(), tasks=tasks, scheduler=Scheduler(tasks)), tasks, run["id"])
        return ended, await answers(store, run["id"])

    run, items = asyncio.run(scenario())
    assert run["status"] == "failed" and "ALLOWED_MODELS" in run["error"]
    assert ("q2", "error") not in items


def test_runs_and_examples_page_with_a_cursor(client):
    """A page goes on where the last stopped, newest runs first, oldest examples first; a new run meanwhile does not
    make the next page repeat one."""
    d = client.post("/admin/datasets", json={"name": "paged"}).json()
    client.post(f"/admin/datasets/{d['id']}/examples", json={"examples": [{"input": {"text": f"e{i}"}} for i in range(3)]})
    first = client.get(f"/admin/datasets/{d['id']}/examples", params={"limit": 2}).json()
    rest = client.get(f"/admin/datasets/{d['id']}/examples", params={"limit": 2, "cursor": first["next"]}).json()
    assert [e["input"]["text"] for e in first["examples"] + rest["examples"]] == ["e0", "e1", "e2"] and "next" not in rest
    # A page goes on after the last one's place, so an example deleted meanwhile does not make it skip another.
    client.delete(f"/admin/datasets/{d['id']}/examples/{first['examples'][0]['id']}")
    rest = client.get(f"/admin/datasets/{d['id']}/examples", params={"limit": 2, "cursor": first["next"]}).json()
    assert [e["input"]["text"] for e in rest["examples"]] == ["e2"]
    # An offset, another list's cursor, is refused.
    assert client.get(f"/admin/datasets/{d['id']}/examples", params={"cursor": encode_cursor(2)}).status_code == 400
    made = [client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ev/model"}).json()["id"] for _ in range(3)]
    page = client.get("/admin/runs", params={"dataset_id": d["id"], "limit": 2}).json()
    assert [r["id"] for r in page["runs"]] == made[:0:-1]
    client.post("/admin/runs", json={"dataset_id": d["id"], "model_id": "ev/model"})
    older = client.get("/admin/runs", params={"dataset_id": d["id"], "limit": 2, "cursor": page["next"]}).json()
    assert [r["id"] for r in older["runs"]] == made[:1] and "_seq" not in older["runs"][0]
    assert client.delete(f"/admin/datasets/{d['id']}").status_code == 200
