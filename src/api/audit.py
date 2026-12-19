"""
Which requests the audit log (monitoring/audit.py) keeps: every change through
a route that needs the admin key, or through the setup wizard, and every
delete, whatever key it takes: a DELETE, or a route whose grant needs delete
(access/grants.py: _bulk-delete, _edges/_delete, a transaction, which may
delete). A change is a POST, PUT, PATCH or DELETE; the
few admin POSTs that only read or try something (a query, a probe, a test)
are marked ``reads`` where they are declared, and left out, as is what a page
saves by itself while an admin works on it (``autosaves``: an open desk). A route's level is
its key check (api/deps.py), the one
tests/test_access.py holds every route to, so a route added later is audited
by the rule without being named here. A request without a key, or with one
that opens nothing, is not kept: the key usage counts those (access/usage.py).

``record`` hands one answered request to the log, if it is one of those; the
middleware in api/app.py calls it for every request.
"""

import time
from typing import Any

from fastapi import Request

from access import grants
from monitoring import AuditLog

from . import deps, setup_routes

WRITES = frozenset({"POST", "PUT", "PATCH", "DELETE"})
SETUP = frozenset(route.endpoint for route in setup_routes.router.routes)


def reads(endpoint):
    """Mark a route's function, under its ``@router.post``: a POST that changes nothing, which the log leaves out."""
    endpoint.audit_reads = True
    return endpoint


def autosaves(endpoint):
    """Mark a route's function, under its ``@router.put``: the page calls it by itself, every second or so of someone's
    work, so its rows would bury the others. Making and deleting the same thing stay in the log."""
    endpoint.audit_autosaves = True
    return endpoint


def _guards(dependant, found: set) -> set:
    for sub in dependant.dependencies:
        found.add(sub.call)
        _guards(sub, found)
    return found


def _deletes(route: str) -> bool:
    reach = grants.ROUTES.get(route)
    return reach is not None and "delete" in reach[0]


def audited(route, method: str) -> bool:
    """Whether a request to ``route`` (the app's matched route) with ``method`` goes in the audit log."""
    endpoint = getattr(route, "endpoint", None)
    if method not in WRITES or getattr(endpoint, "audit_reads", False) or getattr(endpoint, "audit_autosaves", False):
        return False
    if method == "DELETE" or endpoint in SETUP or _deletes(f"{method} {route.path}"):
        return True
    dependant = getattr(route, "dependant", None)
    return dependant is not None and deps.require_admin_key in _guards(dependant, set())


# ``audited`` of each route and method of a change the requests named: a route's dependencies are fixed once the app
# is built, and walking them cost every write. The route is kept with its answer, so its id is not reused while it is
# here; only the four methods of a change are, whatever method a client sends.
_KNOWN: dict[tuple[int, str], tuple[Any, bool]] = {}


def _audited_once(route, method: str) -> bool:
    if method not in WRITES:
        return False
    known = _KNOWN.get((id(route), method))
    if known is None:
        known = _KNOWN[(id(route), method)] = (route, audited(route, method))
    return known[1]


def record(log: AuditLog | None, request: Request, status: int, started: float) -> None:
    """Put the answered request in the log when it is one it keeps (``audited``); ``started`` is its
    time.time() when it came in."""
    route = request.scope.get("route")
    if log is None or route is None or not _audited_once(route, request.method):
        return
    who = deps.caller(request)
    # Refused before it could change anything; counted by the hour instead (access/usage.py), so strangers cannot
    # fill the log.
    if who.level in ("none", "wrong"):
        return
    query = request.url.query
    log.record(
        ts=started, method=request.method, route=route.path, path=request.url.path + (f"?{query}" if query else ""),
        status=status, duration_ms=(time.time() - started) * 1000,
        actor=who.level, key_id=who.key,
        ip=request.client.host if request.client else None, forwarded=request.headers.get("x-forwarded-for"),
        agent=request.headers.get("user-agent"),
    )


def routes(app) -> frozenset[str]:
    """Every "METHOD route" of ``app`` the log keeps (the tests check the list)."""
    from fastapi.routing import iter_route_contexts

    found = set()
    for ctx in iter_route_contexts(app.routes):
        if getattr(ctx, "dependant", None) is None:
            continue
        found.update(f"{method} {ctx.path}" for method in ctx.methods or () if audited(ctx, method))
    return frozenset(found)
