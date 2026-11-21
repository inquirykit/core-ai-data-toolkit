import base64
import io
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from api import app as app_module
from core.config import Config
from models import contracts
from models.families.decision.strands import StrandsDecisionModel
from models.families.decision.vega import VegaDecisionModel
from tests.fakes import FakeModel, swapped


class FakeDecider(FakeModel):
    """Answers in Perplexity's shape: first option wins, probabilities fixed."""

    calls = []

    async def predict(self, request):
        # The image as the model reads it: decoded (model_dump() would re-encode it).
        input_data = {**request.model_dump(), "image": request.image}
        FakeDecider.calls.append(input_data)
        answers = {}
        for name, q in input_data["questions"].items():
            if q["type"] == "noul":
                answers[name] = {"type": "noul", "noul": 0.8, "abstain": False}
            elif q["type"] == "choice":
                options = list(q["criteria"])
                probs = {o: (0.8 if i == 0 else 0.2 / (len(options) - 1)) for i, o in enumerate(options)}
                answers[name] = {"type": "choice", "choice": options[0], "probabilities": probs, "confidence": 0.8}
            else:
                levels = q["criteria"]
                answers[name] = {"type": "score", "score": 1.2, "confidence": 0.8,
                                 "legend": {str(i): level for i, level in enumerate(levels)},
                                 "probabilities": {str(i): 1 / len(levels) for i in range(len(levels))}}
        return {"answers": answers, "n_tokens": 42}


class FakeVegaEngine:
    """vegaml's engine: answers in its own shape."""

    def decide(self, state, questions):
        self.questions = questions
        common = {"confidence": 0.8, "abstain": False, "unbound": False}
        return {"n_tokens": 7, "answers": {
            "churn": {**common, "boolean": 0.8, "probs": {"False": 0.2, "True": 0.8}, "prediction_set": [True]},
            "team": {**common, "choice": "billing", "probs": {"billing": 0.8, "sales": 0.2}, "prediction_set": ["billing"]},
            "urgency": {**common, "score": 1, "expected_score": 1.2, "probs": {"0": 0.2, "1": 0.6, "2": 0.2}},
        }}


@pytest.fixture(scope="module")
def client():
    with swapped(VegaDecisionModel, FakeDecider), TestClient(app_module.app) as c:
        yield c


@pytest.fixture(autouse=True)
def reset_calls():
    FakeDecider.calls.clear()


def decide(client, **overrides):
    payload = {
        "model": "vega-0.8b",
        "state": {"subject": "Invoice overdue", "body": "Third notice. Pay now or I cancel."},
        "questions": {
            "team": {"type": "choice", "instructions": "Which team handles this?",
                     "criteria": {"billing": "payments", "technical": "bugs", "sales": None}},
            "churn": {"type": "noul", "instructions": "Is the customer about to leave?"},
            "urgency": {"type": "score", "instructions": "How urgent is it?",
                        "criteria": ["not urgent", "soon", "today"]},
        },
        **overrides,
    }
    return client.post("/v1/decisions", json=payload)


def png_data_url() -> str:
    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (4, 4), "red").save(buf, format="PNG")
    return "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()


def test_answers_come_back_in_perplexity_shape(client):
    r = decide(client)
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == "vega-0.8b"
    assert body["usage"] == {"input_tokens": 42, "output_tokens": 0}
    assert body["answers"]["churn"] == {"type": "noul", "noul": 0.8, "abstain": False}
    assert body["answers"]["team"]["choice"] == "billing"
    assert body["answers"]["urgency"]["legend"] == {"0": "not urgent", "1": "soon", "2": "today"}


def test_questions_reach_the_model_as_sent(client):
    decide(client, questions={"spam": {"type": "noul", "criteria": {"true": "an advert"}}})
    call = FakeDecider.calls[0]
    assert call["questions"] == {"spam": {"type": "noul", "instructions": None, "criteria": {"true": "an advert"}}}
    assert call["state"]["subject"] == "Invoice overdue"
    assert call["image"] is None


def test_vega_translates_questions_and_answers():
    model = VegaDecisionModel("vega-0.8b", "decision")
    model.engine = FakeVegaEngine()
    request = contracts.get("decision").parse_input({"state": "s", "questions": {
        "churn": {"type": "noul", "criteria": {"true": "leaving"}},
        "team": {"type": "choice", "criteria": {"billing": None, "sales": None}},
        "urgency": {"type": "score", "criteria": ["not urgent", "soon", "today"]},
    }})
    out = model.predict(request)
    assert model.engine.questions["churn"] == {"type": "boolean", "instructions": "", "criteria": {"true": "leaving"}}
    assert out["n_tokens"] == 7
    assert out["answers"]["churn"] == {"type": "noul", "noul": 0.8, "abstain": False, "prediction_set": [True],
                                       "unbound": False}
    assert out["answers"]["team"]["probabilities"] == {"billing": 0.8, "sales": 0.2}
    urgency = out["answers"]["urgency"]
    assert (urgency["score"], urgency["confidence"]) == (1.2, 0.8)
    assert urgency["legend"] == {"0": "not urgent", "1": "soon", "2": "today"}


def test_strands_takes_the_questions_as_they_are():
    model = StrandsDecisionModel("StrandsAgents/strands-decider-2B-qwen3.5-v1-2610", "decision")
    sent = []
    answer = SimpleNamespace(model_dump=lambda: {"type": "noul", "noul": 0.9})
    model.request_type = SimpleNamespace(model_validate=lambda payload: payload)
    model.engine = SimpleNamespace(evaluate=lambda request: sent.append(request) or SimpleNamespace(
        answers={"spam": answer}, usage=SimpleNamespace(input_tokens=12)))
    request = contracts.get("decision").parse_input(
        {"image": "iVBORw==", "questions": {"spam": {"type": "noul", "criteria": {"true": "an advert"}}}})
    assert model.predict(request) == {"answers": {"spam": {"type": "noul", "noul": 0.9}}, "n_tokens": 12}
    assert sent == [{"state": "", "images": ["iVBORw=="],
                     "questions": {"spam": {"type": "noul", "instructions": "", "criteria": {"true": "an advert"}}}}]


def test_text_parts_are_joined(client):
    r = decide(client, state=[{"type": "text", "text": "line one"}, {"type": "text", "text": "line two"}])
    assert r.status_code == 200
    assert FakeDecider.calls[0]["state"] == "line one\nline two"


def test_plain_list_state_is_passed_through(client):
    r = decide(client, state=[{"sku": "A1", "qty": 2}])
    assert r.status_code == 200
    assert FakeDecider.calls[0]["state"] == [{"sku": "A1", "qty": 2}]


def test_image_state_is_decoded_to_bytes(client):
    r = decide(client, state=[{"type": "image_url", "image_url": {"url": png_data_url()}}])
    assert r.status_code == 200
    call = FakeDecider.calls[0]
    assert call["state"] is None
    assert call["image"].startswith(b"\x89PNG")


@pytest.mark.parametrize("state, status", [
    ([{"type": "image_url", "image_url": {"url": "https://example.com/a.png"}}], 400),
    ([{"type": "image_url", "image_url": {"url": "data:image/gif;base64,R0lGOD"}}], 400),
    ([{"type": "image_url", "image_url": {"url": "data:image/png;base64,not base64!"}}], 400),
    ([{"type": "text", "text": "hi"}, {"type": "image_url", "image_url": {"url": "data:image/png;base64,AA=="}}], 400),
])
def test_bad_image_states_are_rejected(client, state, status):
    assert decide(client, state=state).status_code == status
    assert FakeDecider.calls == []


def test_image_size_follows_max_media_bytes(client, monkeypatch):
    monkeypatch.setattr(Config, "MAX_MEDIA_BYTES", 16)
    r = decide(client, state=[{"type": "image_url", "image_url": {"url": png_data_url()}}])
    assert r.status_code == 413
    assert FakeDecider.calls == []


@pytest.mark.parametrize("questions", [
    {},
    {"q": {"type": "noul"}},
    {"q": {"type": "noul", "criteria": {"maybe": "?"}}},
    {"q": {"type": "choice", "instructions": "pick"}},
    {"q": {"type": "choice", "criteria": {f"o{i}": None for i in range(256)}}},
    {"q": {"type": "score", "criteria": {"a": "b"}}},
    {"q": {"type": "score", "criteria": [str(i) for i in range(11)]}},
    {"q": {"type": "rank", "criteria": ["a"]}},
    {"q": {"type": "noul", "instructions": "x", "extra": 1}},
    {f"q{i}": {"type": "noul", "instructions": "x"} for i in range(129)},
])
def test_invalid_questions_are_rejected(client, questions):
    assert decide(client, questions=questions).status_code == 422


def test_null_state_and_unknown_fields_are_rejected(client):
    assert decide(client, state=None).status_code == 422
    assert decide(client, temperature=0).status_code == 422


def test_long_state_is_rejected(client):
    assert decide(client, state="x" * (Config.MAX_INPUT_CHARS + 1)).status_code == 413


def test_allowed_models_is_enforced(client, monkeypatch):
    monkeypatch.setattr(Config, "ALLOWED_MODELS", ["vega-4b"])
    assert decide(client).status_code == 403


def test_vega_models_are_listed_under_decision(client):
    data = client.get("/v1/models").json()["data"]
    tasks = {m["id"]: m["task"] for m in data}
    assert tasks["vega-0.8b"] == "decision"
    assert tasks["vega-4b"] == "decision"


def test_non_vega_model_is_rejected(client):
    assert decide(client, model="gpt2").status_code == 400
    assert FakeDecider.calls == []


def test_decision_input_needs_questions_and_one_of_state_or_image():
    contract = contracts.get("decision")
    questions = {"q": {"type": "noul", "instructions": "x"}}
    with pytest.raises(ValueError):
        contract.parse_input("just text")
    with pytest.raises(ValueError, match="either state or image"):
        contract.parse_input({"questions": questions})
    with pytest.raises(ValueError, match="either state or image"):
        contract.parse_input({"state": "s", "image": "AA==", "questions": questions})
    # Over /inference the image arrives as base64.
    assert contract.parse_input({"image": "iVBORw==", "questions": questions}).image == b"\x89PNG"


def test_open_image_rejects_garbage():
    with pytest.raises(ValueError):
        VegaDecisionModel._open_image(b"not an image")
