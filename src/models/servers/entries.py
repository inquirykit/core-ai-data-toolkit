"""
What MODEL_SERVERS_FILE and /admin say about model servers: providers and
models.

An entry is a name the operator chooses for a model, and the one backend that
serves it (models/servers/model.py), which says where with one of:

- ``provider``: a server named once under [providers], such as Ollama or LM
  Studio;
- ``url``: a server that already runs elsewhere;
- ``cmd``: a server this service starts, ``{port}`` replaced by a free port;
- ``hub``: a Hugging Face model run in this process by the model file that
  serves it;
- ``engine``: a server this service starts from an engine the file sets up
  under [engines] (llama.cpp, mlx-lm...), its command made from the entry's
  ``args``. The program and its flags are the file's; the entry gives only
  values, each one word, never a flag, a path inside the folder its field
  names. So /admin may save such an entry without
  MODEL_SERVERS_ALLOW_COMMANDS, and only the file names engines;
- ``same``: another model this one is a name for, loaded once under that
  one's ID: an entry (a vision model's server, say) or any model this
  service runs. Each name keeps its own task, ``defaults``, description and grants, but the
  model it names serves the same task, and is not itself another name.

An entry's ``defaults`` are input fields filled in when a request leaves them
out: one vision model can be "ocr" and "caption", each with its own prompt,
for clients that send only the image.

An entry may be for any task with a contract (models/contracts.py, or a
model file's ``define_task``). A server elsewhere answers only the tasks the
OpenAI API has (``REMOTE_TASKS``); an entry for any other task, a classifier
say, runs its model here, so its backend is a ``hub`` one. A ``hub`` backend
may name any model this service runs, a classifier a job trained
(``trained:<job id>``) too: so an entry is also an alias, and pointing its
``hub`` at the next model trained keeps the name that clients, workflows,
grants and vector fields hold.

A ``hub`` backend can say how its model loads: ``revision`` and ``max_length``,
for the model files that read them (their ``load_settings``; the embedding and
rerank ones). Which repos may run their own code is TRUST_REMOTE_CODE_MODELS's
to say, not an entry's.

The TOML file (MODEL_SERVERS_FILE) is the operator's. Entries saved from /admin
go to a JSON file of the same shape (in DATA_DIR). One saved there replaces the
file's entry of the same name, and deleting it brings the file's back, as with
enrichers. Commands run on this host, so /admin may only save the ``cmd`` and
``env`` the file already gives the same model, unless
MODEL_SERVERS_ALLOW_COMMANDS is on (``new_command``).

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
ENGINE_NAME = re.compile(r"^[a-z][a-z0-9._-]{0,62}$")
MODEL_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/@+-]{0,199}$")
# What a hub backend may say about how its model loads (see BaseModel.load_settings).
LOAD_SETTINGS = ("revision", "max_length")

FROZEN = ConfigDict(extra="forbid", frozen=True)
# The keys that say where a backend is; exactly one is given.
PLACES = ("provider", "url", "cmd", "hub", "engine", "same")
# What a backend is, as /admin shows it (``Backend.kind``).
Kind = Literal["url", "cmd", "hub", "same"]
# What a backend takes from its provider unless it sets them itself.
INHERITED = ("url", "health_path", "max_concurrency", "request_timeout", "on_evict")
# What a backend takes from its engine unless it sets them itself.
ENGINE_SETTINGS = ("health_path", "max_concurrency", "startup_timeout", "request_timeout", "on_evict")
# A field in an engine's command: {name}. {port} is the free port the server is started on.
FIELD = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
# The flag with which a server runs the Python a model's repo or folder brings (vLLM, SGLang, mlx-lm, TGI...).
TRUSTS_REMOTE_CODE = "--trust-remote-code"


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


class EngineField(BaseModel):
    """One value an entry gives its engine: what it is, its checks, and its default."""

    model_config = FROZEN

    type: Literal["path", "int", "text"] = Field("text", description="path: a file or folder on this host; int: a whole number")
    description: str = Field("", max_length=500)
    default: int | str | None = Field(None, description="Taken when the entry gives none")
    optional: bool = Field(False, description="May be left out: the group of words it is in is dropped")
    under: str | None = Field(None, description="path: the folder it must be inside, e.g. ~/models (required)")
    min: int | None = None
    max: int | None = None
    sets: Literal["max_concurrency"] | None = Field(
        None, description="The backend setting this value sets too, e.g. llama-server's --parallel and max_concurrency"
    )

    @model_validator(mode="after")
    def consistent(self) -> EngineField:
        if (self.under is not None) != (self.type == "path"):
            raise ValueError("a path field names the folder its files must be inside (under), and only a path field")
        if self.under is not None:
            try:
                Path(self.under).expanduser()
            except RuntimeError:
                raise ValueError(f"under: {self.under} names no user's home") from None
        if (self.min is not None or self.max is not None or self.sets) and self.type != "int":
            raise ValueError("min, max and sets are for int fields")
        if self.sets and not (self.min is not None and self.min >= 1 and self.max is not None and self.max <= 1024):
            raise ValueError(f"a field that sets {self.sets} has a min of 1 or more and a max of 1024 or less")
        if self.optional and self.default is not None:
            raise ValueError("a field with a default is never left out, so it is not optional")
        if self.default is not None:
            self.value("default", self.default)
        return self

    def value(self, name: str, raw: Any) -> str:
        """``raw`` as the one word of the command it becomes. ValueError for one this field refuses: a value can never
        become a flag, nor reach a file outside ``under``."""
        if self.type == "int":
            if isinstance(raw, bool) or not isinstance(raw, int):
                raise ValueError(f"{name} is a whole number")
            if (self.min is not None and raw < self.min) or (self.max is not None and raw > self.max):
                raise ValueError(f"{name} is from {self.min} to {self.max}")
            # A negative number starts with -: only where the operator's min allows one.
            if raw < 0 and self.min is None:
                raise ValueError(f"{name} is 0 or more")
            return str(raw)
        if not isinstance(raw, str) or not raw.strip():
            raise ValueError(f"{name} is text, not empty")
        if raw.startswith("-"):
            raise ValueError(f"{name} cannot start with -, which would make it a flag")
        if any(c in raw for c in "{}\0\n"):
            raise ValueError(f"{name} cannot hold braces or line breaks")
        if self.type == "path":
            try:
                path = Path(raw).expanduser()
            except RuntimeError:
                raise ValueError(f"{name}: {raw.split('/')[0]} names no user's home") from None
            if not path.is_absolute():
                raise ValueError(f"{name} is a path from / or ~")
            # Checked where it leads, given as named: a file in the Hub cache is a link to a blob without its name.
            if not path.resolve().is_relative_to(Path(str(self.under)).expanduser().resolve()):
                raise ValueError(f"{name} must be inside {self.under}")
            return os.path.abspath(path)
        return raw

    def json_schema(self, name: str) -> dict[str, Any]:
        """This field as a JSON Schema property, for /admin's form."""
        inside = f"inside {self.under}" if self.under else ""
        hint = f"{self.description} ({inside})" if self.description and inside else self.description or inside
        schema: dict[str, Any] = {"title": name, "description": hint,
                                  "type": "integer" if self.type == "int" else "string"}
        if self.min is not None:
            schema["minimum"] = self.min
        if self.max is not None:
            schema["maximum"] = self.max
        if self.default is not None:
            schema["default"] = self.default
        if self.type != "int":
            schema["minLength"] = 1
        return schema


class Engine(BaseModel):
    """A program the operator sets up once (llama.cpp's llama-server, mlx_lm.server, vllm serve): its command with
    fields for each entry to fill, and the backend settings it brings. Only MODEL_SERVERS_FILE names engines, so an
    entry saved from /admin chooses values, never a program."""

    model_config = FROZEN

    description: str = Field("", max_length=500)
    cmd: tuple[str | tuple[str, ...], ...] = Field(
        ..., description="Its words: {name} is a field, {port} the free port; a list inside is a group of words, "
                         "dropped when an optional field in it is left out"
    )
    fields: dict[str, EngineField] = Field(default_factory=dict)
    health_path: str | None = Field(None, pattern=r"^/", description="GET path that answers 200 when it is up")
    max_concurrency: int | None = Field(None, ge=1, le=1024)
    startup_timeout: float | None = Field(None, gt=0, le=86400)
    request_timeout: float | None = Field(None, gt=0, le=86400)
    on_evict: Literal["stop", "sleep"] | None = None
    env: dict[str, str] = Field(default_factory=dict, description="Environment variables for every server it starts")
    upstream_model: str | None = Field(
        None, description='The "model" sent to the server, its fields filled in (e.g. "{model}" for a server that '
                          'loads the model a request names); an entry\'s own wins. Default: the model ID'
    )

    @field_validator("cmd", mode="before")
    @classmethod
    def split_cmd(cls, value: Any) -> Any:
        return shlex.split(value) if isinstance(value, str) else value

    @model_validator(mode="after")
    def fields_match_the_command(self) -> Engine:
        if not self.cmd or not isinstance(self.cmd[0], str) or FIELD.search(self.cmd[0]):
            raise ValueError("cmd starts with the program, which no field fills")
        used: set[str] = set()
        for word in self.cmd:
            group = word if isinstance(word, tuple) else (word,)
            names = {name for w in group for name in FIELD.findall(w)}
            if isinstance(word, tuple) and not names - {"port"}:
                raise ValueError(f"the group {list(word)} holds no field, so nothing would drop it")
            if isinstance(word, tuple) and "port" in names:
                raise ValueError("{port} cannot be in a group: the server always needs it")
            for name in names - {"port"}:
                if name not in self.fields:
                    raise ValueError(f"cmd names {{{name}}}, which is not among the fields")
                if self.fields[name].optional and not isinstance(word, tuple):
                    raise ValueError(f"{name} is optional, so it goes in a group, e.g. [\"--flag\", \"{{{name}}}\"]")
            used |= names
        if "port" not in used:
            raise ValueError("cmd has no {port}: the server must listen on the port it is given")
        if "port" in self.fields:
            raise ValueError("port is the free port the server is given, not a field")
        unknown = sorted(set(FIELD.findall(self.upstream_model or "")) - set(self.fields))
        if unknown:
            raise ValueError(f"upstream_model names {unknown}, which are not among the fields")
        unused = sorted(set(self.fields) - used)
        if unused:
            raise ValueError(f"fields {unused} are not in cmd")
        # A text field takes any word, so /admin could name any repo or folder, and this flag would run its code.
        words = [w for word in self.cmd for w in (word if isinstance(word, tuple) else (word,))]
        text = sorted(name for name, spec in self.fields.items() if spec.type == "text")
        if text and any(w.partition("=")[0].replace("_", "-") == TRUSTS_REMOTE_CODE for w in words):
            raise ValueError(f"{TRUSTS_REMOTE_CODE} runs the code of what the server loads, and the text fields "
                             f"{text} let /admin name anything: make them path fields (under a folder), or give such "
                             "a model a cmd entry of its own")
        return self

    def values(self, args: dict[str, Any]) -> dict[str, str]:
        """Each field's word for ``args`` (defaults filled in, optional ones left out). ValueError for a value it
        refuses, a required one missing, or one it has no field for."""
        unknown = sorted(set(args) - set(self.fields))
        if unknown:
            raise ValueError(f"the engine has no field {', '.join(unknown)}")
        values = {}
        for name, spec in self.fields.items():
            raw = args.get(name, spec.default)
            if raw is None:
                if not spec.optional:
                    raise ValueError(f"{name} is required" + (f": {spec.description}" if spec.description else ""))
                continue
            values[name] = spec.value(name, raw)
        return values

    def command(self, args: dict[str, Any]) -> tuple[tuple[str, ...], dict[str, Any]]:
        """The command for ``args`` ({port} kept, for the start to fill), and the settings its fields set: a ``sets``
        field's, and ``upstream_model``."""
        values = self.values(args)

        def fill(word: str) -> str:
            return FIELD.sub(lambda m: m[0] if m[1] == "port" else values[m[1]], word)

        argv: list[str] = []
        for word in self.cmd:
            if isinstance(word, tuple):
                if all(name in values for w in word for name in FIELD.findall(w)):
                    argv += [fill(w) for w in word]
            else:
                argv.append(fill(word))
        settings: dict[str, Any] = {
            spec.sets: int(values[name]) for name, spec in self.fields.items() if spec.sets and name in values
        }
        if self.upstream_model and all(name in values for name in FIELD.findall(self.upstream_model)):
            settings["upstream_model"] = fill(self.upstream_model)
        return tuple(argv), settings

    def paths(self, args: dict[str, Any]) -> list[Path]:
        """The files and folders ``args`` names (its path fields), as the command gets them."""
        values = self.values(args)
        return [Path(values[name]) for name, spec in self.fields.items() if spec.type == "path" and name in values]

    def args_schema(self) -> dict[str, Any]:
        """What an entry's ``args`` are, as a JSON Schema, for /admin's form."""
        required = [name for name, spec in self.fields.items() if not spec.optional and spec.default is None]
        return {"type": "object", "properties": {name: spec.json_schema(name) for name, spec in self.fields.items()},
                "required": required, "additionalProperties": False}

    def display(self) -> str:
        """The command as one line, each group in brackets."""
        def quoted(word: str) -> str:
            return word if re.fullmatch(r"[\w@%+=:,./{}-]+", word) else shlex.quote(word)

        return " ".join(f"[{' '.join(map(quoted, word))}]" if isinstance(word, tuple) else quoted(word)
                        for word in self.cmd)


class Backend(BaseModel):
    """What serves a model, and how. Exactly one of provider, url, cmd, hub, engine and same says where."""

    model_config = FROZEN

    provider: str | None = Field(None, description="A server named under [providers]")
    url: str | None = Field(None, description="A server that already runs: its base URL")
    cmd: tuple[str, ...] = Field((), description="A server to start here; {port} is replaced by a free port")
    hub: str | None = Field(None, description="A model run in this process: a Hub ID, or trained:<job id>")
    engine: str | None = Field(
        None, description="A server to start here from an engine in MODEL_SERVERS_FILE (llama.cpp, mlx-lm...), its "
                          "command filled in from args"
    )
    args: dict[str, int | str] = Field(
        default_factory=dict, description="The engine's fields, e.g. the model file (GET /admin/model-servers lists them)",
    )
    same: str | None = Field(
        None, pattern=MODEL_ID.pattern,
        description="Another model this is a name for, loaded once under its ID: an entry, a Hub ID, trained:<job id>",
    )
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
    def one_place(self) -> Backend:
        given = [name for name in PLACES if getattr(self, name)]
        if len(given) != 1:
            raise ValueError("give one of provider, url, cmd, hub, engine or same"
                             + (f", not {' and '.join(given)}" if given else ""))
        if self.same and (settings := sorted(self.model_fields_set & set(Backend.model_fields) - {"same"})):
            raise ValueError(f"{', '.join(settings)}: a name for another model runs as that one does; set "
                             f"{'it' if len(settings) == 1 else 'them'} there")
        if self.on_evict == "sleep" and not (self.cmd or self.engine):
            raise ValueError('on_evict "sleep" is for cmd and engine backends (vLLM sleep mode)')
        if self.on_evict == "unload" and (self.cmd or self.hub or self.engine):
            raise ValueError('on_evict "unload" is for provider and url backends (Ollama)')
        if self.env and not self.cmd:
            raise ValueError("env is for cmd backends (an engine's comes from the engine)")
        if self.args and not self.engine:
            raise ValueError("args are for engine backends")
        given = [name for name in LOAD_SETTINGS if getattr(self, name)]
        if given and not self.hub:
            raise ValueError(f"{', '.join(given)} {'is' if len(given) == 1 else 'are'} for hub backends")
        return self

    def load_settings(self) -> dict[str, Any]:
        """The load settings this backend gives, for the in-process model's options."""
        return {name: getattr(self, name) for name in LOAD_SETTINGS if getattr(self, name)}

    @property
    def kind(self) -> Kind:
        """"cmd", "hub", "url" or "same" (a provider's backend is a url one, an engine's a cmd one)."""
        return "same" if self.same else "cmd" if self.cmd or self.engine else "hub" if self.hub else "url"

    def label(self) -> str:
        """What /admin, the log and traces call it: the provider, the engine, the URL, the program, in-process, or the
        model it is a name for."""
        if self.same:
            return f"same as {self.same}"
        if self.provider:
            return self.provider
        if self.engine:
            return self.engine
        if self.cmd:
            return Path(self.cmd[0]).name
        if self.hub:
            return "in-process"
        return without_credentials(self.url) if self.url else ""


class ModelEntry(Backend):
    """What a file or /admin says about one model ID: its task, and its backend beside it."""

    task: str = Field(..., min_length=1, max_length=100, description="A task with a contract (GET /tasks)")
    description: str = Field("", max_length=500, description="One line the model browser shows")
    tags: tuple[str, ...] = Field((), max_length=20, description="Labels to filter by in the model browser")
    defaults: dict[str, Any] = Field(
        default_factory=dict, max_length=20,
        description="Input fields filled in when a request leaves them out, e.g. the prompt for an image (GET /tasks)",
    )

    @model_validator(mode="after")
    def served_here_or_elsewhere(self) -> ModelEntry:
        if self.task not in tasks():
            raise ValueError(f"no task named {self.task!r}; the tasks are {', '.join(tasks())}")
        if self.task not in REMOTE_TASKS and not (self.hub or self.same):
            raise ValueError(f"{self.task} runs in this process, so its backend is a hub one, not {self.label()} "
                             f"(a server elsewhere answers {', '.join(REMOTE_TASKS)})")
        check_defaults(self.task, self.defaults)
        return self


def check_defaults(task: str, defaults: dict[str, Any]) -> None:
    """ValueError unless each of ``defaults`` is a field of ``task``'s input, with a value it takes."""
    contract = contracts.get(task)
    unknown = sorted(set(defaults) - set(contract.input.model_fields)) if contract else sorted(defaults)
    if unknown:
        raise ValueError(f"defaults: the {task} input has no {', '.join(unknown)}")
    if not contract or not defaults:
        return
    # Each value as the field's own validation takes it; what the whole input needs (a prompt) is the request's.
    blank = contract.input.model_construct()
    for name, value in defaults.items():
        try:
            contract.input.__pydantic_validator__.validate_assignment(blank, name, value)
        except ValidationError as e:
            own = [error for error in e.errors() if error["loc"][:1] == (name,)]
            if own:
                raise ValueError(f"defaults.{name}: {own[0]['msg'].removeprefix('Value error, ')}") from None


def tasks() -> list[str]:
    """The tasks an entry may be for: every task with a contract, the model files' own once they are imported."""
    return list(contracts.defined())


class ServerSpec(ModelEntry):
    """A model entry with its ID."""

    model_config = ConfigDict(**FROZEN, protected_namespaces=())

    model_id: str

    @model_validator(mode="after")
    def not_itself(self) -> ServerSpec:
        if self.same == self.model_id:
            raise ValueError("same names the entry itself")
        return self


def with_provider(spec: ServerSpec, providers: dict[str, Provider]) -> ServerSpec:
    """``spec`` with its provider's settings filled in (the ones it sets win). KeyError: no such provider."""
    if not spec.provider:
        return spec
    provider = providers[spec.provider]
    inherited = {name: getattr(provider, name) for name in INHERITED if name not in spec.model_fields_set}
    return spec.model_copy(update=inherited)


def with_engine(spec: ServerSpec, engines: dict[str, Engine]) -> ServerSpec:
    """``spec`` with its engine's command made from its args, and the engine's settings filled in (the ones it sets
    win, but for a setting a field sets). KeyError: no such engine; ValueError: args the engine refuses."""
    if not spec.engine:
        return spec
    engine = engines[spec.engine]
    cmd, settings = engine.command(spec.args)
    if "upstream_model" in spec.model_fields_set:
        settings.pop("upstream_model", None)
    both = sorted(set(settings) & spec.model_fields_set)
    if both:
        field = next(name for name, f in engine.fields.items() if f.sets == both[0])
        raise ValueError(f"{both[0]} comes from {field} with {spec.engine}: leave it out")
    inherited = {name: getattr(engine, name) for name in ENGINE_SETTINGS
                 if getattr(engine, name) is not None and name not in spec.model_fields_set}
    return spec.model_copy(update={**inherited, **settings, "cmd": cmd, "env": dict(engine.env)})


def filled(spec: ServerSpec, providers: dict[str, Provider], engines: dict[str, Engine]) -> ServerSpec:
    """``spec`` as it runs: its provider's or its engine's settings filled in. KeyError: no such provider or engine;
    ValueError: args its engine refuses."""
    return with_engine(with_provider(spec, providers), engines)


# ------------------------------------------------------------------ parsing


def describe_error(error: ValidationError) -> str:
    """A validation error in one line: where and what, for each problem."""
    parts = []
    for problem in error.errors():
        where = ".".join(str(p) for p in problem["loc"])
        message = problem["msg"].removeprefix("Value error, ")
        parts.append(f"{where}: {message}" if where else message)
    return "; ".join(parts)


def parse_entry(model_id: str, raw: Any) -> ServerSpec:
    """One ``[models."<id>"]`` table. ValueError when it is not valid."""
    if not MODEL_ID.match(model_id):
        raise ValueError(f"{model_id}: a model ID is letters, digits and ._:/@+- (up to 200)")
    if not isinstance(raw, dict):
        raise ValueError(f"{model_id}: expected a table")
    unknown = sorted(set(raw) - set(ModelEntry.model_fields))
    if unknown:
        raise ValueError(f"{model_id}: unknown keys {unknown}")
    try:
        return ServerSpec(model_id=model_id, **raw)
    except ValidationError as e:
        raise ValueError(f"{model_id}: {describe_error(e)}") from None


def parse_provider(name: str, raw: Any) -> Provider:
    if not PROVIDER_NAME.match(name):
        raise ValueError(f"{name}: a provider name is lower case letters, digits, _ and - (up to 63)")
    if not isinstance(raw, dict):
        raise ValueError(f"{name}: expected a table")
    try:
        return Provider(**raw)
    except ValidationError as e:
        raise ValueError(f"{name}: {describe_error(e)}") from None


def parse_engine(name: str, raw: Any) -> Engine:
    if not ENGINE_NAME.match(name):
        raise ValueError(f"{name}: an engine name is lower case letters, digits, ., _ and - (up to 63)")
    if not isinstance(raw, dict):
        raise ValueError(f"{name}: expected a table")
    try:
        return Engine(**raw)
    except ValidationError as e:
        raise ValueError(f"{name}: {describe_error(e)}") from None


@dataclass
class Layer:
    """What one file says: its engines, providers and models, and what it could not read (where -> why)."""

    providers: dict[str, Provider] = field(default_factory=dict)
    models: dict[str, ServerSpec] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)
    engines: dict[str, Engine] = field(default_factory=dict)


def parse_layer(data: dict[str, Any], engines: bool = True) -> Layer:
    """The engines, providers and models of ``data`` (the files' shape); a bad entry is a problem, the rest still
    count. ``engines``: whether it may name engines, which only MODEL_SERVERS_FILE does."""
    layer = Layer()
    unknown = sorted(set(data) - {"providers", "models", "engines"})
    if unknown:
        layer.problems["file"] = f"unknown tables {unknown}"
    if data.get("engines") and not engines:
        layer.problems["engines"] = "engines are named in MODEL_SERVERS_FILE only"
    for name, raw in (data.get("engines") or {}).items() if engines else ():
        try:
            layer.engines[name] = parse_engine(name, raw)
        except ValueError as e:
            layer.problems[f"engines.{name}"] = str(e)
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


def new_command(spec: ModelEntry, *known: ModelEntry | None) -> str | None:
    """The command ``spec`` would run, unless one of ``known`` runs it too (with the same env): what /admin may not add
    unless MODEL_SERVERS_ALLOW_COMMANDS is on. ``known``: the file's entry and the one in effect."""
    def command(entry: ModelEntry) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...]]:
        return entry.cmd, tuple(sorted(entry.env.items()))

    if not spec.cmd or any(entry is not None and command(entry) == command(spec) for entry in known):
        return None
    return shlex.join(spec.cmd)


# -------------------------------------------------------------------- store
@dataclass
class Effective:
    """The model servers in effect: the file's, each replaced by the saved one of the same name."""

    file: Layer
    saved: Layer
    providers: dict[str, Provider] = field(default_factory=dict)
    models: dict[str, ServerSpec] = field(default_factory=dict)
    problems: dict[str, str] = field(default_factory=dict)
    engines: dict[str, Engine] = field(default_factory=dict)

    def __post_init__(self):
        self.engines = dict(self.file.engines)
        self.providers = {**self.file.providers, **self.saved.providers}
        self.models = {**self.file.models, **self.saved.models}
        self.problems = {
            **{f"file: {k}": v for k, v in self.file.problems.items()},
            **{f"saved: {k}": v for k, v in self.saved.problems.items()},
        }
        for model_id, spec in self.models.items():
            if problem := self.problem(spec):
                self.problems[f"models.{model_id}"] = f"{model_id}: {problem}"

    def problem(self, spec: ServerSpec) -> str | None:
        """What stops ``spec`` serving beside the entries in effect: a provider, engine or model it names that is not
        there or does not fit. None when nothing does."""
        if spec.provider and spec.provider not in self.providers:
            return f"no provider named {spec.provider!r}"
        # An engine's program and flags are the file's; the entry chooses values, which the engine checks.
        return (spec.engine and engine_problem(spec, self.engines)) or (spec.same and same_problem(spec, self.models))

    def origin(self, table: str, name: str) -> str:
        """"file", "saved", or "replaced" (saved, over the file's of the same name)."""
        in_file = name in getattr(self.file, table)
        if name in getattr(self.saved, table):
            return "replaced" if in_file else "saved"
        return "file"

    def users(self, provider: str) -> list[str]:
        """The models served by ``provider``."""
        return [m for m, spec in self.models.items() if spec.provider == provider]


def engine_problem(spec: ServerSpec, engines: dict[str, Engine]) -> str | None:
    """What stops ``spec``'s engine making its command: no such engine, or args it refuses. None when nothing does."""
    if spec.engine not in engines:
        return f"no engine named {spec.engine!r} in MODEL_SERVERS_FILE"
    try:
        with_engine(spec, engines)
    except ValueError as e:
        return f"{spec.engine}: {e}"
    return None


def draft(model_id: str, entry: ModelEntry) -> ServerSpec:
    """``entry`` as the spec of ``model_id``; Refused, saying why, when it cannot be (it names itself)."""
    try:
        return ServerSpec.model_validate({**entry.model_dump(exclude_unset=True), "model_id": model_id})
    except ValidationError as e:
        raise Refused(f"{model_id}: {describe_error(e)}") from None


def same_problem(spec: ServerSpec, models: dict[str, ServerSpec]) -> str | None:
    """What stops ``spec`` running as the entry its ``same`` names: that one is another name too, or for another
    task. None when nothing does, or when it names no entry (a load finds out whether this service runs it)."""
    target = models.get(spec.same or "")
    if target is None:
        return None
    if (further := target.same) is not None:
        return f"{spec.same} is another name, for {further}: point at {further}"
    if target.task != spec.task:
        return f"{spec.same} is for {target.task}, not {spec.task}"
    return None


def _names_still_run(effective: Effective, model_id: str, spec: ServerSpec) -> None:
    """Conflict when ``spec``, in effect for ``model_id``, would leave a name for it unable to run as it."""
    models = {**effective.models, model_id: spec}
    for name, other in effective.models.items():
        if other.same == model_id and (problem := same_problem(other, models)):
            raise Conflict(f"{name} is another name for {model_id}, and {problem}")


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
    def from_config(cls) -> ServerStore:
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
            return parse_layer(self._saved_raw(), engines=False)
        except (OSError, ValueError) as e:
            return Layer(problems={"file": f"{self.saved}: {e}"})

    def effective(self) -> Effective:
        return Effective(self.read_file(), self.read_saved())

    # ------------------------------------------------------------ writing
    @_one_at_a_time
    def save_provider(self, name: str, provider: Provider) -> None:
        """Create or replace a saved provider; every model on it uses the new settings. A provider's API key is for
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
        model uses it."""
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
            raise Conflict(f"{', '.join(users)} {'uses' if len(users) == 1 else 'use'} {name}; change "
                           f"{'it' if len(users) == 1 else 'them'} first")
        return effective

    @_one_at_a_time
    def save_model(self, model_id: str, entry: ModelEntry) -> None:
        """Create or replace a model's saved entry. Forbidden for a command (``cmd``, ``env``) neither the file's entry
        nor the one in effect gives, unless ``allow_commands`` (MODEL_SERVERS_ALLOW_COMMANDS): commands run on this
        host."""
        if not MODEL_ID.match(model_id):
            raise Refused("A model ID is letters, digits and ._:/@+- (up to 200)")
        effective = self.effective()
        spec = draft(model_id, entry)
        if problem := effective.problem(spec):
            raise Refused(problem)
        _names_still_run(effective, model_id, spec)
        if not self.allow_commands:
            added = new_command(spec, effective.file.models.get(model_id), effective.models.get(model_id))
            if added:
                raise Forbidden(
                    f"MODEL_SERVERS_ALLOW_COMMANDS is off, so /admin cannot add a command ({added}). "
                    f"Put it in {self.file}, or turn the setting on."
                )
        self._change("models", model_id, dump_entry(spec))

    @_one_at_a_time
    def delete_model(self, model_id: str) -> None:
        """Remove a saved entry, or the saved changes to one in the file (which comes back)."""
        effective = self.effective()
        if model_id not in effective.models:
            raise NotFound(f"No model server entry for {model_id}")
        origin = effective.origin("models", model_id)
        if origin == "file":
            raise Refused(f"{model_id} is in {self.file}; remove it there")
        names = [name for name, spec in effective.models.items() if spec.same == model_id]
        if origin == "saved" and names:
            raise Conflict(f"{', '.join(names)} {'is another name' if len(names) == 1 else 'are other names'} for "
                           f"{model_id}: point {'it' if len(names) == 1 else 'them'} elsewhere first")
        if origin == "replaced":
            _names_still_run(effective, model_id, effective.file.models[model_id])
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
