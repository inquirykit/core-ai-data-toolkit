"""
What MODEL_SERVERS_FILE and /admin say about model servers: providers, models
and their backends.

An entry is a name the operator chooses for a model, and what serves it. A
model ID is served by one or more backends, tried in order when the model
loads (models/servers/model.py). Each backend says where with one of:

- ``provider``: a server named once under [providers], such as Ollama or LM
  Studio;
- ``url``: a server that already runs elsewhere;
- ``cmd``: a server this service starts, ``{port}`` replaced by a free port;
- ``hub``: a Hugging Face model run in this process by the model file that
  serves it.

An entry may be for any task with a contract (models/contracts.py, or a
model file's ``define_task``). A server elsewhere answers only the tasks the
OpenAI API has (``REMOTE_TASKS``); an entry for any other task, a classifier
say, runs its model here, so its backends are ``hub`` ones. A ``hub`` backend
may name any model this service runs, a classifier a job trained
(``trained:<job id>``) too: so an entry is also an alias, and pointing its
``hub`` at the next model trained keeps the name that clients, workflows,
grants and vector fields hold.

A ``hub`` backend can say how its model loads: ``revision`` and ``max_length``,
for the model files that read them (their ``load_settings``; the embedding and
rerank ones). Which repos may run their own code is TRUST_REMOTE_CODE_MODELS's
to say, not an entry's.

A model without ``backends`` is its own one backend: the flat form, with
``cmd`` or ``url`` beside ``task``, as the file has always taken.

The TOML file (MODEL_SERVERS_FILE) is the operator's. Entries saved from /admin
go to a JSON file of the same shape (in DATA_DIR). One saved there replaces the
file's entry of the same name, and deleting it brings the file's back, as with
enrichers. Commands run on this host, so /admin may only save the ``cmd`` and
``env`` the file already gives the same model, unless
MODEL_SERVERS_ALLOW_COMMANDS is on (``new_commands``).

A provider's API key is in neither file: it is an environment variable named
after the provider (``key_variable``), which /admin saves encrypted
(core/keystore.py) and fills at startup.
"""

import functools
import json
import os
import re
import shlex
import threading
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal
from collections.abc import Callable
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from core.errors import Conflict, Forbidden, NotFound, Refused, ServiceError

from .. import contracts

# The tasks a server elsewhere answers, through the OpenAI API (openai_client.py: chat, embeddings, rerank,
# transcriptions). An entry for another task runs its model in this process.
REMOTE_TASKS = ("text-generation", "vision-language", "embedding", "rerank", "speech-to-text")

PROVIDER_NAME = re.compile(r"^[a-z][a-z0-9_-]{0,62}$")
MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")
# What a hub backend may say about how its model loads (see BaseModel.load_settings).
LOAD_SETTINGS = ("revision", "max_length")

FROZEN = ConfigDict(extra="forbid", frozen=True)
# The keys that say where a backend is; exactly one is given.
PLACES = ("provider", "url", "cmd", "hub")
# What a backend takes from its provider unless it sets them itself.
INHERITED = ("url", "health_path", "max_concurrency", "request_timeout", "on_evict")


def _base_url(value: str | None) -> str | None:
    if value is None:
        return None
    if not re.match(r"^https?://[^\s/]+", value):
        raise ValueError("url starts with http:// or https:// and a host")
    return value.rstrip("/")


def without_credentials(url: str) -> str:
    """``url`` as the service shows it (a backend's label, a probe's detail, a model's upstream; so logs, traces,
    answers and /admin): without a user and password, which only the requests to it carry."""
    parts = urlsplit(url)
    return parts._replace(netloc=parts.netloc.rpartition("@")[2]).geturl()


def key_variable(provider: str) -> str:
    """The environment variable that holds a provider's API key. It is made from the name, never chosen, so a provider
    cannot be pointed at another of the service's secrets and send that to its URL."""
    return f"PROVIDER_{re.sub(r'[^A-Z0-9]', '_', provider.upper())}_API_KEY"


def provider_key(provider: str) -> str:
    """The provider's API key as it is now; "" when it has none."""
    return os.environ.get(key_variable(provider), "")


def is_key_variable(name: str) -> bool:
    """Whether ``name`` is a provider's key, by its form: the provider need not exist."""
    return name.startswith("PROVIDER_") and name.endswith("_API_KEY")


class Provider(BaseModel):
    """A server that runs elsewhere (Ollama, LM Studio, a GPU box), named once for every backend that uses it."""

    model_config = FROZEN

    url: str = Field(..., description="Its base URL, e.g. http://127.0.0.1:11434")
    health_path: str = Field("/v1/models", pattern=r"^/", description="GET path that answers 200 when it is up")
    max_concurrency: int = Field(8, ge=1, le=1024, description="Requests sent at once")
    request_timeout: float = Field(600.0, gt=0, le=86400, description="Seconds per request")
    on_evict: Literal["stop", "unload"] = Field(
        "stop", description='"unload": ask the server to unload the model when the cache evicts it (Ollama)'
    )
    description: str = Field("", max_length=500)

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        return _base_url(value)


class Backend(BaseModel):
    """One way to serve a model. Exactly one of provider, url, cmd and hub says where."""

    model_config = FROZEN

    provider: str | None = Field(None, description="A server named under [providers]")
    url: str | None = Field(None, description="A server that already runs: its base URL")
    cmd: tuple[str, ...] = Field((), description="A server to start here; {port} is replaced by a free port")
    hub: str | None = Field(None, description="A model run in this process: a Hub ID, or trained:<job id>")
    revision: str | None = Field(
        None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$",
        description="The hub model's branch, tag or commit to load (default: main)",
    )
    max_length: int | None = Field(
        None, ge=1, le=1_048_576,
        description="Tokens the hub model reads of each text or pair, at most its own length; the rest is cut",
    )
    upstream_model: str | None = Field(None, description='The "model" sent to the server (default: the model ID)')
    memory_gb: float = Field(
        0.0, ge=0, le=4096,
        description="Counted against MAX_MEMORY_GB. 0: estimated from the weights (cmd, hub), none for a server elsewhere",
    )
    max_concurrency: int = Field(8, ge=1, le=1024, description="Requests sent at once")
    startup_timeout: float = Field(600.0, gt=0, le=86400, description="Seconds a started server has to answer")
    request_timeout: float = Field(600.0, gt=0, le=86400, description="Seconds per request")
    health_path: str = Field("/v1/models", pattern=r"^/", description="GET path that answers 200 when it is up")
    on_evict: Literal["stop", "sleep", "unload"] = Field(
        "stop", description='"sleep": vLLM sleep mode (cmd); "unload": ask the server to unload the model (Ollama)'
    )
    env: dict[str, str] = Field(default_factory=dict, description="Extra environment variables for a cmd server")
    extra: dict[str, Any] = Field(
        default_factory=dict, description="Fields added to each chat request; the request's own win",
    )

    @field_validator("cmd", mode="before")
    @classmethod
    def split_cmd(cls, value: Any) -> Any:
        return shlex.split(value) if isinstance(value, str) else value

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str | None) -> str | None:
        return _base_url(value)

    @model_validator(mode="after")
    def one_place(self) -> "Backend":
        given = [name for name in PLACES if getattr(self, name)]
        if len(given) != 1:
            raise ValueError("give one of provider, url, cmd or hub" + (f", not {' and '.join(given)}" if given else ""))
        if self.on_evict == "sleep" and not self.cmd:
            raise ValueError('on_evict "sleep" is for cmd backends (vLLM sleep mode)')
        if self.on_evict == "unload" and (self.cmd or self.hub):
            raise ValueError('on_evict "unload" is for provider and url backends (Ollama)')
        if self.env and not self.cmd:
            raise ValueError("env is for cmd backends")
        given = [name for name in LOAD_SETTINGS if getattr(self, name)]
        if given and not self.hub:
            raise ValueError(f"{', '.join(given)} {'is' if len(given) == 1 else 'are'} for hub backends")
        return self

    def load_settings(self) -> dict[str, Any]:
        """The load settings this backend gives, for the in-process model's options."""
        return {name: getattr(self, name) for name in LOAD_SETTINGS if getattr(self, name)}

    @property
    def kind(self) -> str:
        """"cmd", "hub" or "url" (a provider's backend is a url one)."""
        return "cmd" if self.cmd else "hub" if self.hub else "url"

    def label(self) -> str:
        """What /admin, the log and traces call it: the provider, the URL, the program, or in-process."""
        if self.provider:
            return self.provider
        if self.cmd:
            return Path(self.cmd[0]).name
        if self.hub:
            return "in-process"
        return without_credentials(self.url) if self.url else ""


class ModelEntry(BaseModel):
    """What a file or /admin says about one model ID: its task and its backends, in the order they are tried."""

    model_config = FROZEN

    task: str = Field(..., min_length=1, max_length=100, description="A task with a contract (GET /tasks)")
    backends: tuple[Backend, ...] = Field(..., min_length=1, max_length=16)
    description: str = Field("", max_length=500, description="One line the model browser shows")
    tags: tuple[str, ...] = Field((), max_length=20, description="Labels to filter by in the model browser")

    @model_validator(mode="after")
    def served_here_or_elsewhere(self) -> "ModelEntry":
        if self.task not in tasks():
            raise ValueError(f"no task named {self.task!r}; the tasks are {', '.join(tasks())}")
        elsewhere = [b.label() for b in self.backends if not b.hub]
        if self.task not in REMOTE_TASKS and elsewhere:
            raise ValueError(f"{self.task} runs in this process, so its backends are hub ones, not "
                             f"{', '.join(elsewhere)} (a server elsewhere answers {', '.join(REMOTE_TASKS)})")
        return self


def tasks() -> list[str]:
    """The tasks an entry may be for: every task with a contract, the model files' own once they are imported."""
    return list(contracts.defined())


class ServerSpec(ModelEntry):
    """A model entry with its ID."""

    model_config = ConfigDict(**FROZEN, protected_namespaces=())

    model_id: str


def with_provider(backend: Backend, providers: dict[str, Provider]) -> Backend:
    """``backend`` with its provider's settings filled in (the ones it sets win). KeyError: no such provider."""
    if not backend.provider:
        return backend
    provider = providers[backend.provider]
    inherited = {name: getattr(provider, name) for name in INHERITED if name not in backend.model_fields_set}
    return backend.model_copy(update=inherited)


# ------------------------------------------------------------------ parsing
MODEL_KEYS = {"task", "backends", "description", "tags"}
BACKEND_KEYS = set(Backend.model_fields)


def describe_error(error: ValidationError, strip: str = "") -> str:
    """A validation error in one line: where and what, for each problem (``strip``: a location prefix to drop)."""
    problems = error.errors()
    # A list whose items failed also reports itself as too short; the items' errors say why.
    if any(p["type"] != "too_short" for p in problems):
        problems = [p for p in problems if p["type"] != "too_short"]
    parts = []
    for problem in problems:
        where = ".".join(str(p) for p in problem["loc"])
        if strip and (where == strip or where.startswith(strip + ".")):
            where = where[len(strip) + 1:]
        message = problem["msg"].removeprefix("Value error, ")
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts)


def parse_entry(model_id: str, raw: Any) -> ServerSpec:
    """One ``[models."<id>"]`` table, with ``backends`` or flat. ValueError when it is not valid."""
    if not MODEL_ID.match(model_id):
        raise ValueError(f"{model_id}: a model ID is letters, digits and ._:/@+- (up to 200)")
    if not isinstance(raw, dict):
        raise ValueError(f"{model_id}: expected a table")
    unknown = sorted(set(raw) - MODEL_KEYS - BACKEND_KEYS)
    if unknown:
        raise ValueError(f"{model_id}: unknown keys {unknown}")
    values = dict(raw)
    flat = {key: values.pop(key) for key in list(values) if key in BACKEND_KEYS}
    if "backends" in values and flat:
        raise ValueError(f"{model_id}: {', '.join(sorted(flat))} go on each backend when backends is given")
    if "backends" not in values:
        values["backends"] = [flat]
    try:
        return ServerSpec(model_id=model_id, **values)
    except ValidationError as e:
        raise ValueError(f"{model_id}: {describe_error(e, '' if 'backends' in raw else 'backends.0')}") from None


def parse_provider(name: str, raw: Any) -> Provider:
    if not PROVIDER_NAME.match(name):
        raise ValueError(f"{name}: a provider name is lower case letters, digits, _ and - (up to 63)")
    if not isinstance(raw, dict):
        raise ValueError(f"{name}: expected a table")
    try:
        return Provider(**raw)
    except ValidationError as e:
        raise ValueError(f"{name}: {describe_error(e)}") from None


@dataclass
class Layer:
    """What one file says: its providers and models, and what it could not read (where -> why)."""

    providers: dict[str, Provider] = field(default_factory=dict)
    models: dict[str, ServerSpec] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)


def parse_layer(data: dict[str, Any]) -> Layer:
    """The providers and models of ``data`` (the files' shape); a bad entry is a problem, the rest still count."""
    layer = Layer()
    unknown = sorted(set(data) - {"providers", "models"})
    if unknown:
        layer.problems["file"] = f"unknown tables {unknown}"
    for name, raw in (data.get("providers") or {}).items():
        try:
            layer.providers[name] = parse_provider(name, raw)
        except ValueError as e:
            layer.problems[f"providers.{name}"] = str(e)
    for model_id, raw in (data.get("models") or {}).items():
        try:
            layer.models[model_id] = parse_entry(model_id, raw)
        except ValueError as e:
            layer.problems[f"models.{model_id}"] = str(e)
    return layer


def parse_specs(data: dict[str, Any]) -> dict[str, ServerSpec]:
    """The models of ``data``; ValueError on the first entry that is not valid."""
    layer = parse_layer(data)
    if layer.problems:
        raise ValueError(next(iter(layer.problems.values())))
    return layer.models


def dump_entry(spec: ModelEntry) -> dict[str, Any]:
    """An entry as the saved file holds it: only what was given, so a provider's settings stay inherited."""
    return spec.model_dump(mode="json", exclude_unset=True, exclude={"model_id"})


def new_commands(spec: ModelEntry, *known: ModelEntry | None) -> list[str]:
    """The commands ``spec`` would run that none of ``known`` does (with the same env): what /admin may not add
    unless MODEL_SERVERS_ALLOW_COMMANDS is on. ``known``: the file's entry and the one in effect."""
    def command(backend: Backend) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        return backend.cmd, tuple(sorted(backend.env.items()))

    seen = {command(b) for entry in known if entry is not None for b in entry.backends if b.cmd}
    return [shlex.join(b.cmd) for b in spec.backends if b.cmd and command(b) not in seen]


# -------------------------------------------------------------------- store
@dataclass
class Effective:
    """The model servers in effect: the file's, each replaced by the saved one of the same name."""

    file: Layer
    saved: Layer
    providers: dict[str, Provider] = field(default_factory=dict)
    models: dict[str, ServerSpec] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)

    def __post_init__(self):
        self.providers = {**self.file.providers, **self.saved.providers}
        self.models = {**self.file.models, **self.saved.models}
        self.problems = {
            **{f"file: {k}": v for k, v in self.file.problems.items()},
            **{f"saved: {k}": v for k, v in self.saved.problems.items()},
        }
        for model_id, spec in self.models.items():
            for backend in spec.backends:
                if backend.provider and backend.provider not in self.providers:
                    self.problems[f"models.{model_id}"] = f"{model_id}: no provider named {backend.provider!r}"

    def origin(self, table: str, name: str) -> str:
        """"file", "saved", or "replaced" (saved, over the file's of the same name)."""
        in_file = name in getattr(self.file, table)
        if name in getattr(self.saved, table):
            return "replaced" if in_file else "saved"
        return "file"

    def users(self, provider: str) -> list[str]:
        """The models with a backend on ``provider``."""
        return [m for m, spec in self.models.items() if any(b.provider == provider for b in spec.backends)]


# The saved file's edits, one at a time in this process: each reads the file, checks the change against what is in
# effect and writes the file whole (through one .tmp file), and the routes run them on threads, each with a store of
# its own.
_EDITING = threading.Lock()


def _one_at_a_time(edit: Callable) -> Callable:
    @functools.wraps(edit)
    def locked(*args: Any) -> Any:
        with _EDITING:
            return edit(*args)
    return locked


class ServerStore:
    """Reads MODEL_SERVERS_FILE and the saved file (on every call: they are small), and writes the saved one: the
    edits /admin makes, each checked against what is in effect."""

    def __init__(self, file: Path, saved: Path, allow_commands: bool = False):
        self.file = Path(file)
        self.saved = Path(saved)
        self.allow_commands = allow_commands

    @classmethod
    def from_config(cls) -> "ServerStore":
        from core.config import Config

        return cls(Config.MODEL_SERVERS_FILE, Config.MODEL_SERVERS_SAVED_FILE, Config.MODEL_SERVERS_ALLOW_COMMANDS)

    def read_file(self) -> Layer:
        if not self.file.is_file():
            return Layer()
        try:
            return parse_layer(tomllib.loads(self.file.read_text()))
        except (OSError, tomllib.TOMLDecodeError) as e:
            return Layer(problems={"file": f"{self.file}: {e}"})

    def _saved_raw(self) -> dict[str, Any]:
        if not self.saved.is_file():
            return {}
        data = json.loads(self.saved.read_text())
        if not isinstance(data, dict):
            raise ValueError("expected a JSON object")
        return data

    def read_saved(self) -> Layer:
        try:
            return parse_layer(self._saved_raw())
        except (OSError, ValueError) as e:
            return Layer(problems={"file": f"{self.saved}: {e}"})

    def effective(self) -> Effective:
        return Effective(self.read_file(), self.read_saved())

    # ------------------------------------------------------------ writing
    @_one_at_a_time
    def save_provider(self, name: str, provider: Provider) -> None:
        """Create or replace a saved provider; every backend on it uses the new settings. A provider's API key is for
        its URL, so Conflict for a new URL while it has one, and for a new provider whose key is already set, which was
        given for no URL here: such a provider goes in the file."""
        if not PROVIDER_NAME.match(name):
            raise Refused("A provider name is lower case letters, digits, _ and - (up to 63)")
        effective = self.effective()
        if any(other != name and key_variable(other) == key_variable(name) for other in effective.providers):
            raise Conflict(f"{name} would share its API key with a provider of nearly the same name: choose another")
        before = effective.providers.get(name)
        if provider_key(name) and before is None:
            raise Conflict(f"{key_variable(name)} is set, and not for {provider.url}: add {name} to {self.file}, or "
                           "choose another name")
        if provider_key(name) and before.url != provider.url:
            raise Conflict(f"The API key of {name} was given for {before.url}: remove it before changing the URL")
        self._change("providers", name, provider.model_dump(mode="json", exclude_unset=True))

    def provider_key_goes(self, name: str) -> bool:
        """Whether deleting provider ``name`` takes its API key with it: unless the file's version, which comes back,
        has the same URL. Refuses what delete_provider would, so that a key is not removed for a delete refused."""
        effective = self._deletable_provider(name)
        restored = effective.file.providers.get(name)
        return restored is None or restored.url != effective.providers[name].url

    @_one_at_a_time
    def delete_provider(self, name: str) -> None:
        """Remove a saved provider, or the saved changes to one in the file (which comes back). Conflict while a
        model's backends use it."""
        self._deletable_provider(name)
        self._change("providers", name, None)

    def _deletable_provider(self, name: str) -> Effective:
        effective = self.effective()
        if name not in effective.providers:
            raise NotFound(f"No provider named {name!r}")
        origin = effective.origin("providers", name)
        if origin == "file":
            raise Refused(f"{name} is in {self.file}; remove it there")
        users = effective.users(name)
        if origin == "saved" and users:
            raise Conflict(f"{', '.join(users)} use {name}; change their backends first")
        return effective

    @_one_at_a_time
    def save_model(self, model_id: str, entry: ModelEntry) -> None:
        """Create or replace a model's saved entry. Forbidden for a command (``cmd``, ``env``) neither the file's entry
        nor the one in effect gives, unless ``allow_commands`` (MODEL_SERVERS_ALLOW_COMMANDS): commands run on this
        host."""
        if not MODEL_ID.match(model_id):
            raise Refused("A model ID is letters, digits and ._:/@+- (up to 200)")
        effective = self.effective()
        spec = ServerSpec.model_validate({**entry.model_dump(exclude_unset=True), "model_id": model_id})
        missing = sorted({b.provider for b in spec.backends if b.provider and b.provider not in effective.providers})
        if missing:
            raise Refused(f"No provider named {', '.join(missing)}")
        if not self.allow_commands:
            added = new_commands(spec, effective.file.models.get(model_id), effective.models.get(model_id))
            if added:
                raise Forbidden(
                    f"MODEL_SERVERS_ALLOW_COMMANDS is off, so /admin cannot add commands ({'; '.join(added)}). "
                    f"Put them in {self.file}, or turn the setting on."
                )
        self._change("models", model_id, dump_entry(spec))

    @_one_at_a_time
    def delete_model(self, model_id: str) -> None:
        """Remove a saved entry, or the saved changes to one in the file (which comes back)."""
        effective = self.effective()
        if model_id not in effective.models:
            raise NotFound(f"No model server entry for {model_id}")
        if effective.origin("models", model_id) == "file":
            raise Refused(f"{model_id} is in {self.file}; remove it there")
        self._change("models", model_id, None)

    def _change(self, table: str, name: str, value: dict[str, Any] | None) -> None:
        """Set (or with None remove) one saved entry, keeping the rest of the file as it is."""
        try:
            raw = self._saved_raw()
            entries = raw.setdefault(table, {})
            if value is None:
                entries.pop(name, None)
            else:
                entries[name] = value
            self.saved.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.saved.with_name(self.saved.name + ".tmp")
            tmp.write_text(json.dumps(raw, indent=2) + "\n")
            os.replace(tmp, self.saved)
        except OSError as e:
            raise ServiceError(f"Could not write the saved model servers file: {e.strerror or e}", status=500) from e
