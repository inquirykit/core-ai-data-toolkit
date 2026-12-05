"""
GET /metrics: the service in Prometheus' text format, for a scraper.

Request counts, latency and token counts come from monitoring.Metrics (this
process, since it started); the gauges read the model cache, the task queue and
the host at scrape time. The client key (or the admin key) opens it: a scrape config's
bearer token.
"""

import asyncio
import shutil

from fastapi import APIRouter, Request
from fastapi.responses import PlainTextResponse

from core.config import Config
from monitoring import system
from tasks.runner import QUEUED, RUNNING
from . import deps

router = APIRouter(tags=["monitoring"], dependencies=deps.CLIENT)

CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"


@router.get("/metrics", response_class=PlainTextResponse)
async def metrics(request: Request, counts: deps.Metrics, manager: deps.Manager, tasks: deps.Tasks,
                  audit: deps.Audit):
    """Request counts, latency histogram, token counts, model and memory gauges, the background tasks queued and
    running by kind, the data folder's free disk, and the request log's and audit log's rows dropped by a full
    queue, in Prometheus format. Counters run from the process's start;
    gauges are read from the cache, the queue and the host at each scrape."""
    cache = {"device": manager.device, **manager.get_cache_status()}
    # Every kind with both statuses, so a series reads 0 rather than going missing when the queue empties.
    now = {(kind, status): 0 for kind in tasks.kinds for status in (QUEUED, RUNNING)}
    now.update(await tasks.tally([QUEUED, RUNNING]))
    # The host's figures (a GPU's through torch) and the disk's are blocking calls: on a thread.
    host, disk = await asyncio.to_thread(lambda: (system.snapshot(), shutil.disk_usage(Config.DATA_DIR)))
    text = counts.render(cache, host, version=request.app.version, tasks=now, disk=disk,
                         audit_dropped=audit.dropped if audit is not None else None)
    return PlainTextResponse(text, media_type=CONTENT_TYPE)
