"""/admin: the dashboard's stats, events, requests, logs and config."""

from typing import Any, Literal


from monitoring.logs import Level

from .common import Json, ModelEventKind, Out, RequestStatus


class TimelinePoint(Out):
    start: float
    ok: int
    client_error: int
    error: int
    p50_ms: float | None
    p95_ms: float | None


class ModelStats(Out):
    model_key: str
    model_id: str
    task: str
    requests: int
    client_errors: int
    errors: int
    cold_starts: int
    last_request: float | None
    p50_ms: float | None
    p95_ms: float | None
    # Tokens of generation requests, as their models reported them; None when none did
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class Totals(Out):
    requests: int
    ok: int
    client_errors: int
    errors: int
    error_rate: float
    requests_per_min: float
    # Its requests by where they came from: api, admin, data, workflow, eval (other: before the log kept it)
    sources: dict[str, int]
    p50_ms: float | None
    p95_ms: float | None
    # Tokens of generation requests, as their models reported them; None when none did
    prompt_tokens: int | None = None
    completion_tokens: int | None = None


class Timeline(Out):
    """GET /admin/timeline: request metrics over a range."""
    since: float
    until: float
    bucket_s: float
    totals: Totals
    models: list[ModelStats]
    timeline: list[TimelinePoint]


class LoadedModel(Out):
    model_id: str
    task: str
    device: str
    torch_dtype: str
    loaded_at: float | None
    last_used: float | None
    # GB counted against the memory budget
    memory_usage: float | None
    # Requests holding the model now, running or waiting
    in_use: int
    # Of those, the ones beyond what it runs at once (the metrics' model_queued)
    queued: int
    # Requests waiting for the model now: for one of its slots, and for a batch when it batches
    waiting: int
    # How long a request arriving now would wait for the model, in ms; None before one has finished
    estimated_wait_ms: float | None
    # Running average of a forward pass's time in ms (a request's, for a model that does not batch); None before one
    # has finished
    avg_request_ms: float | None
    # Requests it runs at once
    max_concurrency: int
    # The most single requests it answers in one pass, when it batches them (models/batching.py); None otherwise
    batch_size: int | None = None
    # Never evicted: only an unload removes it
    pinned: bool
    # "in-process", or "server" for a model with its own server process
    kind: str
    # Which backend of a model server answers, e.g. "ollama: qwen3.5:4b"; None for other models
    backend: str | None = None
    # The server elsewhere that answers it, e.g. "ollama" or "gpu-box:8000"; None when it runs on this machine
    upstream: str | None = None
    # That server is another toolkit; ``backend`` then goes on to the backend that answered there
    peer: bool = False
    # The Hub commit its weights were loaded from; None when they are not from the Hub cache
    revision: str | None = None
    # The other names requests ask for it by (model server entries that are names for it), for this task
    names: list[str] = []


class CacheStatus(Out):
    cached_models: list[str]
    cache_size: int
    memory_backend: str
    memory_used_gb: float
    device_memory_gb: float | None
    free_memory_gb: float | None
    max_memory_gb: float
    # Models being loaded now
    loads_pending: int
    # Only beside a CUDA GPU, whose memory the figures above are: the models in RAM, which have the budget too.
    ram_used_gb: float | None = None
    free_ram_gb: float | None = None
    model_details: dict[str, LoadedModel]


class Gpu(Out):
    index: int
    name: str
    allocated_gb: float
    reserved_gb: float
    total_gb: float


class HostMemory(Out):
    total_gb: float
    available_gb: float
    percent: float


class ProcessInfo(Out):
    device: str
    pid: int
    python: str
    uptime_s: float
    gpus: list[Gpu]
    # Only with psutil installed.
    cpu_percent: float | None = None
    cpu_seconds: float | None = None
    cpu_count: int | None = None
    rss_gb: float | None = None
    host_memory: HostMemory | None = None


class MonitoringInfo(Out):
    enabled: bool
    dropped: int
    retention_days: float


Window = Literal["1h", "24h", "7d"]
# The key an audited request carried (api/deps.py caller): open is that no key is set. None (no key) and wrong (a key
# that opens nothing) are no longer kept, but rows kept before have them until AUDIT_RETENTION_DAYS.
Actor = Literal["admin", "client", "none", "wrong", "open"]


class Stats(Timeline):
    """GET /admin/stats: process and cache state now, plus request metrics over ``window``."""
    window: Window
    monitoring: MonitoringInfo
    process: ProcessInfo
    cache: CacheStatus


class ModelEvent(Out):
    id: int
    ts: float
    kind: ModelEventKind
    model_key: str
    duration_ms: float | None
    detail: str | None
    # The service's process that recorded it: a restart changes it
    pid: int | None = None


class ModelEvents(Out):
    events: list[ModelEvent]


class AuditEntry(Out):
    """A change made through the API (api/audit.py): what was asked, with which key, from where, and how it went."""
    id: int
    ts: float
    method: str
    # The route's path, /db/{workspace}/{table}; ``path`` is the one asked for, with its query
    route: str
    path: str
    status: int
    duration_ms: float
    actor: Actor
    # The client key's id (GET /admin/keys), when the key sent was one, live or not
    key_id: str | None
    ip: str | None
    forwarded: str | None
    agent: str | None


class AuditEntries(Out):
    entries: list[AuditEntry]
    next: str | None = None
    # Whether the audit log is on (AUDIT_RETENTION_DAYS above 0, and the database)
    on: bool
    retention_days: float


class RequestRow(Out):
    id: int
    ts: float
    model_id: str
    task: str
    status: RequestStatus
    duration_ms: float
    cold: bool
    # The error's type
    error: str | None
    # Its first input's trace while kept (with q, one whose words match): GET /admin/traces/{trace_id}
    trace_id: str | None
    tags: list[str]
    session: str | None
    # Which backend of a model server answered, e.g. "ollama: qwen3.5:4b"
    backend: str | None
    # Where it came from: api (an app), admin (the playground, /admin), data (a /db table), workflow, eval
    source: str | None = None
    # The client key that sent it (GET /admin/keys), when one did
    key_id: str | None = None
    # What its model worked through, each counted: an embedding's texts, a reranker's documents, a batch's inputs
    inputs: int | None = None
    # The first words of its input and output, while its trace is kept
    preview: str | None
    # Tokens of generation requests, as their models reported them; None when none did
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    # That trace's feedback (POST /traces/{trace_id}/feedback): its score, and whether it gave a correction
    feedback_score: float | None = None
    corrected: bool = False


class TraceCapture(Out):
    """Whether requests' inputs and outputs are kept, how long, cut to how many characters, and how many requests
    were not kept because the queue was full."""
    enabled: bool
    retention_days: float
    max_chars: int
    dropped: int


class RequestRows(Out):
    requests: list[RequestRow]
    capture: TraceCapture


class TraceFeedback(Out):
    """What a client made of a trace's answer: how right it was, what it should have been, and why."""
    trace_id: str
    ts: float
    score: float | None
    correction: Any = None
    comment: str | None
    # The client key that gave it; null for the admin
    key_id: str | None


class Trace(Out):
    """One input of a request with its output, and the request's model, outcome and timing."""
    id: str
    ts: float
    model_id: str
    task: str
    status: RequestStatus
    duration_ms: float
    cold: bool
    # The request's error, with its text
    error: str | None
    tags: list[str]
    session: str | None
    backend: str | None
    input_chars: int
    output_chars: int
    preview: str
    input: Json
    output: Json | None
    # What the client made of the answer, when it said
    feedback: TraceFeedback | None = None


class LogLine(Out):
    id: int
    ts: float
    level: Level
    levelno: int
    logger: str
    message: str


class Logs(Out):
    lines: list[LogLine]
    # How many lines the server keeps
    capacity: int
    # The server's LOG_LEVEL: nothing below it is ever logged
    level: str


class SettingField(Out):
    # Whether /admin may change it and when that takes effect: "now", on "restart", or null: only on the host
    applies: Literal["now", "restart"] | None
    kind: Literal["flag", "integer", "number", "list", "text"]
    # Its comment in env.example
    about: str
    minimum: float | None = None
    # Set by a real environment variable, which wins over the .env file: not changed from /admin
    environment: bool = False
    default: Any = None
    # The value the .env file holds when the running one is not yet it: it waits for a restart
    saved: Any = None


class AdminConfig(Out):
    settings: dict[str, Any]
    warnings: list[str]
    fields: dict[str, SettingField]
    # Whether POST /admin/restart can restart this process
    restart: bool


class ConfigChanged(Out):
    # Taken effect now
    applied: list[str]
    # Saved, taking effect when the service restarts
    on_restart: list[str]
    # Models unloaded to fit a lower MAX_MEMORY_GB
    evicted: list[str]
    env_file: str


class Restarting(Out):
    restarting: bool
