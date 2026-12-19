"""
What a desk is: cards placed on a board, and the chat beside it.

A card is a file, a text or a note. A file's bytes are not the desk's: they are in the browser it was dropped in until
it is sent, and in its bucket after (``sent``). A card made by a step (a model reading a scan, transcribing a
recording, answering a question; a file's text taken out) says which (``step``) and the cards it was made from
(``sources``), which draws the lines between cards and lets the step run again. A file has ``versions`` of itself, each
the settings the page makes it by (smaller, trimmed), and the one ``open``, which is what is sent and what steps read.

A desk refers to buckets, tables and files by name and id, and nothing checks that they are there: they may go at any
time, and the page says so.
"""

from typing import Annotated, Any, Literal

from pydantic import Field, model_validator

from core.bodies import NoExtra

MAX_NODES = 1000
MAX_TEXT = 200_000
MAX_SOURCES = 100
MAX_VERSIONS = 20
MAX_FIELDS = 20

CardId = Annotated[str, Field(min_length=1, max_length=64)]


class DeskTarget(NoExtra):
    """Where a card goes when it is sent."""
    workspace: str = Field(..., min_length=1, max_length=128)
    name: str = Field(..., min_length=1, max_length=128, description="The bucket or the table")
    kind: Literal["bucket", "table", "new-bucket", "new-table"] = Field(
        "bucket", description="A table takes a file's rows; a new one is made by the first file sent to it")


class DeskSent(NoExtra):
    """Where a card went, as it is now."""
    workspace: str = Field(..., max_length=128)
    name: str = Field(..., max_length=128)
    file_id: str | None = Field(None, max_length=128, description="Its file in the bucket; null for rows imported")
    note: str = Field("", max_length=1000, description="How it went, in a few words")


class DeskVersion(NoExtra):
    name: str = Field(..., min_length=1, max_length=64, description="Its tab")
    settings: dict[str, Any] = Field(..., max_length=32, description="What the page makes it by")


class DeskStep(NoExtra):
    """What made a card."""
    action: str = Field(..., min_length=1, max_length=64, description="The page's name for it: read, transcribe, ask...")
    model: str = Field("", max_length=256, description="The model it runs; empty when none is chosen or needed")
    prompt: str = Field("", max_length=MAX_TEXT, description="What the model is asked, for the steps that ask")


class Card(NoExtra):
    id: CardId
    x: float = Field(..., allow_inf_nan=False)
    y: float = Field(..., allow_inf_nan=False)


class Made(Card):
    """A card that can be sent, and made by a step."""
    name: str = Field(..., min_length=1, max_length=255)
    target: DeskTarget | None = Field(None, description="Where it goes; null: it stays on the desk")
    sent: DeskSent | None = None
    step: DeskStep | None = None
    sources: list[CardId] = Field(default_factory=list, max_length=MAX_SOURCES, description="The cards it was made from")
    stale: bool = Field(False, description="A source has changed since the step ran")


class DeskFile(Made):
    kind: Literal["file"]
    dropped_as: str = Field("", max_length=255, description="The name it came with")
    media_type: str = Field("", max_length=255)
    size: int = Field(0, ge=0)
    sha256: str | None = Field(None, pattern="^[0-9a-f]{64}$")
    folder: str | None = Field(None, max_length=1000, description="The folders it was in")
    fields: dict[str, str] = Field(default_factory=dict, max_length=MAX_FIELDS, description="Its own fields in its bucket")
    versions: list[DeskVersion] = Field(default_factory=list, max_length=MAX_VERSIONS)
    open: int = Field(0, ge=0, description="The version shown, from 1; 0 is the original")
    keep_original: bool | None = Field(None, description="Whether a version of it is sent with the original; null: as "
                                                         "the browser's own choice for every file says")

    @model_validator(mode="after")
    def open_is_there(self) -> DeskFile:
        if self.open > len(self.versions):
            raise ValueError(f"{self.name} has {len(self.versions)} versions: {self.open} is not one")
        return self


class DeskText(Made):
    kind: Literal["text"]
    text: str = Field("", max_length=MAX_TEXT)
    edited: bool = Field(False, description="What its step wrote was changed by hand: only running that very card writes "
                                            "over it")


class DeskNote(Card):
    kind: Literal["note"]
    text: str = Field("", max_length=MAX_TEXT)


class DeskChat(NoExtra):
    conversation: str | None = Field(None, max_length=64, description="The playground conversation it is saved as")
    model: str = Field("", max_length=256)


class DeskSpec(NoExtra):
    title: str = Field(..., min_length=1, max_length=200)
    nodes: list[Annotated[DeskFile | DeskText | DeskNote, Field(discriminator="kind")]] = Field(
        default_factory=list, max_length=MAX_NODES, description="Its cards")
    chat: DeskChat = DeskChat(conversation=None, model="")

    @model_validator(mode="after")
    def sources_are_before(self) -> DeskSpec:
        """Each card's id is its own, and what it was made from is on the desk and was not made from it."""
        made = {n.id: n.sources if isinstance(n, Made) else [] for n in self.nodes}
        if len(made) != len(self.nodes):
            raise ValueError("two cards have the same id")
        lost = next((s for sources in made.values() for s in sources if s not in made), None)
        if lost is not None:
            raise ValueError(f"a card is made from {lost!r}, which is not on the desk")
        # Take away the cards whose sources are all taken away, until none is left: what stays goes round in a circle.
        waiting = {id: set(sources) for id, sources in made.items()}
        feeds: dict[str, list[str]] = {}
        for id, sources in waiting.items():
            for source in sources:
                feeds.setdefault(source, []).append(id)
        ready = [id for id, sources in waiting.items() if not sources]
        while ready:
            done = ready.pop()
            del waiting[done]
            for id in feeds.get(done, ()):
                waiting[id].discard(done)
                if not waiting[id]:
                    ready.append(id)
        if waiting:
            raise ValueError(f"the cards {', '.join(sorted(waiting)[:5])} are made from each other")
        return self
