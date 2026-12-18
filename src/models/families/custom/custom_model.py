"""
The smallest possible model: no weights, just Python. Copy it to start a new
one; see models/README.md.

It also defines its own task, "echo": the models a task's requests are
checked against, and what every model for the task must return.
"""

from pydantic import Field

from models import BaseModel, register
from models.contracts import TaskInput, TaskOutput, define_task


class EchoInput(TaskInput):
    text: str = Field(..., min_length=1)


class EchoOutput(TaskOutput):
    text: str


# No category: a task of your own lands in the playground's Other tab unless it names one.
define_task("echo", EchoInput, EchoOutput, "Echo the input, prefixed with the model ID", label="Echo (example)")


@register(task="echo", match="custom:*")
class CustomModel(BaseModel):
    """Echoes its input. Serves any "custom:<name>" ID for the "echo" task."""

    on_device = False

    def load(self):
        self.prefix = f"Processed by {self.model_id}"

    def predict(self, request: EchoInput) -> EchoOutput:
        return EchoOutput(text=f"{self.prefix}: {request.text}")
