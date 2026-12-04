"""
Writing settings and keys, as the routes that change them do: a setting to the .env file (``write_settings``: setup,
PUT /admin/config, which checks its values with ``settings_text`` first), a key typed into /admin to the encrypted
KeyStore (``save_secret``: a provider's, an enricher's, a remote's), and which variables an admin may name to hold a
secret (``check_secret_name``).
"""

import asyncio
import logging
from typing import Any

from pydantic import BaseModel, Field, field_validator

from core import envfile, procs
from core.config import SETTINGS, Config
from core.errors import Conflict, Refused, ServiceError
from core.keystore import KeyStore
from models.servers import is_key_variable

logger = logging.getLogger(__name__)


def settings_text(values: dict[str, Any]) -> dict[str, str]:
    """``values`` as the .env file keeps them (a flag true or false, a list comma-separated), each checked: a setting
    /admin may change (``admin=`` in core/config.py), not set by a real environment variable, which would win over
    the file (409), and a value it takes. Refused whole on the first that is not (400)."""
    texts = {}
    for name, value in values.items():
        spec = SETTINGS.get(name)
        if spec is None or spec.admin is None:
            raise Refused(f"{name} is not a setting /admin may change")
        if Config.set_by_environment(name):
            raise Conflict(f"{name} is set in the server's environment, which wins over the .env file")
        if isinstance(value, bool):
            text = "true" if value else "false"
        elif isinstance(value, list):
            if any("," in item for item in value):
                raise Refused(f"{name}: an item cannot hold a comma, which separates them")
            text = ",".join(item.strip() for item in value if item.strip())
        else:
            text = str(value).strip()
        # Read back as the file is read: a line break would start a setting of its own, and quotes or " #" change it.
        if "\x00" in text or envfile.parse(f"{name}={text}").get(name) != text:
            raise Refused(f"{name}: the .env file cannot keep this value as it is (a line break, quotes around it, "
                          "or ' #')")
        try:
            spec.check(text)
        except ValueError as e:
            raise Refused(str(e)) from None
        texts[name] = text
    return texts


async def write_settings(values: dict) -> None:
    """Save ``values`` to the .env file (Config.ENV_FILE); 500 if it cannot be written."""
    try:
        await asyncio.to_thread(envfile.update, Config.ENV_FILE, values)
    except OSError as e:
        logger.exception("Could not write %s", Config.ENV_FILE)
        raise ServiceError(f"Could not write {Config.ENV_FILE}: {e.strerror or type(e).__name__}", status=500) from e


class SecretRequest(BaseModel):
    model_config = {"extra": "forbid"}

    value: str = Field("", max_length=4096, description="The key; empty clears it")

    @field_validator("value")
    @classmethod
    def _fits_the_environment(cls, value: str) -> str:
        # Checked before it is saved: the environment cannot hold a NUL, so a saved one would stop the next start.
        if "\x00" in value:
            raise ValueError("a key cannot hold a NUL character")
        return value


# What a process's loader, its shell and the runtimes it may start read from its environment as they start: never a
# secret's name, though no child gets them (child_env).
RUNTIME_PREFIXES = ("LD_", "DYLD_", "PYTHON", "NODE_", "GIT_", "PERL5", "RUBY")
RUNTIME_NAMES = {"BASH_ENV", "ENV", "OPENSSL_CONF", "GCONV_PATH"}


def check_secret_name(variable: str) -> None:
    """Refuse a variable an enricher or a remote may not name as its secret: a setting of this service, which saving a
    key would change and a request would carry away; a provider's key, which is for that provider's URL alone; or one
    every child process gets (core/procs.py, passed), where a key would not stay with the service; or one a loader, a
    shell or a runtime reads as a process starts (LD_PRELOAD, DYLD_INSERT_LIBRARIES, PYTHONPATH, BASH_ENV,
    NODE_OPTIONS), which steers what runs."""
    if variable.startswith(RUNTIME_PREFIXES) or variable in RUNTIME_NAMES:
        raise Refused(f"{variable} is read by the loader or Python as a process starts: name a variable of its own")
    if variable in SETTINGS or is_key_variable(variable):
        raise Refused(f"{variable} is a setting of this service or a provider's key: name a variable of its own")
    if procs.passed(variable):
        raise Refused(f"{variable} is passed to the service's child processes (jobs, model servers): name a variable "
                      "of its own")


async def save_secret(keys: KeyStore, variable: str, value: str, *, provider: bool = False) -> None:
    """Keep a key typed into /admin encrypted (core/keystore.py) and in this process's environment, where it takes effect
    at once; empty removes it. A value in the .env file goes, so no plain copy stays. 400 for a variable no admin may
    name (check_secret_name), but for a provider's own key (``provider``, from its key_variable), 409 when a real
    environment variable would win over it, 503 without a master key."""
    if not provider:
        check_secret_name(variable)
    if Config.set_by_environment(variable):
        raise Conflict(f"{variable} is set in the server's environment, which wins over what is saved here")
    await asyncio.to_thread(keys.put, variable, value)
    if await asyncio.to_thread(envfile.holds, Config.ENV_FILE, variable):
        await write_settings({variable: ""})
    Config.apply({variable: value})
