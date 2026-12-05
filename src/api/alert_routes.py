"""
/admin/alerts: rules over the service's own figures (the request log, the task queue, the disk) that send
``alert.fired`` and ``alert.resolved`` to the webhook endpoints when their condition starts and stops holding
(alerts/). All of it needs the admin key; the Alerts section of /admin is a client of these routes.
"""

from typing import Any

from fastapi import APIRouter, Response

from alerts import FIRED, MEASURES, RESOLVED, Rule
from core.errors import Refused
from . import audit, deps
from . import responses

router = APIRouter(prefix="/admin/alerts", tags=["alerts"], dependencies=deps.ADMIN)


@router.get("", **responses.answering(responses.Alerts))
async def list_alerts(alerts: deps.Alerts) -> dict[str, Any]:
    """Every rule with its state (an admin's handful), the measures a rule may watch, the kinds of task its ``kind``
    may name, the events rules send, and whether anyone hears them (``heard``: WEBHOOK_URLS, or an endpoint naming
    alert.fired)."""
    measures = [{"name": name, "label": m.label, "unit": m.unit, "description": m.description,
                 "takes": list(m.takes), "needs": list(m.needs), "windowed": m.windowed} for name, m in MEASURES.items()]
    return {"rules": await alerts.list(), "measures": measures, "kinds": sorted(alerts.sources.tasks.kinds),
            "events": [FIRED, RESOLVED], "heard": await alerts.webhooks.hears(FIRED)}


@router.put("/{name}", **responses.answering(responses.AlertRule))
async def put_alert(alerts: deps.Alerts, name: str, rule: Rule) -> dict[str, Any]:
    """Create or replace a rule. A replaced one keeps its state, so a threshold raised past the value resolves it at
    the next check; one disabled while firing sends ``alert.resolved`` now, its ``reason`` "disabled". 400 for a
    filter its measure does not take, a missing one it needs (hours_since_ok's kind), a kind of task or a task the
    service has none of, or a window over the request log longer than it keeps (MONITORING_RETENTION_DAYS)."""
    if rule.name != name:
        raise Refused(f"The body names {rule.name!r}, the path {name!r}")
    return await alerts.put(rule)


@router.delete("/{name}", status_code=204, response_class=Response)
async def delete_alert(alerts: deps.Alerts, name: str):
    """Delete a rule. One firing sends ``alert.resolved`` first, its ``reason`` "deleted"."""
    await alerts.delete(name)


@router.post("/check", **responses.answering(responses.AlertCheck))
@audit.reads
async def check_alert(alerts: deps.Alerts, rule: Rule) -> dict[str, Any]:
    """Read a rule's measure now, saved or not, and say whether its condition holds, changing no state and sending
    nothing."""
    return await alerts.measure(rule)
