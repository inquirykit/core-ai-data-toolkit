"""Lists of values kept in two places because one side cannot import the other: workflows/ groups the enrichers'
statuses (a domain does not import another, AGENTS.md), and the pages hold a few of db/'s limits, evals/'s
metrics where less is better, and the feedback score that is good, that the API's schema does not carry. Where the API's schema does carry a list, it is
built from the domain's own (a response's ``Literal`` is the domain's), and the pages key theirs by the schema's
types, so tsc fails instead.
"""

import json
import re
from pathlib import Path
from typing import get_args

from core import datafiles
from db import refs, schema
from desks import spec as desk_spec
from enrichers import runner as enrichers
from evals import scoring
from models.capture import GOOD_FEEDBACK
from workflows import nodes

ROOT = Path(__file__).resolve().parent.parent
DATA_TS = ROOT / "frontend/src/admin/data/data.ts"
EVALS_TS = ROOT / "frontend/src/admin/evals/evals.ts"
ACTIVITY_TS = ROOT / "frontend/src/admin/activity/activity.ts"
IMPORTS_TS = ROOT / "frontend/src/admin/data/tables/imports.ts"
REFS_TS = ROOT / "frontend/src/admin/data/refs.ts"
DESK_TS = ROOT / "frontend/src/admin/desk/session.ts"
AUTOGLUON_TS = ROOT / "frontend/src/admin/autogluon/autogluon.ts"


def test_the_enrich_node_groups_every_enricher_status_once():
    groups = [nodes.ANSWERED, nodes.UNASKED, nodes.OFF]
    every = set(get_args(enrichers.Status))
    assert set().union(*groups) == every, "workflows/nodes.py's groups and enrichers/runner.py's Status differ"
    assert sum(map(len, groups)) == len(every), "a status is in two of workflows/nodes.py's groups"


def _constant(name: str, file: Path = DATA_TS) -> str:
    found = re.search(rf"export const {name}\b[^=]*= (.+?);\n", file.read_text(), re.S)
    assert found, f"{name} is not in {file.relative_to(ROOT)}"
    return found.group(1)


def test_the_pages_know_which_metrics_are_better_lower():
    assert set(re.findall(r'"(\w+)"', _constant("LOWER_IS_BETTER", EVALS_TS))) == scoring.LOWER_IS_BETTER


def test_the_pages_know_which_feedback_is_good():
    assert float(_constant("GOOD_FEEDBACK", ACTIVITY_TS)) == GOOD_FEEDBACK


def test_the_pages_know_which_types_an_index_covers():
    assert re.findall(r'"(\w+)"', _constant("INDEXABLE")) == list(schema.INDEXABLE)


def test_the_pages_know_how_long_a_vector_may_be():
    assert int(_constant("MAX_DIMENSIONS")) == schema.MAX_DIMENSIONS


def test_the_pages_name_a_workspace_table_or_view_as_db_does():
    pattern = json.loads(_constant("NAME_PATTERN"))  # a TS string in JSON's own quoting
    assert "^" + pattern.replace("(", "(?:") + "$" == schema.NAME.pattern
    assert int(_constant("MAX_NAME")) == schema.MAX_NAME


def test_the_graph_labels_a_row_by_the_fields_db_names_it_by():
    # Only the fields: db/refs.py names one row by the first it holds, the graph labels a table's nodes by the one
    # most of them hold.
    assert re.findall(r'"(\w+)"', _constant("NAMING", REFS_TS)) == list(refs.NAMING)


def test_the_pages_read_the_data_files_the_service_reads():
    endings = dict(re.findall(r'(\w+): "(\w+)"', _constant("EXTENSIONS", IMPORTS_TS)))
    assert {f".{e}": f for e, f in endings.items()} == datafiles.FORMATS
    assert set(json.loads(_constant("DATA_FILES", AUTOGLUON_TS)).split(",")) == set(datafiles.FORMATS)


def test_the_pages_know_the_most_a_desk_holds():
    """Past one of these a desk's save is refused, so the page refuses first."""
    most = {"MOST_CARDS": desk_spec.MAX_NODES, "MOST_TEXT": desk_spec.MAX_TEXT, "MOST_SOURCES": desk_spec.MAX_SOURCES,
            "MOST_VERSIONS": desk_spec.MAX_VERSIONS, "MOST_FIELDS": desk_spec.MAX_FIELDS}
    assert {name: int(_constant(name, DESK_TS).replace("_", "")) for name in most} == most
