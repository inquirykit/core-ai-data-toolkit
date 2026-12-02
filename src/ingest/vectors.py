"""
Vectors for the rows a table held before its vector field: a write embeds the
rows it writes, but a field added to a table with rows leaves them without.

A fill is a task of the kind "vectors" (tasks/runner.py), one per table at a
time (``one_per_ref``, by ``<workspace>/<table>``). It reads the rows that have
the field's text but no vector by id, a page (PAGE) at a time, embeds each page
as one batch through the model manager, as a write does
(TableStore.fill_vectors), and keeps how far it read on its task, so it goes on
from there after a restart (``on_interrupt="resume"``). A row whose text is too
long for the model is left without, and counted. A fill is queued when a schema
change adds a vector field with a model to a table that holds rows
(``vector_added``, which api/app.py hands the table store), and by an admin
(``fill``). Its requests are of low priority, as a workflow run's: a client's
for the same model go first. They leave no traces. A fill a model with no
room stopped (Unavailable) is tried again later, RETRIES times.
"""

from typing import Any

from core.errors import Forbidden, NotFound, Refused, Unavailable
from db.tables import TableStore
from tasks.runner import Kind, TaskFailed, TaskRunner, public

# The kind of task a fill is.
KIND = "vectors"
# Rows embedded as one batch.
PAGE = 64
# Days an ended fill is kept (TaskRunner.prune deletes it then).
KEEP_DAYS = 7
# Times a fill a busy model stopped is tried again, the first after RETRY_DELAY_S (the wait doubles each time).
RETRIES = 3
RETRY_DELAY_S = 60.0


def _ref(workspace: str, table: str) -> str:
    return f"{workspace}/{table}"


class VectorFill:
    """The fills of tables' missing vectors: the "vectors" kind of task, on ``tasks``, through ``tables``."""

    def __init__(self, tables: TableStore, tasks: TaskRunner):
        self.tables = tables
        self.tasks = tasks
        # Its embeddings are the data's, at the fill's priority (low), not traced (models/events.py).
        tasks.add(Kind(KIND, run=self._run, on_interrupt="resume", one_per_ref=True, keep_s=KEEP_DAYS * 86400,
                       event="vectors.finished", source="data"))

    async def fill(self, workspace: str, table: str) -> dict[str, Any]:
        """Queue the table's fill (or find the one queued already), then ``state``. NotFound for a table that is not
        there, Forbidden for one the service keeps, Refused for one without a vector field with a model."""
        await self.tables.without_vectors(workspace, table)
        await self.tasks.submit(KIND, ref=_ref(workspace, table), params={"workspace": workspace, "table": table},
                                priority="low", retries=RETRIES, retry_delay_s=RETRY_DELAY_S)
        return await self.state(workspace, table)

    async def vector_added(self, workspace: str, table: str) -> None:
        """A vector field with a model was added to the table: queue its fill, when it has rows to embed."""
        if await self.tables.without_vectors(workspace, table):
            await self.fill(workspace, table)

    async def state(self, workspace: str, table: str) -> dict[str, Any]:
        """The rows of the table with the field's text but no vector, and its fill running here, else its latest
        (null before the first). Refused as ``fill``."""
        missing = await self.tables.without_vectors(workspace, table)
        ref = _ref(workspace, table)
        running = self.tasks.running_on(KIND, ref)
        task = await self.tasks.lookup(running) if running is not None else None
        if task is None:
            task = await self.tasks.find(KIND, ref)
        return {"missing": missing, "task": public(task) if task is not None else None}

    async def _run(self, task: dict[str, Any]) -> dict[str, Any]:
        """One fill (its task's run): ``{filled, too_long}``. TaskFailed when the table or its field is gone or
        changed, or the model refused."""
        workspace, table = task["params"]["workspace"], task["params"]["table"]
        done = {"after": "", "filled": 0, "too_long": 0, **(task.get("state") or {})}
        try:
            left = await self.tables.without_vectors(workspace, table)
            total = done["filled"] + done["too_long"] + left
            while True:
                page = await self.tasks.stoppable(task, self.tables.fill_vectors(workspace, table, done["after"], PAGE))
                if page["last"] is None:
                    break
                done = {"after": page["last"], "filled": done["filled"] + page["filled"],
                        "too_long": done["too_long"] + page["too_long"]}
                await self.tasks.checkpoint(task["id"], done)
                read = done["filled"] + done["too_long"]
                await self.tasks.progress(task["id"], min(read / total, 1.0) if total else None,
                                          f"{done['filled']} rows embedded")
        except (NotFound, Forbidden, Refused) as e:
            raise TaskFailed(str(e), retry=False) from None
        except Unavailable as e:
            raise TaskFailed(str(e)) from None
        return {"filled": done["filled"], "too_long": done["too_long"]}
