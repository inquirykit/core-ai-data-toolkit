import asyncio
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from core.errors import Forbidden, Refused, Unavailable
from models import contracts, memory, registry, servers
from models.manager import LoadFailed, ModelManager
from models.servers import ServerModel, processes
from models.servers.entries import Provider, ServerStore, parse_entry, parse_layer
from tests.fakes import FakeModel, registered
from tests.waits import until_async
from core.config import Config
from models import hub
from models.servers import registry as server_registry
from models.servers.entries import Engine
from models.servers.entries import parse_engine
import json

FAKE = str(Path(__file__).resolve().parent / "fake_model_server.py")
CMD = (sys.executable, FAKE, "--port", "{port}")


@pytest.fixture(autouse=True)
def clean_registry():
    with registry.restored(), servers.restored():
        yield


def parse_specs(data):
    """The models of ``data``; ValueError on the first entry that is not valid."""
    layer = parse_layer(data)
    if layer.problems:
        raise ValueError(next(iter(layer.problems.values())))
    return layer.models


def serve(**specs):
    """Serve each model ID by its entry, the fake server started here unless it names a provider, url or hub."""
    def entry(kw):
        elsewhere = any(key in kw for key in ("provider", "url", "hub"))
        return {"task": "text-generation", **({} if elsewhere else STARTED), **kw}

    servers.register_specs({model_id: parse_entry(model_id, entry(kw)) for model_id, kw in specs.items()})


def chat(text, **kw):
    return {"text": text, "messages": [{"role": "user", "content": text}], "max_length": 8, **kw}


def start_fake(*args, port=None):
    """The fake server as one that runs elsewhere (Ollama, say): its port and process, once it answers."""
    port = port or processes._free_port()
    proc = subprocess.Popen([sys.executable, FAKE, "--port", str(port), *args])
    for _ in range(100):
        try:
            httpx.get(f"http://127.0.0.1:{port}/v1/models", timeout=1)
            break
        except httpx.HTTPError:
            time.sleep(0.05)
    return port, proc


def provider(name, port, **kw):
    servers.register_specs({}, {name: Provider(url=f"http://127.0.0.1:{port}", **kw)})


def urls_answer(monkeypatch):
    """Fake probes: every url backend answers and lists its model, so nothing need run there to resolve an entry."""
    async def answers(backend, name, probe):
        probe.state, probe.detail = "ok", f"answers and lists {name}"
        return probe

    monkeypatch.setattr(servers.model, "_probe_url", answers)


STARTED = {"cmd": list(CMD), "startup_timeout": 20}
# The label a cmd backend of the fake server gets: its program's name.
PYTHON = Path(sys.executable).name


def run(scenario):
    async def wrapped():
        try:
            return await scenario()
        finally:
            await servers.stop_all()
    return asyncio.run(wrapped())


def test_specs_are_validated():
    specs = parse_specs({"models": {
        "a": {"task": "vision-language", "cmd": "mlx_vlm.server --port {port}", "memory_gb": 3},
        "b": {"task": "text-generation", "url": "http://gpu:8000"},
    }})
    a, b = specs["a"], specs["b"]
    assert a.cmd == ("mlx_vlm.server", "--port", "{port}") and a.kind == "cmd" and a.memory_gb == 3
    assert b.kind == "url" and b.url == "http://gpu:8000"
    for bad in (
        {"task": "text-classification", "url": "http://x"},
        {"task": "text-generation"},
        {"task": "text-generation", "cmd": "x", "url": "http://x"},
        {"task": "text-generation", "url": "http://x", "colour": "red"},
        {"task": "text-generation", "url": "http://x", "on_evict": "pause"},
    ):
        with pytest.raises(ValueError):
            parse_specs({"models": {"m": bad}})


def test_server_starts_on_demand_answers_streams_and_stops():
    serve(**{"local/chat": {"upstream_model": "org/weights", "memory_gb": 2}})

    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=10)
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        assert out["cold_start"] is True
        assert out["result"].text == "echo: hi (model=org/weights, max_tokens=8)"

        pieces = []
        out = await mgr.run_inference("local/chat", "text-generation", chat("again"), on_text=pieces.append)
        assert out["cold_start"] is False
        assert "".join(pieces) == out["result"].text == "echo: again (model=org/weights, max_tokens=8) "

        status = mgr.get_cache_status()
        assert status["memory_used_gb"] == pytest.approx(2)
        assert status["model_details"]["local/chat:text-generation"]["kind"] == "server"

        process = mgr.cache.entries["local/chat:text-generation"].model.process
        await mgr.unload_model("local/chat", "text-generation")
        assert process.returncode is not None

    run(scenario)


def test_server_refusal_is_a_client_error():
    # The request's own: the model stays loaded for the next.
    serve(**{"local/chat": {}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        with pytest.raises(ValueError, match="answered 400"):
            await mgr.run_inference("local/chat", "text-generation", chat("bad"))
        assert (await mgr.run_inference("local/chat", "text-generation", chat("hi")))["cold_start"] is False

    run(scenario)


def test_crashed_server_is_dropped_and_restarted():
    serve(**{"local/chat": {}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        first = mgr.cache.entries["local/chat:text-generation"].model.process.pid
        with pytest.raises(httpx.HTTPError):
            await mgr.run_inference("local/chat", "text-generation", chat("crash"))
        # Dropped as it ended, though its exit is seen a moment after the request broke off.
        await until_async(lambda: mgr.get_cache_status()["cache_size"] == 0, 2.5, "the dead server is still cached")
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        assert out["cold_start"] is True
        assert mgr.cache.entries["local/chat:text-generation"].model.process.pid != first

    run(scenario)


def test_server_that_fails_to_start_is_reported():
    serve(**{"local/broken": {"cmd": (*CMD, "--fail")}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        with pytest.raises(LoadFailed) as failed:
            await mgr.run_inference("local/broken", "text-generation", chat("hi"))
        assert "exited with code 7" in str(failed.value.__cause__)
        assert mgr.get_cache_status()["cache_size"] == 0
        # Nothing is remembered of it: the next request tries it again.
        with pytest.raises(LoadFailed) as failed:
            await mgr.run_inference("local/broken", "text-generation", chat("hi"))
        assert "exited with code 7" in str(failed.value.__cause__)

    run(scenario)


def test_sleep_mode_keeps_the_process_and_wakes_it():
    serve(**{"local/sleepy": {"on_evict": "sleep", "memory_gb": 1}, "local/other": {"memory_gb": 1}})

    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=1)
        await mgr.run_inference("local/sleepy", "text-generation", chat("hi"))
        process = mgr.cache.entries["local/sleepy:text-generation"].model.process
        # Loading another model evicts it: it sleeps instead of exiting.
        await mgr.run_inference("local/other", "text-generation", chat("hi"))
        assert process.returncode is None and "local/sleepy" in processes._sleeping
        out = await mgr.run_inference("local/sleepy", "text-generation", chat("back"))
        assert out["result"].text.startswith("echo: back")
        assert mgr.cache.entries["local/sleepy:text-generation"].model.process is process
        await servers.stop_all()
        assert process.returncode is not None

    run(scenario)


def test_an_edit_to_a_loaded_sleep_mode_entry_stops_its_server():
    """Its server runs the old entry's command, so the unload that the edit brings stops it rather than put it to
    sleep for the new entry to wake."""
    serve(**{"local/sleepy": {"on_evict": "sleep"}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        await mgr.run_inference("local/sleepy", "text-generation", chat("hi"))
        process = mgr.cache.entries["local/sleepy:text-generation"].model.process
        # Edited as /admin does: saved, then the files read again.
        store.save_model("local/sleepy", parse_entry("local/sleepy", {
            "task": "text-generation", **STARTED, "on_evict": "sleep", "upstream_model": "edited"}))
        await servers.reload(mgr.cache)
        assert process.returncode is not None and "local/sleepy" not in processes._sleeping
        out = await mgr.run_inference("local/sleepy", "text-generation", chat("again"))
        assert "model=edited" in out["result"].text
        assert mgr.cache.entries["local/sleepy:text-generation"].model.process is not process


    store = ServerStore(Config.MODEL_SERVERS_FILE, Config.MODEL_SERVERS_SAVED_FILE, allow_commands=True)
    try:
        run(scenario)
    finally:
        Path(Config.MODEL_SERVERS_SAVED_FILE).unlink(missing_ok=True)


def test_a_sleeping_server_whose_wake_is_cancelled_is_stopped(monkeypatch):
    serve(**{"local/sleepy": {"on_evict": "sleep", "memory_gb": 1}, "local/other": {"memory_gb": 1}})

    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=1)
        await mgr.run_inference("local/sleepy", "text-generation", chat("hi"))
        process = mgr.cache.entries["local/sleepy:text-generation"].model.process
        await mgr.run_inference("local/other", "text-generation", chat("hi"))
        assert "local/sleepy" in processes._sleeping
        post = httpx.AsyncClient.post

        async def slow_wake(self, url, *args, **kwargs):
            if url == "/wake_up":
                await asyncio.sleep(30)
            return await post(self, url, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "post", slow_wake)
        waking = asyncio.create_task(mgr.run_inference("local/sleepy", "text-generation", chat("back")))
        await until_async(lambda: "local/sleepy" not in processes._sleeping, what="the wake to start")
        await asyncio.sleep(0.2)
        waking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waking
        # Out of _sleeping and woken for nobody: stopped, not left running for the next load to start another beside.
        assert process.returncode is not None and process.pid not in processes._processes
        await servers.stop_all()

    run(scenario)


def test_url_server_is_used_but_never_stopped():
    port, proc = start_fake()
    try:
        servers.register_specs({"remote/chat": parse_entry(
            "remote/chat", {"task": "vision-language", "url": f"http://127.0.0.1:{port}"})})

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("remote/chat", "vision-language", {
                "text": "x",
                "messages": [{"role": "user", "content": [
                    {"type": "text", "text": "what?"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
                ]}],
            })
            assert out["result"].text.startswith("echo: what? [image_url]")
            status = mgr.get_cache_status()
            # Answered elsewhere, by the server at its URL.
            assert status["memory_used_gb"] == 0
            assert status["model_details"]["remote/chat:vision-language"]["upstream"] == f"127.0.0.1:{port}"
            await mgr.clear_all_models()

        run(scenario)
        assert proc.poll() is None
    finally:
        proc.kill()


def test_a_url_s_user_and_password_go_with_its_requests_and_are_never_shown(caplog):
    import api.app  # noqa: F401 (the service's logging: httpx's request lines name the URL whole)

    caplog.set_level("INFO")
    port, proc = start_fake("--basic", "svc:s3cret")  # 401 to a request without them
    try:
        servers.register_specs({
            "remote/chat": parse_entry("remote/chat", {"task": "text-generation", "url": f"http://svc:s3cret@127.0.0.1:{port}"}),
            "remote/gone": parse_entry("remote/gone", {"task": "text-generation", "url": "http://svc:s3cret@127.0.0.1:9"}),
        })

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("remote/chat", "text-generation", chat("hi"))
            # Shown without them: in the answer, the model's details, a probe that failed and its 503.
            assert out["backend"] == f"http://127.0.0.1:{port}: remote/chat"
            details = mgr.get_cache_status()["model_details"]["remote/chat:text-generation"]
            assert details["upstream"] == f"127.0.0.1:{port}" and "s3cret" not in str(details)
            found = await servers.probe(servers.specs()["remote/gone"])
            assert found.label == "http://127.0.0.1:9" and "s3cret" not in found.detail
            with pytest.raises(Exception) as refused:
                await mgr.run_inference("remote/gone", "text-generation", chat("hi"))
            assert "s3cret" not in str(refused.value)
            await mgr.clear_all_models()

        run(scenario)
        assert "s3cret" not in caplog.text
    finally:
        proc.kill()


def test_configured_servers_are_allowed_and_listed(monkeypatch):
    from api import deps

    serve(**{"local/chat": {}})
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["gpt2"])
    deps.check_model_allowed("local/chat")
    with pytest.raises(Exception):
        deps.check_model_allowed("other/model")
    assert registry.resolve("local/chat", "text-generation") is ServerModel
    assert "local/chat" in registry.catalog()["text-generation"]


def test_estimate_falls_back_to_the_weights(monkeypatch):
    monkeypatch.setattr(memory, "estimate_bytes", lambda model_id, *a: 123 if model_id == "org/weights" else None)
    serve(**{"local/chat": {"upstream_model": "org/weights"}})
    assert asyncio.run(ServerModel.resolve("local/chat", "text-generation", "cpu", {})).estimate == 123


def test_a_started_server_is_sized_by_the_weight_files_its_command_names(monkeypatch, tmp_path):
    monkeypatch.setattr(memory, "estimate_bytes", lambda *a: pytest.fail("the files tell; the Hub is not asked"))
    (tmp_path / "m.gguf").write_bytes(b"\0" * 1000)
    (tmp_path / "proj.gguf").write_bytes(b"\0" * 500)
    (tmp_path / "mlx").mkdir()
    (tmp_path / "mlx" / "model.safetensors").write_bytes(b"\0" * 250)
    (tmp_path / "notes.txt").write_bytes(b"\0" * 9999)
    cmd = [*CMD, "--model", str(tmp_path / "m.gguf"), f"--mmproj={tmp_path / 'proj.gguf'}", str(tmp_path / "mlx"),
           "--log", str(tmp_path / "notes.txt")]
    serve(**{"local/gguf": {"cmd": cmd}})
    estimate = asyncio.run(ServerModel.resolve("local/gguf", "text-generation", "cpu", {})).estimate
    assert estimate == int(1750 * memory.OVERHEAD)


def test_streamed_image_chat_through_the_api():
    from fastapi.testclient import TestClient

    from api import app as app_module

    serve(**{"local/vlm": {"task": "vision-language"}})
    with TestClient(app_module.app) as client:
        r = client.post("/v1/chat/completions", json={
            "model": "local/vlm",
            "stream": True,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "what?"},
                {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}},
            ]}],
        })
        assert r.status_code == 200, r.text
        chunks = [json.loads(line[6:]) for line in r.text.splitlines() if line.startswith("data: {")]
        text = "".join(c["choices"][0]["delta"].get("content", "") for c in chunks)
        assert text.startswith("echo: what? [image_url]")
        assert chunks[-1]["toolkit"]["cold_start"] is True
    # Leaving the client shuts the app down, which stops the server.
    assert processes._processes == {}


def test_embeddings_and_transcriptions_go_to_their_server():
    serve(**{"local/embed": {"task": "embedding"}, "local/stt": {"task": "speech-to-text", "upstream_model": "whisper-1"}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        out = await mgr.run_inference("local/embed", "embedding", {"texts": ["a", "bcd"]})
        # Put back in input order, whatever order the server answered in.
        assert out["result"].embeddings == [[1.0, 1.0], [3.0, 1.0]]
        assert out["result"].tokens == 3
        import base64
        out = await mgr.run_inference("local/stt", "speech-to-text", {
            "audio": base64.b64encode(b"RIFF1234").decode(), "filename": "a.wav", "language": "de",
        })
        assert out["result"].text == "8 bytes of a.wav for whisper-1"
        assert out["result"].language == "de"
        assert out["result"].segments is None
        # With timestamps, the server's verbose_json gives the segments and the length.
        out = await mgr.run_inference("local/stt", "speech-to-text", {
            "audio": base64.b64encode(b"RIFF1234").decode(), "filename": "a.wav", "timestamps": True,
        })
        assert (out["result"].duration, out["result"].language) == (1.5, "en")
        assert [s.model_dump() for s in out["result"].segments] == [
            {"start": 0.0, "end": 1.5, "text": "8 bytes of a.wav for whisper-1"}]

    run(scenario)


def test_toml_description_and_tags_reach_the_catalog():
    specs = parse_specs({"models": {
        "local/chat": {"task": "text-generation", "url": "http://x", "description": "Remote chat", "tags": ["chat"]},
    }})
    servers.register_specs(specs)
    assert registry.cards()["text-generation"]["local/chat"] == registry.ModelCard("local/chat", "Remote chat", ("chat",))
    # A server that runs elsewhere loads no files here; a managed one loads its upstream model's.
    assert ServerModel.weights_source("local/chat") is None
    serve(**{"mlx/chat": {"upstream_model": "org/weights"}})
    assert ServerModel.weights_source("mlx/chat") == "org/weights"


def test_tools_and_json_mode_go_to_the_server():
    serve(**{"local/chat": {}})
    tools = [{"type": "function", "function": {"name": "lookup", "parameters": {"type": "object"}}}]

    async def scenario():
        mgr = ModelManager(device="cpu")
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi", tools=tools, tool_choice="required"))
        [call] = out["result"].tool_calls
        assert (call.id, call.function.name, call.function.arguments) == ("call_fake", "lookup", '{"q": "hi"}')

        # Streamed: the call arrives in fragments and is put back together.
        pieces = []
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi", tools=tools), on_text=pieces.append)
        assert pieces == [] and out["result"].tool_calls[0].function.arguments == '{"q": "hi"}'

        out = await mgr.run_inference("local/chat", "text-generation", chat("hi", json_schema={"type": "object"}))
        assert out["result"].text == '{"echo": "hi", "format": "json_schema"}'
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi", json_schema={}))
        assert out["result"].text == '{"echo": "hi", "format": "json_object"}'

    run(scenario)


def test_images_are_made_by_their_server_as_data_urls():
    serve(**{"local/draw": {"task": "image-generation"}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        out = await mgr.run_inference("local/draw", "image-generation", {"text": "dunes", "count": 2})
        assert out["result"].images == ["data:image/png;base64,iVBORw0KGgo=", "data:image/jpeg;base64,/9j/4AAQSkY="]

    run(scenario)


def test_rerank_goes_to_its_server():
    serve(**{"local/rerank": {"task": "rerank"}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        out = await mgr.run_inference("local/rerank", "rerank", {"query": "q", "documents": ["a", "ccc", "bb"]})
        # Sorted best first, whatever order the server answered in.
        assert [(r.index, r.score) for r in out["result"].results] == [(1, 3.0), (2, 2.0), (0, 1.0)]
        assert out["result"].tokens == 5
        # A batch goes to the server one request at a time.
        out = await mgr.run_batch("local/rerank", "rerank", [{"query": "q", "documents": ["a", "bb"]}] * 2)
        assert [[r.index for r in result.results] for result in out["results"]] == [[1, 0], [1, 0]]

    run(scenario)


def test_server_reports_token_counts():
    serve(**{"local/chat": {}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        assert out["result"].prompt_tokens == 3
        assert out["result"].completion_tokens == len(out["result"].text.split(" "))

        pieces = []
        out = await mgr.run_inference("local/chat", "text-generation", chat("again"), on_text=pieces.append)
        # The counts come in the closing chunk the server sends when asked for usage.
        assert out["result"].prompt_tokens == 3 and out["result"].completion_tokens == len(pieces)

    run(scenario)


def test_server_completions_score_tokens_with_logprobs_and_echo():
    serve(**{"local/chat": {}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        # lm-evaluation-harness's shape: token IDs, echo, no new tokens.
        out = await mgr.run_inference("local/chat", "text-generation", {"tokens": [1, 2, 3], "echo": True, "logprobs": 1, "max_length": 0})
        result = out["result"]
        assert result.text == "", "the contract's text is the new text only"
        assert result.prompt_tokens == 3 and result.completion_tokens == 0
        assert result.logprobs.tokens == ["t1", " t2", " t3"]
        assert result.logprobs.token_logprobs[0] is None and result.logprobs.top_logprobs[1]["other"] == -2.0

        out = await mgr.run_inference("local/chat", "text-generation", {"text": "hi there", "echo": True, "logprobs": 0, "max_length": 2})
        assert out["result"].text == " echo: hi"
        assert out["result"].logprobs.tokens == ["hi", " there", " echo:", " hi"]

        out = await mgr.run_inference("local/chat", "text-generation", {"text": "hi there", "logprobs": 0, "max_length": 2})
        assert out["result"].text == " echo: hi" and out["result"].logprobs.tokens == [" echo:", " hi"]

    run(scenario)


# ---------------------------------------------------------- where it runs
def test_the_example_file_is_valid():
    import tomllib

    from models.servers.entries import parse_layer

    example = Path(__file__).resolve().parent.parent / "model_servers.example.toml"
    layer = parse_layer(tomllib.loads(example.read_text()))
    assert layer.problems == {} and set(layer.providers) == {"ollama", "lmstudio"}
    assert layer.models["qwen3.5-4b"].label() == "ollama"
    assert set(layer.engines) == {"llama.cpp", "mlx-lm", "mlx-vlm", "vllm"}


def test_an_entry_has_one_backend_and_its_keys_are_checked():
    entry = parse_entry("m", {"task": "text-generation", "url": "http://x:1/", "upstream_model": "u"})
    assert entry.url == "http://x:1" and entry.kind == "url"
    for bad, message in (
        ({"task": "text-generation", "backends": [{"url": "http://y"}]}, "unknown keys"),
        ({"task": "text-generation", "url": "http://x", "hub": "org/m"}, "not url and hub"),
        ({"task": "text-generation", "hub": "org/m", "on_evict": "sleep"}, "for cmd and engine backends"),
        ({"task": "text-generation", "url": "http://x", "env": {"A": "1"}}, "env is for cmd"),
        ({"task": "text-generation"}, "give one of provider, url, cmd, hub, engine or same"),
        ({"task": "embedding", "url": "http://x", "revision": "v1", "max_length": 8}, "revision, max_length are for hub"),
    ):
        with pytest.raises(ValueError, match=message):
            parse_entry("m", bad)


def test_a_started_server_runs_here_and_counts_its_memory():
    serve(**{"local/vlm": {"memory_gb": 1}})

    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=10)
        out = await mgr.run_inference("local/vlm", "text-generation", chat("hi"))
        assert out["backend"] == f"{PYTHON}: local/vlm"
        status = mgr.get_cache_status()
        assert status["memory_used_gb"] == pytest.approx(1)
        details = status["model_details"]["local/vlm:text-generation"]
        # A server this service started runs on this machine: nothing elsewhere answers it.
        assert details["backend"] == out["backend"] and details["upstream"] is None

    run(scenario)


def test_a_provider_counts_no_memory():
    port, proc = start_fake()
    try:
        provider("ollama", port)
        serve(**{"local/chat": {"provider": "ollama", "upstream_model": "fake"}})

        async def scenario():
            mgr = ModelManager(device="cpu", max_memory_gb=10)
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == "ollama: fake"
            assert out["result"].text.startswith("echo: hi (model=fake,")
            assert mgr.get_cache_status()["memory_used_gb"] == 0
            assert mgr.cache.entries["local/chat:text-generation"].model.process is None
            # Answered elsewhere, by the provider it names.
            assert mgr.get_cache_status()["model_details"]["local/chat:text-generation"]["upstream"] == "ollama"

        run(scenario)
    finally:
        proc.kill()


def test_another_toolkit_is_a_peer_and_its_backend_the_second_hop():
    port, proc = start_fake("--toolkit", "ollama: qwen3:8b")
    try:
        provider("gpu-box", port)
        serve(**{"local/chat": {"provider": "gpu-box", "upstream_model": "fake"}})

        async def scenario():
            assert (await servers.probe(servers.specs()["local/chat"])).peer is True
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            # The request's backend goes on to the one the other toolkit used, and so does the model's.
            assert out["backend"] == "gpu-box: fake → ollama: qwen3:8b"
            details = mgr.get_cache_status()["model_details"]["local/chat:text-generation"]
            assert details["peer"] is True and details["upstream"] == "gpu-box" and details["backend"] == out["backend"]
            # Streamed, its last chunk says so too.
            pieces = []
            out = await mgr.run_inference("local/chat", "text-generation", chat("again"), on_text=pieces.append)
            assert pieces and out["backend"] == "gpu-box: fake → ollama: qwen3:8b"

        run(scenario)
    finally:
        proc.kill()


def test_a_peer_that_runs_the_model_itself_and_a_server_that_is_no_toolkit():
    port, proc = start_fake("--toolkit")
    plain_port, plain = start_fake()
    try:
        serve(**{
            "peer/embed": {"task": "embedding", "url": f"http://127.0.0.1:{port}", "upstream_model": "fake"},
            "plain/embed": {"task": "embedding", "url": f"http://127.0.0.1:{plain_port}", "upstream_model": "fake"},
        })

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("peer/embed", "embedding", {"texts": ["a"]})
            assert out["backend"] == f"http://127.0.0.1:{port}: fake → in-process"
            out = await mgr.run_inference("plain/embed", "embedding", {"texts": ["a"]})
            assert out["backend"] == f"http://127.0.0.1:{plain_port}: fake"
            details = mgr.get_cache_status()["model_details"]
            assert [details["peer/embed:embedding"]["peer"], details["plain/embed:embedding"]["peer"]] == [True, False]

        run(scenario)
    finally:
        proc.kill()
        plain.kill()


def test_a_server_that_does_not_list_the_model_is_tried_all_the_same():
    port, proc = start_fake()
    try:
        serve(**{"local/chat": {"url": f"http://127.0.0.1:{port}", "upstream_model": "other"}})

        async def scenario():
            found = await servers.probe(servers.specs()["local/chat"])
            assert found.state == "unlisted" and found.detail == "answers, but does not list other (it lists fake)"
            out = await ModelManager(device="cpu").run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == f"http://127.0.0.1:{port}: other"

        run(scenario)
    finally:
        proc.kill()


@pytest.mark.parametrize("task, request_, streamed", [
    ("text-generation", chat("hi"), False),
    ("text-generation", chat("hi"), True),
    ("text-generation", {"text": "hi", "logprobs": 1}, False),
    ("embedding", {"texts": ["hi"]}, False),
    ("rerank", {"query": "hi", "documents": ["a"]}, False),
])
def test_a_server_that_cannot_serve_the_entry_refuses_the_request_as_no_backend_saying_why(task, request_, streamed):
    # The server starts and answers, but has no such model (a 404): the request is NoBackend (503), which stops an
    # eval run or a workflow rather than fail each row.
    serve(**{"local/m": {"task": task, "upstream_model": "missing-model"}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        with pytest.raises(servers.NoBackend, match="cannot serve it .*answered 404: .*model 'missing-model' not found"):
            await mgr.run_inference("local/m", task, request_, on_text=(lambda _: None) if streamed else None)

    run(scenario)


def test_one_request_s_own_refusal_ends_nothing():
    # A 404 of this request's own (logprobs sent to a chat model's server, say) looks as one for the model does: only
    # this request is refused, the model stays loaded, and the next is answered.
    port, proc = start_fake()
    events = []

    class Monitor:
        def record_event(self, kind, model_key, duration_ms=None, detail=None):
            events.append(kind)

    try:
        serve(**{"local/chat": {"url": f"http://127.0.0.1:{port}", "upstream_model": "chat-only"}})

        async def scenario():
            mgr = ModelManager(device="cpu", monitor=Monitor())
            with pytest.raises(servers.NoBackend, match="answered 404") as refused:
                await mgr.run_inference("local/chat", "text-generation", {"text": "hi", "logprobs": 1})
            assert refused.value.retry_after == servers.model.RETRY_AFTER
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["result"].text.startswith("echo: hi") and out["cold_start"] is False
            assert "unload" not in events

        run(scenario)
    finally:
        proc.kill()


def test_a_refusal_that_comes_after_the_entry_changed_goes_to_the_entry_as_it_is_now():
    serve(**{"local/chat": {"upstream_model": "missing-staggered"}})  # its 404 a tenth of a second late

    async def scenario():
        mgr = ModelManager(device="cpu")
        await mgr.load_model("local/chat", "text-generation")
        # The first refusal drops the instance under the others in flight, which go on to the new entry too.
        requests = [asyncio.create_task(mgr.run_inference("local/chat", "text-generation", chat(f"q{i}")))
                    for i in range(6)]
        await asyncio.sleep(0.05)
        serve(**{"local/chat": {"upstream_model": "edited"}})
        assert all("model=edited" in out["result"].text for out in await asyncio.gather(*requests))

    run(scenario)


def test_a_server_that_refuses_the_key_is_as_one_without_the_model(monkeypatch):
    # The probe passes (as a server whose model list needs no key does), the request is a 401.
    urls_answer(monkeypatch)
    locked, locked_proc = start_fake("--key", "K")
    try:
        serve(**{"local/alone": {"url": f"http://127.0.0.1:{locked}"}})

        async def scenario():
            with pytest.raises(servers.NoBackend, match="answered 401: .*wrong key"):
                await ModelManager(device="cpu").run_inference("local/alone", "text-generation", chat("hi"))

        run(scenario)
    finally:
        locked_proc.kill()


def test_a_load_sends_the_server_nothing():
    # A base model on vLLM: its chat is refused (no chat template), its completions answered, and the entry loads.
    port, proc = start_fake()
    try:
        serve(**{"local/base": {"url": f"http://127.0.0.1:{port}", "upstream_model": "base-model"}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            await mgr.load_model("local/base", "text-generation")
            async with httpx.AsyncClient() as http:
                assert (await http.get(f"http://127.0.0.1:{port}/v1/models")).json()["posts"] == 0
            out = await mgr.run_inference("local/base", "text-generation", {"text": "hi", "logprobs": 1})
            assert out["result"].text == " echo: hi"
            with pytest.raises(ValueError, match="answered 400: .*no chat template"):
                await mgr.run_inference("local/base", "text-generation", chat("hi"))

        run(scenario)
    finally:
        proc.kill()


def test_a_busy_server_is_a_503_with_its_retry_after_and_a_broken_one_a_500():
    port, proc = start_fake()
    try:
        serve(**{f"m{status}": {"url": f"http://127.0.0.1:{port}", "upstream_model": f"status-{status}"}
                 for status in (408, 413, 429, 500, 502, 503, 504)})

        async def scenario():
            mgr = ModelManager(device="cpu")
            for status in (408, 429, 502, 503, 504):
                with pytest.raises(servers.NoBackend, match=f"busy .*answered {status}") as busy:
                    await mgr.run_inference(f"m{status}", "text-generation", chat("hi"))
                assert busy.value.headers == {"Retry-After": "7"}
            with pytest.raises(ValueError, match="answered 413"):
                await mgr.run_inference("m413", "text-generation", chat("hi"))
            with pytest.raises(RuntimeError, match="answered 500"):
                await mgr.run_inference("m500", "text-generation", chat("hi"))

        run(scenario)
    finally:
        proc.kill()


def test_a_server_that_does_not_answer_in_time_is_busy_not_broken(monkeypatch):
    """Connected, but no answer before the timeout: NoBackend (503), which a task's run is tried again on, not an
    error nobody foresaw, which ends it."""
    from models.servers.openai_client import OpenAIClient

    port, proc = start_fake()
    try:
        serve(slow={"url": f"http://127.0.0.1:{port}"})

        async def timed_out(self, request, on_text):
            raise httpx.ReadTimeout("no answer")

        monkeypatch.setattr(OpenAIClient, "chat", timed_out)

        async def scenario():
            mgr = ModelManager(device="cpu")
            with pytest.raises(servers.NoBackend, match="did not answer in time"):
                await mgr.run_inference("slow", "text-generation", chat("hi"))

        run(scenario)
    finally:
        proc.kill()


def test_an_eval_run_over_a_server_without_the_model_stops_at_once(own_db):
    from db.graph import GraphStore
    from db.tables import TableStore
    from evals.runner import RunExecutor
    from evals.store import EvalStore
    from tasks.runner import TaskRunner
    from tasks.schedule import Scheduler
    from tasks.store import TaskStore

    port, proc = start_fake()
    try:
        serve(**{"local/m": {"url": f"http://127.0.0.1:{port}", "upstream_model": "missing-model"}})

        async def scenario():
            store = EvalStore(own_db, GraphStore(own_db))
            dataset = await store.create_dataset("d")
            await store.add_examples(dataset["id"], [{"input": {"text": f"q{i}"}} for i in range(40)])
            run_ = await store.create_run(dataset["id"], {"model_id": "local/m", "task": "text-generation"})
            tasks = TaskRunner(TaskStore(own_db, TableStore(own_db)))
            runner = RunExecutor(store, manager=ModelManager(device="cpu"), tasks=tasks, scheduler=Scheduler(tasks))
            await runner.submit(run_["id"])
            await tasks.start()

            async def waiting():
                task = await tasks.find("run", run_["id"])
                return task if task["status"] == "queued" and task["retried"] == 1 else None

            task = await until_async(waiting, 10, "the run was never queued for its retry")
            await tasks.stop()
            return task, await store.items(run_["id"])

        task, items = run(scenario)
        assert "model 'missing-model' not found" in task["error"] and items == []
        # The first, and at most one more let through as the run stops.
        assert httpx.get(f"http://127.0.0.1:{port}/v1/models").json()["posts"] <= 2
    finally:
        proc.kill()


def test_a_server_that_goes_away_is_dropped_and_loaded_again_once_it_is_back():
    port, proc = start_fake()
    procs = [proc]
    try:
        provider("ollama", port)
        serve(**{"local/chat": {"provider": "ollama", "upstream_model": "fake"}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == "ollama: fake"
            proc.kill()
            proc.wait()
            # The instance on Ollama is dropped, and the request's one retry finds nothing answering there.
            with pytest.raises(servers.NoBackend, match="nothing answers at"):
                await mgr.run_inference("local/chat", "text-generation", chat("again"))
            assert not mgr.is_loaded("local/chat")
            procs.append(start_fake(port=port)[1])
            out = await mgr.run_inference("local/chat", "text-generation", chat("back"))
            assert out["result"].text.startswith("echo: back") and out["cold_start"] is True

        run(scenario)
    finally:
        for p in procs:
            p.kill()


def test_hub_backend_runs_the_model_in_process():
    with registered(FakeModel, task="text-generation", ids=["org/small"]):
        serve(**{"local/chat": {"hub": "org/small"}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["result"].text == "echo: hi" and out["backend"] == "in-process: org/small"
            details = mgr.get_cache_status()["model_details"]["local/chat:text-generation"]
            assert details["kind"] == "in-process" and details["upstream"] is None
            model = mgr.cache.entries["local/chat:text-generation"].model
            assert model.model_id == "org/small" and model.is_loaded
            await mgr.unload_model("local/chat", "text-generation")
            assert not model.is_loaded and model.unload_calls == 1

        run(scenario)


class OwnProcess(FakeModel):
    """A model that runs in a process of its own and in RAM, as a trained predictor does."""

    kind = "server"
    on_device = False


def test_names_of_one_model_load_it_once():
    """Two names for one model and the model's own ID: one load, one line in the cache, one size. A hub entry loads
    its own, under the entry's ID."""
    with registered(OwnProcess, task="text-classification", ids=["org/predictor"]):
        servers.register_specs({
            "intent": parse_entry("intent", {"task": "text-classification", "same": "org/predictor"}),
            "intent-b": parse_entry("intent-b", {"task": "text-classification", "same": "org/predictor"}),
            "intent-hub": parse_entry("intent-hub", {"task": "text-classification", "hub": "org/predictor"}),
        })

        async def scenario():
            mgr = ModelManager(device="cpu")
            for name in ("intent", "intent-b", "org/predictor"):
                out = await mgr.run_inference(name, "text-classification", {"text": "hi"})
                assert out["model_used"] == "org/predictor:text-classification"
            assert list(mgr.cache.entries) == ["org/predictor:text-classification"]
            model = mgr.cache.entries["org/predictor:text-classification"].model
            assert type(model) is OwnProcess and model.load_calls == 1
            assert mgr.is_loaded("intent") and mgr.model_state("intent-b", "text-classification") == "loaded"
            out = await mgr.run_inference("intent-hub", "text-classification", {"text": "hi"})
            assert (out["model_used"], out["backend"]) == ("intent-hub:text-classification", "in-process: org/predictor")
            assert mgr.get_cache_status()["model_details"]["org/predictor:text-classification"]["names"] == [
                "intent", "intent-b"]
            # Unloading one name unloads the model every name runs on.
            await mgr.unload_model("intent-b", "text-classification")
            assert not mgr.is_loaded("intent") and not model.is_loaded

        run(scenario)


def test_a_name_for_a_started_server_shares_its_process_with_its_own_defaults():
    serve(**{"local/chat": {}})
    servers.register_specs({"short": parse_entry("short", {"task": "text-generation", "same": "local/chat",
                                                           "defaults": {"max_length": 3}})})

    async def scenario():
        # Only the name is allowed: the model it names need not be.
        mgr = ModelManager(device="cpu", allowed=lambda model_id: model_id == "short")
        out = await mgr.run_inference("short", "text-generation", {"text": "hi"})
        assert out["result"].text == "echo: hi (model=local/chat, max_tokens=3)"
        assert out["model_used"] == "local/chat:text-generation" and out["backend"] == f"{PYTHON}: local/chat"
        # The request's own values win; a request parsed already gets the defaults for what it left out.
        out = await mgr.run_inference("short", "text-generation", {"text": "hi", "max_length": 5})
        assert out["result"].text.endswith("max_tokens=5)") and out["cold_start"] is False
        out = await mgr.run_inference("short", "text-generation", {"text": "hi", "max_length": None})
        assert out["result"].text.endswith("max_tokens=3)")
        parsed = contracts.get("text-generation").parse_input({"text": "hi"})
        assert (await mgr.run_inference("short", "text-generation", parsed))["result"].text.endswith("max_tokens=3)")
        with pytest.raises(Forbidden):
            await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        mgr.allowed = None
        out = await mgr.run_inference("local/chat", "text-generation", {"text": "hi"})
        assert out["cold_start"] is False and out["result"].text.endswith("max_tokens=None)")
        assert list(mgr.cache.entries) == ["local/chat:text-generation"]
        assert mgr.model_state("short", "text-generation") == "loaded" and mgr.parallelism("short", "text-generation")

    run(scenario)


def test_a_name_points_at_a_model_that_serves_its_task():
    serve(**{"local/chat": {}})
    servers.register_specs({name: parse_entry(name, {"task": task, "same": same}) for name, task, same in (
        ("a", "text-generation", "local/chat"), ("b", "text-generation", "a"),
        ("v", "vision-language", "local/chat"), ("c1", "text-generation", "c2"), ("c2", "text-generation", "c1"),
    )})
    specs = servers.specs()

    async def scenario():
        mgr = ModelManager(device="cpu")
        # What the operator set up wrong is the service's (503), saying why, as a backend that cannot serve is.
        with pytest.raises(Unavailable, match="b is another name for a, which is another name for local/chat: point b at local/chat"):
            await mgr.run_inference("b", "text-generation", chat("hi"))
        with pytest.raises(Unavailable, match="c1 is another name for c2, which is another name for c1"):
            await mgr.run_inference("c1", "text-generation", chat("hi"))
        with pytest.raises(Unavailable, match="v is another name for local/chat, which cannot serve it: local/chat serves text-generation, not vision-language"):
            await mgr.run_inference("v", "vision-language", {"text": "hi"})
        # A name is for its own task: loading or sizing it for another is refused, as running it is.
        for ask in (mgr.load_model("a", "vision-language"), mgr.plan_load("a", "vision-language")):
            with pytest.raises(registry.UnsupportedModel, match="a serves text-generation, not vision-language"):
                await ask
        assert mgr.cache.entries == {} and mgr.model_state("b", "text-generation") == "unloaded"
        found = await servers.probe(specs["b"])
        assert (found.state, found.detail) == ("unavailable", "a is another name, for local/chat: point at local/chat")
        assert (await servers.probe(specs["v"])).detail == "local/chat is for text-generation, not vision-language"
        found = await servers.probe(specs["a"])
        assert found.state == "ok" and found.detail.startswith(f"{PYTHON}: ") and found.label == "same as local/chat"

    run(scenario)


def test_a_rerank_names_top_n_default_leaves_a_db_search_every_score():
    class Reranker(FakeModel):
        def predict(self, request):
            ranked = [{"index": i, "score": 1.0 / (i + 1)} for i in range(len(request.documents))]
            return {"results": ranked[: request.top_n or None], "tokens": 1}

    with registered(Reranker, task="rerank", ids=["org/rerank"]):
        servers.register_specs({"top1": parse_entry("top1", {"task": "rerank", "same": "org/rerank",
                                                             "defaults": {"top_n": 1}})})

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("top1", "rerank", {"query": "q", "documents": ["a", "b", "c"]})
            assert len(out["result"].results) == 1
            scores, _ = await mgr.rerank("top1", "q", ["a", "b", "c"])
            assert scores == [1.0, 0.5, pytest.approx(1 / 3)]

        run(scenario)


def test_a_name_sets_nothing_of_how_its_model_runs():
    for raw, said in (
        ({"same": "m", "max_concurrency": 2}, "max_concurrency: a name for another model runs as that one does"),
        ({"same": "m", "hub": "org/x"}, "give one of provider, url, cmd, hub, engine or same, not hub and same"),
        ({"same": "x"}, "same names the entry itself"),
        ({"same": "m", "defaults": {"nope": 1}}, "defaults: the text-generation input has no nope"),
        ({"same": "m", "defaults": {"max_length": -1}}, "defaults.max_length: Input should be greater than or equal to 0"),
    ):
        with pytest.raises(ValueError, match=re.escape(said)):
            parse_entry("x", {"task": "text-generation", **raw})


class BatchingEmbedder(FakeModel):
    """An in-process embedding model that answers several requests in one call and reads one load setting."""

    load_settings = ("revision",)
    batch_size = 8
    items_field = "texts"
    sizes = []

    @classmethod
    def prompts(cls, model_id, revision=None):
        return {"query": f"{model_id}@{revision}: "}

    def predict_batch(self, requests):
        BatchingEmbedder.sizes.append(len(requests))
        return [{"embeddings": [[1.0, 0.0]] * len(r.texts), "tokens": 1} for r in requests]

    async def predict(self, request):
        return self.predict_batch([request])[0]


def test_hub_backend_gets_its_load_settings_batches_and_has_its_models_prompts():
    BatchingEmbedder.sizes = []
    with registered(BatchingEmbedder, task="embedding", ids=["org/emb"]):
        servers.register_specs({"my-emb": parse_entry("my-emb", {
            "task": "embedding", "hub": "org/emb", "revision": "v2",
        })})

        async def scenario():
            mgr = ModelManager(device="cpu", batch_wait_s=0.02)
            await mgr.run_inference("my-emb", "embedding", {"texts": ["warm"]})
            BatchingEmbedder.sizes = []
            outs = await asyncio.gather(*[mgr.run_inference("my-emb", "embedding", {"texts": [f"t{i}"]})
                                          for i in range(4)])
            assert all(o["result"].embeddings == [[1.0, 0.0]] for o in outs)
            assert sum(BatchingEmbedder.sizes) == 4 and len(BatchingEmbedder.sizes) < 4
            assert mgr.cache.entries["my-emb:embedding"].model.options["revision"] == "v2"

        run(scenario)
        assert registry.prompts("my-emb") == {"query": "org/emb@v2: "}


def test_an_entry_says_the_revision_of_its_weights(monkeypatch):
    """The commit of the weights loaded: the hub backend's at the entry's revision, none for a server elsewhere."""

    monkeypatch.setattr(hub, "commit_of", lambda repo_id, revision=None: f"{repo_id}@{revision or 'main'}")
    with registered(BatchingEmbedder, task="embedding", ids=["org/emb"]):
        servers.register_specs({"my-emb": parse_entry("my-emb", {"task": "embedding", "hub": "org/emb",
                                                                 "revision": "v2"})})

        async def scenario():
            out = await ModelManager(device="cpu").run_inference("my-emb", "embedding", {"texts": ["x"]})
            assert out["revision"] == "org/emb@v2"

        run(scenario)
        servers.register_specs({"remote": parse_entry("remote", {"task": "embedding", "url": "http://127.0.0.1:9"})})
        urls_answer(monkeypatch)
        resolved = asyncio.run(ServerModel.resolve("remote", "embedding", "cpu", {}))
        assert resolved.model.find_revision() is None


def test_an_entry_resolves_to_what_runs_its_backend(monkeypatch):
    """A server's backend hands the cache a ServerModel bound to it, a hub backend the in-process model itself; both
    under the entry's ID, labelled, and sized by the entry's memory_gb when it gives one."""
    monkeypatch.setattr(BatchingEmbedder, "size_bytes", 5)
    with registered(BatchingEmbedder, task="embedding", ids=["org/emb"]):
        servers.register_specs({
            "remote": parse_entry("remote", {"task": "embedding", "url": "http://gpu-box:8000", "upstream_model": "bge"}),
            "local": parse_entry("local", {"task": "embedding", "hub": "org/emb", "revision": "v2"}),
            "sized": parse_entry("sized", {"task": "embedding", "hub": "org/emb", "memory_gb": 2}),
        })

        async def resolved(model_id):
            found = await ServerModel.resolve(model_id, "embedding", "cpu", {"torch_dtype": "float16"})
            return found, found.model

        async def scenario():
            found, model = await resolved("local")
            assert type(model) is BatchingEmbedder and (found.model_id, model.model_id) == ("local", "org/emb")
            assert model.options == {"torch_dtype": "float16", "revision": "v2"}
            assert (model.backend, model.upstream, found.estimate) == ("in-process: org/emb", None, 5)
            found, model = await resolved("sized")
            assert type(model) is BatchingEmbedder and found.estimate == 2 * memory.GB

            urls_answer(monkeypatch)
            found, model = await resolved("remote")
            assert type(model) is ServerModel and (found.model_id, model.model_id) == ("remote", "remote")
            assert (model.backend, model.upstream, found.estimate) == ("http://gpu-box:8000: bge", "gpu-box:8000", 0)
            assert not model.batches and model.items_in({"texts": ["a", "b"]}) == 1

        asyncio.run(scenario())


class Broken(FakeModel):
    def load(self):
        raise RuntimeError("no weights")


def test_a_hub_model_that_fails_to_load_fails_the_load():
    with registered(Broken, task="text-generation", ids=["org/broken"]):
        serve(**{"alone": {"hub": "org/broken"}})

        async def scenario():
            with pytest.raises(LoadFailed) as failed:
                await ModelManager(device="cpu").run_inference("alone", "text-generation", chat("hi"))
            assert "no weights" in str(failed.value.__cause__)

        run(scenario)


def test_hub_backend_with_a_setting_its_model_does_not_read_is_refused():
    with registered(BatchingEmbedder, task="embedding", ids=["org/emb"]):
        servers.register_specs({"my-emb": parse_entry("my-emb", {
            "task": "embedding", "hub": "org/emb", "max_length": 64,
        })})

        async def scenario():
            with pytest.raises(servers.NoBackend, match="BatchingEmbedder, which runs org/emb, does not read "
                                                        "max_length"):
                await ModelManager(device="cpu").run_inference("my-emb", "embedding", {"texts": ["x"]})

        run(scenario)


def test_a_backend_that_cannot_serve_now_is_unavailable_saying_why():
    serve(**{"down": {"url": f"http://127.0.0.1:{processes._free_port()}"},
             "missing": {"cmd": ["no-such-model-server", "--port", "{port}"]}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        with pytest.raises(servers.NoBackend, match="nothing answers at http://127.0.0.1:") as caught:
            await mgr.run_inference("down", "text-generation", chat("hi"))
        assert caught.value.retry_after == servers.model.RETRY_AFTER
        with pytest.raises(servers.NoBackend, match="no-such-model-server is not installed"):
            await mgr.run_inference("missing", "text-generation", chat("hi"))

    run(scenario)


def test_extra_fields_reach_the_server_and_the_request_wins():
    serve(**{"local/chat": {"extra": {"top_k": 3, "model": "ignored"}}})

    async def scenario():
        out = await ModelManager(device="cpu").run_inference("local/chat", "text-generation", chat("hi"))
        assert out["result"].text == "echo: hi (model=local/chat, max_tokens=8) top_k=3"

    run(scenario)


def test_ollama_is_asked_to_unload_on_evict():
    port, proc = start_fake()
    try:
        provider("ollama", port, on_evict="unload")
        serve(**{"local/chat": {"provider": "ollama", "upstream_model": "fake"}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            await mgr.unload_model("local/chat", "text-generation")

        run(scenario)
        assert httpx.get(f"http://127.0.0.1:{port}/v1/models").json()["unloaded"] == ["fake"]
    finally:
        proc.kill()


def test_a_server_ends_with_a_service_killed_without_stopping_it():
    """A server's command runs behind core/watchdog.py: a service killed hard (SIGKILL, out of memory) takes it along,
    so it does not hold its GPU memory with nobody to stop it."""

    from models.servers.processes import WATCHDOG
    from tests.waits import until

    service = subprocess.Popen([sys.executable, "-c", (
        "import subprocess, sys, time\n"
        "import os\n"
        f"p = subprocess.Popen([sys.executable, {str(WATCHDOG)!r}, str(os.getpid()), 'sleep', '60'], "
        "start_new_session=True)\n"
        "print(p.pid, flush=True)\n"
        "time.sleep(60)\n")], stdout=subprocess.PIPE, text=True)
    group = int(service.stdout.readline())
    service.kill()
    service.wait()

    def ended():
        try:
            os.killpg(group, 0)
        except ProcessLookupError:
            return True
        except PermissionError:
            # macOS, while every process of the group has ended and one is not reaped yet (Linux gives no error).
            return False
        return False

    until(ended, 8, "the server's process group to end")


def test_the_watchdog_ends_as_its_command_did():
    """The service reads how a server ended from the watchdog: its command's exit code, or the signal that killed it
    (SIGKILL of an out-of-memory kill among them, which takes no handler)."""
    import signal

    from models.servers.processes import WATCHDOG

    def ended(*command):
        return subprocess.run([sys.executable, str(WATCHDOG), str(os.getpid()), *command]).returncode

    assert ended("sh", "-c", "exit 3") == 3
    assert ended("sh", "-c", "kill -TERM $$") == -signal.SIGTERM
    assert ended("sh", "-c", "kill -KILL $$") == -signal.SIGKILL


# ------------------------------------------------------------------ engines
def engine(tmp_path, **kw):
    """The fake server as an engine, its model file a field under ``tmp_path``."""

    return Engine(**{
        "cmd": [*CMD, "--model", "{model}"], "health_path": "/v1/models", "startup_timeout": 20,
        "fields": {"model": {"type": "path", "under": str(tmp_path), "description": "The weights"}},
        **kw,
    })


def test_an_engine_makes_the_command_from_an_entry_s_args(tmp_path):
    from models.servers.entries import with_engine

    eng = engine(tmp_path, cmd=[*CMD, "--model", "{model}", ["--key", "{key}"], "-np", "{parallel}"], fields={
        "model": {"type": "path", "under": str(tmp_path), "description": "The weights"},
        "key": {"type": "text", "optional": True},
        "parallel": {"type": "int", "default": 2, "min": 1, "max": 8, "sets": "max_concurrency"},
    })
    weights = tmp_path / "m.gguf"

    def made(**args):
        spec = parse_entry("e", {"task": "text-generation", "engine": "fake", "args": args})
        return with_engine(spec, {"fake": eng})

    spec = made(model=str(weights))
    assert spec.cmd == (*CMD, "--model", str(weights.resolve()), "-np", "2") and spec.kind == "cmd"
    assert spec.max_concurrency == 2 and spec.startup_timeout == 20 and spec.label() == "fake"
    # An optional field given brings its group; a value is one word, never a flag.
    assert made(model=str(weights), key="k k", parallel=4).cmd == (
        *CMD, "--model", str(weights.resolve()), "--key", "k k", "-np", "4")
    assert made(model=str(weights), parallel=4).max_concurrency == 4
    for args, message in (
        ({}, "model is required: The weights"),
        ({"model": "/etc/passwd"}, f"model must be inside {tmp_path}"),
        ({"model": str(tmp_path / ".." / "x.gguf")}, "must be inside"),
        ({"model": "relative.gguf"}, "a path from / or ~"),
        ({"model": str(weights), "key": "--no-auth"}, "cannot start with -"),
        ({"model": str(weights), "parallel": 99}, "parallel is from 1 to 8"),
        ({"model": str(weights), "parallel": "4"}, "whole number"),
        ({"model": str(weights), "threads": 4}, "no field threads"),
        ({"model": "~nosuchuser9/m.gguf"}, "names no user's home"),
    ):
        with pytest.raises(ValueError, match=message):
            made(**args)
    # A setting a field sets is not the entry's to set as well.
    spec = parse_entry("e", {"task": "text-generation", "engine": "fake", "args": {"model": str(weights)},
                             "max_concurrency": 3})
    with pytest.raises(ValueError, match="max_concurrency comes from parallel"):
        with_engine(spec, {"fake": eng})


@pytest.mark.parametrize("bad, message", [
    ({"cmd": ["srv", "--port", "{port}", "{model}"]}, "not among the fields"),
    ({"cmd": ["srv", "--port", "{port}"], "fields": {"m": {}}}, "fields \\['m'\\] are not in cmd"),
    ({"cmd": ["srv", "--port", "{port}", "{m}"], "fields": {"m": {"optional": True}}}, "goes in a group"),
    ({"cmd": ["srv", "{m}"], "fields": {"m": {}}}, "has no {port}"),
    ({"cmd": ["srv", "--port", "{port}", ["--x"]]}, "holds no field"),
    ({"cmd": ["{m}", "--port", "{port}"], "fields": {"m": {}}}, "starts with the program"),
    ({"cmd": ["srv", "--port", "{port}", "{m}"], "fields": {"m": {"type": "int", "under": "/"}}}, "only a path field"),
    ({"cmd": ["srv", "--port", "{port}", "{m}"], "fields": {"m": {"type": "path"}}}, "names the folder"),
    ({"cmd": ["srv", "--port", "{port}", "{m}"], "fields": {"m": {"type": "path", "under": "~nosuchuser9/x"}}},
     "names no user's home"),
    ({"cmd": ["srv", "--port", "{port}", "{m}"], "fields": {"m": {"type": "int", "min": 1, "sets": "max_concurrency"}}},
     "max of 1024 or less"),
    ({"cmd": ["srv", "--port", "{port}", "{port}"], "fields": {"port": {}}}, "not a field"),
    ({"cmd": ["srv", "--port", "{port}"], "upstream_model": "{model}"}, "not among the fields"),
    ({"cmd": ["srv", "--port", "{port}", "{m}"], "fields": {"m": {"type": "int", "default": "x"}}}, "whole number"),
    ({"cmd": ["srv", "--port", "{port}", "{m}", "--trust-remote-code"], "fields": {"m": {}}}, "runs the code"),
    ({"cmd": ["srv", "--port", "{port}", "{n}", ["--model", "{m}"], "--trust_remote_code=true"],
      "fields": {"n": {"type": "int"}, "m": {"optional": True}}}, "text fields \\['m'\\]"),
])
def test_an_engine_s_fields_and_command_must_agree(bad, message):
    with pytest.raises(ValueError, match=message):
        parse_engine("x", bad)


def test_an_engine_that_runs_a_model_s_code_takes_the_model_from_a_folder_of_the_operator_s():
    parse_engine("x", {"cmd": ["srv", "--port", "{port}", "{m}", "--trust-remote-code"],
                       "fields": {"m": {"type": "path", "under": "~/models"}}})


def test_engines_are_the_file_s_and_admin_saves_entries_on_them_without_the_command_setting(tmp_path):
    from core.errors import Refused

    (tmp_path / "w").mkdir()
    file, saved = tmp_path / "servers.toml", tmp_path / "saved.json"
    file.write_text(f"""
[engines.fake]
cmd = ["srv", "--model", "{{model}}", "--port", "{{port}}"]
fields.model = {{ type = "path", under = "{tmp_path / 'w'}" }}
""")
    store = ServerStore(file, saved, allow_commands=False)
    entry = parse_entry("m", {"task": "text-generation", "engine": "fake", "args": {"model": str(tmp_path / "w/a.gguf")}})
    store.save_model("m", entry)
    effective = store.effective()
    assert effective.models["m"].engine == "fake" and not effective.problems
    for args, message in (({"model": "/etc/passwd"}, "fake: model must be inside"), ({}, "fake: model is required")):
        with pytest.raises(Refused, match=message):
            store.save_model("m", parse_entry("m", {"task": "text-generation", "engine": "fake", "args": args}))
    with pytest.raises(Refused, match="no engine named 'other'"):
        store.save_model("m", parse_entry("m", {"task": "text-generation", "engine": "other"}))
    # The saved file cannot name an engine: only the operator's file says which programs run.
    saved.write_text(json.dumps({**json.loads(saved.read_text()), "engines": {"x": {"cmd": ["sh", "{port}"]}}}))
    effective = store.effective()
    assert effective.engines.keys() == {"fake"} and "MODEL_SERVERS_FILE only" in effective.problems["saved: engines"]


def test_an_engine_entry_starts_its_server_and_is_sized_by_its_files(tmp_path):
    weights = tmp_path / "m.gguf"
    weights.write_bytes(b"\0" * 1000)
    servers.register_specs({"local/eng": parse_entry("local/eng", {
        "task": "text-generation", "engine": "fake", "args": {"model": str(weights)}})}, engines={"fake": engine(tmp_path)})

    async def scenario():
        found = await servers.probe(servers.specs()["local/eng"])
        assert found.state == "ok" and found.label == "fake" and found.kind == "cmd"
        assert (await ServerModel.resolve("local/eng", "text-generation", "cpu", {})).estimate == int(1000 * memory.OVERHEAD)
        mgr = ModelManager(device="cpu", max_memory_gb=10)
        out = await mgr.run_inference("local/eng", "text-generation", chat("hi"))
        assert out["backend"] == "fake: local/eng" and out["result"].text.startswith("echo: hi")
        model = mgr.cache.entries["local/eng:text-generation"].model
        assert model.process.returncode is None

    run(scenario)


def test_an_engine_entry_whose_file_is_missing_or_whose_engine_went_cannot_load(tmp_path):
    servers.register_specs({"local/eng": parse_entry("local/eng", {
        "task": "text-generation", "engine": "fake", "args": {"model": str(tmp_path / "gone.gguf")}})},
        engines={"fake": engine(tmp_path)})
    found = asyncio.run(servers.probe(servers.specs()["local/eng"]))
    assert found.state == "unavailable" and found.detail == f"{(tmp_path / 'gone.gguf').resolve()} does not exist"
    spec = parse_entry("x", {"task": "text-generation", "engine": "nope"})
    assert asyncio.run(servers.probe(spec)).detail == "no engine named 'nope'"


def test_an_edited_engine_changes_the_entries_on_it(tmp_path):
    spec = parse_entry("e", {"task": "text-generation", "engine": "fake", "args": {"model": str(tmp_path / "m")}})
    server_registry.apply({}, {"e": spec}, {"fake": engine(tmp_path)})
    assert server_registry.apply({}, {"e": spec}, {"fake": engine(tmp_path)}) == []
    assert server_registry.apply({}, {"e": spec}, {"fake": engine(tmp_path, startup_timeout=30)}) == ["e"]


def test_an_engine_names_the_model_it_is_sent_and_an_int_is_never_a_flag(tmp_path):
    from models.servers.entries import Engine, with_engine

    eng = Engine(cmd=["srv", "--model", "{model}", "--n", "{n}", "--port", "{port}"], upstream_model="{model}",
                 fields={"model": {"type": "text"}, "n": {"type": "int", "default": 0}})
    spec = parse_entry("mine", {"task": "text-generation", "engine": "mlx", "args": {"model": "org/m"}})
    assert with_engine(spec, {"mlx": eng}).upstream_model == "org/m"
    own = parse_entry("mine", {**spec.model_dump(exclude_unset=True, exclude={"model_id"}), "upstream_model": "x"})
    assert with_engine(own, {"mlx": eng}).upstream_model == "x"
    with pytest.raises(ValueError, match="n is 0 or more"):
        with_engine(parse_entry("m", {"task": "text-generation", "engine": "mlx", "args": {"model": "a", "n": -5}}),
                    {"mlx": eng})


def test_an_edited_engine_wakes_no_sleeping_server_of_its_old_command(tmp_path):
    (tmp_path / "m").write_bytes(b"\0")
    spec = parse_entry("local/eng", {"task": "text-generation", "engine": "fake", "on_evict": "sleep",
                                     "args": {"model": str(tmp_path / "m")}})
    server_registry.apply({}, {"local/eng": spec}, {"fake": engine(tmp_path)})

    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=10)
        await mgr.run_inference("local/eng", "text-generation", chat("hi"))
        first = mgr.cache.entries["local/eng:text-generation"].model.process
        # The operator edits the engine; the reload unloads the entry on it.
        server_registry.apply({}, {"local/eng": spec}, {"fake": engine(tmp_path, env={"X": "1"})})
        await mgr.unload_model("local/eng", "text-generation")
        # Stopped, not put to sleep for the next load to wake: that starts the new command.
        assert first.returncode is not None and "local/eng" not in processes._sleeping
        await mgr.run_inference("local/eng", "text-generation", chat("again"))
        model = mgr.cache.entries["local/eng:text-generation"].model
        assert model.process is not first and model.server.env == {"X": "1"}

    run(scenario)


def test_an_engine_entry_s_weights_are_its_upstream_model_s(tmp_path):
    eng = Engine(cmd=["srv", "{model}", "--port", "{port}"], upstream_model="{model}", fields={"model": {}})
    servers.register_specs({"mine": parse_entry("mine", {"task": "text-generation", "engine": "vllm",
                                                         "args": {"model": "org/m"}})}, engines={"vllm": eng})
    assert ServerModel.weights_source("mine") == "org/m"


def test_a_server_started_on_weight_files_has_no_hub_revision_and_its_files_are_its_weights(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "commit_of", lambda repo_id, revision=None: f"{repo_id}@main")
    gguf = tmp_path / "x.gguf"
    gguf.write_bytes(b"\0" * 1000)
    # Named after the Hub repo its GGUF came from, whose safetensors the Hub cache may also hold.
    servers.register_specs({"org/vl": parse_entry("org/vl", {
        "task": "vision-language", "cmd": ["llama-server", "--model", str(gguf), "--port", "{port}"]})})
    assert ServerModel.weights_source("org/vl") == str(gguf)
    spec = servers.specs()["org/vl"]
    model = ServerModel("org/vl", "vision-language", "cpu", {}, backend=spec, spec=spec, label="x", peer=False)
    assert model.find_revision() is None

    async def scenario():
        with pytest.raises(Refused, match="x.gguf, not the Hub cache's"):
            await ModelManager(device="cpu").delete_weights("org/vl", "vision-language")

    run(scenario)
    assert memory.local_weights(str(gguf)) == 1000  # what the catalog shows on disk


def test_a_server_started_on_weight_files_in_the_hub_cache_reads_that_repo_at_that_commit(tmp_path, monkeypatch):
    monkeypatch.setattr(hub, "cache_dir", lambda: tmp_path)
    snapshot = tmp_path / "models--org--vl-gguf" / "snapshots" / ("c" * 40)
    snapshot.mkdir(parents=True)
    (snapshot / "x.gguf").write_bytes(b"\0" * 1000)
    servers.register_specs({"org/vl": parse_entry("org/vl", {
        "task": "vision-language", "cmd": ["llama-server", "--model", str(snapshot / "x.gguf"), "--port", "{port}"]})})
    assert ServerModel.weights_source("org/vl") == "org/vl-gguf"
    spec = servers.specs()["org/vl"]
    model = ServerModel("org/vl", "vision-language", "cpu", {}, backend=spec, spec=spec, label="x", peer=False)
    assert model.find_revision() == "c" * 40
    # An MLX model's folder, as mlx_lm names it, is that snapshot too; a path that leaves the cache is not.
    (snapshot / "model.safetensors").write_bytes(b"\0" * 1000)
    servers.register_specs({"org/mlx": parse_entry("org/mlx", {
        "task": "text-generation", "cmd": ["mlx_lm.server", "--model", str(snapshot), "--port", "{port}"]})})
    assert ServerModel.weights_source("org/mlx") == "org/vl-gguf"
    assert hub.repo_of(snapshot / ".." / ".." / ".." / "x.gguf") is None


def test_an_engine_s_path_is_given_as_named_so_a_link_in_the_hub_cache_keeps_its_name(tmp_path):
    from models.servers.engines import EngineField

    blob = tmp_path / "blobs" / "abc"
    blob.parent.mkdir()
    blob.write_bytes(b"\0")
    link = tmp_path / "snapshots" / "x.gguf"
    link.parent.mkdir()
    link.symlink_to(blob)
    field = EngineField(type="path", under=str(tmp_path))
    assert field.value("model", str(link)) == str(link)
    outside = tmp_path / "snapshots" / "out.gguf"
    outside.symlink_to("/etc/hosts")
    with pytest.raises(ValueError, match="must be inside"):
        field.value("model", str(outside))


def test_a_started_server_s_program_is_looked_for_on_the_path_its_entry_gives(tmp_path):
    program = tmp_path / "myserver"
    program.write_text("#!/bin/sh\n")
    program.chmod(0o755)
    spec = parse_entry("m", {"task": "text-generation", "cmd": ["myserver", "--port", "{port}"],
                             "env": {"PATH": f"{tmp_path}{os.pathsep}/usr/bin"}})
    servers.register_specs({"m": spec})
    found = asyncio.run(servers.probe(spec))
    assert (found.state, found.detail) == ("ok", f"{program} is installed; it starts when the model loads")


def test_a_server_that_did_not_answer_is_not_probed_again_for_a_while(monkeypatch):
    probed = []

    async def silent(backend, name, probe):
        probed.append(name)
        await asyncio.sleep(0.2)  # stands for PROBE_TIMEOUT
        probe.detail = "nothing answers"
        return probe

    monkeypatch.setattr(servers.model, "_probe_url", silent)
    monkeypatch.setattr(servers.model, "SLOW_PROBE_S", 0.1)
    serve(**{"m": {"url": "http://127.0.0.1:9"}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        started = time.monotonic()
        asks = [mgr.run_inference("m", "text-generation", chat("hi")) for _ in range(5)]
        results = await asyncio.gather(*asks, return_exceptions=True)
        assert all(isinstance(r, servers.NoBackend) and "nothing answers" in str(r) for r in results)
        # The requests that waited behind the first got its answer, not a probe each.
        assert len(probed) == 1 and time.monotonic() - started < 0.5
        # Entries applied again (an edit to it, its provider or its engine): probed again.
        serve(**{"m": {"url": "http://127.0.0.1:9"}})
        with pytest.raises(servers.NoBackend):
            await mgr.run_inference("m", "text-generation", chat("hi"))
        assert len(probed) == 2
        monkeypatch.setattr(servers.model, "UNANSWERED_S", 0)
        with pytest.raises(servers.NoBackend):
            await mgr.run_inference("m", "text-generation", chat("hi"))
        assert len(probed) == 3

    run(scenario)
