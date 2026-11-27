"""
vegaml implementation for typed decisions (https://github.com/NandhaKishorM/vegaml)

A frozen Qwen3.5 backbone reads the state once and a small trained engine
answers each question with calibrated probabilities. No text is generated.
"""

import io
from typing import Any

from models import BaseModel, ModelCard, register
from models.contracts import DecisionInput, DecisionQuestion

# Perplexity's yes/no type is "noul"; vegaml calls it "boolean".
VEGA_TYPES = {"noul": "boolean", "choice": "choice", "score": "score"}


@register(task="decision", ids=[
    ModelCard("vega-0.8b", "vegaml on Qwen3.5 0.8B: typed answers with probabilities about a text or image",
              ["image", "calibrated"]),
    ModelCard("vega-4b", "vegaml on Qwen3.5 4B: slower, more accurate typed answers", ["image", "calibrated"]),
], match=["vega-*", "*/vega-*"])
class VegaDecisionModel(BaseModel):
    """Answers choice, score and boolean questions about a text or image state.

    Other vega-* or owner/vega-* IDs are loaded as Hub repos or local paths.
    """

    # Toolkit model IDs -> the argument vegaml.load() takes.
    variants = {
        "vega-0.8b": None,  # vegaml's default checkpoint
        "vega-4b": "4b",
    }

    def load(self):
        try:
            import vegaml
        except ImportError:
            raise RuntimeError("vegaml is not installed: uv sync --extra vega --extra strands  (or: pip install vegaml[vision])") from None

        source = self.variants.get(self.model_id, self.model_id)
        self.engine = vegaml.load(source, device=self.device, mode="engine")

    @staticmethod
    def _open_image(data: bytes):
        from PIL import Image

        try:
            image = Image.open(io.BytesIO(data))
            if image.format not in ("PNG", "JPEG", "WEBP"):
                raise ValueError(f"unsupported format {image.format}")
            return image.convert("RGB")
        except Exception as e:
            raise ValueError(f"Image could not be decoded: {e}") from e

    def predict(self, request: DecisionInput) -> dict[str, Any]:
        """vegaml's answers to the request's questions, in Perplexity's shape"""
        questions = {
            name: {"type": VEGA_TYPES[q.type], "instructions": q.instructions or "", "criteria": q.criteria}
            for name, q in request.questions.items()
        }
        if request.image is not None:
            # The image path loads the backbone's vision tower on first use.
            out = self.engine.decide_image(self._open_image(request.image), questions)
        else:
            out = self.engine.decide(request.state, questions)
        answers = {name: perplexity_answer(q, out["answers"][name]) for name, q in request.questions.items()}
        return {"answers": answers, "n_tokens": out["n_tokens"]}


def perplexity_answer(question: DecisionQuestion, answer: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"type": question.type}
    if question.type == "noul":
        out["noul"] = answer["boolean"]
    elif question.type == "choice":
        out["choice"] = answer["choice"]
        out["confidence"] = answer["confidence"]
        out["probabilities"] = answer["probs"]
    else:
        out["score"] = answer["expected_score"]
        out["confidence"] = answer["confidence"]
        out["legend"] = {str(i): level for i, level in enumerate(question.criteria or [])}
        out["probabilities"] = answer["probs"]
    # vegaml's own: whether the engine stands behind the answer, the conformal answer set, and whether the input
    # looked out of distribution.
    for key in ("abstain", "prediction_set", "unbound"):
        if key in answer:
            out[key] = answer[key]
    return out
