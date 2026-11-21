"""
Token classifiers the token-classifier job trained (jobs/train/token_classifier.py),
served as model ID "trained:<job id>" for token-classification, as the text
classifiers beside them are for text-classification (classifier.py).

Such a model is an ordinary Transformers token classifier, tagged B-/I-, in
the job's model/ folder, so it is the generic token classifier (TokenModel),
loading from that folder: windows, words and entities as for a Hub NER model.
Deleting the job (DELETE /jobs/{id}) deletes the model.
"""

from models import ModelCard, register, trained

from ..generic.token_model import TokenModel
from .classifier import MODEL_DIR, MODEL_ID_PREFIX, model_dir

__all__ = ["MODEL_DIR", "MODEL_ID_PREFIX", "TASK", "TrainedTagger"]

TASK = "token-classification"


@register(task=TASK, match=f"{MODEL_ID_PREFIX}*")
class TrainedTagger(TokenModel):
    """A token classifier fine-tuned by a job here, loaded from the job's folder."""

    @classmethod
    def listed(cls, task: str) -> list[ModelCard]:
        return [ModelCard(t.model_id, t.name) for t in trained.listed(MODEL_ID_PREFIX, task)]

    @classmethod
    def weights_source(cls, model_id: str) -> str | None:
        path = model_dir(model_id, TASK)
        return str(path) if path else None

    @classmethod
    def operator_chose(cls, model_id: str) -> bool:
        return model_dir(model_id, TASK) is not None  # a job here trained it, and only an admin starts jobs
