"""
A table's actions: named changes of one row, which the admin declares beside the table's CRUD and a client runs
(POST .../{id}/_actions/{name}), as Firebase Data Connect's named mutations or Hasura's actions are, but as data
kept with the table's schema.

An action has ``if`` (filters as the list takes them, ``status`` or ``price:gte``, all of which the row must meet),
``params`` (a JSON Schema of an object, as views take: core/params.py), ``set`` (merged into the row as a PATCH is)
and ``inc`` (added to declared integer or number fields, a field with no value counting as 0). A value is given by a
parameter as ``{"$param": "<name>"}``, and ``{"$now": true}`` is the time of the run in seconds (whole ones for an
integer field). rows.py runs them.
"""

import math
import time
from typing import Annotated, Any

from pydantic import Field, model_validator

from core.bodies import NoExtra
from core.errors import Refused
from core.params import EMPTY_PARAMS, check_params_schema, declared, param_refs, substitute, values

from .schema import FIELD, FILTER, MAX_NAME, NAME, TableError, TableSchema

MAX_ACTIONS = 50
NUMBERS = ("integer", "number")
NOW = {"$now": True}

FieldName = Annotated[str, Field(pattern=FIELD.pattern)]
ActionName = Annotated[str, Field(min_length=1, max_length=MAX_NAME, pattern=NAME.pattern)]


def _number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _param(value: Any) -> bool:
    return isinstance(value, dict) and set(value) == {"$param"} and isinstance(value["$param"], str)


class ActionSpec(NoExtra):
    """One action, as the admin declares it."""

    params: dict[str, Any] = Field(default_factory=lambda: dict(EMPTY_PARAMS),
                                   description="A JSON Schema of an object: what a run may give, as a view's params")
    if_: dict[Annotated[str, Field(pattern=FILTER.pattern)], Any] = Field(
        default_factory=dict, alias="if", max_length=64,
        description="Filters the row must meet, as the list takes them (field or field:gte...: a value); 409 if not")
    set: dict[FieldName, Any] = Field(default_factory=dict, max_length=200,
                                      description="Merged into the row as a PATCH is (null removes a field)")
    inc: dict[FieldName, Any] = Field(default_factory=dict, max_length=64,
                                      description="Added to declared integer or number fields (no value counts as 0)")

    @model_validator(mode="after")
    def _checked(self) -> ActionSpec:
        check_params_schema(self.params)
        if not self.set and not self.inc:
            raise ValueError("An action sets fields or adds to them: give set or inc")
        if "id" in self.set or "id" in self.inc:
            raise ValueError("An action never changes a row's id")
        both = sorted(set(self.set) & set(self.inc))
        if both:
            raise ValueError(f"{both[0]} is both set and added to")
        bad = [name for name, v in self.inc.items() if not _number(v) and not _param(v)]
        if bad:
            raise ValueError(f"inc {bad[0]}: a number, or a parameter's ({{\"$param\": name}})")
        bad = [key for key, v in self.if_.items() if isinstance(v, (dict, list)) and not _param(v) and v != NOW]
        if bad:
            raise ValueError(f"if {bad[0]}: a text, number, true, false or null, a parameter's or the time's")
        # A condition left out when its parameter is not given would let a run past it.
        properties, required = self.params.get("properties", {}), self.params.get("required", [])
        optional = [p for p in param_refs(self.if_) if p not in required and "default" not in properties.get(p, {})]
        if optional:
            raise ValueError(f"if takes {optional[0]!r}: make it required, or give it a default")
        missing = [p for p in param_refs([self.if_, self.set, self.inc]) if p not in declared(self.params)]
        if missing:
            raise ValueError(f"{{\"$param\": {missing[0]!r}}} names no parameter of params")
        return self


def check_actions(actions: dict[str, ActionSpec], schema: TableSchema) -> None:
    """TableError unless every action fits the table: what ``inc`` adds to is a declared integer or number field,
    and a number given for an integer field is whole."""
    if len(actions) > MAX_ACTIONS:
        raise TableError(f"At most {MAX_ACTIONS} actions a table")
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


def saved(actions: dict[str, ActionSpec]) -> dict[str, dict[str, Any]]:
    """The actions as they are saved and shown: what each leaves out is its default."""
    return {name: a.model_dump(by_alias=True, exclude_defaults=True) for name, a in actions.items()}


def resolved(action: ActionSpec, given: dict[str, Any],
             schema: TableSchema) -> tuple[list[tuple[str, Any]], dict[str, Any], dict[str, Any]]:
    """A run's filters, patch and additions: its parameters checked against ``params`` (Refused naming one), put
    where the action takes them (one with no value leaves out what holds it), and ``{"$now": true}`` the time: in
    whole seconds for an integer field of ``schema``, which a fraction would not fit."""
    params = values(action.params, given)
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
