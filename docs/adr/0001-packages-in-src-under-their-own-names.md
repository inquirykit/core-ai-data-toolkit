# The packages are in src/ under their own names

The Python packages live in `src/` and are imported by their own top-level names (`core`, `db`, `api`, ...), not
inside one `ai_toolkit` package. The service is an application run from its folder, never installed: `main.py`, the
tests' conftest and the scripts put `src/` on the path, and every child process gets it first on its `PYTHONPATH`
(`core/procs.py`). One namespace would have rewritten 867 imports and every module path the code writes as text
(`-m jobs.worker`, the model registry's discovery), and every open branch would have conflicted with it.

## Consequences

- The cost is the names. A job environment that installs a distribution with a top-level package of one of these
  names (`models`, `core`, `tasks`) imports ours in its place, since `src/` comes first. None does today (checked
  against `.venv` and both job environments). If a job ever needs such a library, the setup-env job is the place to
  refuse it.
- The docs give a package's paths from `src/` (`api/app.py`), as its module name reads. AGENTS.md and STRUCTURE.md say
  so once.
