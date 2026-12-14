"""
The workflows, in the service's own table.

``tk_workflow`` (a SpecStore: db/specs.py) is a row per workflow, by id: its spec as JSON, ``last_read``, the write
number of the source table a run with ``only_new`` read up to, so the next one
reads only what came after, and ``resets``. Its trigger's schedule is the
scheduler's (tasks/schedule.py), kept by runner.py. A run is a task (tasks/store.py), which keeps how far it got
as its state: the spec it runs (the workflow as saved when it started), the
write number it has read up to, the one it stops at, and its counts.
"""

import builtins
import uuid
from typing import Any
from collections.abc import Sequence

from core.errors import NotFound
from db import on_long_pool, on_pool
from db.specs import SpecStore

WORKFLOW = "tk_workflow"
# A page of the list of workflows, at most.
MAX_PAGE = 200


class WorkflowStore(SpecStore):
    """The workflows, by id (db/specs.py: the service's own, scope ""), with ``last_read``."""

    TABLE = WORKFLOW
    # resets: times last_read was set back to 0, so a run that started before one leaves it so (``advance``).
    EXTRA = {"last_read": "BIGINT", "resets": "INTEGER"}

    def _spec(self, row: dict[str, Any]) -> dict[str, Any]:
        return {**super()._spec(row), "id": row["name"], "last_read": row.get("last_read") or 0}

    # ------------------------------------------------------------ workflows
    async def get(self, id: str) -> dict[str, Any]:
        found = await self._run(self._find, "", id)
        if found is None:
            raise NotFound(f"No workflow {id!r}")
        return found

    @on_pool
    def list(self, limit: int = 100, cursor: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the workflows by name, going on after the one the ``cursor`` names, and the next page's cursor
        (None on the last)."""
        return self._page("", min(limit, MAX_PAGE), cursor)

    @on_pool
    def create(self, spec: dict[str, Any]) -> dict[str, Any]:
        return self._save("", uuid.uuid4().hex[:12], spec)

    @on_pool
    def update(self, id: str, spec: dict[str, Any]) -> dict[str, Any]:
        saved = self._save("", id, spec, create=False)
        if saved is None:
            raise NotFound(f"No workflow {id!r}")
        return saved

    @on_pool
    def reset(self, id: str) -> None:
        """Runs with only_new read the table from its start again: ``last_read`` 0, and one more of its ``resets``."""
        self._command(f"UPDATE {self.TABLE} SET last_read = 0, resets = coalesce(resets, 0) + 1 WHERE scope = '' AND "
                      "name = $n", {"n": id})

    @on_pool
    def advance(self, id: str, last_read: int, found: Sequence[Any]) -> bool:
        """Set ``last_read`` if it is as a run found it as it started (``found``: its last_read and resets), so a
        reset, a change of the table read, or a later run's end meanwhile is not undone; whether it was set."""
        return bool(self._command(f"UPDATE {self.TABLE} SET last_read = $v WHERE scope = '' AND name = $n AND "
                                  "coalesce(last_read, 0) = $last AND coalesce(resets, 0) = $resets",
                                  {"v": last_read, "n": id, "last": found[0], "resets": found[1]}))

    @on_long_pool
    def uses(self, node: str) -> builtins.list[tuple[str, dict[str, Any]]]:
        """Each node of the custom node ``node`` in a workflow: the workflow's name and the params the node gives. Every
        workflow is read."""
        return [(w["name"], n["settings"].get("params") or {}) for w in self._all("") for n in w["nodes"]
                if n["type"] == "custom" and n["settings"].get("node") == node]

    @on_pool
    def delete(self, id: str) -> None:
        self._remove("", id)
