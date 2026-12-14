"""
Where the code may be bloated, ranked, as one Markdown report: the candidates a review then reads, so the review
reads tens of functions, not the whole tree. It only reports; nothing here fails a build.

    python3 scripts/bloat_report.py [--top 25] [--since "6 months ago"] > report.md

Each tool runs at a pinned version through uvx (Python) or npx (the pages), so none is a dependency of the
project; a tool that is missing or fails leaves its section saying so. Every finding is a candidate, not a verdict:
vulture and knip miss uses made by name (a route, a registry, a test), and a dependency deptry calls unused may be
loaded by another package.
"""

import argparse
import json
import shutil
import subprocess
import tempfile
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CODE = ("src", "frontend/src")
SKIP = ("api-schema.d.ts", "src/api/static/", "__pycache__", "components/ui/")
VULTURE = "vulture@2.14"
RADON = "radon@6.0.1"
DEPTRY = "deptry@0.23.0"
JSCPD = "jscpd@4.0.5"
KNIP = "knip@5"
PYRIGHT = "pyright==1.1.414"
OXLINT = "oxlint@1.98.0"
# pyright's rules whose hits here are the repo's own patterns, not faults: Literal[TYPES] made from a tuple, and
# attributes that start as None and are set before use.
PYRIGHT_EXPECTED = {"reportInvalidTypeForm", "reportOptionalMemberAccess", "reportOptionalSubscript"}
# What tsc cannot see in the pages: a hook's missing dependency, state set in an effect, a ref read during render,
# an impure render, a value changed in place.
REACT_RULES = ("react-hooks/exhaustive-deps", "react/set-state-in-effect", "react/refs", "react/purity",
               "react/immutability")
# Uses vulture cannot see: routes, registered models, jobs and tasks, and Pydantic's validators are reached by name.
CALLED_BY_NAME = "@router.*,@admin_router.*,@app.*,@register*,@*.get,@*.post,@*.put,@*.delete,@*_validator,@*_serializer"


def run(cmd: list[str], cwd: Path = ROOT, stderr: bool = False) -> str:
    """A tool's output; a non-zero exit is normal for these tools (it means they found something)."""
    if not shutil.which(cmd[0]):
        raise RuntimeError(f"{cmd[0]} is not on PATH")
    out = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, timeout=600)
    if not out.stdout.strip() and out.returncode not in (0, 1, 3):
        raise RuntimeError(out.stderr.strip().splitlines()[-1] if out.stderr.strip() else f"exit {out.returncode}")
    return out.stdout + (out.stderr if stderr else "")


def kept(path: str) -> bool:
    return path.startswith(CODE) and not any(s in path for s in SKIP) and (ROOT / path).is_file()


def hotspots(top: int, since: str) -> list[str]:
    """Files changed often and long: where size costs the most, since every change has to read them."""
    log = run(["git", "log", f"--since={since}", "--format=", "--name-only", "--", *CODE])
    changes = Counter(p for p in log.splitlines() if p and kept(p))
    scored = []
    for path, n in changes.items():
        lines = sum(1 for _ in (ROOT / path).open(encoding="utf-8", errors="replace"))
        scored.append((n * lines, n, lines, path))
    scored.sort(reverse=True)
    rows = [f"| {path} | {n} | {lines} | {score} |" for score, n, lines, path in scored[:top]]
    return ["| file | changes | lines | score |", "|---|---|---|---|", *rows]


def complex_functions(top: int) -> list[str]:
    """Python functions of radon grade C or worse (cyclomatic complexity 11 and up)."""
    found = json.loads(run(["uvx", "-q", RADON, "cc", "-j", "-n", "C", "src"]) or "{}")
    rows = []
    for path, blocks in found.items():
        if isinstance(blocks, dict):  # radon's error for a file it cannot parse
            continue
        for b in blocks:
            name = f"{b['classname']}.{b['name']}" if b.get("classname") else b["name"]
            rows.append((b["complexity"], f"| {path}:{b['lineno']} | {name} | {b['complexity']} | {b['rank']} |"))
    rows.sort(reverse=True)
    return ["| where | function | complexity | grade |", "|---|---|---|---|", *[r for _, r in rows[:top]]]


def type_errors(top: int) -> list[str]:
    """pyright's errors in src/, the packages with the fewest first: those are nearest to joining the Makefile's TYPED."""
    python = ROOT / ".venv" / "bin" / "python"
    if not python.exists():
        raise RuntimeError("no .venv here: run it from the main checkout")
    out = json.loads(run(["uvx", "-q", PYRIGHT, "--pythonpath", str(python), "--outputjson", "src"]))
    errors = [d for d in out["generalDiagnostics"]
              if d["severity"] == "error" and d.get("rule") not in PYRIGHT_EXPECTED]
    package = Counter(Path(d["file"]).relative_to(ROOT / "src").parts[0] for d in errors)
    errors.sort(key=lambda d: (package[Path(d["file"]).relative_to(ROOT / "src").parts[0]], d["file"]))
    head = ", ".join(f"{name} {n}" for name, n in sorted(package.items(), key=lambda kv: kv[1]))
    rows = [f"- {Path(d['file']).relative_to(ROOT)}:{d['range']['start']['line'] + 1}: {d.get('rule', '')}: "
            f"{d['message'].splitlines()[0]}" for d in errors[:top]]
    return [f"{len(errors)} errors, by package: {head}.", "", *rows] + more(len(errors), top)


def react_rules(top: int) -> list[str]:
    """oxlint's REACT_RULES over the pages."""
    flags = [arg for rule in REACT_RULES for arg in ("-D", rule)]
    out = run(["npx", "-y", OXLINT, "-A", "all", "--react-plugin", *flags, "-f", "json", "src"], cwd=ROOT / "frontend")
    hits = json.loads(out)["diagnostics"]
    rows = [f"- frontend/{h['filename']}:{h['labels'][0]['span'].get('line', '?')}: {h['code']}: {h['message']}"
            for h in hits[:top]]
    return [f"{len(hits)} hits: " + ", ".join(f"{c} {n}" for c, n in Counter(h["code"] for h in hits).most_common()),
            "", *rows] + more(len(hits), top)


def unused_python(top: int) -> list[str]:
    """Functions, methods, classes and attributes nothing in src/ names (variables left out: Pydantic fields)."""
    out = run(["uvx", "-q", VULTURE, "src", "main.py", "--min-confidence", "60", "--ignore-decorators", CALLED_BY_NAME])
    hits = [line for line in out.splitlines() if "unused" in line and "unused variable" not in line]
    return [f"- {h}" for h in hits[:top]] + more(len(hits), top)


def unused_frontend(top: int) -> list[str]:
    """Files, exports and packages of the pages nothing imports (frontend/knip.json names the entries)."""
    out = run(["npx", "-y", KNIP, "--reporter", "compact", "--no-progress",
               "--include", "files,dependencies,devDependencies,exports,unlisted"], cwd=ROOT / "frontend")
    lines = [line for line in out.splitlines() if line.strip()]
    return [f"    {line}" for line in lines[: top * 2]] + more(len(lines), top * 2)


def duplicates(top: int) -> list[str]:
    """Blocks of 10 lines or more that appear twice, across Python and TypeScript."""
    with tempfile.TemporaryDirectory() as tmp:
        run(["npx", "-y", JSCPD, *CODE, "--min-lines", "10", "--silent", "--reporters", "json", "--output", tmp,
             "--ignore", "**/api-schema.d.ts,**/static/**,**/__pycache__/**,**/components/ui/**"])
        report = json.loads((Path(tmp) / "jscpd-report.json").read_text())
    total = report["statistics"]["total"]
    clones = sorted(report["duplicates"], key=lambda c: -c["lines"])
    rows = [f"| {c['lines']} | {c['firstFile']['name']}:{c['firstFile']['start']} "
            f"| {c['secondFile']['name']}:{c['secondFile']['start']} |" for c in clones[:top]]
    head = f"{total['clones']} clones, {total['duplicatedLines']} lines, {total['percentage']:.2f}% of the code."
    return [head, "", "| lines | first | second |", "|---|---|---|", *rows]


def unused_dependencies(top: int) -> list[str]:
    """Packages pyproject.toml declares that src/ never imports (deptry's DEP002)."""
    out = run(["uvx", "-q", DEPTRY, "src", "--no-ansi"], stderr=True)
    hits = [line.split("DEP002 ", 1)[1] for line in out.splitlines() if "DEP002" in line]
    return [f"- {h}" for h in hits[:top]] + more(len(hits), top)


def more(n: int, shown: int) -> list[str]:
    return [f"- … and {n - shown} more"] if n > shown else []


def main() -> None:
    args = argparse.ArgumentParser(description=__doc__.strip().splitlines()[0])
    args.add_argument("--top", type=int, default=25, help="rows per section")
    args.add_argument("--since", default="6 months ago", help="the history hotspots count changes over")
    a = args.parse_args()
    sections = [
        ("Hotspots (changes × lines)", lambda: hotspots(a.top, a.since)),
        ("Complex Python functions", lambda: complex_functions(a.top)),
        ("Type errors outside the Makefile's TYPED (pyright)", lambda: type_errors(a.top)),
        ("React rules (oxlint)", lambda: react_rules(a.top)),
        ("Unused Python code (vulture)", lambda: unused_python(a.top)),
        ("Unused frontend code (knip)", lambda: unused_frontend(a.top)),
        ("Duplicated blocks (jscpd)", lambda: duplicates(a.top)),
        ("Declared but unimported Python packages (deptry)", lambda: unused_dependencies(a.top)),
    ]
    print("# Bloat report\n")
    for title, make in sections:
        try:
            body = make()
        except (RuntimeError, OSError, ValueError, KeyError, subprocess.TimeoutExpired) as e:
            body = [f"_Skipped: {e}_"]
        print(f"## {title}\n", *(body or ["None found."]), "", sep="\n")


if __name__ == "__main__":
    main()
