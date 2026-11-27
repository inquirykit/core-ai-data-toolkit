"""
The client keys' limits (access/grants.py's KeyLimits), kept in memory. Requests a minute and inputs a minute are token
buckets: each holds a minute's worth and refills as the minute goes, so a key may send a burst and then its rate. The
middleware (api/app.py) admits a limited key's request with ``admit``, which counts it, and ``release`` ends it. The
model manager hands each request to ``on_request`` once it was answered, which takes its inputs: a request is not
refused for the inputs it holds, but the key's next ones wait until the bucket has made them up. A key whose limits
change starts afresh, and so does every key at each start, as one process holds the counts. All of it runs on the
event loop.
"""

import math
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

from .grants import KeyLimits

if TYPE_CHECKING:
    from models.events import RequestEvent


@dataclass
class _Key:
    at: float
    # The limits it was last admitted under, which on_request refills by.
    limits: KeyLimits
    # What is left in each bucket; None while it has no limit.
    requests: float | None = None
    inputs: float | None = None
    in_flight: int = 0

    def refill(self, limits: KeyLimits, now: float) -> None:
        if limits != self.limits:
            self.requests = self.inputs = None

        def level(left: float | None, per_minute: int | None) -> float | None:
            if per_minute is None:
                return None
            if left is None:
                return float(per_minute)
            return min(float(per_minute), left + (now - self.at) * per_minute / 60)

        self.requests = level(self.requests, limits.requests_per_minute)
        self.inputs = level(self.inputs, limits.inputs_per_minute)
        self.at, self.limits = now, limits


class Limiter:
    def __init__(self) -> None:
        self._keys: dict[str, _Key] = {}

    def admit(self, key_id: str, limits: KeyLimits, now: float | None = None) -> int | None:
        """None when the key may send a request now, and the request is counted until ``release``; else the whole
        seconds until it may. For a key with a limit (``limited``)."""
        now = time.monotonic() if now is None else now
        key = self._keys.setdefault(key_id, _Key(now, limits))
        key.refill(limits, now)
        waits = []
        if key.requests is not None and key.requests < 1:
            waits.append((1 - key.requests) * 60 / limits.requests_per_minute)
        if key.inputs is not None and key.inputs < 1:
            waits.append((1 - key.inputs) * 60 / limits.inputs_per_minute)
        if limits.in_flight is not None and key.in_flight >= limits.in_flight:
            waits.append(1)
        if waits:
            return max(1, math.ceil(max(waits)))
        if key.requests is not None:
            key.requests -= 1
        key.in_flight += 1
        return None

    def release(self, key_id: str) -> None:
        """A request ``admit`` let through has ended."""
        key = self._keys.get(key_id)
        if key is not None:
            key.in_flight = max(0, key.in_flight - 1)

    def forget(self, key_id: str) -> None:
        """The key has no limit now: what it was counted goes."""
        self._keys.pop(key_id, None)

    def charge(self, key_id: str, inputs: int, now: float | None = None) -> None:
        """Take ``inputs`` from the key's inputs a minute, when it has that limit."""
        key = self._keys.get(key_id)
        if key is None or key.limits.inputs_per_minute is None:
            return
        key.refill(key.limits, time.monotonic() if now is None else now)
        key.inputs -= inputs

    def on_request(self, event: "RequestEvent") -> None:
        """The model manager's sink (models/events.py): what a client key's answered request had its model work
        through."""
        if event.context.key is not None and event.items is not None:
            self.charge(event.context.key, event.items)


def limited(limits: KeyLimits) -> bool:
    """Whether ``limits`` hold any limit."""
    return not (limits.requests_per_minute is None and limits.inputs_per_minute is None and limits.in_flight is None)
