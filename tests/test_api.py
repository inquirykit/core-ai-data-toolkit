import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from core.config import Config
from core.priorities import HIGH, LOW
from models.families.generic.transformers_model import TransformersModel
from models import hub, memory
from models.families.vision.fastvlm import FastVLMModel
from tests.fakes import FakeModel, swapped, write_repo

IMAGES = Path(os.environ["IMAGE_DIR"])


@pytest.fixture(scope="module")
def client():
    IMAGES.mkdir(exist_ok=True)
    (IMAGES / "ok.png").write_bytes(b"not really a png")
    with swapped(TransformersModel, FakeModel), swapped(FastVLMModel, FakeModel), TestClient(app_module.app) as c:
        yield c
    (IMAGES / "ok.png").unlink()


def test_health_says_it_answers_and_nothing_of_the_models(client, monkeypatch):
    client.post("/inference", json=generate())  # a model loaded
    monkeypatch.setattr(Config, "API_KEY", "client-key")
    assert client.get("/health").json() == {"status": "healthy", "device": app_module.app.state.manager.device}


def generate(text="hi", model_id="some/model", **params):
    return {"model_id": model_id, "task": "text-generation", "input": {"text": text, **params}}


def test_inference_roundtrip_and_cache(client):
    r = client.post("/inference", json=generate(max_length=5))
    assert r.status_code == 200, r.text
    assert r.json()["result"] == {"text": "echo: hi", "tool_calls": None, "prompt_tokens": None, "completion_tokens": None, "logprobs": None}
    assert r.json()["task"] == "text-generation"
    assert r.json()["model_used"] == "some/model:text-generation"
    assert FakeModel.last_request.max_length == 5
    assert FakeModel.last_request.temperature == 0.7, "unset fields get the contract's default"
    assert "some/model:text-generation" in client.get("/models/status").json()["cached_models"]


def _asgi_post(client, body, leaves_after=None):
    """POST /inference straight to the app, as a client that sends ``body`` and leaves ``leaves_after`` seconds after
    (None: stays for the answer): what was sent back, and how long the app took. A coroutine for client.portal."""
    import asyncio
    import json
    import time

    async def call():
        messages = [{"type": "http.request", "body": json.dumps(body).encode(), "more_body": False}]
        sent = []

        async def receive():
            if messages:
                return messages.pop()
            if leaves_after is None:
                await asyncio.Event().wait()
            await asyncio.sleep(leaves_after)
            return {"type": "http.disconnect"}

        async def send(message):
            sent.append(message)

        scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
                 "path": "/inference", "raw_path": b"/inference", "query_string": b"", "root_path": "",
                 "headers": [(b"content-type", b"application/json"), (b"host", b"test")],
                 "client": ("127.0.0.1", 1), "server": ("test", 80), "state": {}}
        started = time.perf_counter()
        await client.app(scope, receive, send)
        return sent, time.perf_counter() - started

    return call()


def test_a_client_that_leaves_stops_its_request_before_the_model_answers_it(client):
    """One request holds the model; a second waits behind it, and its client leaves. It stops at once, sends nothing,
    is logged as the client's, and the model never answers it."""
    import asyncio

    async def scenario():
        stays = asyncio.create_task(_asgi_post(client, generate("stays")))
        await asyncio.sleep(0.05)  # the model is busy with it
        left = await _asgi_post(client, generate("leaves"), leaves_after=0.05)
        return left, await stays

    statuses = []
    sinks = client.app.state.manager.sinks
    sinks.append(lambda event: statuses.append(event.status))
    FakeModel.predict_delay = 0.4
    try:
        (left_sent, took), (stayed_sent, _) = client.portal.call(scenario)
    finally:
        sinks.pop()
    assert left_sent == [] and took < 0.3
    assert stayed_sent[0]["status"] == 200
    assert statuses == ["client_error", "ok"]
    assert FakeModel.last_request.text == "stays", "the request that left never reached the model"


def test_a_load_goes_on_when_the_client_that_asked_for_it_leaves(client):
    """Only a wait for the model stops: a client that leaves during a cold load does not throw the load away, so one
    whose timeout is shorter than the load is answered on its next try, not loaded for again and again."""
    body = generate("hi", model_id="cold/leaving")
    FakeModel.load_delay = 0.4
    sent, took = client.portal.call(lambda: _asgi_post(client, body, leaves_after=0.1))
    assert sent == [] and took >= 0.4  # it waited for the load, then stopped before the model answered
    FakeModel.load_delay = 0.0
    again = client.post("/inference", json=body)
    assert again.status_code == 200 and again.json()["cold_start"] is False
    assert [what for what, model in FakeModel.log if model == "cold/leaving"] == ["load"]


def test_x_priority_says_how_urgent_a_request_is(client):
    seen = []
    sinks = client.app.state.manager.sinks
    sinks.append(lambda event: seen.append(event.context.priority))
    try:
        assert client.post("/inference", json=generate(), headers={"X-Priority": "Low"}).status_code == 200
        assert client.post("/inference", json=generate()).status_code == 200
    finally:
        sinks.pop()
    assert seen == [LOW, HIGH]
    r = client.post("/inference", json=generate(), headers={"X-Priority": "urgent"})
    assert r.status_code == 400 and r.json()["detail"] == "X-Priority must be high, normal or low"


@pytest.mark.parametrize("bad", [
    {"max_length": -1},
    {"max_length": 10 ** 6},
    {"temperature": 0},
    {"top_p": 1.5},
    {"text": ""},
    {"context": "not a text-generation field"},
])
def test_request_validation(client, bad):
    assert client.post("/inference", json=generate(model_id="m", **bad)).status_code == 422


@pytest.mark.parametrize("task, bad_input", [
    ("text-classification", {"text": "hi", "max_length": 10}),
    ("question-answering", {"question": "Who?"}),
    ("vision-language", {"text": "hi", "image": "../conftest.py"}),
    ("decision", {"state": "s", "questions": {}}),
])
def test_each_task_checks_its_own_input(client, task, bad_input):
    r = client.post("/inference", json={"model_id": "m", "task": task, "input": bad_input})
    assert r.status_code == 422, r.text


def test_tasks_lists_each_contract(client):
    listed = client.get("/tasks").json()["tasks"]
    assert set(listed) >= {"text-generation", "text-classification", "question-answering", "vision-language", "decision"}
    classification = listed["text-classification"]
    assert classification["input"]["required"] == ["text"]
    assert set(classification["output"]["required"]) == {"label", "confidence", "scores"}
    assert (classification["category"], classification["label"]) == ("text", "Classification")
    assert classification["variant_of"] is None and listed["zero-shot-classification"]["variant_of"] == "text-classification"
    assert (listed["zero-shot-classification"]["group"], listed["zero-shot-classification"]["group_label"]) == (
        "text-classification", "Classification")
    assert list(listed)[:2] == ["text-generation", "text-classification"]  # as models/contracts.py defines them


def test_tasks_list_the_limits_schemas_cannot_show(client):
    limits = client.get("/tasks").json()["limits"]
    assert limits["max_audio_bytes"] == Config.MAX_AUDIO_BYTES
    assert limits["max_media_bytes"] == Config.MAX_MEDIA_BYTES
    assert limits["max_input_chars"] == Config.MAX_INPUT_CHARS


def test_openapi_shows_each_task(client):
    schemas = client.get("/openapi.json").json()["components"]["schemas"]
    assert "QuestionAnsweringInferenceRequest" in schemas
    assert "QuestionAnsweringInferenceResponse" in schemas
    assert "TextClassificationBatchInferenceRequest" in schemas
    assert "TextClassificationBatchInferenceResponse" in schemas


def classify(*texts, model_id="org/classifier"):
    return {"model_id": model_id, "task": "text-classification", "inputs": [{"text": t} for t in texts]}


def test_batch_inference_answers_each_input_in_order(client):
    r = client.post("/inference/batch", json=classify("good", "bad", "fine"))
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["task"] == "text-classification"
    assert [res["label"] for res in body["results"]] == ["POSITIVE"] * 3
    assert len(body["trace_ids"]) == 3 and len(set(body["trace_ids"])) == 3
    assert body["model_used"] == "org/classifier:text-classification"


@pytest.mark.parametrize("body", [
    classify(),                                     # no inputs
    classify("ok", ""),                             # one bad input
    classify(*["t"] * (Config.MAX_BATCH_INPUTS + 1)),
    {"model_id": "m", "task": "text-classification", "input": {"text": "one"}},  # /inference's shape
])
def test_batch_inference_checks_its_inputs(client, body):
    r = client.post("/inference/batch", json=body)
    assert r.status_code == 422, r.text


def test_batch_inference_error_points_at_the_input(client):
    detail = client.post("/inference/batch", json=classify("ok", "")).json()["detail"]
    assert any(e["loc"][:3] == ["body", "text-classification", "inputs"] and e["loc"][3] == 1 for e in detail), detail


def test_image_path_is_confined_to_image_dir(client):
    vision = {"model_id": "apple/FastVLM-1.5B", "task": "vision-language"}
    for outside in ("../conftest.py", "/etc/passwd", "missing.png"):
        r = client.post("/inference", json={**vision, "input": {"text": "x", "image": outside}})
        assert r.status_code == 422, outside
    r = client.post("/inference", json={**vision, "input": {"text": "describe", "image": "ok.png", "max_length": 7}})
    assert r.status_code == 200, r.text
    assert FakeModel.last_request.image == str(IMAGES / "ok.png")
    assert FakeModel.last_request.max_length == 7
    assert r.json()["result"]["text"] == "echo: describe"


def test_errors_do_not_leak_details(client):
    class Failing(FakeModel):
        async def predict(self, *a, **k):
            raise RuntimeError("secret /path/to/weights")

    with swapped(FakeModel, Failing):
        r = client.post("/inference", json=generate(model_id="other"))
    assert r.status_code == 500
    assert "secret" not in r.text
    assert "RuntimeError" in r.text


def test_load_unload_with_slash_in_model_id_and_clear(client):
    r = client.post("/models/load", json={"model_id": "org/name", "task": "text-classification", "torch_dtype": "float16"})
    assert r.status_code == 200, r.text
    assert client.delete("/models/org/name/text-classification").status_code == 200
    assert client.delete("/models/org/name/text-classification").status_code == 404
    assert client.delete("/models/clear").status_code == 200
    assert client.get("/models/status").json()["cache_size"] == 0


def test_bad_dtype_rejected(client):
    r = client.post("/models/load", json={"model_id": "m", "task": "t", "torch_dtype": "int8"})
    assert r.status_code == 422


def test_api_key_required_when_configured(client, monkeypatch):
    monkeypatch.setattr(Config, "API_KEY", "s3cret")
    assert client.get("/models/status").status_code == 401
    assert client.get("/models/status", headers={"X-API-Key": "wrong"}).status_code == 401
    assert client.get("/models/status", headers={"X-API-Key": "s3cret"}).status_code == 200
    assert client.get("/models/status", headers={"Authorization": "Bearer s3cret"}).status_code == 200
    assert client.post("/inference", json=generate(model_id="m")).status_code == 401
    # Container health checks run without credentials.
    assert client.get("/health").status_code == 200


def test_allowed_models_enforced(client, monkeypatch):
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["ok/model"])
    assert client.post("/inference", json=generate(model_id="evil/model")).status_code == 403
    assert client.post("/inference", json=generate(model_id="ok/model")).status_code == 200
    assert client.post("/models/load", json={"model_id": "evil/model", "task": "t"}).status_code == 403


def test_qa_question_and_context_reach_the_model(client):
    r = client.post("/inference", json={
        "model_id": "qa/model", "task": "question-answering",
        "input": {"question": "What is the capital?", "context": "Paris is the capital."},
    })
    assert r.status_code == 200, r.text
    assert FakeModel.last_request.context == "Paris is the capital."
    assert r.json()["result"]["answer"] == "Paris"


def test_a_result_that_breaks_the_contract_is_a_server_error(client):
    class Sloppy(FakeModel):
        async def predict(self, request):
            return {"label": "POSITIVE"}  # no confidence or scores

    with swapped(FakeModel, Sloppy):
        r = client.post("/inference", json={"model_id": "sloppy", "task": "text-classification", "input": {"text": "x"}})
    assert r.status_code == 500
    assert "ContractViolation" in r.text


def test_wrong_task_for_a_claimed_model_is_a_client_error(client):
    assert client.post("/inference", json=generate(model_id="vega-0.8b")).status_code == 400
    r = client.post("/inference", json={"model_id": "any/model", "task": "no-such-task", "input": "hi"})
    assert r.status_code == 400
    cached = client.get("/models/status").json()["cached_models"]
    assert not any(key.startswith(("vega-0.8b:", "any/model:")) for key in cached)


def test_model_types_describe_the_registry(client):
    types = client.get("/models/types").json()["model_types"]
    vega = next(t for t in types if t["class"].endswith("VegaDecisionModel"))
    assert vega["task"] == "decision" and "vega-4b" in vega["ids"]


def by_task(catalog):
    return {t["task"]: t for t in catalog["tasks"]}


def test_catalog_lists_each_task_with_cards_and_status(client):
    tasks = by_task(client.get("/models/catalog").json())
    generation = tasks["text-generation"]
    assert generation["any_id"] and generation["description"]
    qwen = next(m for m in generation["models"] if m["id"] == "Qwen/Qwen2.5-0.5B-Instruct")
    assert "chat" in qwen["tags"] and qwen["description"]
    assert qwen["served_by"] == "FakeModel" and qwen["kind"] == "in-process"
    assert "*/vega-*" in tasks["decision"]["patterns"] and not tasks["decision"]["any_id"]
    # Each task's tab and label; rerank is a text task, not Other.
    assert (tasks["rerank"]["category"], tasks["rerank"]["label"]) == ("text", "Rerank")
    # A variant shares its task's tab and its entry in the task switch.
    zero_shot = tasks["zero-shot-classification"]
    assert (zero_shot["category"], zero_shot["group"], zero_shot["group_label"]) == ("text", "text-classification", "Classification")
    assert tasks["text-classification"]["group"] == "text-classification"
    assert tasks["text-generation"]["category"] == "chat" and tasks["vision-language"]["category"] == "vision"
    assert list(tasks)[:2] == ["text-generation", "text-classification"]

    # A model loaded by ID shows up loaded, under its task, though nobody lists it.
    assert client.post("/models/load", json={"model_id": "loaded/one", "task": "text-generation"}).status_code == 200
    models = {m["id"]: m for m in by_task(client.get("/models/catalog").json())["text-generation"]["models"]}
    assert models["loaded/one"]["status"] == "loaded" and models["loaded/one"]["generic"]
    assert models["Qwen/Qwen2.5-0.5B-Instruct"]["status"] == "unloaded"
    client.delete("/models/loaded/one/text-generation")


def test_catalog_follows_allowed_models(client, monkeypatch):
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["gpt2", "my/model"])
    tasks = by_task(client.get("/models/catalog").json())
    assert [m["id"] for m in tasks["text-generation"]["models"]] == ["gpt2", "my/model"]
    assert not tasks["text-generation"]["any_id"] and tasks["text-generation"]["patterns"] == []
    assert tasks["embedding"]["models"] == []


def test_estimate_plans_a_load_without_loading(client, monkeypatch):
    monkeypatch.setattr(FakeModel, "size_bytes", 2 * 1024 ** 3)
    r = client.get("/models/estimate", params={"model_id": "plan/me", "task": "text-generation"})
    assert r.status_code == 200, r.text
    plan = r.json()
    assert plan["estimate_gb"] == 2 and plan["outcome"] in ("fits", "evicts")
    assert "plan/me:text-generation" not in client.get("/models/status").json()["cached_models"]
    params = {"model_id": "vega-0.8b", "task": "text-generation"}
    assert client.get("/models/estimate", params=params).status_code == 400
    params = {"model_id": "x", "task": "text-generation", "torch_dtype": "int3"}
    assert client.get("/models/estimate", params=params).status_code == 422
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["gpt2"])
    assert client.get("/models/estimate", params={"model_id": "evil/model", "task": "t"}).status_code == 403


def test_downloaded_weights_can_be_deleted(client, monkeypatch, tmp_path):
    monkeypatch.setattr(hub, "cache_dir", lambda: tmp_path)
    write_repo(tmp_path, "disk/model", {"config.json": 10, "model.safetensors": 1000})
    params = {"model_id": "disk/model", "task": "text-generation"}
    # The catalog says which weights are the Hub cache's, which the pages offer to delete.
    manager, on_disk = client.app.state.manager, memory.cached_weights(tmp_path)
    assert manager._catalog_model("disk/model", "text-generation", None, on_disk)["in_hub_cache"] is True
    assert manager._catalog_model(str(tmp_path), "text-generation", None, on_disk)["in_hub_cache"] is False
    # Not while a model reads them.
    assert client.post("/models/load", json=params).status_code == 200
    assert client.delete("/models/weights", params=params).status_code == 409
    client.delete("/models/disk/model/text-generation")
    r = client.delete("/models/weights", params=params)
    assert r.status_code == 200, r.text
    assert not (tmp_path / "models--disk--model").exists()
    assert client.delete("/models/weights", params=params).status_code == 404
    # A folder of its own is not the Hub cache's to delete.
    folder = tmp_path / "trained"
    folder.mkdir()
    assert client.delete("/models/weights", params={"model_id": str(folder), "task": "text-generation"}).status_code == 400
    assert folder.exists()


def test_no_model_loads_weights_while_they_are_deleted(client, monkeypatch, tmp_path):
    import asyncio
    import threading

    from core.errors import Conflict
    from tests.waits import until_async

    manager, gate = client.app.state.manager, threading.Event()

    def slow_delete(source):
        gate.wait(10)  # the files going, on their thread
        return 10

    monkeypatch.setattr(hub, "delete_repo", slow_delete)

    async def scenario():
        deleting = asyncio.create_task(manager.delete_weights("disk/model", "text-generation"))
        await until_async(lambda: manager._deleting, 5, "the delete never started")
        with pytest.raises(Conflict, match="being deleted"):
            await manager.load_model("disk/model", "text-generation")
        with pytest.raises(Conflict, match="already"):
            await manager.delete_weights("disk/model", "text-generation")
        gate.set()
        return await deleting

    assert client.portal.call(scenario) == 10
    assert not manager._deleting
    # A repo folder that links to another disk is deleted there, not followed from here.
    monkeypatch.undo()
    monkeypatch.setattr(hub, "cache_dir", lambda: tmp_path / "cache")
    write_repo(tmp_path / "elsewhere", "link/model", {"model.safetensors": 10})
    (tmp_path / "cache").mkdir()
    (tmp_path / "cache" / "models--link--model").symlink_to(tmp_path / "elsewhere" / "models--link--model")
    r = client.delete("/models/weights", params={"model_id": "link/model", "task": "text-generation"})
    assert r.status_code == 400 and (tmp_path / "elsewhere" / "models--link--model").exists()
    assert client.delete("/models/weights", params={"model_id": "~nobody-here/x", "task": "text-generation"}).status_code == 404


def test_models_can_be_pinned(client):
    r = client.post("/models/load", json={"model_id": "pin/me", "task": "text-generation", "pin": True})
    assert r.status_code == 200, r.text
    details = client.get("/models/status").json()["model_details"]["pin/me:text-generation"]
    assert details["pinned"] is True and details["queued"] == 0

    assert client.put("/models/pin/me/text-generation/pin", json={"pinned": False}).status_code == 200
    assert client.get("/models/status").json()["model_details"]["pin/me:text-generation"]["pinned"] is False
    assert client.put("/models/not/loaded/text-generation/pin", json={"pinned": True}).status_code == 404
    assert client.delete("/models/pin/me/text-generation").status_code == 200


def test_every_store_with_a_retention_is_pruned_and_every_writer_closed():
    """A store that records per request or per event has a prune() (its retention), which lifespan runs hourly, and one
    that records in the background (QueuedStore) a writer, which lifespan closes before the database at shutdown: a
    store missing from api/app.py's lists would grow for good, or lose its queue."""
    import inspect

    from db.engine import QueuedStore

    state = app_module.app.state
    services = [s for s in vars(state)["_state"].values() if not isinstance(s, (list, dict, str))]
    reached = {id(o): o for s in services for o in (s, *getattr(s, "__dict__", {}).values())}.values()

    def prunes(o):
        prune = getattr(type(o), "prune", None)
        return callable(prune) and len(inspect.signature(prune).parameters) == 1  # self alone: its own retention

    assert [type(o).__name__ for o in reached if prunes(o) and not any(o is p for p in state.pruned)] == []
    assert [type(o).__name__ for o in reached if isinstance(o, QueuedStore)
            and not any(o is w for w in state.writers)] == []
    assert len(state.pruned) >= 4 and len(state.writers) >= 2


def test_a_request_sent_in_process_leaves_its_callers_context_as_it_was():
    """The judge asks the service's own /v1 through httpx's ASGITransport, which runs the app in the caller's task: the
    request's context (its tags, priority, source) is the request's, and the caller's comes back after it."""
    import asyncio

    import httpx

    from models.events import RequestContext, request_context

    async def scenario():
        mine = RequestContext(skip=True, source="eval")
        request_context.set(mine)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app_module.app), base_url="http://toolkit",
                                     headers={"X-Trace-Tag": "judge"}) as client:
            assert (await client.get("/health")).status_code == 200
        return mine, request_context.get()

    mine, after = asyncio.run(scenario())
    assert after is mine


def test_every_response_name_is_the_one_its_module_has():
    """api/responses/__init__.py takes every module's names, so two modules holding one name would hide one of them
    (the later wins): a model, a Literal a route validates with, or a module named like a submodule. The routes and the
    schema would then use the wrong one."""
    import importlib
    import pkgutil

    from api import responses

    hidden = []
    for info in pkgutil.iter_modules(responses.__path__):
        module = importlib.import_module(f"{responses.__name__}.{info.name}")
        if getattr(responses, info.name) is not module:
            hidden.append(f"api/responses/{info.name}.py itself")
        for name, value in vars(module).items():
            if not name.startswith("_") and getattr(responses, name) is not value:
                hidden.append(f"api/responses/{info.name}.py: {name}")
    assert hidden == [], "response names another module's hides:\n" + "\n".join(hidden)
