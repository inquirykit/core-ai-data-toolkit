import json
import re
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from models import contracts
from models.families.generic.token_model import TokenModel, Word, entities, positional, split_tag, words_of
from models.families.patterns.patterns_model import PatternModel, find, iban, luhn, phone, rules_of

PII = json.loads((Path(__file__).parent.parent / "models/families/patterns/pii.json").read_text())


@pytest.mark.parametrize("tag, split", [
    ("B-PER", ("B", "PER")), ("I-PER", ("I", "PER")), ("S-EMAIL", ("S", "EMAIL")), ("E-LOC", ("E", "LOC")),
    ("O", ("O", "")), ("PER", ("I", "PER")), ("B-private_person", ("B", "private_person")),
])
def test_a_tag_splits_into_position_and_type(tag, split):
    assert split_tag(tag) == split


def test_a_model_without_a_bio_scheme_keeps_its_tags_whole():
    assert not positional(["O", "E-MAIL", "U-NAME"]) and positional(["O", "B-PER", "I-PER"])
    assert split_tag("E-MAIL", positional=False) == ("I", "E-MAIL")


def test_words_become_entities_by_their_tags():
    text = "Anna Berg met Bo Li in Oslo"
    spans = [(0, 4), (5, 9), (10, 13), (14, 16), (17, 19), (20, 22), (23, 27)]

    def found(tags):
        words = [Word(s, e, t, 0.5 + 0.1 * (i % 2)) for i, ((s, e), t) in enumerate(zip(spans, tags))]
        return [(x.label, x.text) for x in entities(text, words)]

    # BIO: a B- starts an entity, even right after one of its type.
    assert found(["B-PER", "I-PER", "O", "B-PER", "B-PER", "O", "B-LOC"]) == [
        ("PER", "Anna Berg"), ("PER", "Bo"), ("PER", "Li"), ("LOC", "Oslo")]
    # BIOES: an E- or S- closes it, so the next I- starts another.
    assert found(["B-PER", "E-PER", "O", "S-PER", "I-PER", "O", "S-LOC"]) == [
        ("PER", "Anna Berg"), ("PER", "Bo"), ("PER", "Li"), ("LOC", "Oslo")]
    # Plain tags: words in a row of one type are one entity.
    assert found(["PER", "PER", "O", "PER", "PER", "O", "LOC"]) == [("PER", "Anna Berg"), ("PER", "Bo Li"), ("LOC", "Oslo")]
    assert entities(text, [Word(0, 4, "B-PER", 0.5), Word(5, 9, "I-PER", 0.7)])[0].score == pytest.approx(0.6)


def test_a_word_takes_its_first_tokens_tag_and_a_token_its_most_central_reading():
    tokens = [
        (0, 2, 0, "B-PER", 0.9, 3), (2, 4, 0, "O", 0.6, 3),  # "Anna" as two tokens: the word is the first's
        (4, 9, 1, "O", 0.5, 0),  # " Berg" (its space is not its) at a window's edge...
        (4, 9, 1, "I-PER", 0.8, 2),  # ...and inside the next one: this reading wins
    ]
    assert words_of("Anna Berg", tokens) == [Word(0, 4, "B-PER", 0.9), Word(5, 9, "I-PER", 0.8)]


def test_punctuation_a_tokenizer_glues_to_a_word_is_a_word_of_its_own():
    # SentencePiece gives '"John' one word, its first token the quote.
    text = 'He met "John Smith" in São Paulo.'
    tokens = [(0, 2, 0, "O", 1, 5), (3, 6, 1, "O", 1, 5), (7, 8, 2, "O", 1, 5), (8, 12, 2, "B-PER", 1, 5),
              (13, 18, 3, "I-PER", 1, 5), (18, 19, 3, "O", 1, 5), (20, 22, 4, "O", 1, 5),
              (23, 24, 5, "B-LOC", 1, 5), (24, 26, 5, "O", 1, 5), (27, 32, 6, "I-LOC", 1, 5), (32, 33, 6, "O", 1, 5)]
    assert [(e.label, e.text) for e in entities(text, words_of(text, tokens))] == [("PER", "John Smith"), ("LOC", "São Paulo")]


def test_each_token_of_a_script_without_spaces_stands_alone():
    text = "我见了王伟"  # XLM-R gives the run one word
    tokens = [(i, i + 1, 0, tag, 1, 2) for i, tag in enumerate(["O", "O", "O", "B-PER", "I-PER"])]
    assert [(e.label, e.text) for e in entities(text, words_of(text, tokens))] == [("PER", "王伟")]


class Windows(dict):
    """What a fast tokenizer gives with return_overflowing_tokens: each window's word ids and offsets, and its tokens
    (one per word here) as input_ids, each word's number in ``VOCAB``."""

    VOCAB: dict[str, int] = {}

    def __init__(self, texts, max_length, stride):
        torch = pytest.importorskip("torch")
        size, step = max_length - 2, max_length - 2 - stride
        owners, ids, offsets, self.words = [], [], [], []
        for t, text in enumerate(texts):
            found = list(re.finditer(r"\S+", text))
            words = [m.span() for m in found]
            vocab = [self.VOCAB.setdefault(m.group(), len(self.VOCAB) + 1) for m in found]
            for first in range(0, max(1, len(words) - stride), step):
                window = list(range(first, min(first + size, len(words))))
                pad = size - len(window)
                owners.append(t)
                self.words.append([None, *window, None] + [None] * pad)
                ids.append([0, *(vocab[w] for w in window), 0] + [0] * pad)
                offsets.append([(0, 0), *(words[w] for w in window), (0, 0)] + [(0, 0)] * pad)
        super().__init__(overflow_to_sample_mapping=torch.tensor(owners), offset_mapping=torch.tensor(offsets),
                         input_ids=torch.tensor(ids))

    def word_ids(self, i):
        return self.words[i]

    def to(self, device):
        return self


def test_predict_batch_reads_long_texts_in_windows_and_keeps_each_tokens_central_reading():
    torch = pytest.importorskip("torch")

    class Tokenizer:
        model_max_length = 8  # 6 words a window; a stride of 2 (a quarter) makes the windows overlap by 2

        def __call__(self, texts, **options):
            return Windows(texts, options["max_length"], options["stride"])

    class Model:
        device = "cpu"

        def __call__(self, input_ids):
            # A person's name is missed at the edge of a window, as a model with half its context might.
            names = {Windows.VOCAB.get("Anna"), Windows.VOCAB.get("Bo")}
            rows = []
            for row in input_ids.tolist():
                real = [j for j, i in enumerate(row) if i]
                rows.append([[0.0, 5.0 if i in names and j not in (real[0], real[-1]) else -5.0, -5.0]
                             for j, i in enumerate(row)])
            return SimpleNamespace(logits=torch.tensor(rows))

    model = TokenModel("m", "token-classification")
    model.tokenizer, model.model, model.tags, model.positions = Tokenizer(), Model(), {0: "O", 1: "B-PER", 2: "I-PER"}, True
    parse = contracts.get("token-classification").parse_input
    long_text = "on monday we spoke and Anna said it was fine"  # Anna ends the first window, and is inside the second
    first, second = model.predict_batch([parse({"text": long_text}), parse({"text": "Bo left early"})])
    assert [(e.label, e.text, e.start) for e in first.entities] == [("PER", "Anna", 23)]
    # Bo begins its only window, where this model misses it.
    assert second.entities == []


def test_checks_of_numbers():
    assert luhn("4111111111111111") and not luhn("4111111111111112") and not luhn("411111111111")
    assert iban("DE89 3704 0044 0532 0130 00") and iban("gb82west12345698765432") and not iban("DE88370400440532013000")
    assert phone("+44 20 7946 0958") and not phone("2026-11-21")


def labels(text):
    return [(e.label, e.text) for e in find(text, rules_of(PII))]


@pytest.mark.parametrize("text, found", [
    ("+14155552671", [("PHONE", "+14155552671")]),
    ("call +49 170 1234567 now", [("PHONE", "+49 170 1234567")]),
    ("(415) 555-2671", [("PHONE", "(415) 555-2671")]),
    ("pay BE68 5390 0754 7034 EUR 100", [("IBAN", "BE68 5390 0754 7034")]),
    ("AT61 1904 3002 3457 3201 BIC ABC", [("IBAN", "AT61 1904 3002 3457 3201")]),
    ("Logged 2026-11-21 14:30:05, SSN 123-45-6789, 123.456.789 EUR, 12.50 34.99 56.00, 1234-5678-9012", []),
    ("from 192.168.100.200", [("IP", "192.168.100.200")]),
])
def test_rules_against_lookalikes(text, found):
    assert labels(text) == found


def test_rules_take_linear_time_on_long_runs():
    started = time.perf_counter()
    for run in ("a" * 20_000, "1" * 20_000, "a@" * 10_000, "+1 " * 7_000):
        labels(run)
    assert time.perf_counter() - started < 1


def test_rules_find_fixed_shapes_checked_and_without_overlaps():
    text = ("Mail anna.berg@example.co.uk or call +44 20 7946 0958. IBAN DE89 3704 0044 0532 0130 00, card "
            "4111 1111 1111 1111, not 4111 1111 1111 1112. Seen 2026-11-21 from 192.168.1.10, order 12345.")
    found = find(text, rules_of(PII))
    assert [(e.label, e.text) for e in found] == [
        ("EMAIL", "anna.berg@example.co.uk"), ("PHONE", "+44 20 7946 0958"), ("IBAN", "DE89 3704 0044 0532 0130 00"),
        ("CARD", "4111 1111 1111 1111"), ("IP", "192.168.1.10")]
    assert all(text[e.start:e.end] == e.text for e in found)
    with pytest.raises(ValueError, match="no check 'mod11'"):
        rules_of({"X": {"pattern": "x", "check": "mod11"}})
    with pytest.raises(ValueError, match="its pattern is missing or wrong"):
        rules_of({"X": {"pattern": "("}})


def test_a_set_of_rules_is_named_by_its_file():
    model = PatternModel("patterns:../secrets", "token-classification")
    with pytest.raises(ValueError, match="No set of rules"):
        model.load()


def test_the_pii_rules_answer_through_inference_with_nothing_to_download():
    with TestClient(app_module.app) as client:
        r = client.post("/inference", json={"model_id": "patterns:pii", "task": "token-classification",
                                            "input": {"text": "Write to bo@example.org today"}})
        assert r.status_code == 200, r.text
        assert r.json()["result"]["entities"] == [
            {"label": "EMAIL", "text": "bo@example.org", "start": 9, "end": 23, "score": 1.0}]
        assert "dslim/distilbert-NER" in client.get("/models/list").text
