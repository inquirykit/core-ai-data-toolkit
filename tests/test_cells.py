"""ingest/cells.py: what an export writes in a CSV cell, the import reads back as it was."""

import json

import pytest

from ingest import cells


def field(type_: str, **more):
    return {"name": "f", "type": type_, **more}


# Texts that read as something else when written as they are, and some that do not.
HARD_TEXTS = ["30", "true", "false", "null", "1.0", "1e5", "-1", " 3 ", '"quoted"', "[1, 2]", '{"a": 1}', "a, b",
              "line\nbreak", "\r\n", "=SUM(A1)", "@x", "+1", "007", "1,5", "NaN", "Infinity", "0x10", "é", "plain"]


@pytest.mark.parametrize("value", HARD_TEXTS)
@pytest.mark.parametrize("where", [None, field("any")], ids=["undeclared", "any"])
def test_a_text_comes_back_as_itself(where, value):
    assert cells.read(cells.written(value, where), where) == value


@pytest.mark.parametrize("value", HARD_TEXTS)
def test_a_declared_text_is_written_as_it_is(value):
    assert cells.written(value, field("string")) == value
    assert cells.read(value, field("string")) == value


@pytest.mark.parametrize("where,value", [
    (None, 30), (None, -1.5), (None, True), (None, False), (None, [1, "a", None]), (None, {"a": [1], "b": "30"}),
    (None, []), (None, {}), (field("any"), 7), (field("any"), [1, 2]), (field("any"), {"z": 1}),
    (field("integer"), 7), (field("integer"), -3), (field("number"), 2.5), (field("number"), 1e21),
    (field("boolean"), True), (field("boolean"), False), (field("object"), {"k": [1, {"x": None}]}),
    (field("string", list=True), ["a", "b,c", "30"]), (field("integer", list=True), [1, 2]),
    (field("any", list=True), [1, "a"]), (field("ref"), "p1"), (field("ref", list=True), ["p1", "p2"]),
])
def test_a_value_of_each_type_comes_back_as_itself(where, value):
    assert cells.read(cells.written(value, where), where) == value


def test_nothing_and_an_empty_text_are_an_empty_cell():
    # Both come back as no value: the import leaves an empty cell out.
    assert cells.written(None) == cells.written("") == cells.written("", field("string")) == ""


def test_an_undeclared_cell_holding_a_json_list_or_object_is_one():
    assert cells.read("[1, 2]", None) == [1, 2]
    assert cells.read(' {"a": [1]}', field("any")) == {"a": [1]}
    # Not JSON: the text, as before.
    assert cells.read("[draft]", None) == "[draft]"
    assert cells.read("{a}", field("any")) == "{a}"
    # A declared text is never read so.
    assert cells.read("[1, 2]", field("string")) == "[1, 2]"


def test_a_cell_nested_too_deeply_is_refused_not_raised():
    for where in (None, field("any")):
        with pytest.raises(ValueError, match="nested too deeply"):
            cells.read("[" * 100_000 + "]" * 100_000, where)


@pytest.mark.parametrize("text", ["[NaN]", '{"a": Infinity}', "[1e400]", "[" * 260 + "]" * 260])
@pytest.mark.parametrize("where", [None, field("any")], ids=["undeclared", "any"])
def test_a_cell_whose_json_a_row_could_not_hold_stays_text(where, text):
    # A non-finite number, or a list nested past MAX_NESTING, is no row's value (db/schema.py's json_problem): the
    # cell is its text, as a cell that is not JSON is, and is written back as it is.
    assert cells.read(text, where) == text
    assert cells.written(text, where) == text


def test_a_cell_nested_up_to_the_limit_is_a_list():
    from db.schema import MAX_NESTING

    text = "[" * MAX_NESTING + "]" * MAX_NESTING
    assert cells.read(text, None) == json.loads(text)
