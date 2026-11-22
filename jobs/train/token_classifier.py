"""
Fine-tune a small encoder (BERT-style) to find entities in texts, with Hugging Face's Trainer.

The rows are a JSON Lines (or JSON) file of a text and its entities each, as
token-classification answers them: ``{"text": "Ada lives in Paris", "entities":
[{"label": "PER", "start": 0, "end": 3}, {"label": "LOC", "start": 13, "end": 18}]}``,
start and end in characters. An eval dataset's labeled examples are one, which
POST /admin/datasets/{id}/training-file?task=token-classification writes to
DATA_DIR/datasets. Each entity's first token is tagged B-<label> and its others
I-<label>, every other token O; a text past max_length tokens is cut. A share
of the rows is held out: the model is scored on them after every epoch (the
micro F1 over their entities, an entity right when its label and tokens are)
and the best epoch is kept (by its held-out loss when those texts hold no
entity, where F1 says nothing).

The model is saved to model/ and served afterwards as model ID
"trained:<job id>" for token-classification (models/families/trained/), by the
generic token classifier, in the service's own process.
"""

import json
import random
import shutil
import time
from collections import Counter
from typing import Any

from pydantic import Field

from jobs import DataFile, Job, JobContext, JobParams, JobResult, register_job

# What models/families/trained/ serves: the model ID (in the result, which models/trained.py reads), its task and its
# folder. That family has its own copy, as neither side imports the other: tests/test_trained_models.py ties them.
MODEL_ID_PREFIX = "trained:"
MODEL_DIR = "model"
TASK = "token-classification"

Span = tuple[str, int, int]  # label, start, end


class TaggerParams(JobParams):
    train_file: DataFile
    text_column: str = Field("text", min_length=1, max_length=256, description="The field holding the text")
    entities_column: str = Field("entities", min_length=1, max_length=256,
                                 description="The field holding its entities: label, start and end, in characters")
    base_model: str = Field(
        "answerdotai/ModernBERT-base", min_length=1, max_length=256,
        description="The encoder to start from, a Hub ID with a fast tokenizer: jhu-clsp/mmBERT-small for many "
                    "languages, distilbert-base-cased for speed, or a NER model such as dslim/distilbert-NER",
    )
    epochs: int = Field(5, ge=1, le=50)
    learning_rate: float = Field(5e-5, gt=0, le=0.01)
    batch_size: int = Field(16, ge=1, le=256)
    max_length: int = Field(256, ge=16, le=8192, description="Tokens of a text it reads; the rest is cut")
    validation_share: float = Field(0.15, ge=0.0, le=0.5, description="Of the texts, held out to score each epoch")
    seed: int = Field(0, ge=0)


class EpochScores(JobResult):
    epoch: float
    loss: float | None = None
    held_loss: float | None = Field(None, description="The held-out texts' loss")
    precision: float | None = None
    recall: float | None = None
    f1: float | None = None


class TaggerResult(JobResult):
    model_id: str = Field(..., description="Serve the model with POST /inference under this model ID")
    task: str = Field(..., description="... and this task")
    base_model: str
    labels: dict[str, int] = Field(..., description="Each label and how many entities it had")
    train_rows: int
    validation_rows: int
    precision: float | None = Field(None, description="Of the entities it found in the held-out texts, the share "
                                                       "right, at the best epoch")
    recall: float | None = Field(None, description="Of the held-out texts' entities, the share it found")
    f1: float | None = Field(None, description="Their harmonic mean (micro F1)")
    epochs: list[EpochScores] = Field(default_factory=list, description="Each epoch's training loss and held-out scores")
    fit_seconds: float


def read_rows(path: str, text_column: str, entities_column: str) -> list[tuple[str, list[Span]]]:
    """Each row's text and its entities (a list, or one as JSON text), sorted, those that do not fit the text or
    overlap one before them left out; rows without a text are skipped (a text without entities is kept: it teaches
    what is none)."""
    from core.csvfiles import records

    rows = []
    for record in records(path):
        text, entities = (record.get(text_column), record.get(entities_column)) if isinstance(record, dict) else (None, None)
        if not isinstance(text, str) or not text.strip():
            continue
        if isinstance(entities, str):
            try:
                entities = json.loads(entities)
            except ValueError:
                entities = None
        # Those with whole-number offsets, sorted: one without is left out before it could not be sorted.
        given = [e for e in (entities if isinstance(entities, list) else [])
                 if isinstance(e, dict) and type(e.get("start")) is int and type(e.get("end")) is int]
        spans: list[Span] = []
        for e in sorted(given, key=lambda e: (e["start"], e["end"])):
            label, start, end = e.get("label"), e["start"], e["end"]
            if (isinstance(label, str) and label.strip() and 0 <= start < end <= len(text)
                    and (not spans or start >= spans[-1][2])):
                spans.append((label.strip(), start, end))
        rows.append((text, spans))
    return rows


def token_tags(text: str, offsets: list[tuple[int, int]], spans: list[Span]) -> list[str | None]:
    """Each token's tag, from where it is in the text: B-<label> for the first token of an entity, I-<label> for its
    others, O for one outside every entity, None for the tokenizer's own tokens (no characters), which training leaves
    out. A token's leading spaces are not its, as the served model reads it."""
    tags: list[str | None] = []
    for start, end in offsets:
        while start < end and text[start].isspace():
            start += 1
        if start >= end:
            tags.append(None)
            continue
        span = next((s for s in spans if start < s[2] and end > s[1]), None)
        tags.append("O" if span is None else f"{'B' if start <= span[1] else 'I'}-{span[0]}")
    return tags


def tagged_spans(tags: list[str]) -> set[tuple[str, int, int]]:
    """The entities a row's tags mark, as (label, first token, last token): a B- starts one, an I- of the same label
    continues the one open before it, and an I- after anything else starts one (as the served model reads tags)."""
    spans: list[list[Any]] = []
    for i, tag in enumerate(tags):
        if tag == "O":
            continue
        position, label = tag.split("-", 1)
        if position == "I" and spans and spans[-1][0] == label and spans[-1][2] == i - 1:
            spans[-1][2] = i
        else:
            spans.append([label, i, i])
    return {(label, first, last) for label, first, last in spans}


def ranked_by(held_labels: list[list[int]], outside: int) -> str:
    """What the best epoch is picked by: its held-out F1, or its held-out loss ("loss") when the held-out texts, as cut
    to max_length, hold no entity (every tag ``outside`` or left out, -100), where F1 is 0 at every epoch and the
    first would be kept."""
    return "f1" if any(t not in (-100, outside) for row in held_labels for t in row) else "loss"


def scores(predicted: list[list[str]], actual: list[list[str]]) -> dict[str, float]:
    """Micro precision, recall and F1 over the entities of rows of tags."""
    hits = found = wanted = 0
    for p, a in zip(predicted, actual):
        said, true = tagged_spans(p), tagged_spans(a)
        hits, found, wanted = hits + len(said & true), found + len(said), wanted + len(true)
    precision, recall = (hits / found if found else 0.0), (hits / wanted if wanted else 0.0)
    return {"precision": precision, "recall": recall,
            "f1": 2 * precision * recall / (precision + recall) if precision + recall else 0.0}


@register_job("token-classifier")
class TrainTokenClassifier(Job):
    """Fine-tune a small encoder to find entities in texts, from labeled examples; served as trained:<job id>"""

    Params = TaggerParams
    Result = TaggerResult

    def run(self, ctx: JobContext, p: TaggerParams) -> TaggerResult:
        import torch
        from transformers import (AutoModelForTokenClassification, AutoTokenizer, DataCollatorForTokenClassification,
                                  Trainer, TrainerCallback, TrainingArguments, set_seed)

        ctx.progress(0.0, "reading the examples")
        rows = read_rows(p.train_file, p.text_column, p.entities_column)
        counts = Counter(label for _, spans in rows for label, _, _ in spans)
        if not counts:
            raise ValueError(f"Training needs texts with entities; the file has {len(rows)} texts and no entities "
                             f"(fields {p.text_column!r} and {p.entities_column!r})")
        tags = ["O", *(f"{position}-{label}" for label in sorted(counts) for position in "BI")]
        index = {tag: i for i, tag in enumerate(tags)}
        random.Random(p.seed).shuffle(rows)
        n = int(len(rows) * p.validation_share)
        held, train = rows[:n], rows[n:]
        set_seed(p.seed)

        ctx.progress(0.02, f"loading {p.base_model}")
        tokenizer = AutoTokenizer.from_pretrained(p.base_model)
        if not tokenizer.is_fast:
            raise ValueError(f"{p.base_model} has no fast tokenizer, which says where each token is in the text")
        # A NER model to start from has tags of its own: its head is made anew for these.
        model = AutoModelForTokenClassification.from_pretrained(
            p.base_model, num_labels=len(tags), id2label=dict(enumerate(tags)), label2id=index,
            ignore_mismatched_sizes=True)

        class Rows(torch.utils.data.Dataset):
            def __init__(self, part: list[tuple[str, list[Span]]]):
                self.encodings = tokenizer([text for text, _ in part], truncation=True, max_length=p.max_length,
                                           return_offsets_mapping=True)
                offsets = self.encodings.pop("offset_mapping")
                self.labels = [[-100 if tag is None else index[tag] for tag in token_tags(text, row, spans)]
                               for (text, spans), row in zip(part, offsets)]

            def __len__(self) -> int:
                return len(self.labels)

            def __getitem__(self, i: int) -> dict[str, Any]:
                return {**{k: v[i] for k, v in self.encodings.items()}, "labels": self.labels[i]}

        def compute_metrics(prediction: Any) -> dict[str, float]:
            predicted, actual = [], []
            for row, truth in zip(prediction.predictions.argmax(-1).tolist(), prediction.label_ids.tolist()):
                kept = [(tags[guess], tags[t]) for guess, t in zip(row, truth) if t != -100]
                predicted.append([guess for guess, _ in kept])
                actual.append([t for _, t in kept])
            return scores(predicted, actual)

        class Progress(TrainerCallback):
            def on_step_end(self, args, state, control, **kwargs):
                if state.max_steps:
                    ctx.progress(0.05 + 0.9 * state.global_step / state.max_steps, f"epoch {state.epoch or 0:.1f} of {p.epochs}")

        checkpoints = ctx.path("checkpoints")
        every_epoch = "epoch" if held else "no"
        held_rows = Rows(held) if held else None
        best_by = ranked_by(held_rows.labels if held_rows else [], index["O"])
        args = TrainingArguments(
            output_dir=str(checkpoints), num_train_epochs=p.epochs, learning_rate=p.learning_rate,
            per_device_train_batch_size=p.batch_size, per_device_eval_batch_size=p.batch_size,
            eval_strategy=every_epoch, save_strategy=every_epoch, logging_strategy="epoch",
            load_best_model_at_end=bool(held), metric_for_best_model=best_by, save_total_limit=1,
            seed=p.seed, report_to="none", disable_tqdm=True, dataloader_num_workers=0,
            use_cpu=ctx.device == "cpu",
        )
        trainer = Trainer(model=model, args=args, train_dataset=Rows(train), eval_dataset=held_rows,
                          data_collator=DataCollatorForTokenClassification(tokenizer), compute_metrics=compute_metrics,
                          callbacks=[Progress()])
        started = time.monotonic()
        trainer.train()
        fit_seconds = time.monotonic() - started

        ctx.progress(0.96, "saving")
        trainer.save_model(str(ctx.path(MODEL_DIR)))
        tokenizer.save_pretrained(str(ctx.path(MODEL_DIR)))
        shutil.rmtree(checkpoints, ignore_errors=True)
        epochs: dict[float, dict[str, Any]] = {}
        for entry in trainer.state.log_history:
            if "epoch" not in entry:
                continue
            row = epochs.setdefault(round(entry["epoch"], 2), {"epoch": round(entry["epoch"], 2)})
            if "loss" in entry:
                row["loss"] = entry["loss"]
            for key in ("precision", "recall", "f1", "loss"):
                if f"eval_{key}" in entry:
                    row["held_loss" if key == "loss" else key] = entry[f"eval_{key}"]
        # The epoch kept: the first with the best F1 (or the lowest held-out loss), as the Trainer chose it.
        scored = [row for row in epochs.values() if row.get("f1" if best_by == "f1" else "held_loss") is not None]
        best = (max(scored, key=lambda row: row["f1"]) if best_by == "f1" else
                min(scored, key=lambda row: row["held_loss"])) if scored else {}
        return TaggerResult(
            model_id=f"{MODEL_ID_PREFIX}{ctx.id}", task=TASK, base_model=p.base_model, labels=dict(sorted(counts.items())),
            train_rows=len(train), validation_rows=len(held), precision=best.get("precision"), recall=best.get("recall"),
            f1=best.get("f1"), epochs=[EpochScores(**row) for row in epochs.values()], fit_seconds=round(fit_seconds, 1),
        )
