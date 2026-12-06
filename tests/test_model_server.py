import asyncio
import subprocess
import sys
import time
from pathlib import Path

import httpx
import pytest

from core.errors import Unavailable
from models import memory, registry, servers
from models.manager import LoadFailed, ModelManager
from models.servers import ServerModel, parse_specs
from models.servers.entries import Provider, parse_entry
from tests.fakes import FakeModel, registered
from tests.waits import until_async

FAKE = str(Path(__file__).resolve().parent / "fake_model_server.py")
CMD = (sys.executable, FAKE, "--port", "{port}")


@pytest.fixture(autouse=True)
def clean_registry():
    with registry.restored(), servers.restored():
        yield


def serve(**specs):
    """Serve each model ID by its entry (flat, or with backends), started from the fake server by default."""
    def entry(kw):
        if "backends" in kw:
            return {"task": "text-generation", **kw}
        return {"task": "text-generation", "cmd": list(CMD), "startup_timeout": 20, **kw}

    servers.register_specs({model_id: parse_entry(model_id, entry(kw)) for model_id, kw in specs.items()})


def chat(text, **kw):
    return {"text": text, "messages": [{"role": "user", "content": text}], "max_length": 8, **kw}


def start_fake(*args):
    """The fake server as one that runs elsewhere (Ollama, say): its port and process, once it answers."""
    port = servers._free_port()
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
    [a], [b] = specs["a"].backends, specs["b"].backends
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

        process = mgr.cache.get_model("local/chat:text-generation").process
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
        first = mgr.cache.get_model("local/chat:text-generation").process.pid
        with pytest.raises(httpx.HTTPError):
            await mgr.run_inference("local/chat", "text-generation", chat("crash"))
        # Dropped as it ended, though its exit is seen a moment after the request broke off.
        await until_async(lambda: mgr.get_cache_status()["cache_size"] == 0, 2.5, "the dead server is still cached")
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        assert out["cold_start"] is True
        assert mgr.cache.get_model("local/chat:text-generation").process.pid != first

    run(scenario)


def test_server_that_fails_to_start_is_reported():
    serve(**{"local/broken": {"cmd": (*CMD, "--fail")}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        with pytest.raises(LoadFailed) as failed:
            await mgr.run_inference("local/broken", "text-generation", chat("hi"))
        assert "exited with code 7" in str(failed.value.__cause__)
        assert mgr.get_cache_status()["cache_size"] == 0
        # Its only backend is not skipped afterwards: the next request tries it again.
        with pytest.raises(LoadFailed) as failed:
            await mgr.run_inference("local/broken", "text-generation", chat("hi"))
        assert "exited with code 7" in str(failed.value.__cause__)

    run(scenario)


def test_sleep_mode_keeps_the_process_and_wakes_it():
    serve(**{"local/sleepy": {"on_evict": "sleep", "memory_gb": 1}, "local/other": {"memory_gb": 1}})

    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=1)
        await mgr.run_inference("local/sleepy", "text-generation", chat("hi"))
        process = mgr.cache.get_model("local/sleepy:text-generation").process
        # Loading another model evicts it: it sleeps instead of exiting.
        await mgr.run_inference("local/other", "text-generation", chat("hi"))
        assert process.returncode is None and "local/sleepy" in servers._sleeping
        out = await mgr.run_inference("local/sleepy", "text-generation", chat("back"))
        assert out["result"].text.startswith("echo: back")
        assert mgr.cache.get_model("local/sleepy:text-generation").process is process
        await servers.stop_all()
        assert process.returncode is not None

    run(scenario)


def test_a_sleeping_server_whose_wake_is_cancelled_is_stopped(monkeypatch):
    serve(**{"local/sleepy": {"on_evict": "sleep", "memory_gb": 1}, "local/other": {"memory_gb": 1}})

    async def scenario():
        mgr = ModelManager(device="cpu", max_memory_gb=1)
        await mgr.run_inference("local/sleepy", "text-generation", chat("hi"))
        process = mgr.cache.get_model("local/sleepy:text-generation").process
        await mgr.run_inference("local/other", "text-generation", chat("hi"))
        assert "local/sleepy" in servers._sleeping
        post = httpx.AsyncClient.post

        async def slow_wake(self, url, *args, **kwargs):
            if url == "/wake_up":
                await asyncio.sleep(30)
            return await post(self, url, *args, **kwargs)

        monkeypatch.setattr(httpx.AsyncClient, "post", slow_wake)
        waking = asyncio.create_task(mgr.run_inference("local/sleepy", "text-generation", chat("back")))
        await until_async(lambda: "local/sleepy" not in servers._sleeping, what="the wake to start")
        await asyncio.sleep(0.2)
        waking.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waking
        # Out of _sleeping and woken for nobody: stopped, not left running for the next load to start another beside.
        assert process.returncode is not None and process.pid not in servers._processes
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
            probes, _ = await servers.probe(servers.specs()["remote/gone"])
            assert probes[0].label == "http://127.0.0.1:9" and "s3cret" not in probes[0].detail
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
    from core.config import Config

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


def test_streamed_image_chat_through_the_api():
    import json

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
    assert servers._processes == {}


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


# ------------------------------------------------------------------ backends
def test_the_example_file_is_valid():
    import tomllib

    from models.servers.entries import parse_layer

    example = Path(__file__).resolve().parent.parent / "model_servers.example.toml"
    layer = parse_layer(tomllib.loads(example.read_text()))
    assert layer.problems == {} and set(layer.providers) == {"ollama", "lmstudio"}
    assert [b.label() for b in layer.models["qwen3.5-4b"].backends] == ["ollama", "lmstudio", "mlx_vlm.server"]


def test_flat_and_listed_backends_parse_alike():
    flat = parse_entry("m", {"task": "text-generation", "url": "http://x:1/", "upstream_model": "u"})
    listed = parse_entry("m", {"task": "text-generation", "backends": [{"url": "http://x:1", "upstream_model": "u"}]})
    assert flat == listed and flat.backends[0].url == "http://x:1"
    for bad, message in (
        ({"task": "text-generation", "url": "http://x", "backends": [{"url": "http://y"}]}, "go on each backend"),
        ({"task": "text-generation", "backends": [{"url": "http://x", "hub": "org/m"}]}, "not url and hub"),
        ({"task": "text-generation", "backends": [{"hub": "org/m", "on_evict": "sleep"}]}, "for cmd backends"),
        ({"task": "text-generation", "backends": [{"url": "http://x", "env": {"A": "1"}}]}, "env is for cmd"),
        ({"task": "text-generation", "backends": []}, "at least 1"),
        ({"task": "embedding", "url": "http://x", "revision": "v1", "max_length": 8}, "revision, max_length are for hub"),
    ):
        with pytest.raises(ValueError, match=message):
            parse_entry("m", bad)


def test_provider_that_is_down_falls_back_to_the_started_server():
    provider("ollama", servers._free_port())
    serve(**{"local/vlm": {"backends": [{"provider": "ollama", "upstream_model": "fake"}, {**STARTED, "memory_gb": 1}]}})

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


def test_provider_that_lists_the_model_wins_and_counts_no_memory():
    port, proc = start_fake()
    try:
        provider("ollama", port)
        serve(**{"local/chat": {"backends": [{"provider": "ollama", "upstream_model": "fake"}, {**STARTED, "memory_gb": 3}]}})

        async def scenario():
            mgr = ModelManager(device="cpu", max_memory_gb=10)
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == "ollama: fake"
            assert out["result"].text.startswith("echo: hi (model=fake,")
            assert mgr.get_cache_status()["memory_used_gb"] == 0
            assert mgr.cache.get_model("local/chat:text-generation").process is None
            # Answered elsewhere, by the provider it names.
            assert mgr.get_cache_status()["model_details"]["local/chat:text-generation"]["upstream"] == "ollama"

        run(scenario)
    finally:
        proc.kill()


def test_another_toolkit_is_a_peer_and_its_backend_the_second_hop():
    port, proc = start_fake("--toolkit", "ollama: qwen3:8b")
    try:
        provider("gpu-box", port)
        serve(**{"local/chat": {"backends": [{"provider": "gpu-box", "upstream_model": "fake"}]}})

        async def scenario():
            probes, _ = await servers.probe(servers.specs()["local/chat"])
            assert probes[0].peer is True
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
            "peer/embed": {"task": "embedding", "backends": [{"url": f"http://127.0.0.1:{port}", "upstream_model": "fake"}]},
            "plain/embed": {"task": "embedding", "backends": [{"url": f"http://127.0.0.1:{plain_port}", "upstream_model": "fake"}]},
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


def test_server_that_does_not_list_the_model_is_passed_over():
    port, proc = start_fake()
    try:
        serve(**{"local/chat": {"backends": [{"url": f"http://127.0.0.1:{port}", "upstream_model": "other"}, STARTED]}})

        async def scenario():
            probes, chosen = await servers.probe(servers.specs()["local/chat"])
            assert [p.state for p in probes] == ["unlisted", "ok"] and chosen == 1
            assert probes[0].detail == "answers, but does not list other (it lists fake)"
            out = await ModelManager(device="cpu").run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == f"{PYTHON}: local/chat"

        run(scenario)
    finally:
        proc.kill()


def test_server_that_fails_to_start_moves_on_to_the_next_backend():
    serve(**{"local/chat": {"backends": [
        {**STARTED, "cmd": [*CMD, "--fail"]}, {**STARTED, "upstream_model": "second"},
    ]}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        assert "model=second" in out["result"].text
        # The failed one is skipped for a while, and says why.
        probes, chosen = await servers.probe(servers.specs()["local/chat"])
        assert chosen == 1 and probes[0].state == "unavailable" and "exited with code 7" in probes[0].detail

    run(scenario)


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


def test_one_request_s_own_refusal_ends_nothing_on_an_entry_with_one_backend():
    # A 404 of this request's own (logprobs sent to a chat model's server, say) looks as one for the model does: with
    # no other backend, only this request is refused, and the next is answered.
    port, proc = start_fake()
    try:
        serve(**{"local/chat": {"backends": [{"url": f"http://127.0.0.1:{port}", "upstream_model": "chat-only"}]}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            with pytest.raises(servers.NoBackend, match="answered 404"):
                await mgr.run_inference("local/chat", "text-generation", {"text": "hi", "logprobs": 1})
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["result"].text.startswith("echo: hi") and out["cold_start"] is False

        run(scenario)
    finally:
        proc.kill()


def test_a_server_that_cannot_serve_the_entry_moves_it_on_to_the_next_backend():
    serve(**{"local/chat": {"backends": [{**STARTED, "upstream_model": "missing-model"},
                                         {**STARTED, "upstream_model": "second"}]}})

    async def scenario():
        out = await ModelManager(device="cpu").run_inference("local/chat", "text-generation", chat("hi"))
        assert "model=second" in out["result"].text
        probes, chosen = await servers.probe(servers.specs()["local/chat"])
        assert chosen == 1 and probes[0].state == "unavailable" and "not found" in probes[0].detail

    run(scenario)


def test_requests_in_flight_when_a_backend_refuses_move_on_with_the_first():
    # The n-th 404 comes n tenths of a second late: the first drops the instance under the others, which go on too.
    serve(**{"local/chat": {"backends": [{**STARTED, "upstream_model": "missing-staggered"},
                                         {**STARTED, "upstream_model": "second"}]}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        await mgr.load_model("local/chat", "text-generation")
        outs = await asyncio.gather(*(mgr.run_inference("local/chat", "text-generation", chat(f"q{i}")) for i in range(8)))
        assert all("model=second" in out["result"].text for out in outs)

    run(scenario)


def test_a_refusal_that_comes_after_the_entry_changed_goes_to_the_entry_as_it_is_now():
    serve(**{"local/chat": {"upstream_model": "missing-staggered"}})  # its 404 a tenth of a second late

    async def scenario():
        mgr = ModelManager(device="cpu")
        await mgr.load_model("local/chat", "text-generation")
        request = asyncio.create_task(mgr.run_inference("local/chat", "text-generation", chat("hi")))
        await asyncio.sleep(0.05)
        serve(**{"local/chat": {"upstream_model": "edited"}})
        assert "model=edited" in (await request)["result"].text
        probes, _ = await servers.probe(servers.specs()["local/chat"])
        assert probes[0].state == "ok", "the new entry's backend is not skipped for the old one's answer"

    run(scenario)


def test_a_backend_dropped_for_a_refusal_says_so_and_retry_after_is_when_its_skip_ends():
    serve(**{"local/chat": {"backends": [{**STARTED, "upstream_model": "missing-model"},
                                         {"url": f"http://127.0.0.1:{servers._free_port()}"}]}})
    events = []

    class Monitor:
        def record_event(self, kind, model_key, duration_ms=None, detail=None):
            events.append((kind, detail))

    async def scenario():
        mgr = ModelManager(device="cpu", monitor=Monitor())
        with pytest.raises(servers.NoBackend, match="skipped for") as refused:
            await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        assert ("unload", "refused") in events
        assert refused.value.retry_after == pytest.approx(servers.model.FAILED_COOLDOWN, abs=5)

    run(scenario)


def test_two_backends_that_refuse_are_a_503_then_skipped_for_a_third():
    # A request is tried twice: the second refusal is the service's (503), not a 500, and the next goes to the third.
    serve(**{"local/chat": {"backends": [{**STARTED, "upstream_model": "missing-1"},
                                         {**STARTED, "upstream_model": "missing-2"},
                                         {**STARTED, "upstream_model": "third"}]}})

    async def scenario():
        mgr = ModelManager(device="cpu")
        with pytest.raises(Unavailable, match="missing-2' not found"):
            await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
        assert "model=third" in out["result"].text

    run(scenario)


def test_a_server_that_refuses_the_key_is_as_one_without_the_model(monkeypatch):
    # The probe passes (as a server whose model list needs no key does), the request is a 401.
    urls_answer(monkeypatch)
    locked, locked_proc = start_fake("--key", "K")
    port, proc = start_fake()
    try:
        serve(**{"local/alone": {"backends": [{"url": f"http://127.0.0.1:{locked}"}]},
                 "local/chat": {"backends": [{"url": f"http://127.0.0.1:{locked}"},
                                             {"url": f"http://127.0.0.1:{port}"}]}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            with pytest.raises(servers.NoBackend, match="answered 401: .*wrong key"):
                await mgr.run_inference("local/alone", "text-generation", chat("hi"))
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == f"http://127.0.0.1:{port}: local/chat"

        run(scenario)
    finally:
        locked_proc.kill()
        proc.kill()


def test_a_load_sends_the_server_nothing():
    # A base model on vLLM: its chat is refused (no chat template), its completions answered, and the entry loads.
    port, proc = start_fake()
    try:
        serve(**{"local/base": {"backends": [{"url": f"http://127.0.0.1:{port}", "upstream_model": "base-model"}]}})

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


def test_a_load_does_not_wait_on_the_server(monkeypatch):
    # A server that takes the connection and never answers: the entry loads at once, and only a request waits on it.
    import socket

    urls_answer(monkeypatch)
    with socket.create_server(("127.0.0.1", 0)) as silent:
        port = silent.getsockname()[1]
        serve(**{"local/chat": {"backends": [{"url": f"http://127.0.0.1:{port}", "request_timeout": 30}]}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            await asyncio.wait_for(mgr.load_model("local/chat", "text-generation"), 5)
            assert mgr.model_state("local/chat", "text-generation") == "loaded"

        run(scenario)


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
        serve(**{"local/m": {"backends": [{"url": f"http://127.0.0.1:{port}", "upstream_model": "missing-model"}]}})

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


def test_server_that_goes_away_is_replaced_and_the_request_retried():
    port, proc = start_fake()
    try:
        provider("ollama", port)
        serve(**{"local/chat": {"backends": [{"provider": "ollama", "upstream_model": "fake"}, STARTED]}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == "ollama: fake"
            assert mgr.get_cache_status()["model_details"]["local/chat:text-generation"]["upstream"] == "ollama"
            proc.kill()
            proc.wait()
            # Answered all the same: the instance on Ollama is dropped, and the request runs on the next backend.
            out = await mgr.run_inference("local/chat", "text-generation", chat("again"))
            assert out["backend"] == f"{PYTHON}: local/chat" and out["cold_start"] is True
            assert out["result"].text.startswith("echo: again")

        run(scenario)
    finally:
        proc.kill()


def test_hub_backend_runs_the_model_in_process():
    with registered(FakeModel, task="text-generation", ids=["org/small"]):
        serve(**{"local/chat": {"backends": [{"url": f"http://127.0.0.1:{servers._free_port()}"}, {"hub": "org/small"}]}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["result"].text == "echo: hi" and out["backend"] == "in-process: org/small"
            details = mgr.get_cache_status()["model_details"]["local/chat:text-generation"]
            assert details["kind"] == "in-process" and details["upstream"] is None
            model = mgr.cache.get_model("local/chat:text-generation")
            assert model.model_id == "org/small" and model.is_loaded
            await mgr.unload_model("local/chat", "text-generation")
            assert not model.is_loaded and model.unload_calls == 1

        run(scenario)


class OwnProcess(FakeModel):
    """A model that runs in a process of its own and in RAM, as a trained predictor does."""

    kind = "server"
    on_device = False


def test_the_cache_holds_the_model_a_hub_backend_runs_under_the_entrys_id():
    with registered(OwnProcess, task="text-classification", ids=["org/predictor"]):
        servers.register_specs({"intent": parse_entry("intent", {"task": "text-classification",
                                                                 "hub": "org/predictor"})})

        async def scenario():
            mgr = ModelManager(device="cpu")
            await mgr.run_inference("intent", "text-classification", {"text": "hi"})
            model = mgr.cache.get_model("intent:text-classification")
            assert type(model) is OwnProcess and model.model_id == "org/predictor"
            # Shown as it runs, in a process of its own, under the ID clients ask for it by.
            details = mgr.get_cache_status()["model_details"]["intent:text-classification"]
            assert (details["model_id"], details["kind"], details["backend"]) == ("intent", "server",
                                                                                  "in-process: org/predictor")
            assert mgr.is_loaded("intent") and not mgr.is_loaded("org/predictor")

        run(scenario)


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
            assert mgr.cache.get_model("my-emb:embedding").options["revision"] == "v2"

        run(scenario)
        assert registry.prompts("my-emb") == {"query": "org/emb@v2: "}


def test_an_entry_says_the_revision_of_the_backend_that_answers(monkeypatch):
    """The commit of the weights loaded: the hub backend's at the entry's revision, none for a server elsewhere (not
    its hub fallback's)."""
    from models import hub

    monkeypatch.setattr(hub, "commit_of", lambda repo_id, revision=None: f"{repo_id}@{revision or 'main'}")
    with registered(BatchingEmbedder, task="embedding", ids=["org/emb"]):
        servers.register_specs({"my-emb": parse_entry("my-emb", {"task": "embedding", "hub": "org/emb",
                                                                 "revision": "v2"})})

        async def scenario():
            out = await ModelManager(device="cpu").run_inference("my-emb", "embedding", {"texts": ["x"]})
            assert out["revision"] == "org/emb@v2"

        run(scenario)
        servers.register_specs({"two": parse_entry("two", {"task": "embedding", "backends": [
            {"url": "http://127.0.0.1:9"}, {"hub": "org/emb"}]})})
        urls_answer(monkeypatch)
        chosen = asyncio.run(ServerModel.resolve("two", "embedding", "cpu", {}))
        assert chosen.model.find_revision() is None


def test_an_entry_resolves_to_what_runs_its_first_backend_that_can_serve_it(monkeypatch):
    """A server's backend hands the cache a ServerModel bound to it, a hub backend the in-process model itself; both
    under the entry's ID, labelled, and sized by the backend's memory_gb when it gives one."""
    monkeypatch.setattr(BatchingEmbedder, "size_bytes", 5)
    with registered(BatchingEmbedder, task="embedding", ids=["org/emb"]):
        servers.register_specs({
            "remote": parse_entry("remote", {"task": "embedding", "backends": [
                {"url": "http://gpu-box:8000", "upstream_model": "bge"}, {"hub": "org/emb"}]}),
            "local": parse_entry("local", {"task": "embedding", "backends": [
                {"url": f"http://127.0.0.1:{servers._free_port()}"}, {"hub": "org/emb", "revision": "v2"}]}),
            "sized": parse_entry("sized", {"task": "embedding", "hub": "org/emb", "memory_gb": 2}),
        })

        async def resolved(model_id):
            chosen = await ServerModel.resolve(model_id, "embedding", "cpu", {"torch_dtype": "float16"})
            return chosen, chosen.model

        async def scenario():
            # Nothing answers at the second entry's URL: its hub backend is chosen.
            chosen, model = await resolved("local")
            assert type(model) is BatchingEmbedder and (chosen.model_id, model.model_id) == ("local", "org/emb")
            assert model.options == {"torch_dtype": "float16", "revision": "v2"}
            assert (model.backend, model.upstream, chosen.estimate) == ("in-process: org/emb", None, 5)
            chosen, model = await resolved("sized")
            assert type(model) is BatchingEmbedder and chosen.estimate == 2 * memory.GB

            urls_answer(monkeypatch)
            chosen, model = await resolved("remote")
            assert type(model) is ServerModel and (chosen.model_id, model.model_id) == ("remote", "remote")
            assert (model.backend, model.upstream, chosen.estimate) == ("http://gpu-box:8000: bge", "gpu-box:8000", 0)
            assert not model.batches and model.items_in({"texts": ["a", "b"]}) == 1

        asyncio.run(scenario())


class Broken(FakeModel):
    def load(self):
        raise RuntimeError("no weights")


def test_a_hub_backend_that_fails_to_load_moves_the_entry_on_to_the_next():
    with registered(Broken, task="text-generation", ids=["org/broken"]), \
            registered(FakeModel, task="text-generation", ids=["org/small"]):
        serve(**{"local/chat": {"backends": [{"hub": "org/broken"}, {"hub": "org/small"}]},
                 "alone": {"backends": [{"hub": "org/broken"}]}})

        async def scenario():
            mgr = ModelManager(device="cpu")
            out = await mgr.run_inference("local/chat", "text-generation", chat("hi"))
            assert out["backend"] == "in-process: org/small"
            probes, chosen = await servers.probe(servers.specs()["local/chat"])
            assert chosen == 1 and "failed 0 s ago" in probes[0].detail and "no weights" in probes[0].detail
            # With no other backend, the load's own error.
            with pytest.raises(LoadFailed) as failed:
                await mgr.run_inference("alone", "text-generation", chat("hi"))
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


def test_no_backend_is_unavailable_with_the_reasons():
    serve(**{"local/chat": {"backends": [
        {"url": f"http://127.0.0.1:{servers._free_port()}"}, {"cmd": ["no-such-model-server", "--port", "{port}"]},
    ]}})

    async def scenario():
        with pytest.raises(servers.NoBackend) as caught:
            await ModelManager(device="cpu").run_inference("local/chat", "text-generation", chat("hi"))
        assert "nothing answers at http://127.0.0.1:" in str(caught.value)
        assert "no-such-model-server is not installed" in str(caught.value)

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
        serve(**{"local/chat": {"backends": [{"provider": "ollama", "upstream_model": "fake"}]}})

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
    import os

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
    import os
    import signal

    from models.servers.processes import WATCHDOG

    def ended(*command):
        return subprocess.run([sys.executable, str(WATCHDOG), str(os.getpid()), *command]).returncode

    assert ended("sh", "-c", "exit 3") == 3
    assert ended("sh", "-c", "kill -TERM $$") == -signal.SIGTERM
    assert ended("sh", "-c", "kill -KILL $$") == -signal.SIGKILL
