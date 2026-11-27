"""
Rules that find what has a fixed shape in a text: email addresses, phone
numbers, IBANs, card numbers, IP addresses. They are data, a JSON file beside
this one per set (pii.json is "patterns:pii"): each rule a label, a regular
expression, and maybe a check of what it matched (``CHECKS``: an IBAN's
mod-97, a card's Luhn digit), so a number that only looks like one is left
out, and a score (1 unless it says): how sure a match of it is, as rules go
(about one random 16-digit number in ten passes Luhn). A match whose check
fails is tried again cut at each space, longest first, so an IBAN followed
by a word is still found.

They answer token-classification like any model, so whoever asks (a client, a
workflow's Task node) picks rules or a model, or both, by the model ID alone.
They load nothing and need no download. Where two rules find overlapping text,
the match that starts first (then the longer, then the rule listed first) is
kept.
"""

import json
import re
from pathlib import Path

from models import BaseModel, ModelCard, register
from models.contracts import Entity, TokenClassificationInput, TokenClassificationOutput

PREFIX = "patterns:"
NAME = re.compile(r"[a-z0-9_-]+")


def luhn(digits: str) -> bool:
    """A card number's check digit: every second digit from the right doubled, the sum a multiple of 10."""
    total = 0
    for i, d in enumerate(int(c) for c in reversed(digits)):
        total += d if i % 2 == 0 else (d * 2 - 9 if d > 4 else d * 2)
    return 13 <= len(digits) <= 19 and total % 10 == 0


def iban(text: str) -> bool:
    """ISO 13616: the first four characters moved to the end, letters as 10-35, the number is 1 modulo 97."""
    compact = text.replace(" ", "").upper()
    moved = compact[4:] + compact[:4]
    return 15 <= len(compact) <= 34 and int("".join(str(int(c, 36)) for c in moved)) % 97 == 1


def phone(text: str) -> bool:
    """9 to 15 digits (E.164 allows 15): fewer is more likely a date or a count."""
    return 9 <= sum(c.isdigit() for c in text) <= 15


CHECKS = {"luhn": lambda t: luhn("".join(c for c in t if c.isdigit())), "iban": iban, "phone": phone}


def rules_of(spec: dict) -> list[tuple[str, re.Pattern, str | None, float]]:
    """A set's rules, compiled: ValueError naming the first that is wrong."""
    rules = []
    for label, rule in spec.items():
        check = rule.get("check")
        if check is not None and check not in CHECKS:
            raise ValueError(f"{label}: no check {check!r}; there are {', '.join(CHECKS)}")
        try:
            rules.append((label, re.compile(rule["pattern"]), check, float(rule.get("score", 1.0))))
        except (KeyError, re.error) as e:
            raise ValueError(f"{label}: its pattern is missing or wrong ({e})") from e
    return rules


def checked(found: str, pattern: re.Pattern, check: str | None) -> str | None:
    """The match if it passes its check, else its longest part up to a space that still fits the pattern and
    passes; None when none does."""
    if check is None or CHECKS[check](found):
        return found
    for cut in sorted((i for i, c in enumerate(found) if c == " "), reverse=True):
        if pattern.fullmatch(found[:cut]) and CHECKS[check](found[:cut]):
            return found[:cut]
    return None


def find(text: str, rules: list[tuple[str, re.Pattern, str | None, float]]) -> list[Entity]:
    """Every match of the rules that passes its check, overlaps resolved, in the text's order."""
    matches = [(m.start(), -len(found), order, label, found, score)
               for order, (label, pattern, check, score) in enumerate(rules)
               for m in pattern.finditer(text) if m.group() and (found := checked(m.group(), pattern, check))]
    kept: list[Entity] = []
    for start, negative_length, _, label, found, score in sorted(matches):
        if not kept or start >= kept[-1].end:
            kept.append(Entity(label=label, text=found, start=start, end=start - negative_length, score=score))
    return kept


@register(task="token-classification", match=f"{PREFIX}*", ids=[
    ModelCard(f"{PREFIX}pii", "Rules, no model: email addresses, phone numbers (international or North American), "
              "IBANs, card numbers and IP addresses, numbers checked (models/families/patterns/pii.json)",
              ["pii", "rules", "fast"]),
])
class PatternModel(BaseModel):
    """A set of rules from models/families/patterns/<name>.json, for "patterns:<name>" """

    on_device = False

    @classmethod
    def weights_source(cls, model_id: str) -> str | None:
        return None  # rules, no files from the Hub

    async def estimate_bytes(self) -> int | None:
        return 0

    def load(self):
        name = self.model_id[len(PREFIX):]
        path = Path(__file__).parent / f"{name}.json"
        if not NAME.fullmatch(name) or not path.is_file():
            raise ValueError(f"No set of rules {name!r}: models/families/patterns/ holds "
                             f"{', '.join(sorted(p.stem for p in path.parent.glob('*.json')))}")
        self.rules = rules_of(json.loads(path.read_text()))

    def predict(self, request: TokenClassificationInput) -> TokenClassificationOutput:
        return TokenClassificationOutput(entities=find(request.text, self.rules))
