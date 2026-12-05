"""/playground: saved conversations and presets."""

from typing import Literal

from .common import Json, Out


# A saved chat as it was saved: unbounded here, since the limits its body was checked against (MAX_INPUT_CHARS,
# MAX_GENERATION_LENGTH) may have been lowered since, and reading it back must not fail for that.
class ConversationTurn(Out):
    role: Literal["user", "assistant"]
    content: str
    model: str | None = None


class ConversationColumn(Out):
    model: str
    log: list[ConversationTurn]


class ConversationSettings(Out):
    system: str
    temperature: float
    max_tokens: int


class Conversation(Out):
    """A saved conversation, as GET, POST, PUT and PATCH answer with it."""
    id: str
    title: str
    settings: ConversationSettings
    columns: list[ConversationColumn]
    created: float
    updated: float


class ConversationSummary(Out):
    id: str
    title: str
    created: float
    updated: float
    models: list[str]
    turns: int


class Conversations(Out):
    conversations: list[ConversationSummary]
    next: str | None = None


class Preset(Out):
    id: str
    name: str
    system: str
    temperature: float
    max_tokens: int
    created: float
    updated: float


class Presets(Out):
    presets: list[Preset]


class ExampleAdded(Out):
    added: int
    dataset_id: str
    example: Json
