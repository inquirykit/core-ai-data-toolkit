"""
How urgent a piece of work is: a queued task's (tasks/runner.py: of a kind's queued tasks the most urgent starts
first) and a model request's (models/cache.py and models/batching.py: the most urgent gets the room and the slot
first). Both carry it, so it is here, below both. A client's request is high unless it says (X-Priority); a task's
model requests go at the task's priority (an eval run's and the judge's normal unless said; a workflow run's, an
import's and a vector fill's low); low is also for bulk work its client marks so, and for a request nobody tagged
(models/events.py).
"""

from typing import Literal

LOW, NORMAL, HIGH = 0, 1, 2
PRIORITIES = {"low": LOW, "normal": NORMAL, "high": HIGH}
# The names, as a request or a body gives one.
Priority = Literal["high", "normal", "low"]
