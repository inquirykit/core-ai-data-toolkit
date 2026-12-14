"""
Custom nodes: Script nodes an admin saves by name, each a node of its own in the editor's palette.

``tk_custom_node`` (a SpecStore: db/specs.py, the service's own) is a row per
node, by name: its code and how it runs, as a Script node's settings say, and
``params``, the JSON Schema of what a workflow's node of it is given
(core/params.py), which the palette draws a form from. A workflow names one
by a node of type ``custom``, whose settings are ``{node, params}``. When the
runner checks a spec and when a run starts, each becomes the Script node it
stands for (``scripts_of``, ``with_scripts``), so the Script's checks cover it;
a run keeps those Scripts beside the spec as saved, so it resumes with the code
it started with: editing a custom node changes later runs only.
"""

import builtins
from typing import Any

from pydantic import Field, ValidationError, field_validator

from core.errors import NotFound, Refused
from core.params import EMPTY_PARAMS, check_params_schema, values
from db import on_pool
from db.specs import SpecStore

from .nodes import CUSTOM_NAME, NODE_TYPES, ScriptNode
from .spec import WorkflowSpec, first_error

CUSTOM_NODE = "tk_custom_node"
# A page of the list of custom nodes, at most.
MAX_PAGE = 200


class CustomNode(ScriptNode):
    """A custom node, as it is saved: a Script node's settings, with its name, the label and description the palette
    shows, and the JSON Schema of the params a workflow's node of it is given."""

    name: str = Field(..., pattern=CUSTOM_NAME, description="Lower case letters, digits and _: what workflows name it by")
    label: str = Field("", max_length=200, description="Its name in the palette; none: its name")
    description: str = Field("", max_length=2000)
    params: dict[str, Any] = Field(default_factory=lambda: dict(EMPTY_PARAMS),
                                   description="A JSON Schema of an object: the params a workflow's node of it is "
                                               "given, with their types, defaults, enums and bounds; run gets them")

    @field_validator("name")
    @classmethod
    def _not_new(cls, name: str) -> str:
        if name == "new":  # the Custom nodes tab's #/custom-nodes/new
            raise ValueError("new is kept for a node not saved yet: name it otherwise")
        return name

    @field_validator("params")
    @classmethod
    def _params(cls, schema: dict[str, Any]) -> dict[str, Any]:
        return check_params_schema(schema)


class CustomNodeStore(SpecStore):
    """The custom nodes, by name (the service's own, scope "")."""

    TABLE = CUSTOM_NODE

    async def get(self, name: str) -> dict[str, Any]:
        found = await self._run(self._find, "", name)
        if found is None:
            raise NotFound(f"No custom node {name!r}")
        return found

    @on_pool
    def list(self, limit: int = 100, cursor: str | None = None) -> tuple[builtins.list[dict[str, Any]], str | None]:
        """A page of the custom nodes by name, each without its code and params (its own GET's), going on after the one
        the ``cursor`` names, and the next page's cursor (None on the last)."""
        nodes, after = self._page("", min(limit, MAX_PAGE), cursor)
        return [{k: v for k, v in node.items() if k not in ("code", "params")} for node in nodes], after

    @on_pool
    def all(self) -> builtins.list[dict[str, Any]]:
        """Every custom node, by name: the palette's."""
        return self._all("")

    @on_pool
    def save(self, node: dict[str, Any]) -> dict[str, Any]:
        """Create or replace the node (checked by the runner first)."""
        return self._save("", node["name"], node)

    @on_pool
    def delete(self, name: str) -> bool:
        return self._remove("", name)

    async def scripts_of(self, spec: WorkflowSpec) -> dict[str, dict[str, Any]]:
        """The Script node's settings each custom node of ``spec`` stands for, by its id: the saved code and how it
        runs, with the params the node was given, checked against the saved schema and its defaults filled in.
        NotFound for a node of a custom node not saved, Refused for params that do not fit, each naming the node."""
        scripts = {}
        for node in spec.nodes:
            if node.type != "custom":
                continue
            try:
                settings = NODE_TYPES["custom"].settings.model_validate(node.settings)
            except ValidationError as e:
                raise Refused(f"Node {node.id!r}: {first_error(e)}") from None
            saved = await self._run(self._find, "", settings.node)
            if saved is None:
                raise NotFound(f"Node {node.id!r}: no custom node {settings.node!r}")
            try:
                params = values(saved["params"], settings.params)
            except Refused as e:
                raise Refused(f"Node {node.id!r}: {e}") from None
            scripts[node.id] = {**{k: saved[k] for k in ScriptNode.model_fields if k != "params"}, "params": params}
        return scripts


def with_scripts(spec: WorkflowSpec, scripts: dict[str, dict[str, Any]]) -> WorkflowSpec:
    """``spec`` with each custom node the Script node ``scripts`` says it stands for (``scripts_of``)."""
    nodes = [node.model_copy(update={"type": "script", "settings": scripts[node.id]}) if node.type == "custom" else node
             for node in spec.nodes]
    return spec.model_copy(update={"nodes": nodes})


def fits(schema: dict[str, Any], given: dict[str, Any]) -> bool:
    """Whether a node's ``given`` params fit a custom node's params ``schema``."""
    try:
        values(schema, given)
    except Refused:
        return False
    return True
