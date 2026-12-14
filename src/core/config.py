"""
Settings, read from environment variables and the .env file.

Each setting is one line in ``Config``: ``NAME = setting(parse, default)``,
read from the environment variable NAME. ``SETTINGS`` holds them all, so
/admin can list every one (secrets as set or not), ``Config.apply`` can
re-read any, and a test checks env.example mentions each. ``admin=`` says
whether /admin may change it and when the change takes effect: "now", or on
"restart" (what create_app() hands the services is read once). Left out, only
the host's operator can: keys, folders, the address, and the guards that keep
the admin key from running code on the host or reaching its network.
"""

import math
import os
import re
import shutil
from dataclasses import dataclass
from importlib import metadata
from pathlib import Path
from typing import Any, Literal, cast
from collections.abc import Callable

from . import PROJECT_ROOT, agekeys, envfile

# Settings file, read before anything else here. A non-empty environment
# variable wins over it. The setup wizard (/admin/setup) writes to it. Like every
# path in the settings, a relative one is read from the project folder.
ENV_FILE = PROJECT_ROOT / (os.getenv("ENV_FILE") or ".env")
# The real environment, as the process was started with it, before the file is read into it.
_LAUNCHED = dict(os.environ)
# Settings that came from the file, as opposed to the real environment.
_FROM_FILE = set(envfile.load(ENV_FILE))


# How a setting's text becomes its value.
def flag(text: str) -> bool:
    return text.strip().lower() in ("1", "true", "yes", "on")


def items(text: str) -> list[str]:
    """Comma-separated values; empty is none."""
    return [v.strip() for v in text.split(",") if v.strip()]


def optional(text: str) -> str | None:
    """Text, with empty meaning unset (keys and secrets)."""
    return text or None


def folder(text: str) -> Path:
    """A folder that must be given, made absolute with its links followed. A relative one is read from the project
    folder, as the .env file beside it means it, wherever the service was started from."""
    if not text.strip():
        raise ValueError("give a folder")
    return (PROJECT_ROOT / text).resolve()


# Where DATA_DIR keeps each thing: Config.<name> is DATA_DIR/<place>. These are not settings of their own: the folder
# is moved and backed up as one (backup/; docs/GUIDE.md, Backups).
LAYOUT = {
    "DATABASE_PATH": "toolkit.duckdb",       # everything stored: /db, traces, evals, tasks, metrics, the audit log
    "FILES_DIR": "files",                    # the /db buckets' files: files/<workspace>/<bucket>/<row id>
    "JOBS_DIR": "jobs",                      # each job's folder: its log, its files, the predictor it trained
    "JOB_DATA_DIR": "datasets",              # the input files jobs read (POST /jobs/data)
    "IMPORTS_DIR": "imports",                # the files of /db imports, each kept while its import runs
    "SCRIPTS_DIR": ".scripts",               # workflows' Script nodes' folders while they run (a dot: never backed up)
    "SNAPSHOT_DIR": ".snapshot",             # a backup's copy of the database while it is packed (a dot: never backed up)
    "EVIDENCE_DIR": "evidence",              # the evidence captures
    "EVIDENCE_KEY_FILE": "evidence/keys/ed25519.pem",  # the key that signs them (made on first use)
    "SECRETS_FILE": "secrets.json",          # the keys typed into /admin, encrypted (core/keystore.py)
    "MODEL_SERVERS_SAVED_FILE": "model_servers.json",  # the model servers saved from /admin
}


# An amount of memory as DuckDB takes one: a number and its unit, or a share of the machine's.
MEMORY = re.compile(r"\s*\d+(\.\d+)?\s*([kmgt](i?b)?|b|%)\s*", re.IGNORECASE)


UNITS = {"b": 1, "k": 1e3, "kb": 1e3, "kib": 2**10, "m": 1e6, "mb": 1e6, "mib": 2**20, "g": 1e9, "gb": 1e9,
         "gib": 2**30, "t": 1e12, "tb": 1e12, "tib": 2**40}


def memory(text: str) -> str:
    """An amount of memory such as 1GB, 512MB, 1.5GiB or 50%, as DuckDB's memory_limit takes it: at least 64 MB or 1%,
    below which every statement fails for want of memory."""
    parts = re.fullmatch(r"\s*([\d.]+)\s*(\S+)\s*", text)
    if not MEMORY.fullmatch(text) or not parts:
        raise ValueError("give an amount such as 1GB, 512MB or 50%")
    number, unit = parts.groups()
    if unit == "%" and float(number) < 1 or unit != "%" and float(number) * UNITS[unit.lower()] < 64e6:
        raise ValueError("give at least 64MB (or 1%): the database cannot work in less")
    return text.strip()


LEVELS = ("CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG")


# A key shorter than this is warned of (Config.warnings), not refused: the tests set short ones.
MIN_KEY_CHARS = 16
# The devices DEFAULT_DEVICE may name: cuda is the first GPU, the one whose memory is measured (models/device.py).
DEVICES = ("auto", "cpu", "cuda", "mps")


def device(text: str) -> str:
    """A device models run on, as models/device.py resolves it; none given (``DEFAULT_DEVICE=``) is auto."""
    name = text.strip().lower() or "auto"
    if name not in DEVICES:
        raise ValueError(f"give one of {', '.join(DEVICES)}")
    return name


def level(text: str) -> str:
    """A logging level, as both Python's logging and uvicorn know it."""
    if text.strip().upper() not in LEVELS:
        raise ValueError(f"give one of {', '.join(LEVELS)}")
    return text.strip().upper()


@dataclass
class Setting:
    parse: Callable[[str], Any]
    # The value when the variable is unset: text is parsed like the variable's, a callable is called.
    default: Any
    secret: bool = False
    # The least a number may be; None leaves it unchecked.
    minimum: float | None = None
    # Whether /admin may change it and when that takes effect: "now", on "restart", or None: not from /admin.
    admin: Literal["now", "restart"] | None = None
    name: str = ""

    def read(self) -> Any:
        """The value, or a ValueError naming the variable and what is wrong with it (at startup, or when
        ``Config.apply`` re-reads it): not a bare parse error at first use."""
        raw = os.environ.get(self.name)
        if raw is None:
            return self.default_value()
        return self.check(raw)

    def default_value(self) -> Any:
        default = self.default() if callable(self.default) else self.default
        return self.parse(default) if isinstance(default, str) else default

    def check(self, raw: str) -> Any:
        """The value ``raw`` gives, or a ValueError naming the setting and what is wrong with it."""
        # An empty number counts as unset (compose passes "${MAX_MEMORY_GB:-}"); an empty list is none.
        if raw == "" and self.parse in (int, float):
            return self.default_value()
        try:
            value = self.parse(raw)
        except (TypeError, ValueError) as e:
            shown = "(hidden)" if self.secret or isinstance(e, agekeys.IdentityGiven) else repr(raw)
            raise ValueError(f"{self.name}={shown} is not a valid value: {e}") from None
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(f"{self.name}={raw!r} is not a finite number")
        if self.minimum is not None and value < self.minimum:
            raise ValueError(f"{self.name}={raw!r} is below the least allowed, {self.minimum:g}")
        return value


SETTINGS: dict[str, Setting] = {}


def setting[T](parse: Callable[[str], T], default: Any, secret: bool = False, minimum: float | None = None,
            admin: Literal["now", "restart"] | None = None) -> T:
    """Declare a setting; ``_from_environment`` replaces it with its value. Typed as the value for editors."""
    return cast(T, Setting(parse, default, secret, minimum, admin))


def _from_environment(cls: type) -> type:
    for name, value in list(vars(cls).items()):
        if isinstance(value, Setting):
            value.name = name
            SETTINGS[name] = value
            setattr(cls, name, value.read())
    for name, place in LAYOUT.items():
        setattr(cls, name, cls.DATA_DIR / place)
    return cls


@_from_environment
class Config:
    ENV_FILE = ENV_FILE
    # Everything the service keeps, in one folder laid out as LAYOUT says: the database, the buckets' files, the jobs'
    # folders and inputs, what /admin saves (model servers, keys) and the evidence captures with their key.
    DATA_DIR = setting(folder, "data")
    # Send /admin to the setup wizard while no API key is configured.
    SETUP_WIZARD = setting(flag, True)
    # The one-time code the wizard asks for; a random one is logged at startup when unset.
    SETUP_CODE = setting(optional, None, secret=True)

    # Model cache settings. MAX_MEMORY_GB budgets the loaded models' sizes (estimated before loading), in each
    # memory: a CUDA GPU's and the RAM apart; 0 means no budget, only the memory free.
    MAX_MEMORY_GB = setting(float, 8.0, minimum=0, admin="now")
    # Seconds a request may wait for its model, for room to load it or behind the requests ahead of it, before a 503.
    MODEL_WAIT_TIMEOUT = setting(float, 120.0, minimum=0, admin="restart")
    # Unload a model nobody used for this many seconds; 0 keeps it until evicted.
    MODEL_IDLE_TIMEOUT = setting(float, 0.0, minimum=0, admin="restart")
    # Seconds an idle model keeps its place before another model may take it: its client's next request is usually
    # on the way, and swapping models on every request costs a load each time. 0 lets an idle model go at once.
    MODEL_KEEP_S = setting(float, 3.0, minimum=0, admin="restart")
    # Seconds a load waits before it may take a busy model's place from work of the same priority (X-Priority): the
    # busy model's requests finish, new ones wait, and it is unloaded. Keep it well above a load time and below
    # MODEL_WAIT_TIMEOUT. 0: a busy model keeps its place from work of the same priority.
    MODEL_TURN_S = setting(float, 15.0, minimum=0, admin="restart")
    # Models to load at startup, as "model_id:task" (or "model_id" for the
    # task a model file claims it for, else text-generation), comma-separated.
    # PINNED_MODELS are loaded too and never evicted; only an explicit unload
    # removes them.
    PRELOAD_MODELS = setting(items, "", admin="restart")
    PINNED_MODELS = setting(items, "", admin="restart")
    # Models served by OpenAI-compatible servers (Ollama, LM Studio, mlx-vlm,
    # vLLM, llama-server, ...), each by its one backend; see
    # model_servers.example.toml. Missing: none.
    MODEL_SERVERS_FILE = setting(lambda text: PROJECT_ROOT / (text or "model_servers.toml"), PROJECT_ROOT / "model_servers.toml")
    # Let /admin save model server commands (cmd, env), which run on this host
    # as this service's user. Off: /admin keeps only the ones the file gives.
    MODEL_SERVERS_ALLOW_COMMANDS = setting(flag, False)

    # API settings. This machine only unless told otherwise (the image sets
    # 0.0.0.0): until the setup wizard runs, the API has no key.
    HOST = setting(str, "127.0.0.1")
    PORT = setting(int, 8000, minimum=1)
    RELOAD = setting(flag, False)  # dev-only auto reload
    DEBUG = setting(flag, False)   # include exception text in error responses

    # Request limits
    MAX_INPUT_CHARS = setting(int, 20000, minimum=1, admin="restart")
    MAX_GENERATION_LENGTH = setting(int, 1024, minimum=1, admin="restart")
    # Images and audio in chat messages: per item, and items per request.
    MAX_MEDIA_BYTES = setting(int, 10 * 1024 * 1024, minimum=1, admin="restart")
    MAX_MEDIA_PARTS = setting(int, 8, minimum=0, admin="restart")
    # /v1/audio/transcriptions uploads (OpenAI's own limit is 25 MB).
    MAX_AUDIO_BYTES = setting(int, 25 * 1024 * 1024, minimum=1, admin="restart")
    # Texts per /v1/embeddings request.
    MAX_EMBEDDING_INPUTS = setting(int, 256, minimum=1, admin="restart")
    # Inputs per POST /inference/batch request.
    MAX_BATCH_INPUTS = setting(int, 256, minimum=1, admin="restart")
    # Milliseconds a single request to an idle model waits for others to share a forward pass with, on a model that
    # answers several in one call (the generic classifiers, question-answering, embedding and rerank models); requests
    # waiting for a busy model are batched without it. 0 answers each request alone.
    BATCH_WAIT_MS = setting(float, 2.0, minimum=0, admin="restart")
    # Token IDs a prompt given as tokens may hold, and prompts per /v1/completions request.
    MAX_PROMPT_TOKENS = setting(int, 32768, minimum=1, admin="restart")
    MAX_COMPLETION_PROMPTS = setting(int, 64, minimum=1, admin="restart")

    # CORS settings
    CORS_ORIGINS = setting(items, "*", admin="restart")

    # Access control. When API_KEY is set (or a client key was made in /admin:
    # access/keys.py), every endpoint except / and /health requires
    # "Authorization: Bearer <key>" or "X-API-Key: <key>".
    API_KEY = setting(optional, None, secret=True)
    # Model IDs clients may load. Empty means any Hugging Face Hub model.
    ALLOWED_MODELS = setting(items, "", admin="now")
    # Key for administration: the /admin dashboard and its API, loading and
    # unloading models, and /models/status. Unset means API_KEY guards those
    # too. The admin key is also accepted wherever API_KEY is.
    ADMIN_API_KEY = setting(optional, None, secret=True)
    # The key that opens the API keys typed into /admin (kept encrypted in
    # DATA_DIR). Unset: the operating system's credential store keeps one.
    SECRETS_MASTER_KEY = setting(optional, None, secret=True)

    # Model settings
    DEFAULT_DEVICE = setting(device, "auto", admin="restart")
    # Hub repos allowed to run their own Python code (FastVLM needs this, as do some embedding and rerank models).
    # TRUST_REMOTE_CODE=false disables it for all of them.
    TRUST_REMOTE_CODE = setting(flag, True)
    TRUST_REMOTE_CODE_MODELS = setting(items, "apple/FastVLM-0.5B,apple/FastVLM-1.5B,apple/FastVLM-7B")

    # Directory a vision-language request's image must be inside; DATA_DIR/images unless set.
    IMAGE_DIR = setting(folder, lambda: str(SETTINGS["DATA_DIR"].read() / "images"))

    # Most memory DuckDB may use for its work (it shares the process with the models): its memory_limit, as 1GB, 512MB,
    # 50%.
    DATABASE_MEMORY = setting(memory, "1GB", admin="restart")
    # Backups (backup/): each one archive of the database and every other file of DATA_DIR, taken while the service
    # runs, from /admin or on a schedule, kept in BACKUP_DIR (DATA_DIR/backups unless set; never inside a backup). The
    # newest BACKUP_KEEP are kept, the older deleted after each new one; 0 keeps every one.
    BACKUP_DIR = setting(folder, lambda: str(SETTINGS["DATA_DIR"].read() / "backups"))
    BACKUP_KEEP = setting(int, 7, minimum=0, admin="restart")
    # The age recipients (age1..., public keys) each archive is sealed to; none keeps archives plain. Not packed: a
    # restore leaves it as it is. Not changed from /admin: a sealed archive holds the saved keys opened, so whoever
    # names a recipient can read them, and the admin key never reads them back.
    BACKUP_RECIPIENTS = setting(agekeys.recipients, "")
    # Rows a /db table with a vector field holds at most (413 past it): a vector search compares every row, so its
    # time grows with them (about 50 ms per 50,000 vectors of 384 numbers).
    VECTOR_MAX_ROWS = setting(int, 100_000, minimum=1, admin="restart")
    # Largest file a bucket takes (413 past it): 1 GiB. Uploads stream to disk, never into memory, so this guards
    # the disk, not the process: room for a long recording or a dataset, not for a client to fill the disk at once.
    MAX_FILE_BYTES = setting(int, 1024 ** 3, minimum=1, admin="restart")
    # Views (views/: saved reads a client key runs): the rows one answers at most, which a view may lower, and how long
    # its SQL may run, in milliseconds, which a view may lower too (past it the read is stopped: 503).
    VIEW_MAX_ROWS = setting(int, 1000, minimum=1, admin="restart")
    VIEW_TIME_LIMIT_MS = setting(int, 5000, minimum=1, admin="restart")

    # Traces: each request's inputs and outputs, kept in the request log
    # (monitoring/) for debugging and for building benchmark datasets, deleted
    # once older than this many days (hourly), and never kept longer than
    # their request (MONITORING_RETENTION_DAYS); 0 records none, and deletes
    # those kept before.
    TRACE_RETENTION_DAYS = setting(float, 3.0, minimum=0, admin="restart")
    # Longest string a trace keeps per field; longer ones are cut.
    TRACE_MAX_CHARS = setting(int, 8000, minimum=0, admin="restart")
    # The LLM judge for benchmark runs (/admin Evals): a model ID, asked through this service's own /v1 (one on
    # another server is a model server entry). Each judging can name another.
    JUDGE_MODEL = setting(str, "", admin="now")

    # Jobs (jobs/): long-running scripts such as AutoGluon training, each run
    # in its own process and environment:
    # JOB_ENVS_DIR/<env>/bin/python, installed by the setup-env job (scripts/setup_job_env.sh).
    JOB_ENVS_DIR = setting(folder, "envs")
    # Jobs run at once; more wait in a queue.
    MAX_RUNNING_JOBS = setting(int, 1, minimum=1, admin="restart")
    # CPU cores a job may use; 0 is every core but one, which stays with the service.
    JOB_NUM_CPUS = setting(int, 0, minimum=0, admin="restart")
    # cpu, cuda, mps or auto. Jobs get their own process, so on an Apple GPU
    # they do not take turns with the models; cpu keeps them off it.
    JOB_DEVICE = setting(str, "cpu", admin="restart")
    # Webhooks: URLs POSTed to every event (a job, an eval run, a workflow run, a backup, an import... finished; an
    # alert), and the secret their webhook-signature header is made with (empty: no signature). /admin saves
    # endpoints of its own, each told of the events it names. Set on the host only: they may be private addresses, so
    # one /admin could set would let the admin key reach the host's network.
    WEBHOOK_URLS = setting(items, "")
    WEBHOOK_SECRET = setting(optional, None, secret=True)
    # Let the webhook URLs the admin gives (the endpoints /admin saves, a job's, a run's or a workflow run's
    # webhook_url) be private and local addresses (a receiver on the LAN). WEBHOOK_URLS may always be: the host's.
    WEBHOOK_ALLOW_PRIVATE = setting(flag, False)
    # Largest file POST /jobs/data accepts.
    JOB_MAX_UPLOAD_BYTES = setting(int, 2 * 1024 ** 3, minimum=1, admin="restart")

    # Enrichers (enrichers/): look a value up in outside services.
    # Which sources may run, by what their terms allow: open, attribution,
    # non_commercial, paid. A commercial deployment drops non_commercial.
    ENRICHER_TERMS = setting(items, "open,attribution,non_commercial,paid", admin="restart")
    # Let enrichers call private and local addresses (a source on the LAN).
    ENRICH_ALLOW_PRIVATE = setting(flag, False)
    # Enrichers running at once across all lookups.
    ENRICH_CONCURRENCY = setting(int, 8, minimum=1, admin="restart")

    # Evidence capture (evidence/): signed, hash-chained records of web pages a
    # browser extension captures, with their files.
    # RFC 3161 time stamping authority each record's hash is sent to; empty disables it.
    EVIDENCE_TSA_URL = setting(str.strip, "https://freetsa.org/tsr", admin="restart")
    # Browser origins allowed on /evidence, exactly; empty means any chrome-extension:// or moz-extension://.
    EVIDENCE_ALLOWED_ORIGINS = setting(items, "", admin="now")
    # Look the captured page's address and hosts up with the enrichers and keep what they
    # said inside the signed record, within this many seconds in all.
    EVIDENCE_ENRICH = setting(flag, True, admin="now")
    EVIDENCE_ENRICH_TIMEOUT = setting(float, 20.0, minimum=0, admin="now")
    # Largest capture POST /evidence/captures takes, its files and metadata in all, in bytes (413 past it): 256 MiB.
    # A capture's files are held in memory while they are checked, read for their words and signed.
    EVIDENCE_MAX_BYTES = setting(int, 256 * 1024 ** 2, minimum=1, admin="now")

    # Logging
    LOG_LEVEL = setting(level, "INFO", admin="restart")

    # Days of the request log and model events kept for the /admin dashboard,
    # in the database (a request's inputs and outputs, its traces, are kept
    # TRACE_RETENTION_DAYS, above, at most as long). 0 records none.
    MONITORING_RETENTION_DAYS = setting(float, 7.0, minimum=0, admin="restart")

    # Days of the audit log (api/audit.py: every change an admin makes, and every
    # delete), in the database. 0 keeps none.
    AUDIT_RETENTION_DAYS = setting(float, 365.0, minimum=0, admin="restart")

    # Days the client keys' usage is kept (access/usage.py: each key's requests
    # by route and hour, how they went and their time), in the database.
    KEY_USAGE_RETENTION_DAYS = setting(float, 90.0, minimum=1, admin="restart")

    # Workflows' Script nodes (workflows/scripts.py), and custom nodes (Script nodes saved by name, workflows/custom.py):
    # Python an admin writes, run on each page of rows in a process of its own, sandboxed (no network, no files but its
    # own folder), in a job environment's Python. Off unless turned on here: it lets the admin key run code on this
    # host, inside that sandbox. SCRIPT_PROCESSES caps the scripts' processes at once (on macOS the only bound on their
    # memory); SCRIPT_SPARES of them per environment used in the last 10 minutes wait started, for a run to take.
    WORKFLOW_SCRIPTS = setting(flag, False)
    SCRIPT_PROCESSES = setting(int, 4, minimum=1, admin="restart")
    SCRIPT_SPARES = setting(int, 1, minimum=0, admin="restart")

    # Days a workflow's finished runs are kept (workflows/): each run's task, its
    # counts and the spec it ran, which the rows it wrote name in _run; deleted
    # hourly once older. 0 keeps them until their workflow is deleted.
    WORKFLOW_RUN_DAYS = setting(float, 30.0, minimum=0, admin="restart")

    @classmethod
    def needs_setup(cls) -> bool:
        """True until the setup wizard has run (or been skipped) or a key is configured."""
        return cls.SETUP_WIZARD and not cls.API_KEY and not cls.ADMIN_API_KEY

    @classmethod
    def apply(cls, values: dict[str, str]) -> None:
        """Make settings written to the settings file take effect in this process: each one named is read again.

        What is read per request (keys, allowed models, limits) changes at
        once; what was used at startup, such as CORS_ORIGINS, on restart.
        """
        # One a real environment variable sets stays its: it wins again on the next start.
        _FROM_FILE.update(name for name in values if not cls.set_by_environment(name))
        os.environ.update(values)
        for name in values:
            if name in SETTINGS:
                setattr(cls, name, SETTINGS[name].read())

    @classmethod
    def described(cls) -> dict[str, Any]:
        """Every setting's effective value, for /admin: secrets only as set or not, paths as text."""
        out: dict[str, Any] = {}
        for name, spec in SETTINGS.items():
            value = getattr(cls, name)
            if spec.secret:
                value = "set" if value else "not set"
            elif isinstance(value, Path):
                value = str(value)
            out[name] = value
        return out

    @staticmethod
    def set_by_environment(name: str) -> bool:
        """Whether a real environment variable sets ``name``; it then wins over the file on every start."""
        return bool(os.environ.get(name)) and name not in _FROM_FILE

    @classmethod
    def warnings(cls, client_keys: bool = False) -> list[str]:
        """Settings that are risky outside development, logged at startup and shown on /admin. ``client_keys``: whether
        a client key was ever made in /admin, which makes the client routes need a key without API_KEY."""
        found = []
        if cls.SECRETS_MASTER_KEY and not cls.set_by_environment("SECRETS_MASTER_KEY"):
            found.append("SECRETS_MASTER_KEY is in the .env file, in plain text: set it in the real environment")
        if not cls.API_KEY and not client_keys:
            found.append("API_KEY is not set and no client key was made: the API accepts unauthenticated requests")
        elif not cls.ADMIN_API_KEY:
            found.append("ADMIN_API_KEY is not set: anyone with API_KEY can load, unload and clear models" if cls.API_KEY
                         else "ADMIN_API_KEY is not set: the admin's routes accept unauthenticated requests")
        if cls.API_KEY and cls.ADMIN_API_KEY == cls.API_KEY:
            found.append("ADMIN_API_KEY is the same as API_KEY: every client that holds API_KEY is the admin")
        for name in ("API_KEY", "ADMIN_API_KEY"):
            key = getattr(cls, name)
            if key and len(key) < MIN_KEY_CHARS:
                found.append(f"{name} is shorter than {MIN_KEY_CHARS} characters: it can be guessed")
        if not cls.ALLOWED_MODELS:
            found.append("ALLOWED_MODELS is empty: clients can make the server download any Hub model")
        if "*" in cls.CORS_ORIGINS:
            found.append("CORS_ORIGINS is *: any website can call the API from a browser")
        if cls.DEBUG:
            found.append("DEBUG is on: error responses include exception text")
        if cls.MODEL_TURN_S and cls.MODEL_TURN_S >= cls.MODEL_WAIT_TIMEOUT:
            found.append("MODEL_TURN_S is not below MODEL_WAIT_TIMEOUT: a load gives up (503) before its turn comes")
        if cls.DEFAULT_DEVICE in ("auto", "cuda") and _cpu_torch_beside_a_gpu():
            found.append("torch is the CPU build, but this machine has an NVIDIA GPU: models run on the CPU. Install the"
                         " CUDA build (TORCH=cuda make up, or UV_NO_GROUP=cpu; docs/GUIDE.md), or set DEFAULT_DEVICE=cpu")
        return found


# Where the settings are documented, one comment per setting or block of them.
EXAMPLE_FILE = PROJECT_ROOT / "env.example"
_ASSIGNED = re.compile(r"^#?\s*([A-Z][A-Z0-9_]*)=")


def documented(path: Path = EXAMPLE_FILE) -> dict[str, str]:
    """Each setting's comment in env.example, for /admin: the comment lines above its line (``NAME=``, or ``# NAME=``
    for one left at its default), which the settings of one block share. Empty when the file is missing."""
    try:
        lines = path.read_text().splitlines()
    except OSError:
        return {}
    found: dict[str, str] = {}
    comment: list[str] = []
    assigned = False
    for line in lines:
        match = _ASSIGNED.match(line.strip())
        if not line.strip():
            comment, assigned = [], False
        elif match:
            if match.group(1) in SETTINGS:
                found[match.group(1)] = " ".join(comment)
            assigned = True
        elif line.lstrip().startswith("#"):
            if assigned:
                comment, assigned = [], False
            comment.append(line.lstrip("# ").strip())
    return found


def launch_environment() -> dict[str, str]:
    """The environment the service starts again from when /admin restarts it (main.py): the real one it was launched
    with, as it was then (a setting /admin changed for now does not become one), and the variables set since that came
    from neither the .env file nor the keys saved in /admin (main.py's SETUP_CODE), so it reads those afresh."""
    added = {name: value for name, value in os.environ.items() if name not in _LAUNCHED and name not in _FROM_FILE}
    return {**_LAUNCHED, **added}


def _cpu_torch_beside_a_gpu() -> bool:
    """Whether torch is the CPU build (the default install on Linux) while nvidia-smi says there is an NVIDIA GPU,
    so DEFAULT_DEVICE=auto quietly runs on the CPU. Read from the installed package, without importing torch."""
    try:
        return metadata.version("torch").endswith("+cpu") and shutil.which("nvidia-smi") is not None
    except metadata.PackageNotFoundError:
        return False
