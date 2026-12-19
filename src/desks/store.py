"""
The desks, in the service's own table ``tk_desk`` (a SpecStore: db/specs.py): a row per desk, by id, its spec as JSON.
Deleting one leaves what its cards were sent to, and its chat's conversation, as they were.
"""

import json
import time
import uuid
from typing import Any

from core.errors import Conflict, NotFound
from db import Where, on_pool
from db.specs import SpecStore
from db.tables import decode_place, encode_place

# A page of the list of desks, at most.
MAX_PAGE = 200


class Desks(SpecStore):
    """The desks, by id (the service's own, scope "")."""

    TABLE = "tk_desk"

    def _spec(self, row: dict[str, Any]) -> dict[str, Any]:
        return {**super()._spec(row), "id": row["name"]}

    @on_pool
    def list(self, limit: int = 50, cursor: str | None = None) -> tuple[list[dict[str, Any]], str | None]:
        """A page of the desks, the last changed first, each summed up (``get`` one for its cards), after the page whose
        ``next`` is ``cursor``, and this page's next."""
        limit = min(limit, MAX_PAGE)
        # Newest first, so the place is the negated time: ``after`` goes up every column.
        where = Where("scope = ''").after(("-updated", "name"), decode_place(cursor, float, str) if cursor else None)
        rows = self._summed(f"{where} ORDER BY -updated, name LIMIT {int(limit) + 1}", where.params)
        last = rows[limit - 1] if len(rows) > limit else None
        return rows[:limit], encode_place(-last["updated"], last["id"]) if last else None

    def _summed(self, which: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        """The desks ``which`` picks, each summed up. They are picked first: a spec may be most of a megabyte, and only
        those answered are read."""
        return self._select("SELECT name AS id, spec->>'title' AS title, json_array_length(spec, '$.nodes') AS cards, "
                            f"created, updated FROM (SELECT * FROM {self.TABLE}{which}) ORDER BY -updated, name", params)

    @on_pool
    def get(self, id: str) -> dict[str, Any]:
        found = self._find("", id)
        if found is None:
            raise NotFound(f"No desk {id!r}")
        return found

    @on_pool
    def create(self, spec: dict[str, Any]) -> dict[str, Any]:
        return self._save("", uuid.uuid4().hex[:12], spec)

    @on_pool
    def update(self, id: str, spec: dict[str, Any], since: float | None = None) -> dict[str, Any]:
        """Replace the desk, summed up as it is now. With ``since``, only the one last changed then: a Conflict when
        another page changed it meanwhile, whose cards this would drop."""
        desk = Where("scope = ''").add("name", "=", id)
        read = Where("scope = ''").add("name", "=", id).add("updated", "=", since)
        if not self._command(f"UPDATE {self.TABLE} SET spec = $spec::JSON, updated = $now{read}",
                             {**read.params, "spec": json.dumps(spec), "now": time.time()}):
            if not self._summed(f"{desk}", desk.params):
                raise NotFound(f"No desk {id!r}")
            raise Conflict("The desk was changed elsewhere since it was read here")
        return self._summed(f"{desk}", desk.params)[0]

    @on_pool
    def delete(self, id: str) -> None:
        self._remove("", id)
