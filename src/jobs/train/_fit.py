"""
What the trainers share (a file starting with _ is no job): fine-tuning with Hugging Face's Trainer, scored on
the held-out rows each epoch, the best epoch kept and saved with its tokenizer.
"""

import shutil
import time
from typing import Any

from jobs import JobContext

MODEL_DIR = "model"


def fit(ctx: JobContext, p: Any, model: Any, tokenizer: Any, train: Any, held: Any, collator: Any,
        compute_metrics: Any, best_by: str, figures: dict[str, str]) -> tuple[list[dict[str, Any]], float]:
    """Train ``model`` on ``train`` as ``p`` says (epochs, learning rate, batch size, seed), scoring ``held`` (a
    dataset, or None) each epoch and keeping the epoch best by ``best_by``, then save it and ``tokenizer`` to the
    job's MODEL_DIR. Each epoch's row (its loss, and the held-out figures ``figures`` names, the Trainer's name to
    the row's) and the seconds the training took."""
    from transformers import Trainer, TrainerCallback, TrainingArguments

    class Progress(TrainerCallback):
        def on_step_end(self, args, state, control, **kwargs):
            if state.max_steps:
                ctx.progress(0.05 + 0.9 * state.global_step / state.max_steps, f"epoch {state.epoch or 0:.1f} of {p.epochs}")

    checkpoints = ctx.path("checkpoints")
    every_epoch = "epoch" if held is not None else "no"
    args = TrainingArguments(
        output_dir=str(checkpoints), num_train_epochs=p.epochs, learning_rate=p.learning_rate,
        per_device_train_batch_size=p.batch_size, per_device_eval_batch_size=p.batch_size,
        eval_strategy=every_epoch, save_strategy=every_epoch, logging_strategy="epoch",
        load_best_model_at_end=held is not None, metric_for_best_model=best_by, save_total_limit=1,
        seed=p.seed, report_to="none", disable_tqdm=True, dataloader_num_workers=0,
        use_cpu=ctx.device == "cpu",
    )
    trainer = Trainer(model=model, args=args, train_dataset=train, eval_dataset=held, data_collator=collator,
                      compute_metrics=compute_metrics, callbacks=[Progress()])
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
        for key, name in figures.items():
            if f"eval_{key}" in entry:
                row[name] = entry[f"eval_{key}"]
    return list(epochs.values()), fit_seconds
