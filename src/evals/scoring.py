"""
How a run's items are scored.

Every way of scoring gives a run one score row per item: a value (and maybe a
label) with its reason. An item the model failed on scores None with that
reason; so does one the scoring failed on.

METRICS need no model. They are plain functions, run over the items off the
event loop, that compare the output's text with the reference's (word error
rate is the one lower-is-better), a ranking's documents with the relevant
ones the reference names, or an example's entities with the reference's. The
classification and entity reports are the run's, not an item's: precision, a
micro F1 and a confusion matrix are no sums of per-item scores, so they are
worked out from the items when the run is read.

The judge (judge.py) goes through Pydantic Evals, imported when a run is judged.
"""

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Literal
from collections.abc import Callable, Sequence

from pydantic import Field

from core.bodies import NoExtra
from models.capture import output_text

from .store import reference_text


# --------------------------------------------------------------- metrics
def item_failed(item: dict[str, Any]) -> bool:
    return item.get("status") != "ok" or item.get("output") is None


def _norm(text: str) -> str:
    text = re.sub(r"\s+", " ", text).strip().casefold()
    # Without the punctuation around it, unless it is all punctuation ("?" is no "!").
    return text.strip(".!?\"' ") or text


# A metric's score for one item, from its output as text, its reference as text (None without one) and the item
# itself (a ranking reads the output and the reference as they are); None where it does not apply.
Metric = Callable[[str, str | None, dict[str, Any]], float | None]


def exact_match(output: str, reference: str | None, item: dict[str, Any]) -> float | None:
    """1 when the output equals the reference, ignoring case and spacing."""
    return None if reference is None else float(_norm(output) == _norm(reference))


def contains(output: str, reference: str | None, item: dict[str, Any]) -> float | None:
    """1 when the output contains the reference, ignoring case and spacing."""
    return None if reference is None else float(_norm(reference) in _norm(output))


def json_valid(output: str, reference: str | None, item: dict[str, Any]) -> float | None:
    """1 when the output parses as JSON (code fences allowed)."""
    try:
        json.loads(re.sub(r"^```(?:json)?\s*|\s*```$", "", output.strip()))
        return 1.0
    except ValueError:
        return 0.0


def _words(text: str) -> list[str]:
    """The words of ``text``, lowercased, without punctuation: what a word error rate counts."""
    return re.findall(r"\w+(?:['’]\w+)*", text.casefold())


def edit_distance(a: Sequence[Any], b: Sequence[Any]) -> int:
    """The fewest insertions, deletions and substitutions that turn ``a`` into ``b`` (Levenshtein)."""
    row = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        diagonal, row[0] = row[0], i
        for j, y in enumerate(b, 1):
            diagonal, row[j] = row[j], min(row[j] + 1, row[j - 1] + 1, diagonal + (x != y))
    return row[-1]


def word_error_rate(output: str, reference: str | None, item: dict[str, Any]) -> float | None:
    """The words to insert, delete or change to turn the output into the reference, per word of the reference,
    ignoring case and punctuation: 0 is a perfect transcript, and it can pass 1."""
    words = _words(reference or "")
    return edit_distance(words, _words(output)) / len(words) if words else None


def _ranking(item: dict[str, Any]) -> tuple[list[Any], set] | None:
    """The documents a rerank output put first (their indexes, best first) and the relevant ones the reference names
    (a list of indexes, or {"relevant": [...]}); None for an output that is no ranking or a reference that names none.
    A document ranked twice counts at its first place."""
    result, relevant = item.get("output"), item.get("reference")
    if isinstance(relevant, dict):
        relevant = relevant.get("relevant")
    results = result.get("results") if isinstance(result, dict) else None
    relevant = {i for i in relevant if type(i) is int} if isinstance(relevant, list) else None
    if not isinstance(results, list) or not relevant:
        return None
    return list(dict.fromkeys(r.get("index") for r in results if isinstance(r, dict))), relevant


def reciprocal_rank(output: str, reference: str | None, item: dict[str, Any]) -> float | None:
    """1 over the rank of the first relevant document: 1 when it comes first, 0 when none is ranked."""
    ranking = _ranking(item)
    if ranking is None:
        return None
    order, relevant = ranking
    return next((1 / rank for rank, index in enumerate(order, 1) if index in relevant), 0.0)


def ndcg_at_10(output: str, reference: str | None, item: dict[str, Any]) -> float | None:
    """nDCG@10: the relevant documents among the first ten, the higher the more, against the best order possible."""
    ranking = _ranking(item)
    if ranking is None:
        return None
    order, relevant = ranking
    gain = sum(1 / math.log2(rank + 1) for rank, index in enumerate(order[:10], 1) if index in relevant)
    best = sum(1 / math.log2(rank + 1) for rank in range(1, min(10, len(relevant)) + 1))
    return gain / best


def entity_spans(value: Any) -> set[tuple[str, int, int]] | None:
    """The entities of an output or a reference in token-classification's shape (``{"entities": [{"label", "start",
    "end"}, ...]}``), as (label, start, end), the label lowercased and trimmed; None for a value of another shape."""
    entities = value.get("entities") if isinstance(value, dict) else None
    if not isinstance(entities, list):
        return None
    return {(e["label"].strip().lower(), e["start"], e["end"]) for e in entities
            if isinstance(e, dict) and isinstance(e.get("label"), str) and type(e.get("start")) is int
            and type(e.get("end")) is int}


def entity_f1(output: str, reference: str | None, item: dict[str, Any]) -> float | None:
    """F1 of an example's entities against the reference's, each matched by its label (ignoring case), start and
    end, so a span one character off is wrong: 1 when neither has any."""
    found, wanted = entity_spans(item.get("output")), entity_spans(item.get("reference"))
    if found is None or wanted is None:
        return None
    return 2 * len(found & wanted) / (len(found) + len(wanted)) if found or wanted else 1.0


METRICS: dict[str, tuple[str, Metric]] = {
    "exact_match": ("The output equals the reference, ignoring case and spacing", exact_match),
    "contains": ("The output contains the reference", contains),
    "json_valid": ("The output parses as JSON", json_valid),
    "wer": ("Word error rate of a transcript against the reference, lower is better", word_error_rate),
    "mrr": ("A ranking's reciprocal rank of the first relevant document (the reference lists their indexes)",
            reciprocal_rank),
    "ndcg_at_10": ("A ranking's nDCG@10 against the relevant documents (the reference lists their indexes)", ndcg_at_10),
    "entity_f1": ("An example's entities: F1 against the reference's, each matched by label, start and end",
                  entity_f1),
}


def score_metric(items: list[dict[str, Any]], metric: Metric) -> list[dict[str, Any]]:
    """One score row (item_id, example_id, value, label, rationale) per item, by a metric that needs no model.
    Plain work, and a word error rate over long transcripts takes seconds: its caller runs it off the event loop."""
    rows = []
    for item in items:
        row: dict[str, Any] = {"item_id": item["id"], "example_id": item["example_id"], "value": None, "label": None,
                               "rationale": None}
        if item_failed(item):
            row["rationale"] = "This model failed on this example"
        else:
            try:
                row["value"] = metric(output_text(item["output"]), reference_text(item.get("reference")), item)
            except Exception as e:  # one odd output is that item's, not the run's
                row["rationale"] = f"The metric failed: {e}"[:1000]
        rows.append(row)
    return rows


# The metrics where less is better; the pages read their summary the other way round.
LOWER_IS_BETTER = {"wer"}
# The reports' figures a run's threshold can name, besides METRICS: each its report (the run's) and its field there.
REPORT_METRICS = {"accuracy": ("classification", "accuracy"), "macro_f1": ("classification", "macro_f1"),
                  "entity_micro_f1": ("entities", "f1")}
THRESHOLD_METRICS = (*REPORT_METRICS, *METRICS)


class Threshold(NoExtra):
    """What a run must reach to pass, checked when it ends."""

    metric: Literal[THRESHOLD_METRICS] = Field(..., description="A metric of GET /admin/evals/metrics, the "  # type: ignore[valid-type]
                                                               "classification report's accuracy or macro_f1, or "
                                                               "the entity report's micro F1 (entity_micro_f1)")
    value: float = Field(..., allow_inf_nan=False, description="The least it may be (the most, for wer), measured as "
                                                               "the run's report or summary is: over the examples "
                                                               "with a reference")


def passes(threshold: dict[str, Any], measured: float | None, failed: int) -> bool:
    """Whether a run passes its threshold: every example answered, and the metric's value at least the threshold's
    (at most, for a metric where less is better)."""
    if measured is None or failed:
        return False
    value = threshold["value"]
    return measured <= value if threshold["metric"] in LOWER_IS_BETTER else measured >= value


def summarize(counts: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Per metric, from its counts (EvalStore.score_counts): how many items were scored, the mean value, and for
    pairwise judgments the wins, ties and losses; ``lower_is_better`` for a metric where less is better."""
    summary: dict[str, dict[str, Any]] = {}
    for c in counts:
        m = summary[c["metric"]] = {"count": c["count"], "scored": c["scored"],
                                    "mean": c["total"] / c["scored"] if c["scored"] else None}
        if c["wins"] or c["ties"] or c["losses"]:
            m.update(wins=c["wins"], ties=c["ties"], losses=c["losses"])
        if c["metric"] in LOWER_IS_BETTER:
            m["lower_is_better"] = True
    return summary


def _figures(hits: int, predicted: int, support: int) -> dict[str, float]:
    precision = hits / predicted if predicted else 0.0
    recall = hits / support if support else 0.0
    return {"precision": precision, "recall": recall,
            "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0.0}


# A confusion matrix is given for at most this many labels (a row and a column each).
MAX_CONFUSION_LABELS = 50


def classification_report(pairs: Sequence[tuple[str, str, int]]) -> dict[str, Any] | None:
    """For a run whose outputs are labels (text or zero-shot classification), from its labels against the references,
    as (reference, label, how many) (EvalStore.label_pairs): accuracy, each label's precision, recall, F1 and support
    (its references), their mean F1 (macro), and the confusion matrix (a row per reference label, a column per
    predicted one, in ``labels``' order). Labels match ignoring case and spacing, each shown as a reference spells it
    (else as predicted). None when no item has both a label and a reference."""
    if not pairs:
        return None
    shown: dict[str, str] = {}
    for spelling in [r for r, _, _ in pairs] + [p for _, p, _ in pairs]:
        shown.setdefault(_norm(spelling), spelling.strip())
    keys = sorted(shown, key=lambda k: shown[k])
    at = {k: i for i, k in enumerate(keys)}
    matrix = [[0] * len(keys) for _ in keys]
    for actual, predicted, n in pairs:
        matrix[at[_norm(actual)]][at[_norm(predicted)]] += n
    labels = []
    for i, key in enumerate(keys):
        support = sum(matrix[i])
        labels.append({"label": shown[key], **_figures(matrix[i][i], sum(row[i] for row in matrix), support),
                       "support": support})
    count = sum(n for _, _, n in pairs)
    return {
        "count": count,
        "accuracy": sum(matrix[i][i] for i in range(len(keys))) / count,
        "macro_f1": sum(label["f1"] for label in labels) / len(labels),
        "labels": labels,
        "confusion": matrix if len(keys) <= MAX_CONFUSION_LABELS else None,
    }


def entity_report(count: int, labels: Sequence[tuple[str, int, int, int]]) -> dict[str, Any] | None:
    """For a run whose outputs are entities (token classification), over its ``count`` examples with entities in
    both the output and the reference, from each label's (spelling, hits, predicted, support) (EvalStore.entity_counts):
    the micro precision, recall and F1 over every entity, and each label's, with its support (the reference's entities
    of it). An entity is a hit when the reference has one of its label, start and end. None when no item has both.
    Examples with no entities in either are all right, as entity_f1 scores each: 1 throughout."""
    if not count:
        return None
    hits, predicted, support = (sum(row[i] for row in labels) for i in (1, 2, 3))
    micro = _figures(hits, predicted, support) if predicted or support else {"precision": 1.0, "recall": 1.0, "f1": 1.0}
    return {"count": count, **micro,
            "labels": [{"label": label, **_figures(h, p, s), "support": s} for label, h, p, s in labels]}


# ------------------------------------------------------------------ judge
DEFAULT_RUBRIC = (
    "The answer responds to the prompt correctly and completely, follows its instructions, and is no more "
    "verbose than needed. If a reference answer is given, the answer agrees with it in substance."
)


@dataclass
class Judge:
    model: str
    rubric: str = DEFAULT_RUBRIC

    @property
    def name(self) -> str:
        return self.model
