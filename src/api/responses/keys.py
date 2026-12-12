"""/admin/keys: the client keys an admin makes, expires and revokes, and their usage (api/key_routes.py)."""


from access.grants import Grants
from access.keys import State

from .common import Out

KeyState = State


class ClientKeyInfo(Out):
    """A client key as the list shows it. Never its token, which only the reply that makes it holds."""
    # The 8 characters after aitk_ in its token, which the audit log names too
    id: str
    name: str
    # Unix times; expires_at null for a key that never expires, revoked_at while it is not revoked
    created_at: float
    expires_at: float | None
    revoked_at: float | None
    # Null until it opens a request (written each minute)
    last_used_at: float | None
    state: KeyState
    # What it may reach (access/grants.py)
    grants: Grants


class ClientKeyMade(ClientKeyInfo):
    # The key, the only time it is shown: give it to the machine, as X-API-Key or Authorization: Bearer
    token: str


class KeyUsageRow(Out):
    """A key's requests to one route over the range, by how they went."""
    # A client key's id, "api_key" for API_KEY, "unknown" for keys that open nothing, or "none" for requests with no key
    key_id: str
    # The client key's name; null for api_key and unknown
    name: str | None
    # "GET /db/{workspace}/{table}", or "(no route)" for a path and method no route takes
    route: str
    ok: int
    # 4xx but 429
    refused: int
    # 429: over the key's limits
    throttled: int
    # 5xx
    failed: int
    # The time of those not throttled, added up, in milliseconds
    duration_ms: float


class KeyUsageList(Out):
    """Each key's requests by route, the busiest route of each key first."""
    usage: list[KeyUsageRow]
    # How long the counts are kept (KEY_USAGE_RETENTION_DAYS)
    retention_days: float


class ClientKeyList(Out):
    """A page of the client keys, newest first; ``next`` is the next page's cursor, absent on the last."""
    keys: list[ClientKeyInfo]
    next: str | None = None
    # Whether the client routes need a key now: API_KEY is set, or a client key was ever made
    clients_need_a_key: bool
