"""
A /db table's cell in a CSV file, both ways: ``written``, the text an export
writes for a value (exports.py), and ``read``, the value an import makes of a
text (imports.py), each by the field the cell fills (None for an undeclared
one).

A declared field's cell is read as its type: an integer, a number, a boolean
as true/false/1/0/yes/no, a list, an object or a vector as JSON, a text as it
is. An undeclared field's (or an ``any`` field's) is read as a filter on it is
(db/schema.py's ``filter_value``): a number, true, false and null as such, a
JSON-quoted text ("30") as that text, anything else as the text. It is this
module's rule for a file's cell, apart from ``Field.parse``'s for a query
string's text, which refuses what a spreadsheet writes (yes, 1, TRUE) and reads
null as no value.
"""

import json
from typing import Any
from collections.abc import Callable

from db.tables import filter_value

BOOLEANS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}


def _no_comma(text: str) -> float | None:
    """A file whose numbers are written with a dot: no cell is a decimal-comma number."""
    return None


def read(text: str, field: dict[str, Any] | None, number: Callable[[str], float | None] = _no_comma) -> Any:
    """A CSV cell as its field's type (ValueError when it is not one), or as a filter reads it on an undeclared field;
    a number written with the file's decimal comma (``number``: Rows.number) is a number, for a number field or any."""
    written = number(text)
    if field is None:
        if written is not None:
            return written
        try:
            return filter_value(text)
        except RecursionError:
            raise ValueError(f"{text[:100]!r} is nested too deeply") from None
    kind = field["type"]
    if written is not None and kind in ("number", "any") and not field.get("list"):
        return written
    try:
        if field.get("list") or kind in ("object", "vector"):
            return json.loads(text)
        if kind == "integer":
            return int(text)
        if kind == "number":
            return float(text)
        if kind == "boolean":
            return BOOLEANS[text.strip().lower()]
    except (ValueError, KeyError, RecursionError):
        what = f"a list of {kind}" if field.get("list") else kind
        raise ValueError(f"{field['name']}: {text[:100]!r} is not {what}") from None
    return filter_value(text) if kind == "any" else text


def written(value: Any, field: dict[str, Any] | None = None) -> str:
    """A value as a CSV cell: text as it is, a list or an object as its JSON, nothing (null) empty."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    return str(value)
