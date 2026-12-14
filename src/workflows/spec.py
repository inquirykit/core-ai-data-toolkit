"""
What a workflow is: nodes joined by edges, as JSON, checked before it is saved or run.

Rows of a table flow from the one source node (``table.read``) along the
edges, each node's result under its id, read by a JMESPath on the row; a
node's outputs are named, ``error`` for the rows it could not do. A node with
several edges in gets the rows of all of them. The node types, what each one
takes, gives and does, are in nodes.py. A spec's ``ui`` (each node's place on
the canvas) is the editor's: nothing here reads it.

``Graph`` checks what can be told without running: ids, settings, edges and their
outputs, one source, no cycle, every node reached from the source, no node
getting a row twice (by two ways from one output, not put back together by a
Merge), every JMESPath compiled and calling only functions JMESPath has, no run
reading back its own writes, no node after a write into or a delete from the
table read, no file's content written by a Table write of every field; a trigger is a Cadence, checked as the spec is read.
What needs the service (a task's model, the workspaces) each node type checks
itself, when the runner asks (runner.py).
"""

from typing import Any, Literal

import jmespath
from pydantic import Field, ValidationError

from core.bodies import NoExtra
from core.errors import Refused
from tasks.schedule import Cadence

from .nodes import NODE_TYPES, Settings, check_calls, reads

NODE_ID = r"^[A-Za-z][A-Za-z0-9_]{0,39}$"
MAX_NODES = 50


class Node(NoExtra):
    id: str = Field(..., pattern=NODE_ID, description="Unique in the workflow; the key its result goes under")
    type: Literal[tuple(NODE_TYPES)]  # type: ignore[valid-type]
    settings: dict[str, Any] = Field(default_factory=dict, description="As the node type's settings schema says")
    ui: dict[str, Any] | None = Field(None, description="The editor's: where the node is drawn")


class Edge(NoExtra):
    source: str = Field(..., pattern=NODE_ID)
    output: str = Field("out", min_length=1, max_length=40, description="Which output of the source node")
    target: str = Field(..., pattern=NODE_ID)


class Trigger(Cadence, NoExtra):
    """When the workflow runs by itself."""


class WorkflowSpec(NoExtra):
    """A workflow, as it is saved: what the editor sends and gets back."""

    name: str = Field(..., min_length=1, max_length=200)
    description: str = Field("", max_length=2000)
    nodes: list[Node] = Field(..., min_length=1, max_length=MAX_NODES)
    edges: list[Edge] = Field(default_factory=list)
    page_size: int = Field(100, ge=1, le=1000, description="Rows read and taken through the graph at a time")
    trigger: Trigger | None = Field(None, description="Runs it on a cron expression or every interval_s seconds")
    invokable: bool = Field(False, description="A client key may take rows through it at once (POST "
                                               "/workflows/{id}/invoke), reading what its nodes read as the admin")


class Graph:
    """A checked spec: each node's settings parsed, its edges in and out, and the order the nodes run in."""

    def __init__(self, spec: WorkflowSpec):
        self.spec = spec
        self.nodes: dict[str, Node] = {}
        for node in spec.nodes:
            if node.id in self.nodes:
                raise Refused(f"Two nodes are called {node.id!r}")
            self.nodes[node.id] = node
        self.settings: dict[str, Settings] = {}
        for node in spec.nodes:
            try:
                self.settings[node.id] = NODE_TYPES[node.type].settings.model_validate(node.settings)
            except ValidationError as e:
                raise Refused(f"Node {node.id!r}: {first_error(e)}") from e
        self.into: dict[str, list[Edge]] = {id: [] for id in self.nodes}
        self.out_of: dict[str, list[Edge]] = {id: [] for id in self.nodes}
        for edge in spec.edges:
            for end in (edge.source, edge.target):
                if end not in self.nodes:
                    raise Refused(f"An edge names {end!r}, which is no node")
            outputs = self.outputs(edge.source)
            if edge.output not in outputs:
                raise Refused(f"Node {edge.source!r} has no output {edge.output!r}"
                              + (f": its outputs are {', '.join(outputs)}" if outputs else ": it gives none"))
            if NODE_TYPES[self.nodes[edge.target].type].source:
                raise Refused(f"Node {edge.target!r} reads a table: no edge goes into it")
            if any(e.source == edge.source and e.output == edge.output and e.target == edge.target
                   for e in self.out_of[edge.source]):
                raise Refused(f"The edge from {edge.source!r} ({edge.output}) to {edge.target!r} is there twice")
            self.into[edge.target].append(edge)
            self.out_of[edge.source].append(edge)
        sources = [id for id, node in self.nodes.items() if NODE_TYPES[node.type].source]
        if len(sources) != 1:
            raise Refused(f"A workflow reads one table: it has {len(sources)} Table read nodes")
        self.source = sources[0]
        read = self.settings[self.source]
        if read.only_new:
            # Each write gives a row a new write number, so the next run would read back what this one wrote.
            for id, node in self.nodes.items():
                into = self.settings[id]
                if node.type == "table.write" and (into.workspace, into.table) == (read.workspace, read.table):
                    raise Refused(f"Node {id!r} writes to {read.table}, which is read for its new rows only: each "
                                  "run would read back the rows the last one wrote and do them again. Write to "
                                  "another table, or read every row (not only_new) with a filter that leaves out "
                                  "the rows done, such as label: null")
        for id, node in self.nodes.items():
            into = self.settings[id]
            if (node.type in ("table.write", "table.delete") and any(e.output == "out" for e in self.out_of[id])
                    and (into.workspace, into.table) == (read.workspace, read.table)):
                verb, to = ("writes", "to") if node.type == "table.write" else ("deletes", "from")
                raise Refused(f"Node {id!r} {verb} {to} {read.table}, the table read: a page cut short after it (a "
                              f"busy model) is done again without the rows it {verb} there, past what the run reads "
                              f"or gone, so no node follows its out output: do that work before {id!r}")
        self.order = self._ordered()
        unreached = [id for id in self.nodes if id != self.source and not self.into[id]]
        if unreached:
            raise Refused(f"Nothing leads to {', '.join(repr(id) for id in unreached)}")
        self._check_once()
        for id, node in self.nodes.items():
            if node.type == "file":
                self._check_file_content(id)
        for node in spec.nodes:
            for expression in NODE_TYPES[node.type].expressions(self.settings[node.id]):
                try:
                    jmespath.compile(expression)
                except jmespath.exceptions.JMESPathError as e:
                    raise Refused(f"Node {node.id!r}: {expression!r} is not a JMESPath ({e})") from e
                try:
                    check_calls(expression)
                except Refused as e:
                    raise Refused(f"Node {node.id!r}: {e}") from e

    def check_wiring(self) -> None:
        """Refused for an expression that reads a node's result where it is not there: the node is not on a way to
        the node reading it, or its result has no such field (``B.lable`` of a classifier). Asked by the runner once
        the node types checked themselves, so a task a model file defines has its contract by then."""
        for id, node in self.nodes.items():
            before = self.before(id)
            for expression in NODE_TYPES[node.type].expressions(self.settings[id]):
                for name, under in reads(expression):
                    if name not in self.nodes or not NODE_TYPES[self.nodes[name].type].result:
                        continue  # a field of the source's row
                    if name not in before:
                        raise Refused(f"Node {id!r}: {expression!r} reads the result of {name!r}, which is on no way "
                                      f"to {id!r}")
                    gives = NODE_TYPES[self.nodes[name].type].gives(self.settings[name])
                    if under is not None and gives is not None and under not in gives:
                        raise Refused(f"Node {id!r}: {expression!r} reads {name}.{under}, but {name!r} gives "
                                      f"{', '.join(gives)}")

    def before(self, id: str) -> set:
        """The nodes on a way to ``id``."""
        seen: set = set()
        waiting = [e.source for e in self.into[id]]
        while waiting:
            source = waiting.pop()
            if source not in seen:
                seen.add(source)
                waiting.extend(e.source for e in self.into[source])
        return seen

    def _check_once(self) -> None:
        """Refused for a node that would get a row twice: an output with several edges gives each a copy of its rows,
        so ways from there that meet again bring the row twice, and the node would do it twice (ask a model twice).
        A node's outputs take different rows (an IF's true and false), so ways that part at different outputs may
        meet. A Merge puts the ways it gets back into one (by _row), a Gather the items (by id), and a Table write
        of every field writes a row once by its id, the later way's fields winning field by field, and a Table delete
        deletes it once, so these may get a row two ways; a write of named fields is not one of them, since each
        way's copy holds every field it names, null where that way set none, and would write over the other's. A
        write and a delete pass each copy on, so a node after them gets it twice. A row made of a row (a chunk, an
        SQL's) counts as that row: a row and its chunks meeting is refused too, though they are not one row."""
        for id in self.order:
            outputs: dict[str, list[Edge]] = {}
            for edge in self.out_of[id]:
                outputs.setdefault(edge.output, []).append(edge)
            for output, edges in outputs.items():
                if len(edges) < 2:
                    continue
                # Each node's ways from here: the edge each copy left by, or the Merge or Gather that joined them.
                ways: dict[str, set] = {}
                for i, edge in enumerate(edges):
                    ways.setdefault(edge.target, set()).add(i)
                for node in self.order:
                    got, kind = ways.get(node), self.nodes[node].type
                    if not got:
                        continue
                    joins = (kind in ("merge", "gather", "table.delete")
                             or (kind == "table.write" and not self.settings[node].fields))
                    if len(got) > 1 and not joins:
                        raise Refused(f"Node {node!r} would get a row of {id!r} by two ways from its {output} output, "
                                      f"and do it twice: put a Merge before it, which puts the ways back together")
                    for edge in self.out_of[node]:
                        joined = len(got) > 1 and (kind == "merge" or (kind == "gather" and edge.output == "out"))
                        ways.setdefault(edge.target, set()).update({node} if joined else got)

    def _check_file_content(self, file: str) -> None:
        """Refused for a Table write of every field that the rows of ``file``, a File node, reach with its content: a
        file of up to 25 MiB, a third more as base64, written into the table. They hold it on every way from its out
        output (its error output's rows hold none) but a Split's out output that cuts it (``text`` is
        ``<file>.content``), whose chunks leave it out. Any other node between keeps it, or may: a SQL's SELECT *, a
        Gather's first item, a Set or a Script that copies it."""
        cut = f"{file}.content"
        waiting = [e.target for e in self.out_of[file] if e.output == "out"]
        seen: set = set()
        while waiting:
            id = waiting.pop()
            if id in seen:
                continue
            seen.add(id)
            node = self.nodes[id]
            if node.type == "table.write" and not self.settings[id].fields:
                raise Refused(f"Node {id!r} writes every field of its rows, and {file!r} puts a file's content on "
                              f"them: give {id!r} the fields to write")
            cuts = node.type == "split" and self.settings[id].text == cut
            waiting.extend(e.target for e in self.out_of[id] if not (cuts and e.output == "out"))

    def outputs(self, id: str) -> list[str]:
        node = self.nodes[id]
        return NODE_TYPES[node.type].outputs(self.settings[node.id])

    def into_read(self, id: str) -> bool:
        """Whether node ``id`` writes into the table read, or deletes from it."""
        read = self.settings[self.source]
        return (self.nodes[id].type in ("table.write", "table.delete")
                and (self.settings[id].workspace, self.settings[id].table) == (read.workspace, read.table))

    def _ordered(self) -> list[str]:
        """The nodes, each after every node with an edge into it (Kahn's), and the Table writes into the table read
        and the Table deletes from it last; Refused for a cycle. A row written to the table read gets a new write
        number, past what the run reads, and a row deleted is gone, so a page cut short after it (a busy model, a
        failed node, a restart) would not read that row again: written or deleted last, a page cut short has not
        done it yet, and is done again whole. Only the nodes after their error outputs, which take the rows they did
        not write or delete, go after them (but for a write or a delete among those, which goes as late as its edges let):
        no edge leaves their out outputs (refused above)."""
        waiting = {id: len({e.source for e in edges}) for id, edges in self.into.items()}
        ready = [id for id, n in waiting.items() if n == 0]
        order: list[str] = []
        while ready:
            id = ready.pop(0)
            order.append(id)
            for target in dict.fromkeys(e.target for e in self.out_of[id]):
                waiting[target] -= 1
                if waiting[target] == 0:
                    ready.append(target)
        if len(order) != len(self.nodes):
            looped = sorted(id for id in self.nodes if id not in order)
            raise Refused(f"The edges go round in a circle through {', '.join(repr(id) for id in looped)}")
        back = {id for id in order if self.into_read(id)}
        writes = set(back)
        for id in order:  # in order, so a node after one of them comes after it here
            if any(e.source in back for e in self.into[id]):
                back.add(id)
        # The writes with none of those before them first, then the rest of those: each write or delete as late as the
        # edges let, so a node on an error way that does not lead to it (a Notify, whose messages go before it) does
        # its rows before it writes them.
        first = [id for id in order if id in writes and not any(e.source in back for e in self.into[id])]
        placed = [id for id in order if id not in back] + first
        rest = [id for id in order if id in back and id not in first]
        while rest:
            ready = [id for id in rest if all(e.source in placed for e in self.into[id])]
            id = next((id for id in ready if id not in writes), ready[0])
            placed.append(id)
            rest.remove(id)
        return placed


def first_error(e: ValidationError) -> str:
    error = e.errors()[0]
    where = ".".join(str(part) for part in error["loc"])
    return f"{where}: {error['msg']}" if where else error["msg"]


__all__ = ["Edge", "Graph", "Node", "Trigger", "WorkflowSpec", "first_error"]
