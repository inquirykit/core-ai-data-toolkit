"""
A /db table's cell in a CSV file, both ways: ``written``, the text an export
writes for a value (exports.py), and ``read``, the value an import makes of a
text (imports.py), each by the field the cell fills (None for an undeclared
one). What ``written`` writes, ``read`` reads back as it was, so an export
imports back (exports.py says what does not).

A declared field's cell is read as its type: an integer, a number, a boolean
as true/false/1/0/yes/no, a list, an object or a vector as JSON, a text as it
is. An undeclared field's (or an ``any`` field's) is a JSON list or object as
one, when a row may hold it, else read as a filter on it is (``filter_value``): a
number, true, false and null as such, a JSON-quoted text ("30") as that text,
anything else as the text. So the export writes such a field's text as it is
only when it reads back as itself, and as its JSON ("30" quoted) when it would
not ("30", "true", "null", "[1, 2]", " 3 "), as a filter is given a text that
looks like a number.

That is this module's rule for a file's cell, apart from ``Field.parse``'s for
a query string's text, which refuses what a spreadsheet writes (yes, 1, TRUE)
and reads null as no value: merged either way, one of them would change.
"""

import contextlib
import json
from typing import Any
from collections.abc import Callable

from db.tables import filter_value, json_problem

BOOLEANS = {"true": True, "1": True, "yes": True, "false": False, "0": False, "no": False}


def _no_comma(text: str) -> float | None:
    """A file whose numbers are written with a dot: no cell is a decimal-comma number."""
    return None


def _loose(text: str) -> Any:
    """An undeclared (or ``any``) field's cell: a JSON list or object as one, when a row may hold it (no number that
    is not finite, no nesting past MAX_NESTING: db/schema.py's json_problem), else as a filter reads it."""
    try:
        if text.lstrip()[:1] in ("[", "{"):
            with contextlib.suppress(ValueError):
                value = json.loads(text)
                if isinstance(value, (list, dict)) and json_problem(value) is None:
                    return value
        return filter_value(text)
    except RecursionError:
        raise ValueError(f"{text[:100]!r} is nested too deeply") from None


def read(text: str, field: dict[str, Any] | None, number: Callable[[str], float | None] = _no_comma) -> Any:
    """A CSV cell as its field's type (ValueError when it is not one), or as an undeclared field's (``_loose``); a
    number written with the file's decimal comma (``number``: Rows.number) is a number, for a number field or any."""
    written = number(text)
    if field is None or (field["type"] == "any" and not field.get("list")):
        return _loose(text) if written is None else written
    if written is not None and field["type"] == "number" and not field.get("list"):
        return written
    kind = field["type"]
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
    return text


def written(value: Any, field: dict[str, Any] | None = None) -> str:
    """A value as a CSV cell, which ``read`` reads back as it: a list or an object as its JSON, a boolean as true or
    false, nothing (null) and an empty text empty; a text as it is, but an undeclared (or ``any``) field's that would
    be read back as something else, which is written as its JSON."""
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, dict)):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, str) and value and (field is None or (field["type"] == "any" and not field.get("list"))):
        try:
            back = read(value, field)
        except ValueError:
            back = None
        if not (isinstance(back, str) and back == value):
            return json.dumps(value, ensure_ascii=False)
    return str(value)
