"""
Parameters as views and table actions take them: a JSON Schema of an object (``params``) saying what a run may give,
with types, defaults, enums and bounds, and ``{"$param": "<name>"}`` where a run's value goes in a spec's JSON,
replaced as JSON is, never by formatting text.
"""

import copy
import json
import re
from typing import Any

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from .errors import Refused

# A parameter's name: also a DuckDB named parameter ($name) and a key of the page's hash, which keeps the names
# starting with _ for itself.
PARAM = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,63}$")
MAX_PARAMS = 32
# The longest params schema, as JSON.
MAX_SCHEMA_BYTES = 32 * 1024
# What a run takes when nothing declares params.
EMPTY_PARAMS: dict[str, Any] = {"type": "object", "properties": {}}


def check_params_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """``schema`` if it is a JSON Schema of an object whose properties are named as parameters are, no larger than
    MAX_SCHEMA_BYTES, referring to nothing outside itself; else a ValueError saying what is wrong."""
    try:
        size = len(json.dumps(schema))
    except (TypeError, ValueError):
        raise ValueError("params is a JSON Schema: JSON") from None
    if size > MAX_SCHEMA_BYTES:
        raise ValueError(f"params is at most {MAX_SCHEMA_BYTES} bytes of JSON Schema")
    if schema.get("type") != "object":
        raise ValueError('params is the JSON Schema of an object: {"type": "object", "properties": {...}}')
    properties = schema.get("properties", {})
    if not isinstance(properties, dict):
        raise ValueError("params.properties is an object: each parameter's name to its schema")
    if len(properties) > MAX_PARAMS:
        raise ValueError(f"At most {MAX_PARAMS} params")
    bad = [name for name in properties if not PARAM.fullmatch(name)]
    if bad:
        raise ValueError(f"Bad parameter name {bad[0]!r}: letters, digits and _, starting with a letter, up to 64")
    refs = _refs(schema)
    if any(not ref.startswith("#") for ref in refs):
        raise ValueError("params refers only to itself ($ref starting with #), never to another document")
    missing = [ref for ref in refs if not _resolves(schema, ref)]
    if missing:
        raise ValueError(f"params's $ref {missing[0]!r} points at nothing in it")
    try:
        Draft202012Validator.check_schema(schema)
    except SchemaError as e:
        raise ValueError(f"params is not a valid JSON Schema: {e.message}") from None
    except RecursionError:
        raise ValueError("params nests too deep") from None
    return schema


def _refs(value: Any) -> list[str]:
    """Every $ref in a schema."""
    if isinstance(value, dict):
        found = [value["$ref"]] if isinstance(value.get("$ref"), str) else []
        return found + [r for v in value.values() for r in _refs(v)]
    if isinstance(value, list):
        return [r for v in value for r in _refs(v)]
    return []


# What _pointed gives for a $ref that points at nothing.
_NOWHERE = object()


def _pointed(schema: dict[str, Any], ref: str) -> Any:
    """The part of the schema a $ref within it (#, #/$defs/x, a JSON pointer) points at; _NOWHERE for none."""
    node: Any = schema
    for part in [p for p in ref[1:].split("/") if p]:
        part = part.replace("~1", "/").replace("~0", "~")
        if isinstance(node, dict) and part in node:
            node = node[part]
        elif isinstance(node, list) and part.isdigit() and int(part) < len(node):
            node = node[int(part)]
        else:
            return _NOWHERE
    return node


def _resolves(schema: dict[str, Any], ref: str) -> bool:
    """Whether a $ref within the schema (#, #/$defs/x, a JSON pointer) points at a part of it."""
    return isinstance(_pointed(schema, ref), (dict, bool))


def _default(schema: dict[str, Any], prop: Any) -> Any:
    """A parameter's default: its own, or that of what its $ref points at (and so on), as the page's form reads it
    (its own beside a $ref wins); _NOWHERE for none."""
    followed = set()
    while isinstance(prop, dict):
        if "default" in prop:
            return prop["default"]
        ref = prop.get("$ref")
        if not isinstance(ref, str) or not ref.startswith("#") or ref in followed:  # a $ref back to itself ends
            return _NOWHERE
        followed.add(ref)
        prop = _pointed(schema, ref)
    return _NOWHERE


def declared(schema: dict[str, Any]) -> list[str]:
    """The parameters a params schema declares, in order."""
    return list((schema.get("properties") or {}).keys())


def values(schema: dict[str, Any], given: dict[str, Any]) -> dict[str, Any]:
    """A run's parameter values, checked against the params ``schema`` with its defaults filled in: Refused for one
    the schema does not declare (whatever it says of additionalProperties), a required one missing, or a value that
    does not fit (naming the parameter)."""
    names = declared(schema)
    unknown = [name for name in given if name not in names]
    if unknown:
        takes = ", ".join(names) or "none"
        raise Refused(f"Unknown parameter {unknown[0]!r}: this takes {takes}")
    out = dict(given)
    for name, prop in (schema.get("properties") or {}).items():
        if name not in out and (default := _default(schema, prop)) is not _NOWHERE:
            out[name] = copy.deepcopy(default)
    try:
        errors = sorted(Draft202012Validator(schema).iter_errors(out), key=lambda e: [str(p) for p in e.absolute_path])
    except RecursionError:
        raise Refused("The params schema nests too deep to check") from None
    except Exception as e:  # a $ref or a keyword the validator cannot follow (saved before it was checked for)
        raise Refused(f"The params schema cannot be checked: {e}") from None
    if errors:
        error = errors[0]
        if error.validator == "required" and not error.absolute_path:
            missing = next((n for n in error.validator_value if n not in out), "")
            raise Refused(f"Parameter {missing!r} is required")
        name = str(error.absolute_path[0]) if error.absolute_path else ""
        raise Refused(f"Parameter {name!r}: {error.message}" if name else f"The parameters: {error.message}")
    return out


# The value a $param stands for when its parameter has none (not given, no default): the key holding it is left out.
_ABSENT = object()


def substitute(value: Any, params: dict[str, Any]) -> Any:
    """``value`` (a source's JSON) with each ``{"$param": name}`` replaced by that parameter's value, as it is: the
    JSON walked, never text formatted. One whose parameter has no value is left out of the object or list holding
    it, so a filter on an optional parameter applies only when it is given."""
    def walk(v: Any) -> Any:
        if isinstance(v, dict):
            if set(v) == {"$param"}:
                return copy.deepcopy(params[v["$param"]]) if v["$param"] in params else _ABSENT
            walked = {k: walk(x) for k, x in v.items()}
            return {k: x for k, x in walked.items() if x is not _ABSENT}
        if isinstance(v, list):
            return [x for x in (walk(i) for i in v) if x is not _ABSENT]
        return v

    out = walk(value)
    return None if out is _ABSENT else out


def param_refs(value: Any) -> list[str]:
    """The names of the ``$param``s in a source's JSON, in order, each once."""
    found: list[str] = []

    def walk(v: Any) -> None:
        if isinstance(v, dict):
            if set(v) == {"$param"} and isinstance(v["$param"], str):
                found.append(v["$param"])
                return
            for x in v.values():
                walk(x)
        elif isinstance(v, list):
            for x in v:
                walk(x)

    walk(value)
    return list(dict.fromkeys(found))
