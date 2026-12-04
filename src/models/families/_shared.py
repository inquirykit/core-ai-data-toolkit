"""
What the model files of several families share, for models run with transformers: batches by length within a token
budget, features moved to a device and their token counts, generation that streams its text and stops at given
strings, a generated sequence as GeneratedText, the longest input a tokenizer takes, and extractive question
answering. Not a model file: its name starts with _, so discovery passes over it.
"""

from typing import Any
from collections.abc import Callable

from models.contracts import GeneratedText


def answer_questions(
    model: Any, tokenizer: Any, pairs: list[tuple[str, str]], max_length: int = 512
) -> list[dict[str, Any]]:
    """Extractive QA with a *ForQuestionAnswering model: every (question, context) pair in one forward pass.

    Runs the model directly rather than through ``pipeline("question-answering")``,
    which newer transformers releases no longer ship. Several pairs are padded
    to the longest; padding is masked out, so each pair gets the answer it
    would get alone.
    """
    import torch

    inputs = tokenizer(
        [question for question, _ in pairs],
        [context for _, context in pairs],
        max_length=max_length,
        truncation=True,
        padding=len(pairs) > 1,
        return_tensors="pt",
    ).to(model.device)

    with torch.no_grad():
        outputs = model(**inputs)
        start_scores = outputs.start_logits.float()
        end_scores = outputs.end_logits.float()
        mask = inputs.get("attention_mask")
        if mask is not None:
            start_scores = start_scores.masked_fill(mask == 0, float("-inf"))
            end_scores = end_scores.masked_fill(mask == 0, float("-inf"))
        start_probs = torch.softmax(start_scores, dim=1)
        end_probs = torch.softmax(end_scores, dim=1)

    answers = []
    for row in range(len(pairs)):
        start_idx = int(torch.argmax(start_scores[row]))
        end_idx = max(start_idx, int(torch.argmax(end_scores[row])))
        answer_tokens = inputs["input_ids"][row][start_idx:end_idx + 1]
        answers.append({
            "answer": tokenizer.decode(answer_tokens, skip_special_tokens=True),
            "confidence": (float(start_probs[row, start_idx]) + float(end_probs[row, end_idx])) / 2,
            "start_position": start_idx,
            "end_position": end_idx,
        })
    return answers


def length_batches(lengths: list[int], size: int, budget: int) -> list[list[int]]:
    """Indices into ``lengths`` grouped into forward passes: similar lengths together, shortest first.

    A pass holds at most ``size`` items, and at most ``budget`` once every item
    is padded to the pass's longest, so one long text neither pads a pass of
    short ones nor makes a huge one; an item over the budget goes alone.
    """
    batches: list[list[int]] = []
    for i in sorted(range(len(lengths)), key=lambda i: lengths[i]):
        batch = batches[-1] if batches else None
        # Sorted, so lengths[i] is the longest in the pass once added.
        if batch and len(batch) < size and (len(batch) + 1) * lengths[i] <= budget:
            batch.append(i)
        else:
            batches.append([i])
    return batches


def token_counts(features: dict[str, Any], n: int) -> list[int]:
    """Each of ``n`` inputs' tokens once truncated, from the attention mask of sentence-transformers' preprocess();
    0 each for a model without one (static embeddings)."""
    mask = features.get("attention_mask")
    return [int(c) for c in mask.sum(1).tolist()] if mask is not None else [0] * n


def to_device(features: dict[str, Any], device: Any) -> dict[str, Any]:
    """sentence-transformers' preprocess() output with its tensors moved to ``device``, as its batch_to_device() does.
    Written here so that predicting never imports sentence-transformers, which takes seconds: a model's load() has
    imported it already, but a test's stand-in for the model has not."""
    import torch

    return {key: value.to(device) if isinstance(value, torch.Tensor) else value for key, value in features.items()}


def text_streaming(tokenizer: Any, on_text: Callable[[str], Any] | None) -> dict[str, Any]:
    """generate() arguments that hand ``on_text`` each new piece of text as it is
    produced, and stop generating once it returns False. Empty without ``on_text``.

    ``on_text`` is called from the worker thread running generate().
    """
    if on_text is None:
        return {}
    import torch
    from transformers import StoppingCriteria, StoppingCriteriaList, TextStreamer

    class Streamer(TextStreamer):
        keep_going = True

        def on_finalized_text(self, text: str, stream_end: bool = False) -> None:
            if text and self.keep_going:
                self.keep_going = on_text(text) is not False

    class StopWhenAsked(StoppingCriteria):
        def __call__(self, input_ids, scores, **kwargs):
            return torch.full((input_ids.shape[0],), not streamer.keep_going, dtype=torch.bool, device=input_ids.device)

    streamer = Streamer(tokenizer, skip_prompt=True, skip_special_tokens=True)
    return {"streamer": streamer, "stopping_criteria": StoppingCriteriaList([StopWhenAsked()])}


def with_stop_strings(generate_kwargs: dict[str, Any], tokenizer: Any, stop: list[str] | None) -> dict[str, Any]:
    """``generate_kwargs`` (text_streaming()'s, say) plus a criterion that stops at any of ``stop``.

    The text may still end with the stop string itself; the route cuts it.
    Without ``stop`` the arguments are returned unchanged.
    """
    if not stop:
        return generate_kwargs
    from transformers import StoppingCriteriaList
    from transformers.generation import StopStringCriteria

    criteria = generate_kwargs.get("stopping_criteria")
    if criteria is None:
        criteria = generate_kwargs["stopping_criteria"] = StoppingCriteriaList()
    criteria.append(StopStringCriteria(tokenizer, list(stop)))
    return generate_kwargs


def fit_max_length(tokenizer: Any, model: Any) -> None:
    """Cap the tokenizer's length at the model's position embeddings: tokenizers sometimes report a larger
    (or sentinel) limit, and truncation relies on it."""
    positions = getattr(model.config, "max_position_embeddings", None)
    if positions:
        tokenizer.model_max_length = min(tokenizer.model_max_length, positions)


def generated_text(decoder: Any, sequence: Any, prompt_length: int) -> GeneratedText:
    """The text generate() added after the prompt, decoded by ``decoder`` (a tokenizer or processor), with counts."""
    new_tokens = sequence[prompt_length:]
    return GeneratedText(
        text=decoder.decode(new_tokens, skip_special_tokens=True).strip(),
        prompt_tokens=int(prompt_length),
        completion_tokens=int(new_tokens.shape[0]),
    )
