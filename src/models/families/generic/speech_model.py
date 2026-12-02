"""
Generic speech-to-text model: serves any Hub ID for speech-to-text that no
other model file claims, through Transformers' automatic-speech-recognition
pipeline (Whisper, Moonshine, Parakeet, Qwen3-ASR, wav2vec2, ...). Audio
longer than 30 seconds is transcribed in chunks. Whisper says which language it
heard when none was asked for; Whisper times its segments and CTC models
(wav2vec2, Parakeet CTC) their words, when timestamps are asked for. The IDs
below are only what /models/list suggests.
"""

from typing import Any

from core.errors import Refused
from models import BaseModel, ModelCard, register
from models.media import decode_audio, resample
from models.contracts import SpeechToTextInput, Transcript, TranscriptSegment

# The pipeline's kinds of model that can time what they heard, and how: Whisper by segment, CTC models by word.
TIMED: dict[str, bool | str] = {"seq2seq_whisper": True, "ctc": "word", "ctc_with_lm": "word"}


@register(task="speech-to-text", fallback=True, ids=[
    ModelCard("UsefulSensors/moonshine-tiny", "Moonshine tiny (27M): English transcription at Whisper-tiny speed, more accurate",
              ["english", "fast"]),
    ModelCard("UsefulSensors/moonshine-base", "Moonshine base (61M): English transcription, as accurate as Whisper small",
              ["english", "fast"]),
    ModelCard("nvidia/parakeet-tdt-0.6b-v3",
              "NVIDIA Parakeet TDT 0.6B v3: 25 European languages, more accurate than Whisper large and much faster "
              "(CC-BY-4.0)", ["multilingual", "fast"]),
    ModelCard("Qwen/Qwen3-ASR-0.6B",
              "Qwen3-ASR 0.6B: 30 languages and Chinese dialects, Whisper large accuracy at a fraction of the size",
              ["multilingual"]),
    ModelCard("distil-whisper/distil-large-v3.5",
              "Distil-Whisper large v3.5: English, more accurate than Whisper large v3 turbo and faster",
              ["english"]),
    ModelCard("openai/whisper-large-v3-turbo", "Whisper large v3 turbo: most accurate, needs a GPU to be quick",
              ["multilingual"]),
])
class SpeechToTextModel(BaseModel):
    """Any model Transformers' speech recognition pipeline loads"""

    half_on_mps = True

    def load(self):
        from transformers import pipeline

        # The pipeline loads on the CPU and then moves the model: never
        # device_map on MPS (see base.py).
        self.pipeline = pipeline(
            "automatic-speech-recognition", model=self.model_id, dtype=self.dtype, device=self.device,
            trust_remote_code=False,
        )

    def predict(self, request: SpeechToTextInput) -> Transcript:
        samples, rate = decode_audio(request.audio)
        duration = len(samples) / rate
        target = self.pipeline.feature_extractor.sampling_rate
        audio = {"raw": resample(samples, rate, target), "sampling_rate": target}

        generate: dict[str, Any] = {}
        whisper = self.pipeline.type == "seq2seq_whisper"
        # Language, prompt and temperature are Whisper's; other models ignore them.
        if whisper:
            if request.language:
                generate["language"] = request.language
            if request.prompt:
                generate["prompt_ids"] = self.pipeline.tokenizer.get_prompt_ids(request.prompt, return_tensors="pt").to(
                    self.pipeline.device)
            if request.temperature > 0:
                generate.update(do_sample=True, temperature=request.temperature)
        options: dict[str, Any] = {"chunk_length_s": 30}
        if generate:
            options["generate_kwargs"] = generate
        if request.timestamps:
            if self.pipeline.type not in TIMED:
                raise Refused(f"{self.model_id} cannot time what it hears: ask without timestamps, or use a Whisper "
                              f"or CTC model")
            options["return_timestamps"] = TIMED[self.pipeline.type]
        detect = whisper and not request.language
        if detect:
            options["return_language"] = True
        out = self.pipeline(audio, **options)
        chunks = out.get("chunks") or []
        language = request.language if whisper else None
        if detect:
            from transformers.models.whisper.tokenization_whisper import TO_LANGUAGE_CODE

            heard = next((c["language"] for c in chunks if c.get("language")), None)
            language = TO_LANGUAGE_CODE.get(heard) if heard else None
        segments = [_segment(c, duration) for c in chunks if c["text"].strip()] if request.timestamps else None
        return Transcript(text=out["text"].strip(), language=language, duration=round(duration, 3), segments=segments)


def _segment(chunk: dict[str, Any], duration: float) -> TranscriptSegment:
    """A pipeline chunk as a segment. Whisper leaves the last one's end open when the audio stops mid-segment, and
    rounds its times to its own steps, past the audio's end: the audio's end closes it."""
    start, end = chunk["timestamp"]
    start = start or 0.0
    end = duration if end is None else min(end, duration)
    return TranscriptSegment(start=round(start, 3), end=round(max(start, end), 3), text=chunk["text"].strip())
