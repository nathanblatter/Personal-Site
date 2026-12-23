"""Speech to text for the voice journal.

Order of preference: OpenAI (gpt-transcribe), then the local model on newmini, then
Whisper on this container's CPU. Each step only runs when the one before it failed, so
a nightly entry is never lost to an outage. Every result carries its source, which is
stored next to the transcript.
"""

import logging
import mimetypes
import os
import tempfile
from typing import NamedTuple

import httpx

log = logging.getLogger("journal_transcribe")

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY", "")
OPENAI_URL = "https://api.openai.com/v1/audio/transcriptions"
OPENAI_MODEL = os.getenv("OPENAI_TRANSCRIBE_MODEL", "gpt-transcribe")
OPENAI_PROMPT = "A personal spoken journal entry about one day, often recorded outdoors."

# app.journal_mlx_server on newmini. Empty disables it.
MLX_TRANSCRIBE_URL = os.getenv("MLX_TRANSCRIBE_URL", "")

WHISPER_MODEL = os.getenv("WHISPER_MODEL", "large-v3")
WHISPER_DEVICE = os.getenv("WHISPER_DEVICE", "cpu")
WHISPER_COMPUTE = os.getenv("WHISPER_COMPUTE", "int8")


class Transcript(NamedTuple):
    text: str
    source: str


def keywords_from(names: list[str]) -> list[str]:
    """OpenAI rejects the whole request if any keyword holds < > or a line break."""
    cleaned = (" ".join(n.replace("<", " ").replace(">", " ").split()) for n in names)
    return [n for n in cleaned if n]


def _openai(audio: bytes, suffix: str, names: list[str]) -> Transcript:
    if not OPENAI_API_KEY:
        raise RuntimeError("OPENAI_API_KEY is not set")
    resp = httpx.post(
        OPENAI_URL,
        headers={"Authorization": f"Bearer {OPENAI_API_KEY}"},
        files={"file": (f"audio{suffix}", audio, mimetypes.guess_type(f"a{suffix}")[0] or "audio/webm")},
        data={
            "model": OPENAI_MODEL,
            "response_format": "json",
            "prompt": OPENAI_PROMPT,
            "languages[]": ["en"],
            "keywords[]": keywords_from(names),
        },
        timeout=600.0,
    )
    if resp.is_error:
        # The body says why (bad keyword, file too large); it never holds the key.
        raise RuntimeError(f"OpenAI answered {resp.status_code}: {resp.text[:300]}")
    return Transcript(_nonempty(resp.json().get("text")), OPENAI_MODEL)


def _mlx(audio: bytes, suffix: str, names: list[str]) -> Transcript:
    if not MLX_TRANSCRIBE_URL:
        raise RuntimeError("MLX_TRANSCRIBE_URL is not set")
    resp = httpx.post(
        MLX_TRANSCRIBE_URL,
        files={"file": (f"audio{suffix}", audio)},
        data={"prompt": ", ".join(names)},
        # Loads the model on every call, so allow minutes; an unreachable host fails fast.
        timeout=httpx.Timeout(900.0, connect=10.0),
    )
    resp.raise_for_status()
    body = resp.json()
    return Transcript(_nonempty(body.get("text")), body.get("model") or "mlx")


def _cpu(audio: bytes, suffix: str, names: list[str]) -> Transcript:
    from faster_whisper import WhisperModel  # heavy; only in the worker image

    model = WhisperModel(WHISPER_MODEL, device=WHISPER_DEVICE, compute_type=WHISPER_COMPUTE)
    with tempfile.NamedTemporaryFile(suffix=suffix) as f:
        f.write(audio)
        f.flush()
        segments, _info = model.transcribe(f.name, hotwords=", ".join(names) or None)
        text = " ".join(seg.text.strip() for seg in segments).strip()
    return Transcript(text, f"whisper-{WHISPER_MODEL}")


def _nonempty(text: str | None) -> str:
    """No words back from a take counts as a failure, so the next engine gets a try."""
    text = (text or "").strip()
    if not text:
        raise RuntimeError("empty transcript")
    return text


def transcribe(audio: bytes, suffix: str, names: list[str]) -> Transcript:
    for engine in (_openai, _mlx):
        try:
            return engine(audio, suffix, names)
        except Exception as exc:
            log.warning("%s transcription failed (%s); trying the next one", engine.__name__, exc)
    return _cpu(audio, suffix, names)


def transcribe_twice(audio: bytes, suffix: str, names: list[str]) -> list[Transcript]:
    """Two independent hearings for a redo. One is enough if the other is down; with
    neither, raise: a redo must not replace an entry with something worse."""
    heard = []
    for engine in (_openai, _mlx):
        try:
            heard.append(engine(audio, suffix, names))
        except Exception as exc:
            log.warning("redo: %s transcription failed (%s)", engine.__name__, exc)
    if not heard:
        raise RuntimeError("no transcription service is reachable")
    return heard
