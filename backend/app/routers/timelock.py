"""Time-locked secrets: the Screen Time passcode Nathan can only see after a wait.

KPI rider, same X-API-KEY as the phone Shortcuts. One phone Shortcut ("Unlock Code")
calls POST /api/timelock/{name}:

- first run: starts the countdown and says when the code unlocks
- run again before then: says how long is left
- run again after the delay: shows the secret, for REVEAL_WINDOW only; after that
  the next run starts a fresh countdown

PUT /api/timelock/{name} {"secret", "delay_minutes"?} sets or rotates a secret. That's
for setup and is done from the Mac, not the Shortcut, so the code never sits on the
phone. The secret is stored in plain text in the private KPI database; it guards a
4-digit Screen Time code, not anything sensitive.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.routers import kpi

router = APIRouter(prefix="/timelock", tags=["timelock"])

REVEAL_WINDOW = timedelta(minutes=15)

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS time_lock (
    name          TEXT PRIMARY KEY,
    secret        TEXT NOT NULL,
    delay_minutes INTEGER NOT NULL DEFAULT 20,
    requested_at  TIMESTAMPTZ,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


async def init_timelock_db() -> None:
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.execute(CREATE_SQL)


def lock_state(requested_at: Optional[datetime], delay: timedelta, now: datetime) -> str:
    """'idle' (no live request), 'waiting', or 'open' (inside the reveal window)."""
    if requested_at is None:
        return "idle"
    unlock = requested_at + delay
    if now < unlock:
        return "waiting"
    if now < unlock + REVEAL_WINDOW:
        return "open"
    return "idle"


def _local(t: datetime) -> str:
    t = t.astimezone(kpi.LOCAL_TZ)
    return f"{t:%-I:%M %p}"


@router.post("/{name}")
async def request_secret(name: str, _: None = Depends(kpi._verify_health_ingest_key)):
    now = datetime.now(timezone.utc)
    async with kpi._KPI_POOL.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT secret, delay_minutes, requested_at FROM time_lock WHERE name = $1", name)
        if not row:
            raise HTTPException(status_code=404, detail=f"No time lock named {name!r}.")
        delay = timedelta(minutes=row["delay_minutes"])
        state = lock_state(row["requested_at"], delay, now)
        if state == "idle":
            await conn.execute("UPDATE time_lock SET requested_at = $2 WHERE name = $1", name, now)
            unlock = now + delay
            return {"status": "started", "summary": (
                f"Countdown started. The code unlocks at {_local(unlock)} ({row['delay_minutes']} min). "
                "Run Unlock Code again then. Still want it?")}
        unlock = row["requested_at"] + delay
        if state == "waiting":
            mins = max(int((unlock - now).total_seconds() // 60) + 1, 1)
            return {"status": "waiting", "summary": f"Not yet. {mins} min left (unlocks at {_local(unlock)})."}
        closes = unlock + REVEAL_WINDOW
        return {"status": "open", "summary": f"Code: {row['secret']}\n(Visible until {_local(closes)}, then the wait restarts.)"}


class SetRequest(BaseModel):
    secret: str = Field(min_length=1, max_length=64)
    delay_minutes: int = Field(default=20, ge=1, le=24 * 60)


@router.put("/{name}")
async def set_secret(name: str, body: SetRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.execute(
            """INSERT INTO time_lock (name, secret, delay_minutes, requested_at, updated_at)
               VALUES ($1, $2, $3, NULL, NOW())
               ON CONFLICT (name) DO UPDATE SET secret = EXCLUDED.secret,
                 delay_minutes = EXCLUDED.delay_minutes, requested_at = NULL, updated_at = NOW()""",
            name, body.secret, body.delay_minutes)
    return {"status": "ok", "summary": f"Time lock {name!r} set ({body.delay_minutes} min delay)."}
