"""
Alert rules, saved from /admin, and their checks.

A rule watches one measure (measures.py) against a threshold: "error rate
above 5 % over the last 10 minutes", "more than 25 hours since a backup
succeeded", "under 10 GB free". Each is a spec in ``tk_alert`` (a SpecStore:
db/specs.py), and its state is kept beside it (``EXTRA``): ``ok``,
``pending``, ``firing`` or ``unknown`` (never checked), since when, the last
value and check, the last error reading it, the incident it fires as, when
it last told it, and its last HISTORY changes told. So a restart neither
forgets an alert nor fires it again.

``tick`` runs every TICK_S (an every() loop in lifespan) and checks each rule
whose ``every_s`` has passed. A rule whose condition holds is pending until it
has held ``for_s``, then firing; going to firing sends ``alert.fired``, and
from firing back to ok ``alert.resolved``, as webhooks (tasks/webhooks.py), so
the endpoints that name them hear. Both name the incident, and a change told
again keeps its webhook-id, so a receiver can drop the second and match a
``resolved`` that arrives before its ``fired``. With ``repeat_s``, a rule
still firing sends ``alert.fired`` again that often (``repeat``: true). A measure with nothing to
judge (no requests to take a percentile of) does what the rule's ``no_data``
says, one that cannot be read what its ``unreadable`` says: count as ok,
keep the state, or fire. Changing a rule keeps its state, so a threshold
raised past the value resolves it at the next check. A firing rule disabled
or deleted is checked no more, so it sends ``alert.resolved`` then (its
``reason`` says which), and a receiver's incident does not stay open.
"""

import asyncio
import json
import logging
import math
import operator
import time
from typing import Any, Literal, get_args

from pydantic import Field, model_validator

from core.bodies import NoExtra
from core.errors import NotFound, Refused, ServiceError, describe
from db import Database, on_pool
from db.specs import SpecStore
from models import contracts
from tasks.webhooks import Webhooks

from .measures import MEASURES, Sources, check_window

logger = logging.getLogger(__name__)

ALERT = "tk_alert"
# How often the rules are looked at; each is checked as often as its every_s says.
TICK_S = 15.0
FIRED, RESOLVED = "alert.fired", "alert.resolved"
# The changes told that a rule keeps, the newest first.
HISTORY = 50

# A rule's state, as the API declares it too (api/responses/alerts.py).
State = Literal["unknown", "ok", "pending", "firing"]
UNKNOWN, OK, PENDING, FIRING = get_args(State)
OPS = {">": operator.gt, ">=": operator.ge, "<": operator.lt, "<=": operator.le}
# The fields only some measures take (Measure.takes).
FILTERS = ("model_id", "task", "kind", "min_requests")
# What a check with no value to compare does.
Otherwise = Literal["ok", "keep", "firing"]


class Rule(NoExtra):
    """One alert: a measure, compared with a threshold, checked every ``every_s``."""

    name: str = Field(..., pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$", description="Lowercase letters, digits, - and _")
    description: str = Field("", max_length=500, description="What it means when it fires, for whoever hears")
    measure: Literal[tuple(MEASURES)] = Field(..., description="What it watches (GET /admin/alerts lists them)")  # type: ignore[valid-type]
    model_id: str | None = Field(None, max_length=200, description="Only this model's requests")
    task: str | None = Field(None, max_length=64, description="Only this task's requests")
    kind: str | None = Field(None, max_length=32, description="Only tasks of this kind (backup, job, run, workflow...)")
    window_s: float = Field(600, ge=60, le=7 * 86400, description="How far back a measure over a window looks, in "
                                                                   "seconds")
    op: Literal[">", ">=", "<", "<="] = Field(">", description="It fires when the value is this to the threshold")
    threshold: float = Field(..., allow_inf_nan=False)
    every_s: float = Field(60, ge=30, le=86400, description="Seconds between checks")
    for_s: float = Field(0, ge=0, le=86400, description="Seconds it must hold before it fires (pending till then)")
    repeat_s: float | None = Field(None, ge=60, le=7 * 86400, description="Seconds between alert.fired sent again "
                                                                          "while it fires (none: once)")
    min_requests: int | None = Field(None, ge=1, description="Fewer requests in the window is nothing to judge")
    no_data: Otherwise = Field("ok", description="What no requests in the window does")
    unreadable: Otherwise = Field("keep", description="What a measure that cannot be read (the log off) does")
    enabled: bool = Field(True, description="Off, it is not checked; one firing is resolved")

    @model_validator(mode="after")
    def filters_it_takes(self) -> Rule:
        measure = MEASURES[self.measure]
        given = [f for f in FILTERS if getattr(self, f)]
        extra = [f for f in given if f not in measure.takes]
        if extra:
            raise ValueError(f"{self.measure} takes no {' or '.join(extra)}")
        missing = [f for f in measure.needs if not getattr(self, f)]
        if missing:
            raise ValueError(f"{self.measure} needs {' and '.join(missing)}")
        return self

    def holds(self, value: float | None, error: str | None = None) -> bool | None:
        """Whether the condition holds for ``value``, or for what could not be read (``error``) or judged (None) as
        ``unreadable`` and ``no_data`` say; None: the state stays as it is."""
        if error is None and value is not None:
            return OPS[self.op](value, self.threshold)
        otherwise = self.unreadable if error is not None else self.no_data
        return None if otherwise == "keep" else otherwise == FIRING


def _finite(value: float | None) -> float | None:
    """A value as JSON can carry it: "never" (infinitely long ago) is null."""
    return value if value is not None and math.isfinite(value) else None


def _rule(saved: dict[str, Any]) -> Rule:
    """The rule of a saved spec, without its state."""
    return Rule.model_validate({k: saved[k] for k in Rule.model_fields if k in saved})


class Alerts(SpecStore):
    """The rules and their states, in ``tk_alert`` (the service's own, scope ""), and their checks."""

    TABLE = ALERT
    EXTRA = {"state": "VARCHAR", "since": "DOUBLE", "value": "DOUBLE", "checked": "DOUBLE", "error": "VARCHAR",
             "incident": "VARCHAR", "told": "DOUBLE", "history": "JSON"}

    def __init__(self, database: Database, sources: Sources, webhooks: Webhooks):
        super().__init__(database)
        self.sources = sources
        self.webhooks = webhooks
        # Held by a save, a delete, and a check's deciding what changed: a check works from the rule as it is then,
        # never from one a save or delete replaced while its measure was read. One per event loop (``_changing``).
        self._loop_lock: tuple[asyncio.AbstractEventLoop, asyncio.Lock] | None = None
        webhooks.declare(FIRED, RESOLVED)

    @property
    def _changing(self) -> asyncio.Lock:
        """The lock of the running loop: an asyncio.Lock serves only the loop it was first waited in, and the app's
        lifespan runs in a new loop for each TestClient."""
        loop = asyncio.get_running_loop()
        if self._loop_lock is None or self._loop_lock[0] is not loop:
            self._loop_lock = (loop, asyncio.Lock())
        return self._loop_lock[1]

    def _spec(self, row: dict[str, Any]) -> dict[str, Any]:
        spec = super()._spec(row)
        return {**spec, "state": spec["state"] or UNKNOWN, "value": _finite(spec["value"]),
                "history": spec["history"] or []}

    @on_pool
    def list(self) -> list[dict[str, Any]]:
        """Every rule with its state, by name."""
        return self._all("")

    async def get(self, name: str) -> dict[str, Any]:
        found = await self._run(self._find, "", name)
        if found is None:
            raise NotFound(f"No alert {name!r}")
        return found

    def known(self, rule: Rule) -> Rule:
        """``rule``, Refused when it names a kind of task or a task the service has none of (mistyped, a measure would
        read 0, or "never", for ever), or, enabled, when its window reaches back past the request log it reads: the
        rule would be silently wrong."""
        if rule.kind and rule.kind not in self.sources.tasks.kinds:
            raise Refused(f"No kind of task {rule.kind!r}: the kinds are {', '.join(sorted(self.sources.tasks.kinds))}")
        if rule.task and rule.task not in contracts.defined():
            raise Refused(f"No task {rule.task!r} (GET /tasks lists them)")
        # With the request log off, such a rule is kept, and its checks say the log is off. A disabled one is kept
        # too, so a rule saved before the retention was lowered can still be switched off.
        if rule.enabled and MEASURES[rule.measure].reads_requests and self.sources.requests:
            check_window(self.sources, rule)
        return rule

    async def put(self, rule: Rule) -> dict[str, Any]:
        """Create or replace a rule (``known``); a replaced one keeps its state, unless it is disabled while pending or
        firing: then it is ok again, and one firing resolved."""
        self.known(rule)
        async with self._changing:
            if not rule.enabled:
                await self._resolve(rule.name, "disabled")
            return await self._run(self._save, "", rule.name, rule.model_dump())

    async def delete(self, name: str) -> None:
        """Delete a rule; one firing is resolved first."""
        async with self._changing:
            await self._resolve(name, "deleted")
            if not await self._run(self._remove, "", name):
                raise NotFound(f"No alert {name!r}")

    async def _resolve(self, name: str, reason: str) -> None:
        """Make the rule ok as it stops being checked: one firing sends alert.resolved (``reason``), one pending is
        ok silently, so it is not found to have held all along when it is enabled again. Told first, as a check does:
        a send that fails leaves it firing."""
        saved = await self._run(self._find, "", name)
        if saved is None or saved["state"] not in (PENDING, FIRING):
            return
        now = time.time()
        told = {}
        if saved["state"] == FIRING:
            told = await self._tell(_rule(saved), saved, OK, saved["value"], saved["incident"], now, reason=reason)
        await self._note(name, {"state": OK, "since": now, **told})

    async def _tell(self, rule: Rule, saved: dict[str, Any], state: str, value: float | None, incident: str,
                    now: float, *, reason: str | None = None, error: str | None = None,
                    repeat: bool = False) -> dict[str, Any]:
        """Send the change of state of ``incident`` from ``saved``, or with ``repeat`` that it still fires
        (``reason``: why a rule no longer checked was resolved; ``error``: why its measure could not be read), and
        log it; the columns to keep with it. Its webhook-id is the incident's and the state's (and a repeat's, the
        last told's), so a change told again is the same message."""
        measure = MEASURES[rule.measure]
        change = {"state": state, "at": now, "value": _finite(value), "incident": incident,
                  **({"reason": reason} if reason else {}), **({"error": error} if error else {})}
        await self.webhooks.send_each(FIRED if state == FIRING else RESOLVED, [{
            "id": rule.name, **rule.model_dump(), "label": measure.label, "unit": measure.unit, **change,
            "since": saved["since"] if repeat else now, **({"repeat": True} if repeat else {}),
        }], ids=[f"msg_{incident}_{state}" + (f"_{round((saved['told'] or saved['since']) * 1000)}" if repeat else "")])
        logger.info("Alert %s %s%s: %s is %s %s", rule.name,
                    "still firing" if repeat else "fired" if state == FIRING else "resolved",
                    f" ({reason})" if reason else "", measure.label, value, measure.unit)
        told = {"told": now} if state == FIRING else {}
        return told if repeat else {**told, "history": json.dumps([change, *saved["history"]][:HISTORY])}

    @on_pool
    def _note(self, name: str, state: dict[str, Any]) -> bool:
        """Keep what a check found beside the rule; whether it is still there."""
        return self._set("", name, **state)

    async def _read(self, rule: Rule, now: float) -> tuple[float | None, str | None]:
        """The rule's measure now, or why it could not be read."""
        try:
            return await MEASURES[rule.measure].read(self.sources, rule, now), None
        except ServiceError as e:
            return None, str(e)
        except Exception as e:
            logger.exception("Reading %s for the alert %s failed", rule.measure, rule.name)
            return None, describe(e, "Reading it failed", False)

    async def measure(self, rule: Rule) -> dict[str, Any]:
        """Read the rule's measure now, changing nothing: the value or why it could not be read, and whether the
        condition holds (None: the state would stay as it is)."""
        value, error = await self._read(self.known(rule), time.time())
        return {"value": _finite(value), "holds": rule.holds(value, error), "error": error}

    async def tick(self, now: float | None = None) -> None:
        """Check each enabled rule whose every_s has passed since its last check (by ``now``, the time without it)."""
        now = now or time.time()
        for saved in await self.list():
            if saved["enabled"] and (saved["checked"] is None or now - saved["checked"] >= saved["every_s"] - 1):
                try:
                    await self._check(saved, now)
                except Exception:  # one rule that fails (saved by an older version, say) holds up none of the others
                    logger.exception("Checking the alert %s failed", saved["name"])

    async def _check(self, saved: dict[str, Any], now: float) -> None:
        rule = _rule(saved)
        # Read without the lock, so a slow measure holds up no save.
        value, error = await self._read(rule, now)
        async with self._changing:
            # Deleted, disabled or changed while the measure was read: nothing to tell; a changed one is checked as it
            # is now at the next tick.
            saved = await self._run(self._find, "", rule.name)
            if saved is None or _rule(saved) != rule:
                return
            # A value that could not be read leaves the last one read.
            seen = {"checked": now, "value": value, "error": None} if error is None else {"checked": now,
                                                                                          "error": error[:500]}
            holds = rule.holds(value, error)
            if holds is None:
                await self._note(rule.name, seen)
                return
            was = saved["state"]
            if not holds:
                state = OK
            elif was == FIRING:
                state = FIRING
            else:
                held_since = saved["since"] if was == PENDING else now
                state = FIRING if now - held_since >= rule.for_s else PENDING
            since = saved["since"] if state == was else now
            incident = saved["incident"]
            if state == FIRING and was != FIRING:
                # Named by when the state it leaves began, which a check that tells it again finds the same.
                incident = f"{rule.name}-{round((saved['since'] or saved['created']) * 1000)}"
            repeat = (state == was == FIRING and rule.repeat_s is not None
                      and now - (saved["told"] or since) >= rule.repeat_s)
            told = {}
            if (state != was and FIRING in (state, was)) or repeat:
                # Told first, then kept: a send that fails (or a stop between the two) leaves the old state, so the
                # next check finds the change again and tells it. A change may so be told twice, never not at all.
                told = await self._tell(rule, saved, state, value, incident, now, error=error, repeat=repeat)
            await self._note(rule.name, {**seen, "state": state, "since": since, "incident": incident, **told})
