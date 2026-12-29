"""Time-locked secrets: the Screen Time passcode Nathan gets by text after a wait.

KPI rider. The flow (Nathan, 2026-11-29): if he really needs his apps he can wait
20 minutes; if it's an impulse, the wait kills it.

- POST /api/timelock/{name} (the "Unlock Code" Shortcut): starts the countdown, or
  reports how long is left. It never returns the secret. Key: the phone Shortcuts'
  X-API-KEY (HEALTH_INGEST_API_KEY).
- When the delay passes, the supervised `deliver_due()` loop iMessages the secret
  and files a high-priority flightdeck task, "Rotate the Screen Time passcode". A
  used code is burned until an agent rotates it. The next press starts a fresh
  countdown.
- PUT /api/timelock/{name} {"secret", "delay_minutes"?} sets or rotates the secret.
  That's for setup and is done from the Mac, so the code never sits on the phone.
  Key: X-API-KEY = TIMELOCK_ADMIN_API_KEY, a separate key that lives only in
  .env.prod on the Mac mini and is never put in a Shortcut. The phone's key
  (HEALTH_INGEST_API_KEY) is refused here, so the phone can start a countdown but
  cannot replace the locked code. TIMELOCK_ADMIN_API_KEY unset = every PUT is 401.

Rotating: generate a new 4-digit code and PUT it with X-API-KEY set to
TIMELOCK_ADMIN_API_KEY (read it from ~/deploy/Personal-Site/backend/.env.prod on
the mini into a shell variable; never print it or the code). Then on the phone,
go to Screen Time → Change Screen Time Passcode, using the old code (read it from
the time_lock row) and the new one. Close the flightdeck task when that's done.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta, timezone
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from app import imessage_service
from app.auth import api_key_matches
from app.routers import kpi

log = logging.getLogger("timelock")

router = APIRouter(prefix="/timelock", tags=["timelock"])

FLIGHTDECK_URL = os.getenv("FLIGHTDECK_URL", "http://flightdeck:8080")
FLIGHTDECK_INGEST_KEY = os.getenv("FLIGHTDECK_INGEST_KEY", "")
ROTATE_PROJECT = os.getenv("TIMELOCK_FLIGHTDECK_PROJECT", "portfolio-site")

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS time_lock (
    name          TEXT PRIMARY KEY,
    secret        TEXT NOT NULL,
    delay_minutes INTEGER NOT NULL DEFAULT 20,
    requested_at  TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
ALTER TABLE time_lock ADD COLUMN IF NOT EXISTS last_sent_at TIMESTAMPTZ;
"""


async def init_timelock_db() -> None:
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.execute(CREATE_SQL)


def lock_state(requested_at: Optional[datetime], delay: timedelta, now: datetime) -> str:
    """'idle' (no countdown), 'waiting', or 'due' (delay passed, not yet delivered)."""
    if requested_at is None:
        return "idle"
    return "waiting" if now < requested_at + delay else "due"


def _local(t: datetime) -> str:
    return f"{t.astimezone(kpi.LOCAL_TZ):%-I:%M %p}"


@router.post("/{name}")
async def request_secret(name: str, _: None = Depends(kpi._verify_health_ingest_key)):
    now = datetime.now(timezone.utc)
    async with kpi._KPI_POOL.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT delay_minutes, requested_at FROM time_lock WHERE name = $1", name)
        if not row:
            raise HTTPException(status_code=404, detail=f"No time lock named {name!r}.")
        delay = timedelta(minutes=row["delay_minutes"])
        state = lock_state(row["requested_at"], delay, now)
        if state == "idle":
            await conn.execute("UPDATE time_lock SET requested_at = $2 WHERE name = $1", name, now)
            return {"status": "started", "summary": (
                f"OK. I'll text you the code at {_local(now + delay)} ({row['delay_minutes']} min). "
                "If this was an impulse, it'll pass. If you really need it, it's on the way.")}
    unlock = row["requested_at"] + delay
    mins = max(int((unlock - now).total_seconds() // 60) + 1, 1)
    return {"status": state, "summary": f"Already requested. The code texts you at {_local(unlock)} (~{mins} min)."}


async def _file_rotate_task(name: str) -> None:
    if not FLIGHTDECK_INGEST_KEY:
        log.warning("timelock: no FLIGHTDECK_INGEST_KEY; rotate task not filed")
        return
    try:
        async with httpx.AsyncClient(timeout=10) as client:
            resp = await client.post(
                f"{FLIGHTDECK_URL.rstrip('/')}/api/ingest/capture",
                headers={"X-API-Key": FLIGHTDECK_INGEST_KEY},
                json={
                    "project": ROTATE_PROJECT, "type": "task", "priority": "high",
                    "tags": ["screen-time", "rotate-passcode"],
                    "title": "Rotate the Screen Time passcode (the old one was used)",
                    "body": (
                        f"The time lock {name!r} texted Nathan his Screen Time passcode, so that code is burned. "
                        "Agents: bring this up at the start of every session until it's done. Nathan asked to be "
                        "peer-pressured into it. Rotation: generate a new random 4-digit code (never show it), "
                        "PUT /api/timelock/screen-time with X-API-KEY = TIMELOCK_ADMIN_API_KEY (from .env.prod on "
                        "the mini; the phone Shortcut key is refused), then on the phone (iPhone Mirroring) go to Settings, Screen Time, "
                        "Change Screen Time Passcode, using the old code from the time_lock row in the KPI DB and the new "
                        "one. See backend/app/routers/timelock.py."),
                })
            if resp.status_code >= 300:
                log.error("timelock: flightdeck capture failed %s %s", resp.status_code, resp.text[:200])
    except httpx.HTTPError as exc:
        log.error("timelock: flightdeck unreachable: %s", exc)


async def deliver_due() -> str:
    """Supervised loop body: text any secret whose countdown has finished."""
    if not kpi._KPI_POOL:
        return "skip: no pool"
    now = datetime.now(timezone.utc)
    async with kpi._KPI_POOL.acquire() as conn:
        rows = await conn.fetch(
            "SELECT name, secret FROM time_lock WHERE requested_at IS NOT NULL "
            "AND requested_at + make_interval(mins => delay_minutes) <= $1", now)
        for r in rows:
            # Clear the request first so a crash mid-send can't double-text.
            await conn.execute(
                "UPDATE time_lock SET requested_at = NULL, last_sent_at = $2 WHERE name = $1", r["name"], now)
            await imessage_service.send_alert(
                f"Your Screen Time code: {r['secret']}\n"
                "Heads up: this code is now burned. Your AIs will bug you until you rotate it.")
            await _file_rotate_task(r["name"])
            log.info("timelock: delivered %s", r["name"])
    return f"delivered {len(rows)}"


class SetRequest(BaseModel):
    secret: str = Field(min_length=1, max_length=64)
    delay_minutes: int = Field(default=20, ge=1, le=24 * 60)


def _verify_timelock_admin_key(x_api_key: Optional[str] = Header(None)) -> None:
    """Setting the code takes TIMELOCK_ADMIN_API_KEY, never the phone Shortcuts' key.

    The second check holds even if someone configures both variables with the same
    value: a key the phone carries must not be able to replace the locked code.
    """
    if not api_key_matches(x_api_key, "TIMELOCK_ADMIN_API_KEY") \
            or api_key_matches(x_api_key, "HEALTH_INGEST_API_KEY"):
        raise HTTPException(status_code=401, detail="Unauthorized")


@router.put("/{name}")
async def set_secret(name: str, body: SetRequest, _: None = Depends(_verify_timelock_admin_key)):
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.execute(
            """INSERT INTO time_lock (name, secret, delay_minutes, requested_at, updated_at)
               VALUES ($1, $2, $3, NULL, NOW())
               ON CONFLICT (name) DO UPDATE SET secret = EXCLUDED.secret,
                 delay_minutes = EXCLUDED.delay_minutes, requested_at = NULL, updated_at = NOW()""",
            name, body.secret, body.delay_minutes)
    return {"status": "ok", "summary": f"Time lock {name!r} set ({body.delay_minutes} min delay)."}
