"""
Engines: programs the operator sets up once in MODEL_SERVERS_FILE (llama.cpp's
llama-server, mlx_lm.server, vllm serve), each entry that names one filling in
its fields (models/servers/entries.py). An entry gives only values, each one
word, never a flag, a path inside the folder its field names: so /admin may
save such an entry without MODEL_SERVERS_ALLOW_COMMANDS.
"""

import os
import re
import shlex
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ENGINE_NAME = re.compile(r"^[a-z][a-z0-9._-]{0,62}$")
# A field in an engine's command: {name}. {port} is the free port the server is started on.
FIELD = re.compile(r"\{([a-z_][a-z0-9_]*)\}")
# The flag with which a server runs the Python a model's repo or folder brings (vLLM, SGLang, mlx-lm, TGI...).
TRUSTS_REMOTE_CODE = "--trust-remote-code"

FROZEN = ConfigDict(extra="forbid", frozen=True)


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
