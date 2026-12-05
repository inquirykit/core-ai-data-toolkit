"""/admin/datasets, /admin/runs: datasets, runs, scores, the judge."""

from typing import Any, Literal


from evals.runner import RUN_SPLITS
from evals.scoring import METRICS, Threshold
from evals.store import SPLITS, TRAINING
from .tasks import TaskStatus
from .common import Json, Out


# A side of a dataset's split (evals/store.py's SPLITS)
Split = Literal[SPLITS]  # type: ignore[valid-type]


class Dataset(Out):
    id: str
    name: str
    description: str
    created: float
    # The choices a reference is picked from when labeling; empty: typed
    labels: list[str]
    examples: int
    # The share of the examples held out for testing (0: none), and how many are
    test_share: float
    test_examples: int
    runs: int
    # The tasks its examples name
    tasks: list[str]


class Datasets(Out):
    datasets: list[Dataset]


class DatasetExample(Out):
    id: str
    dataset_id: str
    created: float
    task: str | None
    input: Json
    reference: Any
    preview: str
    tags: list[str]
    source_trace_id: str | None
    source_model_id: str | None
    # What the traced model answered, when the example came from a trace
    source_output: Json | None
    # Its side, when its dataset holds examples out for testing
    split: Split | None = None


class ExampleToLabel(DatasetExample):
    # What the chosen run answered for it, else what the traced model did
    suggestion: Json | None


class ExamplesToLabel(Out):
    examples: list[ExampleToLabel]
    # The examples without a reference
    left: int


class SuggestionsAccepted(Out):
    """POST /admin/datasets/{id}/to-label/accept: how many examples it labeled."""
    accepted: int


class DatasetExamples(Out):
    examples: list[DatasetExample]
    total: int
    next: str | None = None


class RunActivity(Out):
    """What is happening to a run while more will: queued, running, or being judged, and how far."""
    kind: Literal["queued", "running", "judging"]
    done: int | None = None
    total: int | None = None


class Run(Out):
    id: str
    dataset_id: str
    name: str
    model_id: str
    task: str | None
    params: Json
    # Its newest task's
    status: TaskStatus
    created: float
    started: float | None
    finished: float | None
    total: int
    done: int
    failed: int
    error: str | None
    # Present exactly while more will happen to it: null once it has ended and nothing judges it
    activity: RunActivity | None = None
    # Why its last judging failed, until it is judged again
    judge_error: str | None = None
    # How far its last judging got when a cancel stopped it short (the other items keep their earlier scores)
    judge_stopped: str | None = None
    threshold: Threshold | None = None
    # Whether it reached its threshold, and the metric's value it measured; null until a run with one has succeeded
    passed: bool | None = None
    measured: float | None = None
    # The schedule that made it, if one did
    schedule_id: str | None = None
    # POSTed to when it ends, besides WEBHOOK_URLS
    webhook_url: str | None = None
    # Which of its dataset's examples it answers, when the dataset has a split; null for a run made before runs had one
    split: Literal[RUN_SPLITS] | None = None  # type: ignore[valid-type]
    # The dataset's test share when the run was made, which its side is by; null for a run of every example
    test_share: float | None = None


class Runs(Out):
    runs: list[Run]
    next: str | None = None


class Score(Out):
    id: str
    run_id: str
    item_id: str
    example_id: str
    metric: str
    value: float | None
    label: str | None
    rationale: str | None
    judge: str | None
    # The other run, for a pairwise judgment
    against: str | None
    created: float


class RunItem(Out):
    id: str
    run_id: str
    example_id: str
    created: float
    output: Json | None
    status: str
    error: str | None
    duration_ms: float
    cold: bool
    input: Json
    reference: Any
    task: str | None
    source_output: Json | None
    source_model_id: str | None
    scores: list[Score]


class MetricSummary(Out):
    count: int
    scored: int
    mean: float | None
    wins: int | None = None
    ties: int | None = None
    losses: int | None = None
    # Set for a metric where less is better (word error rate)
    lower_is_better: bool | None = None


class LabelScores(Out):
    label: str
    precision: float
    recall: float
    f1: float
    # The items whose reference is this label (in an entity report, the reference's entities of it)
    support: int


class ClassificationReport(Out):
    """A run whose outputs are labels, over its items with a reference."""
    count: int
    accuracy: float
    macro_f1: float
    labels: list[LabelScores]
    # A row per reference label, a column per predicted one, in labels' order; none past 50 labels
    confusion: list[list[int]] | None


class RunItems(Out):
    items: list[RunItem]
    next: str | None = None


class EntityReport(Out):
    """A run whose outputs are entities, over its items with entities in the output and the reference: micro
    figures over every entity, an entity right when the reference has one of its label, start and end."""
    # The items counted
    count: int
    precision: float
    recall: float
    f1: float
    # support: the reference's entities of the label
    labels: list[LabelScores]


class RunSummary(Run):
    summary: dict[str, MetricSummary]
    classification: ClassificationReport | None = None
    entities: EntityReport | None = None


class Scored(Out):
    """POST /admin/runs/{id}/score: the run's summary per metric, the new scores included."""
    summary: dict[str, MetricSummary]


class JudgeStarted(Out):
    started: str
    # The other run, when judging pairwise
    against: str | None
    judge: str


class ExamplesAdded(Out):
    added: int


# The tasks a dataset's training file is written for (evals/store.py's TRAINING)
TrainingTask = Literal[tuple(TRAINING)]  # type: ignore[valid-type]


class TrainingFile(Out):
    """POST /admin/datasets/{id}/training-file: what it wrote."""
    # Inside DATA_DIR/datasets: the job's train_file
    path: str
    rows: int
    # Each label and how many examples it has (for entities, how many entities)
    labels: dict[str, int]
    # The job that trains on it
    job: str


class CompareSide(Out):
    id: str
    output: Json | None
    status: str
    error: str | None
    duration_ms: float
    scores: list[Score]


class CompareRow(Out):
    example_id: str
    input: Json
    reference: Any
    a: CompareSide
    b: CompareSide | None


class Comparison(Out):
    a: RunSummary
    b: RunSummary
    rows: list[CompareRow]
    next: str | None = None


# The metrics POST /admin/runs/{id}/score takes
MetricName = Literal[tuple(METRICS)]  # type: ignore[valid-type]


class MetricInfo(Out):
    name: MetricName
    description: str


class JudgeDefaults(Out):
    model: str
    rubric: str


class MetricsInfo(Out):
    metrics: list[MetricInfo]
    judge: JudgeDefaults
