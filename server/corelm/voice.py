"""Offline speech-to-text with faster-whisper (CTranslate2, int8 on CPU). Audio is never written to disk."""
from __future__ import annotations

import io
import threading
import time

from .config import VOICE_DIR

_model = None
_lock = threading.Lock()


def ready() -> bool:
    return (VOICE_DIR / "model.bin").exists()


def _load():
    global _model
    with _lock:
        if _model is None:
            from faster_whisper import WhisperModel
            import psutil
            threads = max(2, (psutil.cpu_count(logical=False) or 4) // 2)  # leave cores for the LLM
            _model = WhisperModel(str(VOICE_DIR), device="cpu", compute_type="int8", cpu_threads=threads)
    return _model


def warm() -> None:
    if ready():
        _load()


def transcribe(audio: bytes) -> dict:
    """Accepts any container ffmpeg/PyAV can read (webm/opus from browsers, wav, ogg, mp3)."""
    if not ready():
        raise RuntimeError("Voice model missing: run tools/fetch_assets.py --only voice")
    t0 = time.perf_counter()
    model = _load()
    segments, info = model.transcribe(io.BytesIO(audio), language="en", beam_size=1, vad_filter=True,
                                      condition_on_previous_text=False)
    text = " ".join(s.text.strip() for s in segments).strip()
    return {"text": text, "audio_s": round(info.duration, 2), "took_s": round(time.perf_counter() - t0, 2)}
