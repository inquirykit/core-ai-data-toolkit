"""
How much each client key sends: its requests to each route, each hour, by how they went (ok, refused, throttled,
failed), with their total time. The middleware (api/app.py) counts every request a client sends, in memory, and
``flush`` adds the counts to their hours' rows each minute; the API keys section of /admin reads them. Kept
``retention_days``, pruned hourly.

A request counts under the key it carried: a client key's id, live or not, ``API_KEY`` for the API_KEY setting, or
``UNKNOWN`` for a key that opens nothing; one without a key as ``NO_KEY``, only when refused for it (401). The
admin's requests are not counted.
"""

import time
from typing import Any

from db import Database, DocumentStore, Where, on_pool

TABLE = "tk_key_usage_hour"
SCHEMA: dict[str, dict[str, Any]] = {
    TABLE: {
        "props": {
            "hour": "BIGINT",       # Unix time the hour starts at
            "key_id": "VARCHAR",    # a client key's id, API_KEY, UNKNOWN or NO_KEY
            "route": "VARCHAR",     # "GET /db/{workspace}/{table}", or NO_ROUTE
            "ok": "INTEGER", "refused": "INTEGER", "throttled": "INTEGER", "failed": "INTEGER",
            "duration_ms": "DOUBLE",
        },
        "indexes": [("hour, key_id, route", True)],
    },
}
# What a request's status counts as: 429 is throttled, any other 4xx refused, 5xx failed.
OUTCOMES = ("ok", "refused", "throttled", "failed")
API_KEY = "api_key"
UNKNOWN = "unknown"
NO_KEY = "none"
NO_ROUTE = "(no route)"


def outcome(status: int) -> str:
    if status == 429:
        return "throttled"
    if status >= 500:
        return "failed"
    return "refused" if status >= 400 else "ok"


class KeyUsage(DocumentStore):
    SCHEMA = SCHEMA

    def __init__(self, database: Database, retention_days: float):
        super().__init__(database)
        self.retention_days = retention_days
        # Counted since the last flush: (hour, key id, route) -> ok, refused, throttled, failed, duration_ms.
        self._counts: dict[tuple[int, str, str], list[float]] = {}

    def count(self, key_id: str, route: str, status: int, duration_ms: float, at: float) -> None:
        """Count one answered request (on the event loop, as the flush takes them)."""
        counts = self._counts.setdefault((int(at // 3600 * 3600), key_id, route), [0, 0, 0, 0, 0.0])
        kind = outcome(status)
        counts[OUTCOMES.index(kind)] += 1
        if kind != "throttled":  # its time is the refusal's, not the route's
            counts[4] += duration_ms

    async def flush(self) -> None:
        """Add the counts made since the last flush to their hours' rows. A write that fails gives them back."""
        counts, self._counts = self._counts, {}
        if not counts:
            return
        try:
            await self.add(counts)
        except Exception:
            for key, values in counts.items():
                kept = self._counts.setdefault(key, [0, 0, 0, 0, 0.0])
                for i, value in enumerate(values):
                    kept[i] += value
            raise

    def _add(self, counts: dict[tuple[int, str, str], list[float]]) -> None:
        columns = ("hour", "key_id", "route", *OUTCOMES, "duration_ms")
        lists = {c: [] for c in columns}
        for (hour, key_id, route), values in counts.items():
            for column, value in zip(columns, (hour, key_id, route, *values)):
                lists[column].append(value)
        kinds = SCHEMA[TABLE]["props"]
        self._command(
            f"INSERT INTO {TABLE} ({', '.join(columns)}) SELECT "
            + ", ".join(f"unnest(${c}::{kinds[c]}[])" for c in columns)
            + " ON CONFLICT (hour, key_id, route) DO UPDATE SET "
            + ", ".join(f"{c} = {c} + excluded.{c}" for c in (*OUTCOMES, "duration_ms")),
            lists)

    add = on_pool(_add)

    @on_pool
    def totals(self, since: float, until: float | None = None, key_id: str | None = None) -> list[dict[str, Any]]:
        """Each key's counts by route over the hours from the one ``since`` falls in to the one ``until`` does, the
        busiest route of each key first."""
        where = (Where().add("hour", ">=", since // 3600 * 3600).add("hour", "<=", until)
                 .add("key_id", "=", key_id))
        sums = ", ".join(f"sum({c})::BIGINT AS {c}" for c in OUTCOMES)
        return self._select(
            f"SELECT key_id, route, {sums}, sum(duration_ms) AS duration_ms FROM {TABLE}{where} GROUP BY key_id, route "
            f"ORDER BY key_id, sum({' + '.join(OUTCOMES)}) DESC, route", where.params)

    def _prune(self) -> int:
        return self._delete_older(TABLE, "hour", time.time() - self.retention_days * 86400)

    prune = on_pool(_prune)
