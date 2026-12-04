"""
The playground's saved conversations and prompt presets (the routes are api/playground_routes.py), and the eval
example a saved conversation becomes.

They live in the ``playground`` workspace of the /db tables (db/tables.py), so they survive the browser and are
browsable in the dashboard's Data section, admin-only and read-only there, so a row written through /db cannot
break the lists: the table store takes writes there only from this store (``owner``). A row is what the page
sent, plus its id and when it was made and last replaced.
"""

import time
import uuid
from typing import Any

from core.errors import NotFound, Refused
from db import Database, DocumentStore, Where, on_pool
from db.tables import TableSchema, TableStore, decode_place, encode_place, schema_of, table_type
from models.chat import ChatMessage, build_prompt

WORKSPACE = "playground"
CONVERSATIONS = "conversations"
PRESETS = "presets"
TABLES = {CONVERSATIONS: schema_of("title:string", "created:number", "updated:number"), PRESETS: TableSchema()}
CONVERSATION = table_type(WORKSPACE, CONVERSATIONS)
# Saved conversations, most recently saved first. A page goes on after the last one's place in this order
# (Where.after), so a chat saved meanwhile does not make it repeat one.
CONVERSATION_ORDER = ("-updated", "id")
# A saved conversation as the list shows it: its title and models, and how many turns the first column has.
SUMMARY = ("id, title, created, updated, [coalesce(c ->> 'model', '') FOR c IN json_extract(_rest, '$.columns[*]')] "
           "AS models, len(list_filter(json_extract_string(_rest, '$.columns[0].log[*].role'), lambda r: r = 'user')) "
           "AS turns")
# The most presets the list reads.
MAX_SAVED = 1000


def _check_id(value: str) -> str:
    if not value or len(value) > 64 or "/" in value:
        raise Refused("bad id")
    return value


class PlaygroundStore(DocumentStore):
    WORKSPACE = WORKSPACE
    OWNER = "saved chats and presets: change them in the playground"
    TABLES = TABLES

    def __init__(self, database: Database, tables: TableStore):
        super().__init__(database, tables)

    async def _rows(self, table: str) -> list[dict[str, Any]]:
        try:
            rows, _ = await self._t.list(self.workspace, table, limit=MAX_SAVED)
        except NotFound:
            return []
        return rows

    @on_pool
    def conversations(self, limit: int, cursor: str | None) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the saved conversations, most recently saved first, summed up (``get`` one for its turns), after
        the page whose ``next`` is ``cursor``, and this page's next."""
        where = Where().after(CONVERSATION_ORDER, decode_place(cursor, float, str) if cursor else None)
        order = ", ".join(CONVERSATION_ORDER)
        # The page is picked first, so only its chats are read for their models and turns.
        rows = self._select(f"SELECT {SUMMARY} FROM (SELECT * FROM {CONVERSATION}{where} ORDER BY {order} "
                            f"LIMIT {int(limit) + 1}) ORDER BY {order}", where.params)
        last = rows[limit - 1] if len(rows) > limit else None
        return rows[:limit], encode_place(-last["updated"], last["id"]) if last else None

    async def presets(self) -> list[dict[str, Any]]:
        """Saved prompt presets, by name."""
        rows = await self._rows(PRESETS)
        rows.sort(key=lambda r: (r.get("name") or "").lower())
        return rows

    async def get(self, table: str, row_id: str) -> dict[str, Any]:
        try:
            return await self._t.get(self.workspace, table, _check_id(row_id))
        except NotFound:
            raise NotFound(f"No saved {table[:-1]} {row_id!r}") from None

    async def create(self, table: str, fields: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        row = {"id": uuid.uuid4().hex[:16], "created": now, "updated": now, **fields}
        await self._t.upsert(self.workspace, table, row, owner=self.OWNER)
        return row

    async def replace(self, table: str, row_id: str, fields: dict[str, Any]) -> dict[str, Any]:
        """Replace a saved row's fields with ``fields``; 404 if it was deleted."""
        current = await self.get(table, row_id)
        row = {**current, **fields, "id": row_id, "updated": time.time()}
        await self._t.upsert(self.workspace, table, row, owner=self.OWNER)
        return row

    async def delete(self, table: str, row_id: str) -> None:
        await self._t.delete(self.workspace, table, [_check_id(row_id)], owner=self.OWNER)


def example_from(conversation: dict[str, Any], column: int, reference: str | None) -> dict[str, Any]:
    """An eval example from one column: the chat up to its last reply as the input, that reply as the reference.

    The input holds the chat as ``messages`` and as the plain transcript
    (``text``), the two forms the text-generation task takes, so any model
    can run it. Without a reply, the whole chat is the input and the
    reference is what the caller gave.
    """
    columns = conversation.get("columns") or []
    if not 0 <= column < len(columns):
        raise Refused(f"column must be 0 to {len(columns) - 1}")
    log = [e for e in columns[column].get("log") or [] if e.get("content")]
    replies = [i for i, e in enumerate(log) if e.get("role") == "assistant"]
    turns, default_reference = (log[: replies[-1]], log[replies[-1]]["content"]) if replies else (log, None)
    system = (conversation.get("settings") or {}).get("system") or ""
    messages = ([{"role": "system", "content": system}] if system.strip() else []) \
        + [{"role": e["role"], "content": e["content"]} for e in turns]
    if not messages or messages[-1]["role"] != "user":
        raise Refused("The column needs a user turn for the model to answer")
    return {
        "input": {"text": build_prompt([ChatMessage(**m) for m in messages]), "messages": messages},
        "reference": reference if reference is not None else default_reference,
        "task": "text-generation",
        "tags": [t for t in ("playground", columns[column].get("model") or "") if t][:16],
    }
