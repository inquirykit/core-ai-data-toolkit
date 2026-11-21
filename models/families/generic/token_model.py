"""
Generic token classifier: serves any Hub ID for token-classification that no
other model file claims, with Transformers' AutoModelForTokenClassification,
so a named-entity or personal-data model is a matter of its ID. Its tags may be
BIO ("B-PER", "I-PER"), BIOES or BILOU, or plain ("PER").

A word takes its first token's tag; words in a row that continue one entity
(of one type, not started again by a B- tag) are one entity, located in the
text in characters. A text longer than the model reads at once goes in
overlapping windows, and each token keeps the tag of the window where it sits
furthest from an edge, so no entity loses its context at a cut. The IDs below
are only what /models/list suggests.
"""

from dataclasses import dataclass
from typing import Any

from models import BaseModel, ModelCard, register
from models.base import fit_max_length, length_batches
from models.contracts import Entity, TokenClassificationInput, TokenClassificationOutput

# Where a tag's position comes from: BIO, BIOES and BILOU.
STARTS, ENDS = {"B", "S", "U"}, {"E", "S", "L", "U"}
POSITIONS = {"B", "I", "E", "S", "L", "U"}


def split_tag(tag: str) -> tuple[str, str]:
    """A tag's position and type: "B-PER" is ("B", "PER"), "O" is ("O", ""), a plain "PER" is ("I", "PER")."""
    if tag.upper() == "O":
        return "O", ""
    for sep in ("-", "_"):
        head, found, kind = tag.partition(sep)
        if found and kind and head.upper() in POSITIONS:
            return head.upper(), kind
    return "I", tag


@dataclass
class Word:
    """A word of the text: where it is, in characters, and its first token's tag and probability."""

    start: int
    end: int
    tag: str
    score: float


def entities(text: str, words: list[Word]) -> list[Entity]:
    """``words`` (in the text's order) gathered into entities. A tagged word continues the entity before it when it
    is of the same type, that entity is still open, and its tag does not start one (B-, S-, U-); an E-, S-, L- or U-
    tag closes it. An entity's score is its words' mean."""
    found: list[tuple[str, int, int, list[float]]] = []
    open_ = False
    for word in words:
        position, kind = split_tag(word.tag)
        if position == "O":
            open_ = False
            continue
        if open_ and found[-1][0] == kind and position not in STARTS:
            label, start, _, scores = found[-1]
            found[-1] = (label, start, word.end, [*scores, word.score])
        else:
            found.append((kind, word.start, word.end, [word.score]))
        open_ = position not in ENDS
    out = []
    for label, start, end, scores in found:
        # Some tokenizers count the space before a word as part of it.
        while start < end and text[start].isspace():
            start += 1
        out.append(Entity(label=label, text=text[start:end], start=start, end=end, score=sum(scores) / len(scores)))
    return out


def words_of(tokens: list[tuple[int, int, int, str, float, int]]) -> list[Word]:
    """The words, from each token's (start, end, word, tag, probability, distance from its window's edge): a token
    seen in two windows keeps the reading furthest from an edge; a word spans its tokens and takes its first's tag."""
    best: dict[int, tuple[int, int, int, str, float, int]] = {}
    for token in tokens:
        if token[0] not in best or token[5] > best[token[0]][5]:
            best[token[0]] = token
    words: dict[int, Word] = {}
    for start, end, word, tag, score, _ in sorted(best.values()):
        if word in words:
            words[word].end = max(words[word].end, end)
        else:
            words[word] = Word(start, end, tag, score)
    return sorted(words.values(), key=lambda w: w.start)


@register(task="token-classification", fallback=True, ids=[
    ModelCard("dslim/distilbert-NER", "DistilBERT NER (66M, Apache-2.0): people, organizations, places and other "
              "names in English; the quickest here", ["english", "fast"]),
    ModelCard("dslim/bert-base-NER", "BERT base NER (108M, MIT): people, organizations, places and other names in "
              "English", ["english"]),
    ModelCard("Davlan/xlm-roberta-base-ner-hrl", "XLM-RoBERTa base NER (277M, AFL-3.0): people, organizations, places "
              "and dates in 10 languages", ["multilingual"]),
])
class TokenModel(BaseModel):
    """Any Transformers token classifier with a fast tokenizer"""

    # Texts the Batcher gathers into one predict_batch() (models/batching.py), from however many requests; inside it,
    # texts per pass, and characters per pass once padded.
    batch_size = 32
    pass_size = 32
    batch_chars = 64_000

    def load(self):
        from transformers import AutoModelForTokenClassification, AutoTokenizer

        self.tokenizer = AutoTokenizer.from_pretrained(self.model_id, trust_remote_code=False)
        if not self.tokenizer.is_fast:
            raise ValueError(f"{self.model_id} has no fast tokenizer, which says where each token is in the text")
        if self.tokenizer.pad_token is None:
            raise ValueError(f"{self.model_id}'s tokenizer has no padding token, which its windows need")
        self.model = self.load_pretrained(AutoModelForTokenClassification)
        fit_max_length(self.tokenizer, self.model)
        self.tags = self.model.config.id2label

    def predict(self, request: TokenClassificationInput) -> TokenClassificationOutput:
        return self.predict_batch([request])[0]

    def predict_batch(self, requests: list[TokenClassificationInput]) -> list[TokenClassificationOutput]:
        """Every request's entities, texts of similar lengths sharing forward passes."""
        import torch

        texts = [r.text for r in requests]
        results: list[Any] = [None] * len(texts)
        with torch.no_grad():
            for batch in length_batches([len(t) for t in texts], self.pass_size, self.batch_chars):
                for i, tokens in zip(batch, self._tag([texts[i] for i in batch])):
                    results[i] = TokenClassificationOutput(entities=entities(texts[i], words_of(tokens)))
        return results

    def _tag(self, texts: list[str]) -> list[list[tuple[int, int, int, str, float, int]]]:
        """Each text's tagged tokens, as words_of takes them, from one forward pass over the texts' windows."""
        import torch

        window = self.tokenizer.model_max_length
        enc = self.tokenizer(texts, truncation=True, max_length=window, stride=min(128, window // 4), padding=True,
                             return_overflowing_tokens=True, return_offsets_mapping=True, return_tensors="pt")
        owners = enc.pop("overflow_to_sample_mapping").tolist()
        offsets = enc.pop("offset_mapping").tolist()
        probs = torch.softmax(self.model(**enc.to(self.model.device)).logits.float(), dim=-1)
        best, ids = probs.max(dim=-1)
        best, ids = best.tolist(), ids.tolist()
        out: list[list[tuple[int, int, int, str, float, int]]] = [[] for _ in texts]
        for w, owner in enumerate(owners):
            word_ids = enc.word_ids(w)
            real = [j for j, word in enumerate(word_ids) if word is not None and offsets[w][j][1] > offsets[w][j][0]]
            if not real:
                continue
            first, last = real[0], real[-1]
            for j in real:
                start, end = offsets[w][j]
                out[owner].append((start, end, word_ids[j], self.tags[ids[w][j]], best[w][j], min(j - first, last - j)))
        return out
