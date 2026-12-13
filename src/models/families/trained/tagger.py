"""
Token classifiers the token-classifier job trained (jobs/train/token_classifier.py),
served as model ID "trained:<job id>" for token-classification, as the text
classifiers beside them are for text-classification (classifier.py).

Such a model is an ordinary Transformers token classifier, tagged B-/I-, in
the job's model/ folder, so it is the generic token classifier (TokenModel),
loading from that folder: windows, words and entities as for a Hub NER model.
Deleting the job (DELETE /jobs/{id}) deletes the model.
"""

from models import register

from ..generic.token_model import TokenModel
from .classifier import MODEL_DIR, MODEL_ID_PREFIX, Trained

__all__ = ["MODEL_DIR", "MODEL_ID_PREFIX", "TASK", "TrainedTagger"]

TASK = "token-classification"


@register(task=TASK, match=f"{MODEL_ID_PREFIX}*")
class TrainedTagger(Trained, TokenModel):
    """A token classifier fine-tuned by a job here."""

    TRAINED_TASK = TASK
