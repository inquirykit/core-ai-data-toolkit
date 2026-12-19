"""Desks (api/desk_routes.py)."""

from pydantic import ConfigDict

from desks import DeskSpec
from .common import OPEN, Out


class DeskInfo(DeskSpec):
    """A desk: its spec, as PUT takes it, with its id and when it was made and last changed (Unix time)."""
    model_config = ConfigDict(**OPEN, json_schema_serialization_defaults_required=True)

    id: str
    created: float
    updated: float


class DeskSummary(Out):
    id: str
    title: str
    # How many cards it has
    cards: int
    created: float
    updated: float


class DeskList(Out):
    """A page of the desks, the last changed first; ``next`` is the next page's cursor, absent on the last."""
    desks: list[DeskSummary]
    next: str | None = None


class FileText(Out):
    """The words of a file."""
    text: str
    # Whether the text went on past what is answered
    cut: bool
