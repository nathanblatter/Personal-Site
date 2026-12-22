"""Cache for the compiled résumé PDF, keyed by content (see ``app.content_cache``).

The key is a hash of everything that feeds the PDF: the exact arguments handed to
the renderer, the renderer's own source, and the tectonic version. An admin edit
changes the arguments, so the next request misses and recompiles. A build that
did not come from LaTeX (the ReportLab fallback, or an exception) is never stored.
"""

import asyncio
import hashlib
import logging
import os
import subprocess
from pathlib import Path

from app.cache import cache
from app.content_cache import ContentCache, content_key

log = logging.getLogger(__name__)

# The key changes whenever the content does, so the TTL only clears out entries
# for content that no longer exists.
PDF_TTL_SECONDS = 7 * 24 * 3600
_MEMORY_ENTRIES = 8  # default flavor plus the admin's tailored variants; ~40 KB each

_store = ContentCache(
    "resume:pdf",
    memory_entries=_MEMORY_ENTRIES,
    ttl=PDF_TTL_SECONDS,
    is_valid=lambda blob: blob.startswith(b"%PDF"),
    backend=lambda: cache,  # looked up per call: tests replace this module's ``cache``
)
_memory = _store.memory
_inflight = _store.inflight
get_or_build = _store.get_or_build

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
    return content_key(renderer_fingerprint(), inputs)


async def pdf_cache_key_async(inputs: dict) -> str:
    """``pdf_cache_key`` without blocking the event loop on the first call's
    ``tectonic --version`` subprocess."""
    if _renderer_fingerprint is None:
        await asyncio.to_thread(renderer_fingerprint)
    return pdf_cache_key(inputs)


def reset() -> None:
    """Forget process-local state (tests)."""
    global _renderer_fingerprint
    _store.reset()
    _renderer_fingerprint = None
