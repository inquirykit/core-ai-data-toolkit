"""
Strands Decider for typed decisions (https://github.com/strands-labs/strands-decider)

A decoder language model whose text head is replaced by a small pointer head: one forward pass scores every option
of a question, the state read once for all of them. Its questions and answers are Perplexity's format, as the
decision task's are, so nothing is translated.
"""

import base64
from typing import Any

from models import BaseModel, ModelCard, register
from models.contracts import DecisionInput


@register(task="decision", ids=[
    ModelCard("StrandsAgents/strands-decider-2B-qwen3.5-v1-2610",
              "Strands Decider 2B on Qwen3.5: typed answers with probabilities about a text or image",
              ["image", "calibrated"]),
    ModelCard("StrandsAgents/strands-decider-E2B-gemma4-v2-2611",
              "Strands Decider v2 on Gemma 4 E2B: more accurate and more decisive, 10 GB of weights",
              ["image", "calibrated"]),
], match=["StrandsAgents/strands-decider-*", "amazon/strands-decider-*"])
class StrandsDecisionModel(BaseModel):
    """Answers noul, choice and score questions about a text or image state.

    A v1 checkpoint (an adapter and a head on Qwen3.5) loads with the base model's vision tower; the v1 ones on
    Gemma 4 read text only and are not served. A later checkpoint's decision_config.json says whether it takes images.
    """

    def load(self):
        try:
            from strands_decider.decision import is_model_checkpoint, load_decision_engine
        except ImportError:
            raise RuntimeError("strands-decider is not installed: uv sync --extra vega --extra strands  (or: pip install strands-decider)") from None

        if is_model_checkpoint(self.model_id):
            from strands_decider.core import Request

            self.engine = load_decision_engine(self.model_id, device=self.device)
            self.request_type = Request
        else:
            from strands_decider.infer import EngineConfig
            from strands_decider.schema import SystemOneRequest
            from strands_decider.vision import load_vision_engine

            self.engine = load_vision_engine(self.model_id, EngineConfig(device=self.device))
            self.request_type = SystemOneRequest

    async def estimate_bytes(self) -> int | None:
        # A v1 repo holds only the adapter and the head, and the package picks the dtype: count what loading takes.
        return None

    def predict(self, request: DecisionInput) -> dict[str, Any]:
        questions = {name: {**q.model_dump(), "instructions": q.instructions or ""} for name, q in request.questions.items()}
        images = [base64.b64encode(request.image).decode()] if request.image is not None else []
        state = "" if request.state is None else request.state
        response = self.engine.evaluate(self.request_type.model_validate({"state": state, "questions": questions, "images": images}))
        answers = {name: answer.model_dump() for name, answer in response.answers.items()}
        return {"answers": answers, "n_tokens": response.usage.input_tokens}
