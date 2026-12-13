"""
Point-in-time process, host and GPU figures for the /admin dashboard.
"""

import os
import platform
import time
from typing import Any

import psutil

from models import device as devices

_PROCESS = psutil.Process(os.getpid())
_PROCESS.cpu_percent(None)  # first call primes the measurement

_STARTED = time.time()
GB = 1024 ** 3


def snapshot() -> dict[str, Any]:
    memory = psutil.virtual_memory()
    cpu = _PROCESS.cpu_times()
    return {
        "pid": os.getpid(),
        "python": platform.python_version(),
        "uptime_s": time.time() - _STARTED,
        "gpus": devices.gpus(),
        # Since the last call, whoever made it: /metrics and the dashboard's polls share it.
        "cpu_percent": _PROCESS.cpu_percent(None),
        "cpu_seconds": cpu.user + cpu.system,
        "cpu_count": psutil.cpu_count(),
        "rss_gb": _PROCESS.memory_info().rss / GB,
        "host_memory": {
            "total_gb": memory.total / GB,
            "available_gb": memory.available / GB,
            "percent": memory.percent,
        },
    }
