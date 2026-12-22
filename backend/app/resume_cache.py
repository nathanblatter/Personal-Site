"""Content-addressed cache for the compiled résumé PDF.

The key is a hash of everything that feeds the PDF: the exact arguments handed to
the renderer, the renderer's own source, and the tectonic version. An admin edit
changes the arguments, so the next request misses and recompiles; nothing has to
remember to bust this cache, and a server whose Redis another server cannot reach
(the site-role nodes) still never serves a stale file.

Lookups go process memory -> Redis -> build. Process memory also covers a Redis
outage. Concurrent requests for one key share a single build, and a build that
did not come from LaTeX (the ReportLab fallback, or an exception) is never stored.
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import subprocess
from collections import OrderedDict
from pathlib import Path
from typing import Callable

from app.cache import cache

log = logging.getLogger(__name__)

# The key changes whenever the content does, so the TTL only clears out entries
# for content that no longer exists.
PDF_TTL_SECONDS = 7 * 24 * 3600
_MEMORY_ENTRIES = 8  # default flavor plus the admin's tailored variants; ~40 KB each

_memory: "OrderedDict[str, bytes]" = OrderedDict()
_inflight: dict[str, "asyncio.Task[tuple[bytes, bool]]"] = {}
_renderer_fingerprint: str | None = None

_RENDERER_SOURCES = ("resume_tex.py", "resume_pdf.py", "resume_skills.py")


def renderer_fingerprint() -> str:
    """Hash of the renderer code and the tectonic build, computed once per process.

    A deploy that changes the template or the LaTeX engine has to produce a new
    PDF even though no row changed.
    """
    global _renderer_fingerprint
    if _renderer_fingerprint is None:
        h = hashlib.sha256()
        here = Path(__file__).parent
        for name in _RENDERER_SOURCES:
            h.update((here / name).read_bytes())
        try:
            version = subprocess.run(
                [os.environ.get("TECTONIC_BIN", "tectonic"), "--version"],
                capture_output=True, text=True, timeout=10,
            ).stdout.strip()
        except Exception:
            version = "unavailable"
        h.update(version.encode())
        _renderer_fingerprint = h.hexdigest()
    return _renderer_fingerprint


def pdf_cache_key(inputs: dict) -> str:
    """Stable hash of the renderer arguments plus the renderer fingerprint."""
    canonical = json.dumps(inputs, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    h = hashlib.sha256()
    h.update(renderer_fingerprint().encode())
    h.update(b"\0")
    h.update(canonical.encode("utf-8"))
    return h.hexdigest()


async def pdf_cache_key_async(inputs: dict) -> str:
    """``pdf_cache_key`` without blocking the event loop on the first call's
    ``tectonic --version`` subprocess."""
    if _renderer_fingerprint is None:
        await asyncio.to_thread(renderer_fingerprint)
    return pdf_cache_key(inputs)


def _remember(key: str, pdf: bytes) -> None:
    _memory[key] = pdf
    _memory.move_to_end(key)
    while len(_memory) > _MEMORY_ENTRIES:
        _memory.popitem(last=False)


async def _load(key: str, build: Callable[[], tuple[bytes, bool]]) -> tuple[bytes, bool]:
    stored = await cache.get(f"resume:pdf:{key}")
    if isinstance(stored, dict) and stored.get("b64"):
        try:
            pdf = base64.b64decode(stored["b64"])
        except Exception:
            pdf = b""
        if pdf.startswith(b"%PDF"):
            _remember(key, pdf)
            return pdf, True

    # The LaTeX compile is a blocking subprocess; keep it off the event loop.
    pdf, cacheable = await asyncio.to_thread(build)
    if cacheable:
        _remember(key, pdf)
        await cache.set(f"resume:pdf:{key}", {"b64": base64.b64encode(pdf).decode("ascii")}, ttl=PDF_TTL_SECONDS)
    return pdf, cacheable


def _finished(key: str, task: "asyncio.Task[tuple[bytes, bool]]") -> None:
    if _inflight.get(key) is task:
        del _inflight[key]
    if not task.cancelled():
        task.exception()  # every waiter already received it; mark it retrieved


async def get_or_build(key: str, build: Callable[[], tuple[bytes, bool]]) -> tuple[bytes, bool]:
    """Return ``(pdf, cached)`` for ``key``.

    ``build`` is a blocking callable returning ``(pdf, cacheable)``. ``cached`` is
    True when the bytes are the stored LaTeX output for this key, which is what
    makes them safe to validate with an ETag.
    """
    hit = _memory.get(key)
    if hit is not None:
        _memory.move_to_end(key)
        return hit, True

    task = _inflight.get(key)
    if task is None:
        # A task of its own, so one client hanging up does not cancel the compile
        # the other waiters are sharing.
        task = asyncio.create_task(_load(key, build))
        _inflight[key] = task
        task.add_done_callback(lambda t: _finished(key, t))
    return await asyncio.shield(task)


def reset() -> None:
    """Forget process-local state (tests)."""
    global _renderer_fingerprint
    _memory.clear()
    _inflight.clear()
    _renderer_fingerprint = None
