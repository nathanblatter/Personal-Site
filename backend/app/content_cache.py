"""Content-addressed cache for generated files (the résumé PDF, the OG cards).

The caller hashes everything that feeds the file into the key, so an admin edit
is a miss on the next request: nothing has to remember to bust this cache, and a
server whose Redis another server cannot reach (the site-role nodes) still never
serves a stale file.

Lookups go process memory -> Redis -> build. Process memory is a small LRU and
also covers a Redis outage. Concurrent requests for one key share a single build,
and a build that reports itself as not cacheable (or raises) is never stored.
"""

import asyncio
import base64
import hashlib
import json
from collections import OrderedDict
from typing import Any, Callable

Build = Callable[[], tuple[bytes, bool]]


def content_key(fingerprint: str, inputs: Any) -> str:
    """Stable SHA-256 of the generator's fingerprint plus its JSON-able inputs."""
    canonical = json.dumps(inputs, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str)
    h = hashlib.sha256()
    h.update(fingerprint.encode())
    h.update(b"\0")
    h.update(canonical.encode("utf-8"))
    return h.hexdigest()


class ContentCache:
    """One kind of generated file, stored under ``<prefix>:<content hash>``.

    ``backend`` is called on each use and returns the Redis cache (``app.cache.cache``);
    a callable so the owning module's reference can be swapped in tests. ``is_valid``
    rejects a damaged Redis value, which is then rebuilt.
    """

    def __init__(
        self,
        prefix: str,
        *,
        memory_entries: int,
        ttl: int,
        is_valid: Callable[[bytes], bool],
        backend: Callable[[], Any],
    ) -> None:
        self.prefix = prefix
        self.memory_entries = memory_entries
        self.ttl = ttl
        self.is_valid = is_valid
        self.backend = backend
        self.memory: "OrderedDict[str, bytes]" = OrderedDict()
        self.inflight: dict[str, "asyncio.Task[tuple[bytes, bool]]"] = {}

    def _remember(self, key: str, blob: bytes) -> None:
        self.memory[key] = blob
        self.memory.move_to_end(key)
        while len(self.memory) > self.memory_entries:
            self.memory.popitem(last=False)

    async def _load(self, key: str, build: Build) -> tuple[bytes, bool]:
        redis_key = f"{self.prefix}:{key}"
        stored = await self.backend().get(redis_key)
        if isinstance(stored, dict) and stored.get("b64"):
            try:
                blob = base64.b64decode(stored["b64"])
            except Exception:
                blob = b""
            if self.is_valid(blob):
                self._remember(key, blob)
                return blob, True

        # Builds are blocking (a LaTeX subprocess, Pillow); keep them off the event loop.
        blob, cacheable = await asyncio.to_thread(build)
        if cacheable:
            self._remember(key, blob)
            await self.backend().set(redis_key, {"b64": base64.b64encode(blob).decode("ascii")}, ttl=self.ttl)
        return blob, cacheable

    def _finished(self, key: str, task: "asyncio.Task[tuple[bytes, bool]]") -> None:
        if self.inflight.get(key) is task:
            del self.inflight[key]
        if not task.cancelled():
            task.exception()  # every waiter already received it; mark it retrieved

    async def get_or_build(self, key: str, build: Build) -> tuple[bytes, bool]:
        """Return ``(blob, cached)`` for ``key``.

        ``build`` is a blocking callable returning ``(blob, cacheable)``. ``cached``
        is True when the bytes are the stored output for this key, which is what
        makes them safe to validate with an ETag.
        """
        hit = self.memory.get(key)
        if hit is not None:
            self.memory.move_to_end(key)
            return hit, True

        task = self.inflight.get(key)
        if task is None:
            # A task of its own, so one client hanging up does not cancel the build
            # the other waiters are sharing.
            task = asyncio.create_task(self._load(key, build))
            self.inflight[key] = task
            task.add_done_callback(lambda t: self._finished(key, t))
        return await asyncio.shield(task)

    def reset(self) -> None:
        """Forget process-local state (tests)."""
        self.memory.clear()
        self.inflight.clear()
