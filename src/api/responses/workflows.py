"""Workflows and their runs (api/workflow_routes.py)."""


from pydantic import ConfigDict

from workflows import WorkflowSpec
from workflows.nodes import ScriptMode
from .common import OPEN, Json, Out
from .tasks import TaskStatus


class WorkflowInfo(WorkflowSpec):
    """A workflow: its spec, as PUT takes it, with its id, how far runs that read only
    new rows have read, and when it was made and last changed (Unix time)."""
    model_config = ConfigDict(**OPEN, json_schema_serialization_defaults_required=True)

    id: str
    # The source table's write number runs with only_new have read up to (0: none yet)
    last_read: int
    # Times last_read was set back to 0 (POST /workflows/{id}/reset)
    resets: int | None = None
    created: float
    updated: float


class WorkflowList(Out):
    """A page of the workflows, by name; ``next`` is the next page's cursor, absent on the last."""
    workflows: list[WorkflowInfo]
    next: str | None = None


class WorkflowNodeType(Out):
    """A node type of the editor's palette, or a custom node."""
    # What the palette keys it by: its type, or custom:<name> for a custom node
    key: str
    type: str
    label: str
    description: str
    # Reads the table: no edge goes into it
    source: bool
    # Puts its result on the row under its id, for the nodes after it to read (a Task's: its task's output)
    result: bool
    # Its outputs; null when its settings decide them (a Switch: a case's number each, default and error)
    outputs: list[str] | None
    # Its result's fields (a File's: content, name...); null when its settings decide them (a Task's: its task's
    # output) or they are not known before it runs (an Enrich's)
    gives: list[str] | None
    # The JSON Schema of its settings
    settings: Json


class WorkflowNodeTypes(Out):
    nodes: list[WorkflowNodeType]


class CustomNodeSummary(Out):
    """A custom node in the list: its spec but its code and params, with when it was made and last changed (Unix
    time)."""
    name: str
    label: str
    description: str
    mode: ScriptMode
    fields: list[str]
    env: str
    timeout_s: float
    models: list[str]
    created: float
    updated: float


class CustomNodeInfo(CustomNodeSummary):
    """A custom node: its spec, as PUT takes it (CustomNode), with when it was made and last changed."""
    code: str
    # The JSON Schema of the params a workflow's node of it is given
    params: Json


class CustomNodeList(Out):
    """A page of the custom nodes, by name; ``next`` is the next page's cursor, absent on the last."""
    nodes: list[CustomNodeSummary]
    next: str | None = None


class WorkflowEdgeCount(Out):
    """The rows that went along an edge."""
    source: str
    output: str
    target: str
    rows: int


class WorkflowNodeCount(Out):
    """A node's rows: in, out (along its outputs but error), failed (to its error output) with the first error."""
    rows_in: int
    rows_out: int
    failed: int
    error: str | None
    # A Table write's rows written (or, in a dry run, that it would write)
    written: int | None = None
    # A Table delete's rows deleted (a run's: a dry run and an invoke delete none); a row not there is not counted
    deleted: int | None = None
    # A Notify's messages sent (queued for the webhook endpoints)
    sent: int | None = None
    # A dry run's: a few rows as they left the node
    samples: list[Json] | None = None
    # A Task's or a Script's: by model, the Hub commits of the weights that answered (usually one; none when not
    # from the Hub cache)
    revisions: dict[str, list[str]] | None = None


class WorkflowRun(Out):
    """A run: its task's status and times, and how far it got."""
    id: str
    workflow_id: str
    status: TaskStatus
    priority: str
    created: float
    started: float | None
    finished: float | None
    error: str | None
    # The schedule that started it, if one did
    schedule_id: str | None
    # Rows read and pages done so far
    rows: int
    pages: int
    edges: list[WorkflowEdgeCount]
    nodes: dict[str, WorkflowNodeCount]
    # The spec it runs, as the workflow was saved when it started; none while it waits (one run's, not in a list)
    spec: WorkflowSpec | None = None
    # The Script node's settings each custom node of the spec ran as, by its id: the code it started with
    resolved: dict[str, Json] | None = None


class WorkflowRuns(Out):
    """A page of a workflow's runs, newest first; ``next`` is the next page's cursor."""
    runs: list[WorkflowRun]
    next: str | None = None


class WorkflowInvoke(Out):
    """A caller's rows through a workflow, nothing written: each as it came out, with every node's result it got under
    the node's id (and ``_error`` where one failed it), in the order given; and the counts."""
    rows: list[Json]
    edges: list[WorkflowEdgeCount]
    nodes: dict[str, WorkflowNodeCount]


class WorkflowDryRun(Out):
    """The first rows of the source through a spec, nothing written."""
    rows: int
    edges: list[WorkflowEdgeCount]
    nodes: dict[str, WorkflowNodeCount]
