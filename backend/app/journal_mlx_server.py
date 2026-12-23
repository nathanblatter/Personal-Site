"""Local speech-to-text server for the voice journal (runs natively on newmini, not Docker).

OpenAI does the everyday transcription (app/journal_worker.py). This service is the
backup when OpenAI cannot be reached, and the second listener for "Redo this entry",
where two independent transcripts show the weave which words are certain.

It needs the Apple GPU, which containers cannot reach, so it runs from a host venv
(~/journal-mlx/venv) under launchd. The model is loaded per request and released
straight after: kept resident, the old Whisper version sat on 5.8 GB between entries.

Install or update:  backend/deploy/install-journal-mlx.sh   (run on the main mini)

Deliberately imports nothing from the `app` package, so the host venv stays small.
"""

import gc
import logging
import os
import subprocess
import tempfile
import threading
import time

from fastapi import FastAPI, File, Form, HTTPException, UploadFile

logging.basicConfig(level=logging.INFO)
log = logging.getLogger("journal_mlx")

MODEL_REPO = os.getenv("MLX_STT_MODEL", "mlx-community/Qwen3-ASR-1.7B-8bit")

app = FastAPI(title="journal-mlx")
_one_at_a_time = threading.Lock()  # two loaded models would not fit comfortably


@app.get("/health")
def health() -> dict:
    return {"ok": True, "model": MODEL_REPO}


def _names(prompt: str | None) -> list[str]:
    """The worker sends the vocabulary as "Jaxon, Kammi, Lake Tulloch."."""
    return [n.strip() for n in (prompt or "").rstrip(". ").split(",") if n.strip()]


def _run_model(wav_path: str, names: list[str]) -> str:
    import mlx.core as mx
    from mlx_audio.stt.utils import load_model

    model = load_model(MODEL_REPO)
    try:
        return model.generate(wav_path, language="English", hotwords=names or None).text.strip()
    finally:
        del model
        gc.collect()
        mx.clear_cache()


@app.post("/transcribe")
def transcribe(file: UploadFile = File(...), prompt: str | None = Form(default=None)) -> dict:
    """Transcribe one audio file. `prompt` is the comma-separated name list."""
    suffix = os.path.splitext(file.filename or "")[1] or ".webm"
    with tempfile.TemporaryDirectory() as tmp:
        src, wav = os.path.join(tmp, f"in{suffix}"), os.path.join(tmp, "audio.wav")
        with open(src, "wb") as f:
            f.write(file.file.read())
        decoded = subprocess.run(
            ["ffmpeg", "-v", "error", "-y", "-i", src, "-ac", "1", "-ar", "16000", wav],
            capture_output=True, text=True,
        )
        if decoded.returncode != 0:
            raise HTTPException(status_code=422, detail="could not decode the audio")
        started = time.monotonic()
        with _one_at_a_time:
            text = _run_model(wav, _names(prompt))
    log.info("transcribed %d chars in %.0f s", len(text), time.monotonic() - started)
    return {"text": text, "model": MODEL_REPO}


def main() -> None:
    import uvicorn

    host = os.getenv("MLX_HOST", "127.0.0.1")
    port = int(os.getenv("MLX_PORT", "4310"))
    log.info("starting journal-mlx on %s:%d (model %s)", host, port, MODEL_REPO)
    uvicorn.run(app, host=host, port=port, log_level="info")


if __name__ == "__main__":
    main()
