"""The AGENTS.md rules a pattern can check, as ast-grep rules (tests/patterns/rules/, configured by sgconfig.yml).
A deliberate exception says why in a comment, then `# ast-grep-ignore: <rule id>` on the line above it; a stale
one is reported too."""

import json
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def ast_grep(*args: str) -> subprocess.CompletedProcess:
    binary = shutil.which("ast-grep")
    assert binary, "ast-grep is not installed: it is in the dev group (uv sync)"
    return subprocess.run([binary, *args], cwd=ROOT, capture_output=True, text=True, timeout=120)


def test_each_rule_catches_its_samples():
    run = ast_grep("test", "--skip-snapshot-tests")
    assert run.returncode == 0, run.stdout + run.stderr


def test_the_code_keeps_the_rules():
    run = ast_grep("scan", "--json=compact", "src", "frontend/src")
    hits = json.loads(run.stdout or "[]")
    found = [f"{h['file']}:{h['range']['start']['line'] + 1}: {h['ruleId']}: {h['message']}" for h in hits]
    assert not found, "\n".join(found)
