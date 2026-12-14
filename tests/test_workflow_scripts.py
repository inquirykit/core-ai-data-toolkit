"""Script nodes (workflows/scripts.py): off unless turned on, one process per run and environment, map and page modes,
params, row errors, asks of models, timeouts, and never a line of code run without the sandbox. Most tests run the harness in a fake
environment whose nono_py applies nothing; the last runs the real sandbox where the scripts environment is set up
(scripts/setup_job_env.sh scripts)."""

import asyncio
import functools
import os
import resource
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import venv
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from access import ClientKeys, Grants
from api import app as app_module
from core import PROJECT_ROOT, SOURCE_ROOT, procs
from core.config import Config
from tests.fakes import FakeModel, registered
from tests.waits import until, until_async
from workflows import CustomNode, ScriptHost, nodes as workflow_nodes, runner as workflow_runner, scripts
from workflows.nodes import Scope
from workflows.script_harness import FILE_BYTES
from core.errors import Unavailable

FAKE_NONO = '''
class AccessMode:
    READ, READ_WRITE = "read", "read_write"

class CapabilitySet:
    def allow_path(self, path, mode): pass
    def block_network(self): pass
    def platform_rule(self, rule): pass

def is_supported(): return True
def support_info(): return "fake"
def apply(caps): pass
'''


def _environment(envs: Path, name: str, nono: bool) -> None:
    """A job environment of the service's own Python, ready, with a nono_py that applies nothing (or none)."""
    venv.EnvBuilder(symlinks=True, with_pip=False).create(envs / name)
    if nono:
        version = f"python{sys.version_info.major}.{sys.version_info.minor}"
        (envs / name / "lib" / version / "site-packages" / "nono_py.py").write_text(FAKE_NONO)
    (envs / name / ".ready").write_text("")


@pytest.fixture(scope="module")
def envs(tmp_path_factory):
    envs = tmp_path_factory.mktemp("envs")
    _environment(envs, "scripts", nono=True)
    _environment(envs, "other", nono=True)
    _environment(envs, "bare", nono=False)
    return envs


@pytest.fixture
def work_dir():
    """The scripts' folders, outside /var/folders (where macOS's sandbox lets DNS through, so the host refuses it)."""
    path = Path(tempfile.mkdtemp(prefix="aitk-scripts-", dir="/tmp"))
    yield path
    shutil.rmtree(path, ignore_errors=True)


def test_scripts_never_run_in_macos_temporary_folders(envs):
    if sys.platform != "darwin":
        pytest.skip("macOS only")
    with pytest.raises(Unavailable, match="DNS"):
        ScriptHost(True, envs, work_dir=Path(tempfile.gettempdir()) / "s").check("scripts")


@pytest.fixture
def client():
    with TestClient(app_module.app) as c:
        yield c


@pytest.fixture
def host(client, envs, work_dir, monkeypatch):
    host = ScriptHost(True, envs, processes=2, work_dir=work_dir)
    monkeypatch.setattr(client.app.state.workflows, "scripts", host)
    return host


@pytest.fixture
def tickets(client):
    client.delete("/db/sc?confirm=sc")
    assert client.post("/db", json={"name": "sc"}).status_code == 201
    for i, body in enumerate(["great", "bad", "fine thanks", "spam offer", "ok"], 1):
        assert client.put(f"/db/sc/tickets/{i}", json={"id": str(i), "body": body}).status_code == 201
    yield "sc"
    client.delete("/db/sc?confirm=sc")


def spec(code, mode="map", page_size=100, more=(), edges=(), **settings):
    nodes = [{"id": "A", "type": "table.read", "settings": {"workspace": "sc", "table": "tickets"}},
             {"id": "S", "type": "script", "settings": {"code": code, "mode": mode, **settings}}, *more]
    return {"name": "Script", "page_size": page_size, "nodes": nodes,
            "edges": [{"source": "A", "output": "out", "target": "S"}, *edges]}


def dry_run(client, body):
    return client.post("/workflows/dry-run", json={"spec": body, "limit": 10})


def test_more_environments_than_scripts_may_run_at_once_are_refused(client, host, tickets):
    more = [{"id": f"S{i}", "type": "script", "settings": {"code": "def run(rows):\n    return rows", "env": env}}
            for i, env in ((2, "two"), (3, "three"))]
    edges = [{"source": "S", "output": "out", "target": "S2"}, {"source": "S2", "output": "out", "target": "S3"}]
    r = client.post("/workflows", json=spec("def run(rows):\n    return rows", more=more, edges=edges))
    assert r.status_code == 400 and "3 environments" in r.json()["detail"], r.text


def test_script_nodes_of_one_environment_share_its_process_each_with_its_own_names(client, host, tickets):
    # Three nodes, more than the two places: one process, as each gives its pid; S's global is not S2's.
    code = "import os\nmine = {!r}\ndef run(rows):\n    return [[os.getpid(), mine] for r in rows]"
    more = [{"id": f"S{i}", "type": "script", "settings": {"code": code.format(f"S{i}")}} for i in (2, 3)]
    edges = [{"source": "S", "output": "out", "target": "S2"}, {"source": "S2", "output": "out", "target": "S3"}]
    out = dry_run(client, spec(code.format("S"), more=more, edges=edges))
    assert out.status_code == 200, out.text
    row = out.json()["nodes"]["S3"]["samples"][0]
    assert row["S"][0] == row["S2"][0] == row["S3"][0]
    assert [row[node][1] for node in ("S", "S2", "S3")] == ["S", "S2", "S3"]
    assert not host.live and host.slots._value == 2


@pytest.mark.parametrize("code, given", [
    ("def run(rows, params):\n    return [params['n'] for r in rows]", 3),
    ("def run(rows, params=None):\n    return [params['n'] for r in rows]", 3),
    # Only a parameter named params gets them: code written for run(rows) runs as it did.
    ("def run(rows):\n    return [1 for r in rows]", 1),
    ("def run(rows, scale=2):\n    return [scale for r in rows]", 2),
    ("def run(*args):\n    return [len(args) for r in args[0]]", 1),
])
def test_run_gets_the_nodes_params_when_it_names_them(client, host, tickets, code, given):
    out = dry_run(client, spec(code, params={"n": 3}))
    assert out.status_code == 200 and out.json()["nodes"]["S"]["samples"][0]["S"] == given, out.text


def test_a_run_with_no_signature_is_called_with_the_rows(client, host, tickets):
    out = dry_run(client, spec("def run(rows):\n    pass\nrun = dict", mode="page", fields=["body"]))
    assert out.status_code == 400 and "something other than a list" in out.json()["detail"], out.text


def test_an_async_run_is_refused_before_it_is_saved(client, host, tickets):
    r = client.post("/workflows", json=spec("async def run(rows):\n    return rows"))
    assert r.status_code == 400 and "plain def" in r.json()["detail"], r.text


def test_a_second_nodes_code_that_fails_to_load_ends_the_run(client, host, tickets):
    more = [{"id": "S2", "type": "script", "settings": {"code": "def run(rows):\n    return rows\n1 / 0"}}]
    r = dry_run(client, spec("def run(rows):\n    return [1 for r in rows]", more=more,
                             edges=[{"source": "S", "output": "out", "target": "S2"}]))
    assert r.status_code == 400 and "Node 'S2': line 3: ZeroDivisionError" in r.json()["detail"], r.text
    assert not host.live and host.slots._value == 2


def test_a_row_error_goes_to_the_error_output_saying_why(client, host, tickets):
    code = "def run(rows):\n    return [{'_error': 'spam'} if 'spam' in r['body'] else len(r['body']) for r in rows]"
    out = dry_run(client, spec(code, more=[{"id": "E", "type": "set", "settings": {"fields": {"seen": "`1`"}}}],
                               edges=[{"source": "S", "output": "error", "target": "E"}])).json()
    assert out["nodes"]["S"]["failed"] == 1 and out["nodes"]["S"]["error"] == "spam"
    assert out["nodes"]["E"]["samples"][0]["_error"] == {"node": "S", "message": "spam"}
    # A result with more than _error is a result.
    out = dry_run(client, spec("def run(rows):\n    return [{'_error': 'x', 'n': 1} for r in rows]")).json()
    assert out["nodes"]["S"]["failed"] == 0
    code = "def run(rows):\n    return [{**r, '_error': 'spam'} if 'spam' in r['body'] else r for r in rows]"
    out = dry_run(client, spec(code, mode="page")).json()
    assert out["nodes"]["S"]["failed"] == 1 and out["nodes"]["S"]["rows_out"] == 4


@pytest.mark.parametrize("mode, code", [
    # A null or empty _error is no error: a DataFrame's nullable column, a field passed through.
    ("map", "def run(rows):\n    return [{'_error': None} for r in rows[:2]] + [{'_error': ''} for r in rows[2:]]"),
    ("page", "def run(rows):\n    return rows"),
])
def test_a_null_or_empty_error_is_no_row_error(client, host, tickets, mode, code):
    out = dry_run(client, spec(code, mode=mode, fields=["body", "_error"] if mode == "page" else [])).json()
    assert out["nodes"]["S"]["failed"] == 0 and out["nodes"]["S"]["rows_out"] == 5, out


def test_a_row_error_with_no_edge_from_error_fails_the_run(client, host, tickets):
    code = "def run(rows):\n    return [{'_error': 'spam'} if 'spam' in r['body'] else 1 for r in rows]"
    workflow = client.post("/workflows", json=spec(code)).json()
    run = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    done = until(lambda: (r := client.get(f"/workflows/runs/{run['id']}").json())["status"]
                 in ("succeeded", "failed") and r, what="the run")
    assert done["status"] == "failed" and "Node 'S': spam" in done["error"], done


def test_script_nodes_are_off_unless_the_operator_turns_them_on(client, tickets):
    r = client.post("/workflows", json=spec("def run(rows):\n    return rows"))
    assert r.status_code == 403 and "WORKFLOW_SCRIPTS" in r.json()["detail"]


@pytest.mark.parametrize("code, detail", [("def run(rows):\n  return [", "line 2"),
                                          ("def go(rows):\n  return rows", "defines no run(rows)")])
def test_code_that_cannot_run_is_refused_before_it_is_saved(client, host, tickets, code, detail):
    r = client.post("/workflows", json=spec(code))
    assert r.status_code == 400 and detail in r.json()["detail"]


def test_an_environment_not_set_up_is_refused_saying_how_to(client, host, tickets):
    r = client.post("/workflows", json=spec("def run(rows):\n  return rows", env="missing"))
    assert r.status_code == 503 and "setup-env" in r.json()["detail"]


def test_map_mode_gives_each_row_its_result_from_one_process_for_the_whole_run(client, host, tickets):
    # A count kept by the code: one process for the run's three pages, so the pages see 1, 2, 3.
    code = "pages = 0\ndef run(rows):\n    global pages\n    pages += 1\n    return [[pages, len(r['body'])] for r in rows]"
    body = spec(code, page_size=2, fields=["body"],
                more=[{"id": "W", "type": "table.write",
                       "settings": {"workspace": "sc", "table": "out", "fields": {"page": "S[0]", "n": "S[1]"}}}],
                edges=[{"source": "S", "output": "out", "target": "W"}])
    workflow = client.post("/workflows", json=body).json()
    run = client.post(f"/workflows/{workflow['id']}/run", json={}).json()
    done = until(lambda: (r := client.get(f"/workflows/runs/{run['id']}").json())["status"]
                 in ("succeeded", "failed") and r, what="the run")
    assert done["status"] == "succeeded", done
    rows = {r["id"]: (r["page"], r["n"]) for r in client.get("/db/sc/out").json()["rows"]}
    assert rows == {"1": (1, 5), "2": (1, 3), "3": (2, 11), "4": (2, 10), "5": (3, 2)}
    # Its process ended with the run, and gave back its place.
    assert not host.live and host.slots._value == 2


def test_map_mode_takes_only_the_fields_named_and_wants_a_result_per_row(client, host, tickets):
    out = dry_run(client, spec("def run(rows):\n    return [sorted(r) for r in rows]", fields=["body"])).json()
    assert out["nodes"]["S"]["samples"][0]["S"] == ["body"]
    r = dry_run(client, spec("def run(rows):\n    return rows[:1]"))
    assert r.status_code == 400 and "gave 1 results for 5 rows" in r.json()["detail"]
    assert not host.live


def test_page_mode_rows_go_on_in_place_of_the_pages(client, host, tickets):
    code = ("def run(rows):\n    kept = [r for r in rows if 'spam' not in r['body']]\n"
            "    return kept + [{'body': 'made', 'count': len(rows)}]")
    out = dry_run(client, spec(code, mode="page")).json()
    assert out["nodes"]["S"]["rows_in"] == 5 and out["nodes"]["S"]["rows_out"] == 5
    assert out["nodes"]["S"]["samples"][0]["_row"] == "1"  # a row it kept keeps its place
    assert not host.live


def test_an_error_says_the_line_of_the_code(client, host, tickets):
    r = dry_run(client, spec("def run(rows):\n    return [1 / 0 for r in rows]"))
    assert r.status_code == 400 and "line 2: ZeroDivisionError" in r.json()["detail"]


def test_a_page_past_its_timeout_stops_the_process(client, host, tickets):
    r = dry_run(client, spec("import time\ndef run(rows):\n    time.sleep(30)", timeout_s=0.5))
    assert r.status_code == 400 and "No answer after 0.5 s" in r.json()["detail"]
    assert not host.live and host.slots._value == 2


def test_without_the_sandbox_the_code_never_runs(client, host, tickets, tmp_path):
    marker = tmp_path / "ran"
    r = dry_run(client, spec(f"open({str(marker)!r}, 'w').write('x')\ndef run(rows):\n    return rows", env="bare"))
    assert r.status_code == 503 and "sandbox could not be applied" in r.json()["detail"]
    assert not marker.exists() and not host.live


# ------------------------------------------------------------------ ask()
class Labeller(FakeModel):
    """Labels a text POSITIVE; a text that is only "bad" it cannot do."""

    async def predict(self, request):
        self.calls["predict"] += 1
        await asyncio.sleep(self.predict_delay)
        if request.text == "bad":
            raise RuntimeError("cannot read this one")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}


@pytest.fixture
def labeller():
    with registered(Labeller, task="text-classification", ids=["test/labeller"]):
        yield


# Each row's label, or the error its input met.
LABELS = ("def run(rows):\n"
          "    out = ask('text-classification', 'test/labeller', [{'text': r['body']} for r in rows])\n"
          "    return [a.get('label') or a['error'] for a in out]")


def refusal(call):
    """Code whose each row gets what ``call`` (an ask) raised: the script sees a refusal and goes on."""
    return (f"def run(rows):\n    try:\n        {call}\n        return ['asked' for r in rows]\n"
            "    except RuntimeError as e:\n        return [str(e) for r in rows]")


def finished(client, run_id):
    return until(lambda: (r := client.get(f"/workflows/runs/{run_id}").json())["status"] in
                 ("succeeded", "failed", "cancelled") and r, what=f"run {run_id} to finish")


def test_ask_answers_each_input_with_its_result_or_its_error_and_keeps_the_models_revision(
        client, host, tickets, labeller, monkeypatch):
    from models import hub
    commit = "0123456789abcdef0123456789abcdef01234567"
    monkeypatch.setattr(hub, "commit_of", lambda repo_id, revision=None: commit)
    client.delete("/models/clear")  # loaded afresh, so its revision is read
    out = dry_run(client, spec(LABELS, models=["test/labeller"]))
    assert out.status_code == 200, out.text
    S = out.json()["nodes"]["S"]
    assert [row["S"] for row in S["samples"]][:3] == ["POSITIVE", "RuntimeError: cannot read this one", "POSITIVE"]
    assert S["revisions"] == {"test/labeller": [commit]}
    client.delete("/models/clear")


@pytest.mark.parametrize("models, call, said", [
    ([], "ask('text-classification', 'test/labeller', [{'text': 'x'}])", "not one of the node's models"),
    (["test/labeller"], "ask('text-classification', 'test/other', [{'text': 'x'}])", "'test/other' is not one"),
    # A malformed ask: what the parent cannot read as one.
    (["test/labeller"], "ask(None, 'test/labeller', [{'text': 'x'}])", "task"),
    (["test/labeller"], "ask('text-classification', 'test/labeller', 'x')", "inputs"),
])
def test_an_ask_the_node_does_not_allow_is_refused_inside_the_script(client, host, tickets, labeller, models, call,
                                                                     said):
    out = dry_run(client, spec(refusal(call), models=models))
    assert out.status_code == 200, out.text
    answer = out.json()["nodes"]["S"]["samples"][0]["S"]
    assert answer.startswith("ask() was refused") and said in answer, answer
    assert Labeller.instances == []  # no model was asked


def test_a_pages_asks_take_at_most_four_inputs_a_row(client, host, tickets, labeller):
    code = ("def run(rows):\n    first = ask('text-classification', 'test/labeller', [{'text': 'x'}] * (4 * len(rows)))\n"
            "    try:\n        ask('text-classification', 'test/labeller', [{'text': 'x'}])\n"
            "    except RuntimeError as e:\n        return [[len(first), str(e)] for r in rows]")
    out = dry_run(client, spec(code, models=["test/labeller"]))
    assert out.status_code == 200, out.text
    given, said = out.json()["nodes"]["S"]["samples"][0]["S"]
    assert given == 20 and "4 inputs a row" in said, said


def test_an_ask_line_past_its_cap_is_refused_and_the_script_goes_on(client, host, tickets, labeller, monkeypatch):
    monkeypatch.setattr(workflow_nodes, "ASK_BYTES", 1000)
    code = ("def run(rows):\n    try:\n        ask('text-classification', 'test/labeller', [{'text': 'x' * 2000}])\n"
            "    except RuntimeError as e:\n        said = str(e)\n"
            "    return [[said, ask('text-classification', 'test/labeller', [{'text': 'x'}])[0]['label']] for r in rows]")
    out = dry_run(client, spec(code, models=["test/labeller"]))
    assert out.status_code == 200, out.text
    said, label = out.json()["nodes"]["S"]["samples"][0]["S"]
    assert "1000 bytes" in said and label == "POSITIVE", said


def test_the_models_time_does_not_count_against_the_pages_timeout(client, host, tickets, labeller, monkeypatch):
    # S starts the process, so T's half second is its own code's and the model's three times that.
    monkeypatch.setattr(Labeller, "predict_delay", 1.5)
    code = "def run(rows):\n    label = ask('text-classification', 'test/labeller', [{'text': 'x'}])[0]['label']\n" \
           "    return [label for r in rows]"
    more = [{"id": "T", "type": "script", "settings": {"code": code, "models": ["test/labeller"], "timeout_s": 0.5}}]
    out = dry_run(client, spec("def run(rows):\n    return rows", more=more,
                               edges=[{"source": "S", "output": "out", "target": "T"}]))
    assert out.status_code == 200, out.text
    assert out.json()["nodes"]["T"]["samples"][0]["T"] == "POSITIVE"


# Every ask counts against the page's cap, an empty, malformed or oversized one too: a flood of them ends.
FLOOD = ("def run(rows):\n    said = []\n    for _ in range(1000):\n        try:\n            {call}\n"
         "            said.append('ok')\n        except RuntimeError as e:\n            said.append(str(e))\n"
         "    return [[said.count('ok'), said[-1]] for r in rows]")


@pytest.mark.parametrize("call, passed", [
    ("ask('text-classification', 'test/labeller', [])", 20),
    ("ask(None, 'test/labeller', [])", 0),
    ("ask('text-classification', 'test/labeller', [{'text': 'x' * 20_000}])", 0),
])
def test_a_flood_of_asks_is_stopped_by_the_pages_cap(client, host, tickets, labeller, monkeypatch, call, passed):
    monkeypatch.setattr(workflow_nodes, "ASK_BYTES", 10_000)
    out = dry_run(client, spec(FLOOD.format(call=call), models=["test/labeller"]))
    assert out.status_code == 200, out.text
    ok, last = out.json()["nodes"]["S"]["samples"][0]["S"]
    assert ok == passed and "4 inputs a row" in last, last


def test_a_refusal_the_script_is_told_is_cut_short(client, host, tickets, labeller):
    out = dry_run(client, spec(refusal("ask('text-classification', 'm' * 100_000, [])"), models=["test/labeller"]))
    assert out.status_code == 200, out.text
    said = out.json()["nodes"]["S"]["samples"][0]["S"]
    assert said.startswith("ask() was refused: 'mmm") and len(said) < 2100, said[:100]


def test_an_ask_while_the_code_loads_fails_the_node(client, host, tickets, labeller):
    r = dry_run(client, spec("ask('text-classification', 'test/labeller', [])\ndef run(rows):\n    return rows",
                             models=["test/labeller"]))
    assert r.status_code == 400 and "not while the code loads" in r.json()["detail"], r.text


def test_a_node_named_input_gets_its_asks_errors(client, host, tickets, labeller):
    body = spec(LABELS, models=["test/labeller"])
    body["nodes"][1]["id"] = "input"
    body["edges"][0]["target"] = "input"
    out = dry_run(client, body)
    assert out.status_code == 200, out.text
    assert out.json()["nodes"]["input"]["samples"][1]["input"] == "RuntimeError: cannot read this one"


# Code that writes to the service's channel itself: the one pipe past stderr.
CHANNEL = ("import json, os, stat, sys\n"
           "def pipe(fd):\n    try:\n        return stat.S_ISFIFO(os.fstat(fd).st_mode)\n    except OSError:\n"
           "        return False\n"
           "channel = next(fd for fd in range(3, 64) if pipe(fd))\n"
           "def say(line):\n    with open(channel, 'wb', closefd=False) as f:\n        f.write(line)\n"
           "DEEP = b'[' * 200_000 + b']' * 200_000\n")


def test_a_line_nested_too_deep_to_read_is_refused_not_an_internal_error(client, host, tickets, labeller):
    asked = CHANNEL + ("def run(rows):\n    say(b'{\"ask\": ' + DEEP + b'}\\n')\n"
                       "    said = json.loads(sys.stdin.readline())['error']\n    return [said for r in rows]")
    out = dry_run(client, spec(asked, models=["test/labeller"]))
    assert out.status_code == 200 and "nested too deep" in out.json()["nodes"]["S"]["samples"][0]["S"], out.text
    rows = CHANNEL + "def run(rows):\n    say(b'{\"rows\": ' + DEEP + b'}\\n')\n    return rows"
    r = dry_run(client, spec(rows))
    assert r.status_code == 400 and "nested too deep" in r.json()["detail"], r.text


def test_a_model_outside_allowed_models_is_refused_on_save_and_ends_a_run(client, host, tickets, labeller,
                                                                          monkeypatch):
    # test_allowed_models.py finds fields named model or model_id; a Script node's are its models.
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["test/labeller"])
    r = client.post("/workflows", json=spec(LABELS, models=["test/labeller", "test/other"]))
    assert r.status_code == 403, r.text
    workflow = client.post("/workflows", json=spec(LABELS, models=["test/labeller"])).json()
    # Taken out of the list once the run was asked for: a run is checked when it is asked for, not when it starts.
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["allowed/model"])
    tasks = client.app.state.tasks
    run = client.portal.call(functools.partial(tasks.submit, "workflow", ref=workflow["id"], params={}, retries=2))
    done = finished(client, run["id"])
    assert done["status"] == "failed" and "refused" in done["error"], done
    assert client.portal.call(tasks.lookup, run["id"])["retried"] == 0
    assert not host.live and host.slots._value == 2


def test_a_busy_model_ends_the_page_and_the_run_is_tried_again(client, host, tickets, labeller, monkeypatch):
    calls = []

    async def busy_once(self, request):
        calls.append(request.text)
        if len(calls) == 3:
            raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}

    monkeypatch.setattr(Labeller, "predict", busy_once)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 1)
    body = spec(LABELS, models=["test/labeller"], page_size=1,
                more=[{"id": "W", "type": "table.write",
                       "settings": {"workspace": "sc", "table": "asked", "fields": {"label": "S"}}}],
                edges=[{"source": "S", "output": "out", "target": "W"}])
    workflow = client.post("/workflows", json=body).json()
    done = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert done["status"] == "succeeded", done
    assert len(calls) == 6  # the pages before the busy one are not asked again
    assert {r["label"] for r in client.get("/db/sc/asked").json()["rows"]} == {"POSITIVE"}
    assert not host.live and host.slots._value == 2


def test_an_invokes_asks_are_held_to_the_nodes_models_not_the_keys(client, host, tickets, labeller, own_db,
                                                                    monkeypatch):
    code = ("def run(rows):\n    try:\n        ask('text-classification', 'someone/else', [{'text': 'x'}])\n"
            "    except RuntimeError as e:\n        said = str(e)\n"
            "    labels = ask('text-classification', 'test/labeller', [{'text': r['body']} for r in rows])\n"
            "    return [[a['label'], said] for a in labels]")
    workflow = client.post("/workflows", json={**spec(code, models=["test/labeller"]), "invokable": True}).json()
    keys = ClientKeys(own_db)
    monkeypatch.setattr(client.app.state, "client_keys", keys)
    _, token = keys._make("worker", grants=Grants(models=["someone/else"]))
    as_key = {"Authorization": f"Bearer {token}"}
    r = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": [{"body": "lovely"}]}, headers=as_key)
    assert r.status_code == 200, r.text
    label, said = r.json()["rows"][0]["S"]
    assert label == "POSITIVE" and "'someone/else' is not one of the node's models" in said
    # And to ALLOWED_MODELS.
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["someone/else"])
    r = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": [{"body": "lovely"}]}, headers=as_key)
    assert r.status_code == 403, r.text


async def started(host, code, timeout=10):
    """A process of the scripts environment with ``code`` loaded as node S."""
    harness = await host.start("scripts", timeout)
    await harness.load("S", code, timeout)
    return harness


def test_a_process_is_left_for_nobody_when_a_page_is_cancelled(envs, work_dir):
    async def go():
        host = ScriptHost(True, envs, processes=1, work_dir=work_dir)
        harness = await started(host, "import time\ndef run(rows):\n    time.sleep(30)")
        page = asyncio.ensure_future(harness.page("S", [{}], {}, 10, None))
        await asyncio.sleep(0.2)
        page.cancel()
        with pytest.raises(asyncio.CancelledError):
            await page
        assert await harness.process.wait() < 0  # killed
        await harness.close()
        assert host.slots._value == 1 and not harness.workdir.exists()

    asyncio.run(go())


def test_a_cancel_while_the_run_ends_leaves_no_process_behind(envs, work_dir):
    async def go():
        host, scope = ScriptHost(True, envs, processes=2, work_dir=work_dir), Scope()
        kept = [await scope.keep(env, lambda: host.start("scripts", 10)) for env in ("a", "b")]
        closing = asyncio.ensure_future(scope.close())
        await asyncio.sleep(0)
        closing.cancel()
        with pytest.raises(asyncio.CancelledError):
            await closing
        await until_async(lambda: host.slots._value == 2 and not any(h.workdir.exists() for h in kept),
                          what="both processes ended")
        assert not host.live and all(h.process.returncode is not None for h in kept)

    asyncio.run(go())


def test_a_process_whose_service_died_ends_itself(envs, work_dir):
    # A stand-in for the service starts a busy script in a session of its own, as Harness.start does, then dies.
    python, harness = envs / "scripts" / "bin" / "python", Path(scripts.__file__).with_name("script_harness.py")
    service = f"""
import json, subprocess
p = subprocess.Popen([{str(python)!r}, "-I", "-B", {str(harness)!r}, {str(work_dir)!r}], stdin=subprocess.PIPE,
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True)
load = {{"load": {{"node": "S", "code": "def run(rows):\\n    while True: pass"}}}}
p.stdin.write(json.dumps(load).encode() + b"\\n" + b'{{"node": "S", "rows": [{{}}], "params": {{}}}}\\n')
p.stdin.flush()
assert [json.loads(p.stdout.readline()) for _ in "ab"] == [{{"ready": True}}] * 2  # the sandbox, then the code
print(p.pid)
"""
    pid = int(subprocess.run([sys.executable, "-c", service], capture_output=True, check=True, timeout=30).stdout)

    def alive():
        try:
            os.kill(pid, 0)
            return True
        except ProcessLookupError:
            return False

    try:
        until(lambda: not alive(), what="the orphaned process to end")
    finally:
        if alive():
            os.kill(pid, signal.SIGKILL)


def test_a_folder_the_code_made_undeletable_is_named_in_the_log(envs, work_dir, caplog):
    code = "import os\nos.makedirs('locked/in')\nos.chmod('locked', 0)\ndef run(rows):\n    return rows"

    async def go():
        harness = await started(ScriptHost(True, envs, processes=1, work_dir=work_dir), code)
        await harness.close()
        return harness.workdir

    workdir = asyncio.run(go())
    try:
        assert workdir.exists() and str(workdir) in caplog.text
    finally:
        (workdir / "locked").chmod(0o700)


def test_a_process_that_left_its_channel_full_is_closed(envs, work_dir, monkeypatch):
    # More than twice the line limit left unread after its answer: the service stops reading the pipe.
    monkeypatch.setattr(scripts, "LINE_LIMIT", 1024)
    code = CHANNEL + "import threading\ndef run(rows):\n    threading.Timer(0.1, os.write, (channel, b'x' * 50_000)).start()\n" \
                     "    return rows"

    async def go():
        harness = await started(ScriptHost(True, envs, processes=1, work_dir=work_dir), code)
        assert await harness.page("S", [{}], {}, 10, None) == [{}]
        await asyncio.sleep(0.5)
        await asyncio.wait_for(harness.close(), 5)
        return harness

    assert not asyncio.run(go()).workdir.exists()


def test_folders_left_by_a_service_that_died_go_at_startup():
    leftover = Path(app_module.Config.SCRIPTS_DIR) / "script-left"
    leftover.mkdir(parents=True, exist_ok=True)
    with TestClient(app_module.app):
        assert not leftover.exists()


def test_no_file_the_code_writes_grows_past_the_cap(envs, work_dir):
    code = "import resource\ndef run(rows):\n    return [{'cap': resource.getrlimit(resource.RLIMIT_FSIZE)}]"

    async def go():
        harness = await started(ScriptHost(True, envs, processes=1, work_dir=work_dir), code)
        try:
            return await harness.page("S", [{}], {}, 10, None)
        finally:
            await harness.close()

    hard = resource.getrlimit(resource.RLIMIT_FSIZE)[1]  # under ulimit -f, the cap is that
    cap = FILE_BYTES if hard == resource.RLIM_INFINITY else min(FILE_BYTES, hard)
    assert asyncio.run(go()) == [{"cap": [cap, cap]}]


# ---------------------------------------------------------------------------------------------------------- spares
def site_packages(envs, env="scripts"):
    return next((envs / env / "lib").glob("python*/site-packages"))


async def used(host, code="def run(rows):\n    return rows"):
    """What a run's page of one row gives from ``code``, in a process of the scripts environment, ended after."""
    harness = await started(host, code)
    try:
        return await harness.page("S", [{}], {}, 10, None)
    finally:
        await harness.close()


def test_a_spare_imports_the_codes_imports_and_forgets_them_when_it_dies_importing(envs, work_dir):
    site = site_packages(envs)
    # Whether the code imported it, or something before the code came.
    (site / "spare_probe.py").write_text("import inspect\n"
                                         "BY_CODE = any(f.filename == '<script>' for f in inspect.stack())\n")
    (site / "spare_dies.py").write_text("import os\nos._exit(1)\n")
    code = "import spare_probe\ndef run(rows):\n    return [not spare_probe.BY_CODE]"

    async def go():
        host = ScriptHost(True, envs, processes=1, work_dir=work_dir, spares=1)
        assert await used(host, code) == [False]
        await host.refill()
        [spare] = host.kept["scripts"]
        assert await used(host, code) == [True]  # the spare's, which imported it before the code came
        assert spare.process.returncode is not None and host.slots._value == 1  # used once
        host.imports["scripts"] = ["spare_dies"]
        await host.refill()
        assert "scripts" not in host.imports and not host.kept["scripts"] and host.slots._value == 1
        await host.refill()
        assert len(host.kept["scripts"]) == 1  # the next starts without them
        await host.close()
        assert host.slots._value == 1 and not spare.workdir.exists()

    asyncio.run(go())


def test_spares_give_their_place_to_a_run_and_wait_for_none(envs, work_dir):
    async def go():
        host = ScriptHost(True, envs, processes=1, work_dir=work_dir, spares=1)
        await used(host)
        await host.refill()
        [spare] = host.kept["scripts"]
        assert host.slots._value == 0
        # Another environment's run takes the spare's place at once, not after SLOT_WAIT_S.
        harness = await asyncio.wait_for(host.start("other", 10), 5)
        assert spare.process.returncode is not None and not host.kept["scripts"]
        await asyncio.wait_for(host.refill(), 5)  # no place free: none started, none waited for
        assert not any(host.kept.values())
        await harness.close()
        await host.refill()
        assert sum(map(len, host.kept.values())) == 1
        await host.close()
        assert host.slots._value == 1

    asyncio.run(go())


def test_a_spare_started_before_its_environment_was_set_up_again_is_never_used(envs, work_dir):
    async def go():
        host = ScriptHost(True, envs, processes=2, work_dir=work_dir, spares=1)
        await used(host)
        await host.refill()
        [spare] = host.kept["scripts"]
        os.utime(envs / "scripts" / ".ready")  # set up again
        harness = await host.start("scripts", 10)
        assert harness is not spare and spare.process.returncode is not None
        await harness.close()
        assert host.slots._value == 2

    asyncio.run(go())


def test_spares_end_once_their_environment_is_idle_and_none_start_unless_asked_for(envs, work_dir, monkeypatch):
    async def go():
        host = ScriptHost(True, envs, processes=2, work_dir=work_dir, spares=2)
        await used(host)
        await host.refill()
        spares = host.kept["scripts"]
        assert len(spares) == 2 and host.slots._value == 0
        monkeypatch.setattr(scripts, "IDLE_S", 0)
        await host.refill()
        assert not host.kept and not host.used and host.slots._value == 2
        assert all(s.process.returncode is not None and not s.workdir.exists() for s in spares)
        none = ScriptHost(True, envs, processes=2, work_dir=work_dir)  # SCRIPT_SPARES=0
        await used(none, "import json\ndef run(rows):\n    return rows")
        await none.refill()
        assert not none.kept.get("scripts") and not none.imports and none.slots._value == 2

    asyncio.run(go())


def test_the_service_ends_its_spares_at_shutdown(envs, work_dir, monkeypatch):
    host = app_module.app.state.workflows.scripts
    monkeypatch.setattr(Config, "WORKFLOW_SCRIPTS", True)
    for name, value in (("enabled", True), ("envs_dir", envs), ("work_dir", work_dir), ("spares", 1)):
        monkeypatch.setattr(host, name, value)
    with TestClient(app_module.app) as c:
        c.portal.call(used, host)
        until(lambda: host.kept.get("scripts"), what="the refill loop started a spare")
        [spare] = host.kept["scripts"]
    assert spare.process.returncode is not None and not spare.workdir.exists() and not host.kept


def test_no_refill_loop_runs_while_scripts_are_off(monkeypatch):
    names = []

    def every(seconds, fn, name, first=0.0):
        names.append(name)
        return asyncio.sleep(3600)

    monkeypatch.setattr(app_module, "every", every)
    with TestClient(app_module.app):
        assert names and not any("spares" in name for name in names)


def test_a_spare_imports_the_leading_imports_of_each_code_loaded_there(envs, work_dir, monkeypatch):
    # What the code does before an import (an environment variable a module reads as it is imported) stays first.
    first = ('"""Doc."""\nimport os\nfrom json import loads\nos.environ["X"] = "1"\nimport csv\n'
             'def run(rows):\n    return rows')

    async def go():
        host = ScriptHost(True, envs, processes=1, work_dir=work_dir, spares=1)
        await used(host, first)
        await used(host, "import os, re\ndef run(rows):\n    return rows")
        assert host.imports["scripts"] == ["os", "json", "re"]
        monkeypatch.setattr(scripts, "IMPORTS_KEPT", 4)
        await used(host, "import abc, ast\ndef run(rows):\n    return rows")
        assert host.imports["scripts"] == ["os", "json", "re", "abc"]

    asyncio.run(go())


def test_a_spare_ended_by_a_run_and_by_the_refill_at_once_gives_its_place_back_once(envs, work_dir):
    async def go():
        host = ScriptHost(True, envs, processes=4, work_dir=work_dir, spares=2)
        await used(host)
        await host.refill()
        os.utime(envs / "scripts" / ".ready")  # both stale
        refill = asyncio.ensure_future(host.refill())
        await asyncio.sleep(0)  # the refill ends the first
        harness = await host.start("scripts", 10)  # the run ends the second
        await refill
        await harness.close()
        await host.close()
        assert host.slots._value == 4

    asyncio.run(go())


def test_a_run_takes_the_place_of_a_spare_still_starting(envs, work_dir):
    (site_packages(envs) / "spare_slow.py").write_text("import time\ntime.sleep(5)\n")

    async def go():
        host = ScriptHost(True, envs, processes=1, work_dir=work_dir, spares=1)
        await used(host)
        host.imports["scripts"] = ["spare_slow"]
        refill = asyncio.ensure_future(host.refill())
        await asyncio.sleep(0.3)  # the spare holds the one place, importing
        harness = await asyncio.wait_for(host.start("other", 10), 2)
        await refill
        assert not host.kept.get("scripts")
        await harness.close()
        await host.close()
        assert host.slots._value == 1

    asyncio.run(go())


def test_a_spare_is_kept_while_its_environment_stays_as_it_was_whatever_the_clock(envs, work_dir):
    ready = envs / "other" / ".ready"
    before = ready.stat().st_mtime
    os.utime(ready, (time.time() + 3600,) * 2)  # set up "in the future": a clock that was ahead, a restored volume

    async def go():
        host = ScriptHost(True, envs, processes=2, work_dir=work_dir, spares=1)
        await (await host.start("other", 10)).close()
        await host.refill()
        [spare] = host.kept["other"]
        await host.refill()
        assert host.kept["other"] == [spare]
        harness = await host.start("other", 10)
        assert harness is spare
        await harness.close()

    try:
        asyncio.run(go())
    finally:
        os.utime(ready, (before, before))


def test_an_environment_forgotten_when_a_spare_cannot_start_ends_the_spares_it_had(envs, work_dir, monkeypatch):
    async def go():
        host = ScriptHost(True, envs, processes=4, work_dir=work_dir, spares=1)
        await used(host)
        await host.refill()
        [spare] = host.kept["scripts"]
        host.spares = 2

        async def failing(*args, **kwargs):
            raise Unavailable("A script's process could not start: too many open files")

        monkeypatch.setattr(scripts.Harness, "start", failing)
        await host.refill()
        assert "scripts" not in host.used and not host.kept.get("scripts") and host.slots._value == 4
        assert spare.process.returncode is not None

    asyncio.run(go())


# ------------------------------------------------------------- the real sandbox
REAL = procs.env_python(PROJECT_ROOT / "envs", "scripts")


@pytest.mark.skipif(REAL is None, reason="the scripts environment is not set up (scripts/setup_job_env.sh scripts)")
def test_the_sandbox_keeps_the_code_off_files_the_network_programs_and_the_clipboard(tmp_path, work_dir):
    secret = tmp_path / ".env"
    secret.write_text("API_KEY=secret")
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    code = f"""
import ctypes, os, socket, subprocess, sys, threading
import polars

def clipboard_service():  # as an app reading the clipboard looks it up, with no program started
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    port = ctypes.c_uint(0)
    lib.bootstrap_look_up.argtypes = [ctypes.c_uint, ctypes.c_char_p, ctypes.POINTER(ctypes.c_uint)]
    if lib.bootstrap_look_up(ctypes.c_uint.in_dll(lib, "bootstrap_port"), b"com.apple.pasteboard.1", ctypes.byref(port)):
        raise PermissionError("denied")

def polars_on_threads():
    polars.DataFrame({{"a": range(1000)}}).write_parquet("a.parquet")
    sums = []
    threads = [threading.Thread(target=lambda: sums.append(polars.read_parquet("a.parquet")["a"].sum()))
               for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sums == [499500] * 8

def attempt(work):
    try:
        work()
        return "allowed"
    except Exception as e:
        return type(e).__name__

def run(rows):
    return [{{
        "read a file outside": attempt(lambda: open({str(secret)!r}).read()),
        "read the service's code": attempt(lambda: open({str(SOURCE_ROOT / "workflows" / "scripts.py")!r}).read()),
        "list the home folder": attempt(lambda: os.listdir({os.path.expanduser("~")!r})),
        "write outside": attempt(lambda: open({str(tmp_path / "written")!r}, "w").write("x")),
        "connect to this host": attempt(lambda: socket.create_connection(("127.0.0.1", {port}), timeout=2)),
        "connect out": attempt(lambda: socket.create_connection(("1.1.1.1", 80), timeout=2)),
        "look a name up": attempt(lambda: socket.getaddrinfo("example.org", 80)),
        "a program it starts reads a file outside":
            attempt(lambda: subprocess.run(["/bin/cat", {str(secret)!r}], check=True, capture_output=True)),
        "start a program": attempt(lambda: subprocess.run(["/usr/bin/true"], check=True)),
        "become a program": attempt(lambda: os.execv("/usr/bin/true", ["true"])),  # if allowed, the page never answers
        "read the clipboard": attempt(lambda: subprocess.run(["/usr/bin/pbpaste"], check=True, capture_output=True)),
        "reach the clipboard's service": attempt(clipboard_service),
        "write its own folder": attempt(lambda: open("mine", "w").write("x")),
        "polars, threads and parquet": attempt(polars_on_threads),
        "environment": sorted(os.environ),
    }}]
"""

    async def go():
        host = ScriptHost(True, PROJECT_ROOT / "envs", processes=1, work_dir=work_dir)
        try:
            harness = await started(host, code, 60)
        except Unavailable as e:
            pytest.skip(f"no sandbox here: {e}")
        try:
            return (await harness.page("S", [{}], {}, 30, None))[0]
        finally:
            await harness.close()

    try:
        found = asyncio.run(go())
    finally:
        listener.close()
    environment = found.pop("environment")
    assert found.pop("write its own folder") == found.pop("polars, threads and parquet") == "allowed"
    if sys.platform != "darwin":  # Landlock has no rule for programs or the clipboard (script_harness.py)
        for name in ("start a program", "become a program", "read the clipboard", "reach the clipboard's service"):
            found.pop(name)
    assert [name for name, outcome in found.items() if outcome == "allowed"] == []
    assert not (tmp_path / "written").exists()
    assert "API_KEY" not in environment and not any(name.startswith("HF_") for name in environment)


# ---------------------------------------------------------------------------------------------------- custom nodes
SHOUT = {"name": "shout", "label": "Shout", "description": "The body in capitals, then a mark",
         "code": "def run(rows, params):\n    return [r['body'].upper() + params['mark'] for r in rows]",
         "params": {"type": "object", "properties": {"mark": {"type": "string", "default": "!", "maxLength": 3}}},
         "fields": ["body"]}
LOUD = {"id": "W", "type": "table.write", "settings": {"workspace": "sc", "table": "loud", "fields": {"loud": "S"}}}


def save_node(client, node=SHOUT, **changes):
    return client.put(f"/workflows/custom-nodes/{node['name']}", json={**node, **changes})


def with_custom(name="shout", write=True, **params):
    """A workflow of the tickets through a node of the custom node ``name``, given ``params``, into sc/loud."""
    nodes = [{"id": "A", "type": "table.read", "settings": {"workspace": "sc", "table": "tickets"}},
             {"id": "S", "type": "custom", "settings": {"node": name, "params": params}}, *([LOUD] if write else [])]
    edges = [{"source": "A", "output": "out", "target": "S"}, *([{"source": "S", "target": "W"}] if write else [])]
    return {"name": "Custom", "page_size": 2, "nodes": nodes, "edges": edges}


def loud(client):
    return {r["id"]: r["loud"] for r in client.get("/db/sc/loud").json()["rows"]}


@pytest.fixture
def shout(client, host):
    """SHOUT saved; the workflows that use a custom node, and it, deleted after."""
    assert save_node(client).status_code == 200
    yield SHOUT["name"]
    for workflow in client.get("/workflows", params={"limit": 200}).json()["workflows"]:
        if any(node["type"] == "custom" for node in workflow["nodes"]):
            client.delete(f"/workflows/{workflow['id']}")
    for name in (SHOUT["name"], "whisper", "label_it"):
        client.delete(f"/workflows/custom-nodes/{name}")


def test_an_invoke_through_a_custom_node_takes_a_spare_started_before_it(client, host, shout, tickets, monkeypatch):
    monkeypatch.setattr(host, "spares", 1)
    pid = "import os\ndef run(rows, params):\n    return [os.getpid() for r in rows]"
    assert save_node(client, code=pid).status_code == 200
    workflow = client.post("/workflows", json={**with_custom(write=False), "invokable": True}).json()

    def invoke():
        r = client.post(f"/workflows/{workflow['id']}/invoke", json={"rows": [{"body": "hi"}]})
        assert r.status_code == 200, r.text
        return r.json()["rows"][0]["S"]

    invoke()  # its environment is used from now on, and the code's imports known
    assert host.imports["scripts"] == ["os"]
    client.portal.call(host.refill)
    [spare] = host.kept["scripts"]
    assert invoke() == spare.process.pid
    assert spare.process.returncode is not None and not host.kept["scripts"] and host.slots._value == 2


def test_a_custom_node_is_saved_listed_replaced_and_deleted(client, shout):
    got = client.get("/workflows/custom-nodes/shout").json()
    assert got["code"] == SHOUT["code"] and got["params"] == SHOUT["params"] and got["mode"] == "map", got
    assert save_node(client, {**SHOUT, "name": "whisper", "label": "Whisper"}).status_code == 200
    assert save_node(client, label="Louder").json()["label"] == "Louder"
    first = client.get("/workflows/custom-nodes", params={"limit": 1}).json()
    assert len(first["nodes"]) == 1 and first["next"], first
    names, after = [n["name"] for n in first["nodes"]], first["next"]
    while after:
        page = client.get("/workflows/custom-nodes", params={"limit": 1, "cursor": after}).json()
        names, after = names + [n["name"] for n in page["nodes"]], page.get("next")
    assert {"shout", "whisper"} <= set(names) and len(names) == len(set(names))
    # The list is of summaries: a node's code and params are its own GET's.
    assert "code" not in first["nodes"][0] and "params" not in first["nodes"][0]
    assert client.delete("/workflows/custom-nodes/whisper").status_code == 204
    assert client.get("/workflows/custom-nodes/whisper").status_code == 404
    assert client.delete("/workflows/custom-nodes/whisper").status_code == 404


def test_custom_nodes_are_saved_only_while_scripts_are_on(client):
    r = save_node(client)
    assert r.status_code == 403 and "WORKFLOW_SCRIPTS" in r.json()["detail"], r.text


@pytest.mark.parametrize("changes, status, said", [
    ({"code": "def run(rows):\n  return ["}, 400, "line 2"),
    ({"code": "async def run(rows):\n  return rows"}, 400, "plain def"),
    ({"code": "def go(rows):\n  return rows"}, 400, "defines no run(rows)"),
    ({"params": {"type": "string"}}, 422, "JSON Schema of an object"),
    ({"params": {"type": "object", "properties": {"_x": {}}}}, 422, "Bad parameter name"),
    ({"models": ["test/other"]}, 403, "ALLOWED_MODELS"),
    ({"name": "other", "path": "shout"}, 400, "names 'other'"),
    ({"name": "new"}, 422, "new"),  # the Custom nodes tab's #/custom-nodes/new
])
def test_a_custom_node_that_cannot_run_is_refused_on_save(client, host, monkeypatch, changes, status, said):
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["test/labeller"])
    path = changes.pop("path", changes.get("name", "shout"))
    r = client.put(f"/workflows/custom-nodes/{path}", json={**SHOUT, **changes})
    assert r.status_code == status and said in str(r.json()["detail"]), r.text


def test_a_custom_node_is_in_the_palette_with_a_form_of_its_params(client, shout):
    entries = {t["key"]: t for t in client.get("/workflows/nodes").json()["nodes"]}
    assert entries["script"]["type"] == "script" and "custom" not in entries
    mine = entries["custom:shout"]
    assert (mine["type"], mine["label"], mine["description"]) == ("custom", "Shout", SHOUT["description"])
    assert mine["outputs"] == ["out", "error"] and mine["result"] and not mine["source"]
    assert mine["settings"]["properties"]["node"]["const"] == "shout"
    assert mine["settings"]["properties"]["params"] == SHOUT["params"]


def test_a_workflow_runs_a_custom_node_as_the_script_it_stands_for(client, shout, tickets):
    workflow = client.post("/workflows", json=with_custom(mark="?")).json()
    # Saved as it was sent: the editor draws the custom node.
    assert client.get(f"/workflows/{workflow['id']}").json()["nodes"][1]["type"] == "custom"
    done = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert done["status"] == "succeeded", done
    assert loud(client) == {"1": "GREAT?", "2": "BAD?", "3": "FINE THANKS?", "4": "SPAM OFFER?", "5": "OK?"}
    # The run keeps the spec as saved, so its runs compare with the workflow's, and beside it the Script each custom
    # node ran as, with the params it was given (and the schema's defaults).
    assert done["spec"]["nodes"][1]["type"] == "custom", done["spec"]
    ran = done["resolved"]["S"]
    assert ran["code"] == SHOUT["code"] and ran["params"] == {"mark": "?"} and ran["fields"] == ["body"], ran
    out = dry_run(client, with_custom(write=False)).json()
    assert out["nodes"]["S"]["samples"][0]["S"] == "GREAT!"


@pytest.mark.parametrize("body, status, said", [
    (with_custom(mark="!!!!"), 400, "Node 'S': Parameter 'mark'"),
    (with_custom(loudness=3), 400, "Unknown parameter 'loudness'"),
    (with_custom(name="nobody"), 404, "no custom node 'nobody'"),
])
def test_a_workflow_is_refused_a_custom_node_it_cannot_run(client, shout, tickets, body, status, said):
    r = client.post("/workflows", json=body)
    assert r.status_code == status and said in r.json()["detail"], r.text


def test_the_script_checks_cover_a_custom_node(client, shout, tickets):
    assert save_node(client, env="missing").status_code == 200
    r = client.post("/workflows", json=with_custom())
    assert r.status_code == 503 and "setup-env" in r.json()["detail"], r.text


def test_a_run_keeps_the_code_it_started_with_and_an_edit_changes_later_runs(client, shout, tickets, labeller,
                                                                              monkeypatch):
    node = {"name": "label_it", "models": ["test/labeller"], "fields": ["body"],
            "code": ("def run(rows):\n    out = ask('text-classification', 'test/labeller', "
                     "[{'text': r['body']} for r in rows])\n    return [a.get('label') or 'none' for a in out]")}
    assert save_node(client, node).status_code == 200
    calls = []

    async def busy_once(self, request):
        """The third row's model is busy: the run is tried again from its last page, the node edited meanwhile."""
        calls.append(request.text)
        if len(calls) == 3:
            v2 = CustomNode(**{**node, "code": "def run(rows):\n    return ['v2' for r in rows]"})
            await client.app.state.workflows.save_node(v2)
            raise Unavailable("No room for the model within MODEL_WAIT_TIMEOUT")
        return {"label": "POSITIVE", "confidence": 0.9, "scores": {"POSITIVE": 0.9}}

    monkeypatch.setattr(Labeller, "predict", busy_once)
    monkeypatch.setitem(workflow_runner.ON_BUSY, "retry_delay_s", 1)
    workflow = client.post("/workflows", json=with_custom("label_it")).json()
    done = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    # The second page of two asked again (and none of v2's code, which asks nothing), the third with v1's code too.
    assert done["status"] == "succeeded" and len(calls) == 7, done
    assert set(loud(client).values()) == {"POSITIVE"}
    again = finished(client, client.post(f"/workflows/{workflow['id']}/run", json={}).json()["id"])
    assert again["status"] == "succeeded" and set(loud(client).values()) == {"v2"}, again


def test_a_custom_node_a_workflow_uses_is_not_deleted(client, shout, tickets):
    workflow = client.post("/workflows", json=with_custom()).json()
    r = client.delete("/workflows/custom-nodes/shout")
    assert r.status_code == 409 and "Custom" in r.json()["detail"], r.text
    assert client.delete(f"/workflows/{workflow['id']}").status_code == 204
    assert client.delete("/workflows/custom-nodes/shout").status_code == 204


def test_a_params_schema_with_defs_keeps_them_where_its_refs_point(client, shout):
    params = {"type": "object", "properties": {"mark": {"$ref": "#/$defs/mark"}},
              "$defs": {"mark": {"type": "string", "default": "!"}}}
    assert save_node(client, params=params).status_code == 200
    entry = {t["key"]: t for t in client.get("/workflows/nodes").json()["nodes"]}["custom:shout"]["settings"]
    # Nested under params, #/$defs would point at the settings' own root: they go there.
    assert entry["$defs"] == params["$defs"] and "$defs" not in entry["properties"]["params"]
    assert entry["properties"]["params"]["properties"]["mark"] == {"$ref": "#/$defs/mark"}


def test_a_node_whose_params_a_workflow_gives_no_longer_fit_is_not_saved(client, shout, tickets):
    workflow = client.post("/workflows", json=with_custom(mark="?")).json()
    narrower = {"type": "object", "properties": {"mark": {"type": "string", "enum": ["!"]}}}
    r = save_node(client, params=narrower)
    assert r.status_code == 409 and "'Custom'" in r.json()["detail"], r.text
    # Its code, or a schema the workflow's params still fit, may change.
    assert save_node(client, code="def run(rows, params):\n    return ['x' for r in rows]").status_code == 200
    assert save_node(client, params={**narrower, "properties": {"mark": {"type": "string"}}}).status_code == 200
    assert client.get(f"/workflows/{workflow['id']}").status_code == 200


def test_a_runs_first_start_checks_the_custom_nodes_as_they_are_then(client, shout, tickets):
    """A node edited after the run was asked for: its start checks the Scripts it resolves to, as a save does."""
    more = [{"id": f"S{i}", "type": "custom", "settings": {"node": f"env{i}"}} for i in (2, 3)]
    for i in (2, 3):
        assert save_node(client, {**SHOUT, "name": f"env{i}"}).status_code == 200
    body = with_custom(write=False)
    body["nodes"] += more
    body["edges"] += [{"source": "S", "target": "S2"}, {"source": "S2", "target": "S3"}]
    workflow = client.post("/workflows", json=body).json()
    for i in (2, 3):  # three environments, where two scripts run at once
        assert save_node(client, {**SHOUT, "name": f"env{i}"}, env=f"env{i}").status_code == 200
    tasks = client.app.state.tasks
    run = client.portal.call(functools.partial(tasks.submit, "workflow", ref=workflow["id"], params={}))
    done = finished(client, run["id"])
    assert done["status"] == "failed" and "3 environments" in done["error"], done
    client.delete(f"/workflows/{workflow['id']}")
    for i in (2, 3):
        client.delete(f"/workflows/custom-nodes/env{i}")
