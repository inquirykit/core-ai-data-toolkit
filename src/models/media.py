"""
Audio decoding for in-process speech models.

soundfile (libsndfile) reads WAV, FLAC, OGG and MP3 without ffmpeg.
"""

import io
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy


def decode_audio(data: bytes) -> tuple[numpy.ndarray, int]:
    """(mono float32 samples in [-1, 1], sample rate). ValueError if it cannot be read."""
    import soundfile

    try:
        samples, rate = soundfile.read(io.BytesIO(data), dtype="float32", always_2d=True)
    except Exception as e:
        raise ValueError(f"Audio could not be decoded: {e}") from None
    return samples.mean(axis=1), rate


def resample(samples: numpy.ndarray, rate: int, target: int) -> numpy.ndarray:
    """Linear resampling, good enough for speech recognition."""
    import numpy as np

    if rate == target or len(samples) == 0:
        return samples
    n = int(round(len(samples) * target / rate))
    return np.interp(np.linspace(0, len(samples) - 1, n), np.arange(len(samples)), samples).astype(np.float32)
