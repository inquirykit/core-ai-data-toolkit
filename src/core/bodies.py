"""The base of the models that refuse a field they do not declare: request bodies and saved specs."""

from pydantic import BaseModel, ConfigDict


class NoExtra(BaseModel):
    """A field the model does not declare is an error (a 422 in a request), not dropped."""

    model_config = ConfigDict(extra="forbid")
