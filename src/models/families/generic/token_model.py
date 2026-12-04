"""
Generic token classifier: serves any Hub ID for token-classification that no
other model file claims, with Transformers' AutoModelForTokenClassification,
so a named-entity or personal-data model is a matter of its ID. Its tags may be
BIO ("B-PER", "I-PER"), BIOES or BILOU, or plain ("PER").

A word takes its first token's tag. Tokens are pieces of one word when the
tokenizer says so and they touch with a letter or digit on both sides, so
punctuation a tokenizer glues to a word ('"John', 'Paulo.') is a word of its
own; in scripts written without spaces (Chinese, Japanese, Thai) each token
stands alone. Words in a row that continue one entity (of one type, not started
again by a B- tag) are one entity, located in the text in characters.

A text is read in overlapping windows of at most WINDOW tokens: NER models are
trained on sentences and read worse deep into a long window (DistilBERT NER
missed names past about 400 tokens). Each token keeps the tag of the window
where it sits furthest from an edge, so no entity loses its context at a cut,
and the windows go through the model pass_size at a time, however long the texts.
The IDs below are only what /models/list suggests.
"""

from dataclasses import dataclass
from typing import Any

from models import BaseModel, ModelCard, register
from models.families._shared import fit_max_length, length_batches
from models.contracts import Entity, TokenClassificationInput, TokenClassificationOutput

# Where a tag's position comes from: BIO, BIOES and BILOU.
STARTS, ENDS = {"B", "S", "U"}, {"E", "S", "L", "U"}
POSITIONS = {"B", "I", "E", "S", "L", "U"}
WINDOW = 256

Token = tuple[int, int, int | None, str, float, int]  # start, end, word, tag, probability, distance from an edge


def split_tag(tag: str, positional: bool = True) -> tuple[str, str]:
    """A tag's position and type: "B-PER" is ("B", "PER"), "O" is ("O", ""). A plain tag, or any tag of a model
    whose tags have no B-/I- scheme (``positional`` false, so "E-MAIL" stays a type), is ("I", tag)."""
    if tag.upper() == "O":
        return "O", ""
    head, found, kind = tag.partition("-")
    if positional and found and kind and head.upper() in POSITIONS:
        return head.upper(), kind
    return "I", tag


def positional(tags: list[str]) -> bool:
    """Whether a model's tags follow a B-/I- scheme."""
    return any(t[:2].upper() in ("B-", "I-") for t in tags)


@dataclass
class Word:
    """A word of the text: where it is, in characters, and its first token's tag and probability."""

    start: int
    end: int
    tag: str
    score: float


def entities(text: str, words: list[Word], positions: bool = True) -> list[Entity]:
    """``words`` (in the text's order) gathered into entities. A tagged word continues the entity before it when it
    is of the same type, that entity is still open, and its tag does not start one (B-, S-, U-); an E-, S-, L- or U-
    tag closes it. An entity's score is its words' mean."""
    found: list[tuple[str, int, int, list[float]]] = []
    open_ = False
    for word in words:
        position, kind = split_tag(word.tag, positions)
        if position == "O":
            open_ = False
            continue
        if open_ and found[-1][0] == kind and position not in STARTS:
            label, start, _, scores = found[-1]
            found[-1] = (label, start, word.end, [*scores, word.score])
        else:
            found.append((kind, word.start, word.end, [word.score]))
        open_ = position not in ENDS
    return [Entity(label=label, text=text[start:end], start=start, end=end, score=sum(scores) / len(scores))
            for label, start, end, scores in found]


def _spaceless(c: str) -> bool:
    """A character of a script written without spaces between words: CJK and kana, Thai, Lao, Myanmar, Khmer."""
    o = ord(c)
    return (0x2E80 <= o <= 0x9FFF or 0xF900 <= o <= 0xFAFF or 0x0E00 <= o <= 0x0EFF or 0x1000 <= o <= 0x109F
            or 0x1780 <= o <= 0x17FF)


def _joins(text: str, at: int) -> bool:
    """Whether the characters either side of ``at`` belong to one word: letters or digits, of a spaced script."""
    a, b = text[at - 1], text[at]
    return a.isalnum() and b.isalnum() and not (_spaceless(a) or _spaceless(b))


def words_of(text: str, tokens: list[Token]) -> list[Word]:
    """The words, from the tokens: a token seen in two windows keeps the reading furthest from an edge; a token's
    leading spaces are not its; a token is a piece of the word before it when the tokenizer gives them one word and
    they touch where ``_joins`` says they may (or overlap)."""
    best: dict[int, Token] = {}
    for start, end, word, tag, score, central in tokens:
        while start < end and text[start].isspace():
            start += 1
        if start < end and (start not in best or central > best[start][5]):
            best[start] = (start, end, word, tag, score, central)
    words: list[Word] = []
    last_word = None
    for start, end, word, tag, score, _ in sorted(best.values()):
        if words and word == last_word and (start < words[-1].end or (start == words[-1].end and _joins(text, start))):
            words[-1].end = max(words[-1].end, end)
        else:
            words.append(Word(start, end, tag, score))
        last_word = word
    return words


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
    # texts tokenized together (and characters of them once padded), and windows in one forward pass.
    batch_size = 32
    pass_size = 32
    batch_chars = 64_000

    def load(self):
        from transformers import AutoModelForTokenClassification, AutoTokenizer

        source = self.weights_source(self.model_id)
        if source is None:
            raise ValueError(f"No weights here for {self.model_id}")
        self.tokenizer = AutoTokenizer.from_pretrained(source, trust_remote_code=False)
        if not self.tokenizer.is_fast:
            raise ValueError(f"{self.model_id} has no fast tokenizer, which says where each token is in the text")
        if self.tokenizer.pad_token is None:
            raise ValueError(f"{self.model_id}'s tokenizer has no padding token, which its windows need")
        self.model = self.load_pretrained(AutoModelForTokenClassification)
        fit_max_length(self.tokenizer, self.model)
        self.tags = self.model.config.id2label
        self.positions = positional(list(self.tags.values()))

    def predict(self, request: TokenClassificationInput) -> TokenClassificationOutput:
        return self.predict_batch([request])[0]

    def predict_batch(self, requests: list[TokenClassificationInput]) -> list[TokenClassificationOutput]:
        """Every request's entities, texts of similar lengths tokenized together."""
        import torch

        texts = [r.text for r in requests]
        results: list[Any] = [None] * len(texts)
        with torch.no_grad():
            for batch in length_batches([len(t) for t in texts], self.pass_size, self.batch_chars):
                for i, tokens in zip(batch, self._tag([texts[i] for i in batch])):
                    found = entities(texts[i], words_of(texts[i], tokens), self.positions)
                    results[i] = TokenClassificationOutput(entities=found)
        return results

    def _tag(self, texts: list[str]) -> list[list[Token]]:
        """Each text's tagged tokens, as words_of takes them: the texts' windows through the model pass_size at a
        time."""
        import torch

        window = min(self.tokenizer.model_max_length, WINDOW)
        enc = self.tokenizer(texts, truncation=True, max_length=window, stride=window // 4, padding=True,
                             return_overflowing_tokens=True, return_offsets_mapping=True, return_tensors="pt")
        owners = enc.pop("overflow_to_sample_mapping").tolist()
        offsets = enc.pop("offset_mapping").tolist()
        best: list[list[float]] = []
        ids: list[list[int]] = []
        for at in range(0, len(owners), self.pass_size):
            part = {k: v[at:at + self.pass_size].to(self.model.device) for k, v in enc.items()}
            top, which = torch.softmax(self.model(**part).logits.float(), dim=-1).max(dim=-1)
            best += top.tolist()
            ids += which.tolist()
        out: list[list[Token]] = [[] for _ in texts]
        for w, owner in enumerate(owners):
            word_ids = enc.word_ids(w)
            real = [j for j, (start, end) in enumerate(offsets[w]) if end > start and word_ids[j] is not None]
            if not real:
                continue
            first, last = real[0], real[-1]
            for j in real:
                start, end = offsets[w][j]
                out[owner].append((start, end, word_ids[j], self.tags[ids[w][j]], best[w][j],
                                   min(j - first, last - j)))
        return out
