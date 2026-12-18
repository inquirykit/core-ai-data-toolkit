"""/admin/alerts: the alert rules, their states, and the measures they watch (api/alert_routes.py)."""

from pydantic import ConfigDict

from alerts import Rule as AlertSpec, State as AlertState
from .common import OPEN, Out


class AlertChange(Out):
    """A change of a rule's state that was told: alert.fired (state firing) or alert.resolved (state ok)."""
    state: AlertState
    at: float
    value: float | None
    incident: str
    # Why a rule no longer checked was resolved (disabled, deleted); why its measure could not be read
    reason: str | None = None
    error: str | None = None


class AlertRule(AlertSpec):
    """A rule as PUT /admin/alerts/{name} takes it, with its state as the last check left it."""
    # Every field of the rule is in the answer, defaults included: required in the schema.
    model_config = ConfigDict(**OPEN, json_schema_serialization_defaults_required=True)

    # unknown until first checked; pending while the condition holds for less than for_s, then firing
    state: AlertState
    # When it took that state, the last value read (null: nothing to judge, or "never" for hours_since_ok), and when
    # it was last checked (Unix time)
    since: float | None
    value: float | None
    checked: float | None
    # Why the last check could not read the measure; the state stays as it was
    error: str | None
    # The incident its last alert.fired named, which the alert.resolved that ends it names too
    incident: str | None
    # Its last changes told, the newest first
    history: list[AlertChange]
    created: float
    updated: float


class AlertMeasure(Out):
    """What a rule may watch (alerts/measures.py)."""
    name: str
    label: str
    unit: str
    description: str
    # The filters it takes (model_id, task, kind, min_requests), those it needs, and whether window_s counts
    takes: list[str]
    needs: list[str]
    windowed: bool


class Alerts(Out):
    rules: list[AlertRule]
    measures: list[AlertMeasure]
    # The kinds of task a rule's kind may name (backup, job, run, workflow...)
    kinds: list[str]
    # The webhook events a rule sends, which an endpoint names to hear them, and whether anyone hears alert.fired
    events: list[str]
    heard: bool


class AlertCheck(Out):
    # The measure now (null: nothing to judge, or "never"), or why it could not be read, and whether the rule's
    # condition holds (null: the state would stay as it is, by its no_data or unreadable)
    value: float | None
    holds: bool | None
    error: str | None
