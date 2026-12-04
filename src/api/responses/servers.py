"""/admin/model-servers: entries, providers and probes."""

from typing import Literal

from pydantic import ConfigDict

from models.servers import ModelEntry, Provider
from .common import OPEN, ModelStatus, Out


# Where an entry comes from: MODEL_SERVERS_FILE, the file /admin saves to, or saved over the file's.
Origin = Literal["file", "saved", "replaced"]


class ProviderInfo(Provider):
    """A provider in effect: GET /admin/model-servers lists these."""
    # Every field of the provider is in the answer, defaults included: required in the schema.
    model_config = ConfigDict(**OPEN, json_schema_serialization_defaults_required=True)

    name: str
    origin: Origin
    # The models with a backend on it
    used_by: list[str]
    # Whether it has an API key; the key itself is never answered
    key_set: bool
    # The file's version, when a saved one replaces it
    file_provider: Provider | None


class ModelServerInfo(ModelEntry):
    """A model server entry in effect. Its backends hold what was given, so a provider's settings stay inherited."""
    model_config = ConfigDict(**OPEN, protected_namespaces=())

    model_id: str
    origin: Origin
    # The file's version, when a saved one replaces it
    file_entry: ModelEntry | None
    status: ModelStatus
    # The backend that answers now, when loaded, e.g. "ollama: qwen3.5:4b"
    serving: str | None


class ModelServerProblem(Out):
    # The file and entry, e.g. "file: models.qwen3.5-4b"
    where: str
    message: str


class ModelServers(Out):
    # MODEL_SERVERS_FILE, and whether it exists
    file: str
    file_exists: bool
    # Where /admin saves its entries, in DATA_DIR
    saved_file: str
    # MODEL_SERVERS_ALLOW_COMMANDS: /admin may add cmd and env
    commands_allowed: bool
    # The tasks an entry may be for, and those a server elsewhere answers (the others take hub backends only)
    tasks: list[str]
    remote_tasks: list[str]
    providers: list[ProviderInfo]
    models: list[ModelServerInfo]
    # Entries that could not be read, and backends on missing providers
    problems: list[ModelServerProblem]
    # What a change did, e.g. which models it unloaded
    notes: list[str]


class BackendProbe(Out):
    index: int
    label: str
    kind: Literal["url", "cmd", "hub"]
    # "unlisted": answers without listing the model, so used only when nothing else can serve it
    state: Literal["ok", "unlisted", "unavailable"]
    detail: str
    # It is another toolkit
    peer: bool = False


class ModelServerProbe(Out):
    model_config = ConfigDict(**OPEN, protected_namespaces=())

    model_id: str
    # The backend a load would use now; None: none can serve the model
    chosen: int | None
    backends: list[BackendProbe]
