"""/playground: saved conversations and presets."""



from .common import Json, Out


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
