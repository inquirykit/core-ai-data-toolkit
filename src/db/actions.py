"""
A table's actions: named writes, which the admin declares beside the table's CRUD and a client runs, as Firebase
Data Connect's named mutations or Hasura's actions are, but as data kept with the table's schema. A key granted
``act`` (or ``act:<name>`` for one) may run them though it may not write: it changes rows only as they say.

An action changes one row (POST .../{id}/_actions/{name}) or, with ``create``, makes one (POST .../_actions/{name}).
It has ``set`` (merged into the row as a PATCH is; a create's whole new row), ``inc`` (added to declared integer or
number fields, a field with no value counting as 0), and ``if`` (filters as the list takes them, ``status`` or
``price:gte``, all of which the row must meet). A value is given by a parameter as ``{"$param": "<name>"}``, and
``{"$now": true}`` is the time of the run in seconds (whole ones for an integer field).

A run's parameters are those ``$param`` names: each is required, of the type of the field it goes into
(``params_of``). ``params``, a JSON Schema of an object as views take (core/params.py), is needed only to say more of
one: its bounds, its default, its values, or that it may be left out. What can be checked of an action against the
table is checked when it is saved (``check_actions``); a change of the table's schema is checked only against what
``inc`` adds to (``check_adds``), so a field can be added, made required or renamed before the actions name it, and
an action it leaves behind is refused as it runs. rows.py runs them.
"""

import copy
import math
import time
from typing import Annotated, Any

from pydantic import Field, model_validator

from core.bodies import NoExtra
from core.errors import Refused
from core.params import EMPTY_PARAMS, check_params_schema, declared, param_refs, substitute, values

from .schema import FIELD, FILTER, MAX_NAME, NAME, REF, VECTOR, TableError, TableSchema, check_id, filter_by, filter_in
from .schema import Field as Column

MAX_ACTIONS = 50
NUMBERS = ("integer", "number")
NOW = {"$now": True}
ID = Column("id", "string")
# What a parameter going into a field of each type is: an item's, for a list field.
PARAM_TYPES: dict[str, dict[str, Any]] = {"string": {"type": "string"}, REF: {"type": "string", "minLength": 1},
                                          "integer": {"type": "integer"}, "number": {"type": "number"},
                                          "boolean": {"type": "boolean"}, "object": {"type": "object"}}
# What a condition compares a field of no one type with (an undeclared, any or object field's): a filter's value.
SCALAR = {"type": ["string", "number", "boolean", "null"]}

FieldName = Annotated[str, Field(pattern=FIELD.pattern)]
ActionName = Annotated[str, Field(min_length=1, max_length=MAX_NAME, pattern=NAME.pattern)]


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _param(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {"$param"} and isinstance(value["$param"], str)


def _bad_param(value: Any) -> bool:
    """Whether ``value`` holds a ``$param`` that names no parameter (``{"$param": 1}``)."""
    if isinstance(value, dict):
        return "$param" in value and not _param(value) or any(_bad_param(v) for v in value.values())
    return isinstance(value, list) and any(_bad_param(v) for v in value)


class ActionSpec(NoExtra):
    """One action, as the admin declares it."""

    create: bool = Field(False, description="Makes a row of set (its id set's, or a new UUIDv7), run by POST "
                                            ".../_actions/{name}; it has no if or inc")
    params: dict[str, Any] = Field(default_factory=lambda: dict(EMPTY_PARAMS),
                                   description="A JSON Schema of an object, for what a $param needs more than its "
                                               "field's type: bounds, a default, its values, or not required")
    if_: dict[Annotated[str, Field(pattern=FILTER.pattern)], Any] = Field(
        default_factory=dict, alias="if", max_length=64,
        description="Filters the row must meet, as the list takes them (field or field:gte...: a value; field:in: a list "
                    "of values); 409 if not")
    set: dict[FieldName, Any] = Field(default_factory=dict, max_length=200,
                                      description="Merged into the row as a PATCH is (null removes a field); a "
                                                  "create's new row")
    inc: dict[FieldName, Any] = Field(default_factory=dict, max_length=64,
                                      description="Added to declared integer or number fields (no value counts as 0)")

    @model_validator(mode="after")
    def _checked(self) -> ActionSpec:
        check_params_schema(self.params)
        if self.create:
            if self.if_ or self.inc:
                raise ValueError("A create action makes the row set says: it has no if or inc")
            if not self.set:
                raise ValueError("A create action makes the row set says: give set")
        elif not self.set and not self.inc:
            raise ValueError("An action sets fields or adds to them: give set or inc")
        elif "id" in self.set:
            raise ValueError("An action never changes a row's id")
        if "id" in self.inc:
            raise ValueError("An action never changes a row's id")
        if _bad_param([self.if_, self.set, self.inc]):
            raise ValueError('A parameter is {"$param": "<name>"}, a name of letters, digits and _')
        both = sorted(set(self.set) & set(self.inc))
        if both:
            raise ValueError(f"{both[0]} is both set and added to")
        bad = [name for name, v in self.inc.items() if not _number(v) and not _param(v)]
        if bad:
            raise ValueError(f"inc {bad[0]}: a number, or a parameter's ({{\"$param\": name}})")
        def one(v: Any) -> bool:
            return not isinstance(v, (dict, list)) or _param(v) or v == NOW

        def fits(key: str, v: Any) -> bool:
            if key.endswith(":in"):
                return _param(v) or isinstance(v, list) and all(one(i) for i in v)
            return one(v)

        bad = [key for key, v in self.if_.items() if not fits(key, v)]
        if bad:
            raise ValueError(f"if {bad[0]}: a text, number, true, false or null, a parameter's or the time's "
                             "(a list of them for :in)")
        # A condition left out when its parameter is not given would let a run past it. One params does not declare
        # is required.
        properties, required = self.params.get("properties", {}), self.params.get("required", [])
        optional = [p for p in param_refs(self.if_) if p in properties and p not in required
                    and not (isinstance(properties[p], dict) and "default" in properties[p])]
        if optional:
            raise ValueError(f"if takes {optional[0]!r}: make it required, or give it a default")
        return self


def _item(schema: TableSchema, name: str) -> dict[str, Any]:
    """What one value of the field is (an item, for a list): what a filter compares, as a JSON Schema."""
    f = ID if name == "id" else schema.fields.get(name)
    return copy.deepcopy(PARAM_TYPES.get(f.type, {})) if f is not None else {}


def _compared(schema: TableSchema, name: str) -> dict[str, Any]:
    """What a condition on the field compares it with: an item's value, or a filter's for a field of no one type."""
    kind = _item(schema, name)
    return kind if kind.get("type") not in (None, "object") else copy.deepcopy(SCALAR)


def _value(schema: TableSchema, name: str) -> dict[str, Any]:
    """What the field holds (a list of items, for a list field; numbers, for a vector), as a JSON Schema."""
    f = schema.fields.get(name)
    if f is not None and (f.list or f.type == VECTOR):
        return {"type": "array", "items": {"type": "number"} if f.type == VECTOR else _item(schema, name)}
    return _item(schema, name)


def _places(action: ActionSpec, schema: TableSchema) -> dict[str, list[dict[str, Any]]]:
    """Each ``$param``, with what each place it goes into takes, in order (``if``, ``set``, ``inc``): a field's
    type, a filter's value, a number for ``inc``, any value within an object."""
    implied: dict[str, list[dict[str, Any]]] = {}

    def imply(value: Any, kind: dict[str, Any]) -> None:
        if _param(value):
            implied.setdefault(value["$param"], []).append(kind)
        elif isinstance(value, list):
            for v in value:
                imply(v, kind.get("items", {}) if kind.get("type") == "array" else {})
        elif isinstance(value, dict):
            for v in value.values():
                imply(v, {})

    for key, v in action.if_.items():
        kind = _compared(schema, key.split(":")[0])
        imply(v, {"type": "array", "items": kind} if key.endswith(":in") else kind)
    for name, v in action.set.items():
        imply(v, _value(schema, name))
    for name, v in action.inc.items():
        imply(v, _item(schema, name) or {"type": "number"})
    return implied


def _implied(action: ActionSpec, schema: TableSchema) -> dict[str, list[dict[str, Any]]]:
    """``_places`` of each ``$param`` that ``params`` does not declare."""
    names = set(declared(action.params))
    return {name: kinds for name, kinds in _places(action, schema).items() if name not in names}


def _types(kind: Any) -> set[str] | None:
    """The JSON types a schema takes, an integer being a number too and a number maybe whole; None for any."""
    t = kind.get("type") if isinstance(kind, dict) else None
    if t is None:
        return None
    types = set(t if isinstance(t, list) else [t])
    return types | {"integer", "number"} if types & {"integer", "number"} else types


def _fits(given: Any, kind: dict[str, Any]) -> bool:
    """Whether a value of schema ``given`` (a declared parameter's) may go where ``kind`` takes one: their types
    meet (null, a parameter left out, always may), and so do their items when both are lists."""
    mine, takes = _types(given), _types(kind)
    if mine is None or takes is None or "null" in mine:
        return True
    if not mine & takes:
        return False
    if mine & takes == {"array"}:
        return _fits(given.get("items"), kind.get("items") or {})
    return True


def _shape(kind: dict[str, Any]) -> str:
    """What a value ``kind`` takes is, in words: ``integer``, ``list of string``, ``string or number``; ``any`` for
    a schema that is no object (``true``)."""
    t = kind.get("type") if isinstance(kind, dict) else None
    if t == "array":
        return f"list of {_shape(kind.get('items') or {})}"
    return " or ".join(t) if isinstance(t, list) else str(t or "any")


def params_of(action: ActionSpec, schema: TableSchema) -> dict[str, Any]:
    """The parameters a run of the action takes: its ``params``, and each ``$param`` they do not declare, required
    and of the type of what it goes into (``_implied``: the first place's that says one)."""
    implied = {name: next((k for k in kinds if k), {}) for name, kinds in _implied(action, schema).items()}
    if not implied:
        return action.params
    required = action.params.get("required", [])
    return {**action.params, "properties": {**action.params.get("properties", {}), **implied},
            "required": [*required, *(name for name in implied if name not in required)]}


def check_actions(actions: dict[str, ActionSpec], schema: TableSchema) -> None:
    """TableError, naming the action, unless every action fits the table, so none is saved that fails every run:
    ``inc`` adds to declared integer or number fields (a whole number to an integer one); a value ``set`` or ``if``
    gives fits its declared field; a strict table has every field either names; a create sets every required field;
    a ``$param`` params declares is of a type that fits where it goes, and one it does not declare goes where values
    of one type go; and its parameters are a valid params schema."""
    if len(actions) > MAX_ACTIONS:
        raise TableError(f"At most {MAX_ACTIONS} actions a table")
    for name, action in actions.items():
        try:
            check_inc(schema, action.inc)
            _check_set(schema, action)
            _check_if(schema, action.if_)
            properties = action.params.get("properties") or {}
            for param, kinds in _places(action, schema).items():
                if param in properties:
                    bad = next((k for k in kinds if not _fits(properties[param], k)), None)
                    if bad is not None:
                        raise TableError(f"$param {param} is declared {_shape(properties[param])}, and goes where a "
                                         f"{_shape(bad)} goes")
                    continue
                shapes = list(dict.fromkeys(_shape(k) for k in kinds if k))
                if len(shapes) > 1:
                    raise TableError(f"$param {param} goes where values differ ({shapes[0]}, {shapes[1]}): "
                                     "use two parameters, or declare it in params")
            check_params_schema(params_of(action, schema))
        except (TableError, ValueError) as e:
            raise TableError(f"Action {name}: {e}") from None


def check_adds(actions: dict[str, ActionSpec], schema: TableSchema) -> None:
    """TableError, naming the action, unless what each ``inc`` adds to is a declared integer or number field of
    ``schema``: what a change of the table's schema is checked against."""
    for name, action in actions.items():
        try:
            check_inc(schema, action.inc)
        except TableError as e:
            raise TableError(f"Action {name}: {e}") from None


def check_inc(schema: TableSchema, inc: dict[str, Any]) -> None:
    """TableError unless each field is a declared integer or number field (not a list), and each value for an
    integer field (a parameter's being checked as it runs) is whole."""
    for name, value in inc.items():
        f = schema.fields.get(name)
        if f is None or f.list or f.type not in NUMBERS:
            raise TableError(f"inc adds to declared integer or number fields: {name} is not one")
        if f.type == "integer" and not _param(value) and not (isinstance(value, int) and abs(value) < 2 ** 63):
            raise TableError(f"inc {name}: {name} is an integer field, so a whole number (64 bits), not {value!r}")


def _check_set(schema: TableSchema, action: ActionSpec) -> None:
    for name, value in action.set.items():
        if name == "id":  # a create's: a parameter's is checked as it runs
            if not _param(value):
                check_id(value)
            continue
        f = schema.fields.get(name)
        if f is None:
            if schema.strict:
                raise TableError(f"set {name}: not a field of this table, whose schema is strict")
            continue
        if param_refs(value):  # a parameter's value is checked as it runs, against the field's type
            continue
        if (value == NOW or isinstance(value, list) and NOW in value) and f.type not in (*NUMBERS, "any"):
            raise TableError(f"set {name}: the time is a number of seconds, and {name} is a {f.type} field")
        try:
            f.check({name: _timeless(value)})
        except TableError as e:
            raise TableError(f"set {name}: {e}") from None
    if action.create:
        missing = [n for n, f in schema.fields.items() if f.required and n not in action.set]
        if missing:
            raise TableError(f"a create action sets every required field: {missing[0]} is not set")


def _timeless(value: Any) -> Any:
    """``value`` with each ``{"$now": true}`` a number, as a run would give it, to check it against its field."""
    if value == NOW:
        return 0
    if isinstance(value, dict):
        return {k: _timeless(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_timeless(v) for v in value]
    return value


def _check_if(schema: TableSchema, conditions: dict[str, Any]) -> None:
    # A parameter's value is checked as it runs; a field no filter takes (a vector) is refused now.
    def known(v: Any) -> Any:
        return None if _param(v) else 0 if v == NOW else v

    for key, value in conditions.items():
        name = key.split(":")[0]
        f = ID if name == "id" else schema.fields.get(name)
        if f is None and schema.strict:
            raise TableError(f"if {key}: not a field of this table, whose schema is strict")
        if key.endswith(":in"):
            filter_in(name, f, [None] if _param(value) else [known(v) for v in value])
        else:
            filter_by(name, f, known(value))


def saved(actions: dict[str, ActionSpec]) -> dict[str, dict[str, Any]]:
    """The actions as they are saved and shown: what each leaves out is its default."""
    return {name: a.model_dump(by_alias=True, exclude_defaults=True) for name, a in actions.items()}


def described(actions: dict[str, ActionSpec], schema: TableSchema) -> dict[str, Any]:
    """The actions as saved (``actions``), and the parameters a run of each takes (``params``: ``params_of``)."""
    return {"actions": saved(actions), "params": {name: params_of(a, schema) for name, a in actions.items()}}


def resolved(action: ActionSpec, given: dict[str, Any],
             schema: TableSchema) -> tuple[list[tuple[str, Any]], dict[str, Any], dict[str, Any]]:
    """A run's filters, patch (a create's row) and additions: its parameters checked against ``params_of``
    (Refused naming one), put where the action takes them (one with no value leaves out what holds it), and
    ``{"$now": true}`` the time: in whole seconds for an integer field of ``schema``, which a fraction would not
    fit."""
    params = values(params_of(action, schema), given)
    at = time.time()

    def timed(value: Any, whole: bool = False) -> Any:
        if value == NOW:
            return int(at) if whole else at
        if isinstance(value, dict):
            return {k: timed(v) for k, v in value.items()}
        if isinstance(value, list):
            # A list field's items are of its type.
            return [timed(v, whole) for v in value]
        return value

    def integer(key: str) -> bool:
        f = schema.fields.get(key.split(":")[0])
        return f is not None and f.type == "integer"

    when = {k: timed(v, integer(k)) for k, v in substitute(action.if_, params).items()}
    patch = {k: timed(v, integer(k)) for k, v in substitute(action.set, params).items()}
    inc = substitute(action.inc, params)
    bad = [name for name, v in inc.items() if not _number(v)]
    if bad:
        raise Refused(f"inc {bad[0]}: a finite number, not {inc[bad[0]]!r}")
    return list(when.items()), patch, inc
