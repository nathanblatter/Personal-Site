"""Claude usage section on /about.

The api never reads a transcript. A job on the host (app/claude_usage_scan.py
run as a script, portfolio-site-115) scans the transcript folders and POSTs
counts here; that payload is stored whole in claude_usage_scan and its days
are also written to claude_usage_days / claude_usage_breakdown_days, which is
the history that outlives the transcripts. GET /usage builds the public answer
from the stored scan plus that history.
"""
import os
import re
from datetime import datetime, timedelta, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from app.database import AsyncSessionLocal
from app.cache import cache
from app import models
from app.claude_usage_scan import (  # noqa: F401  (_project_key is part of this module's contract)
    SCAN_VERSION,
    _project_key,
    empty_scan,
    payload_to_scan,
)
from app.routers.kpi import _verify_health_ingest_key

router = APIRouter(prefix="/claude", tags=["claude"])

CACHE_TTL = 3600  # 1 hour
LOCAL_TZ = ZoneInfo(os.getenv("TZ", "America/Denver"))


# The one place to rename or hide a project in the public usage section on
# /about. Keys are the labels `_project_key` derives from a transcript
# directory (what an unlisted project shows as); the value is the name to
# show, or None to leave the project out of the list. Two keys given the same
# name are added together. A hidden project still counts in the totals, the
# heatmap and the per-model numbers: only its row in the project list goes.
PROJECT_LABELS: dict[str, str | None] = {
    "services-flightdeck": "flightdeck",
}

# Labels the old per-file rule wrote into claude_usage_breakdown_days for
# transcripts of subagents and workflows. Those rows cannot be traced back to
# the project that spawned them, so they are left out of the project list.
_LEGACY_JUNK_RE = re.compile(r"^(subagents|workflows|wf_.*)$")


def _display_name(key: str, home_users: frozenset[str] | set[str] = frozenset()) -> str | None:
    """Public name for a stored project label, or None when it is not a
    project: PROJECT_LABELS first, then the general rules."""
    if key in PROJECT_LABELS:
        return PROJECT_LABELS[key]
    if _LEGACY_JUNK_RE.match(key) or not any(c.isalnum() for c in key):
        return None
    if key in home_users:
        # Sessions started in the home directory itself (or ~/dev, ~/Desktop).
        return None
    for user in home_users:
        if key.startswith(f"{user}-"):
            key = key[len(user) + 1:]
            break
    return PROJECT_LABELS.get(key, key) if key else None


def _public_projects(projects: dict, home_users: frozenset[str] | set[str] = frozenset()) -> dict:
    """Regroup per-label aggregates under their public names, dropping the
    ones that are hidden or are not projects."""
    out: dict[str, dict] = {}
    for key, v in projects.items():
        name = _display_name(key, home_users)
        if name is None:
            continue
        if name not in out:
            out[name] = {"tokens": 0, "cost_cents": 0.0, "sessions": set(), "extra_sessions": 0, "days": {}}
        o = out[name]
        o["tokens"] += v["tokens"]
        o["cost_cents"] += v["cost_cents"]
        if isinstance(v["sessions"], set):
            o["sessions"] |= v["sessions"]
        else:
            o["extra_sessions"] += v["sessions"]
        o["extra_sessions"] += v.get("extra_sessions", 0)
        for day_str, dv in v["days"].items():
            od = o["days"].setdefault(day_str, {"tokens": 0, "cost_cents": 0.0})
            od["tokens"] += dv["tokens"]
            od["cost_cents"] += dv["cost_cents"]
    return out


def _week_key(day_str: str) -> str:
    """ISO year-week bucket for a YYYY-MM-DD date string, e.g. '2026-W31'."""
    iso = datetime.fromisoformat(day_str).isocalendar()
    return f"{iso[0]}-W{iso[1]:02d}"


def _sess_count(v: dict) -> int:
    """Session count for an aggregate whose live sessions are a set, plus any
    integer count merged in from DB-restored history (extra_sessions)."""
    s = v["sessions"]
    return (len(s) if isinstance(s, set) else s) + v.get("extra_sessions", 0)


def _build_result(
    days: dict, models_agg: dict, projects: dict,
    home_users: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """Convert raw aggregation dicts into the final API response shape."""
    projects = _public_projects(projects, home_users)
    sorted_day_keys = sorted(days.keys())
    days_list = [
        {
            "date": d,
            "tokens": days[d]["tokens"],
            "cost_cents": round(days[d]["cost_cents"]),
            "sessions": len(days[d]["sessions"]) if isinstance(days[d]["sessions"], set) else days[d]["sessions"],
        }
        for d in sorted_day_keys
    ]

    local_today = datetime.now(LOCAL_TZ).date()
    all_active = {d for d, v in days.items() if v["tokens"] > 0}

    streak = 0
    if days:
        current = local_today
        while current.isoformat() in all_active:
            streak += 1
            current = current - timedelta(days=1)

    # Longest historical run of consecutive active days (may differ from the
    # current running streak above).
    longest_streak = 0
    if all_active:
        run = 0
        prev_date = None
        for d in sorted(all_active):
            cur_date = datetime.fromisoformat(d).date()
            if prev_date is not None and cur_date == prev_date + timedelta(days=1):
                run += 1
            else:
                run = 1
            longest_streak = max(longest_streak, run)
            prev_date = cur_date

    total_tokens = sum(v["tokens"] for v in days.values())
    total_cost_cents = round(sum(v["cost_cents"] for v in days.values()))
    total_sessions = sum(
        len(v["sessions"]) if isinstance(v["sessions"], set) else v["sessions"]
        for v in days.values()
    )
    active_days = sum(1 for v in days.values() if v["tokens"] > 0)
    first_active_day = min(all_active) if all_active else None
    last_active_day = max(all_active) if all_active else None

    # Last-30-days vs all-time split (based on the days table, which already
    # includes DB-restored historical rows merged in by the caller).
    cutoff_30 = (local_today - timedelta(days=29)).isoformat()
    last_30_tokens = 0
    last_30_cost_cents = 0.0
    last_30_sessions = 0
    last_30_active_days = 0
    for d, v in days.items():
        if d < cutoff_30:
            continue
        last_30_tokens += v["tokens"]
        last_30_cost_cents += v["cost_cents"]
        last_30_sessions += len(v["sessions"]) if isinstance(v["sessions"], set) else v["sessions"]
        if v["tokens"] > 0:
            last_30_active_days += 1

    models_list = sorted(
        [
            {
                "name": k,
                "tokens": v["tokens"],
                "cost_cents": round(v["cost_cents"]),
                "sessions": _sess_count(v),
                "last_active": v["last_active"],
            }
            for k, v in models_agg.items()
        ],
        # Tokens, then name, break cost ties so the order never depends on
        # directory listing order (portfolio-site-146).
        key=lambda x: (-x["cost_cents"], -x["tokens"], x["name"]),
    )

    # Weekly buckets covering the trailing ~12 weeks, used to build a per-
    # project sparkline without shipping a full daily series for every project.
    cutoff_84 = local_today - timedelta(days=83)
    week_order: list[str] = []
    seen_weeks: set[str] = set()
    d = cutoff_84
    while d <= local_today:
        wk = _week_key(d.isoformat())
        if wk not in seen_weeks:
            seen_weeks.add(wk)
            week_order.append(wk)
        d += timedelta(days=1)
    cutoff_84_str = cutoff_84.isoformat()

    projects_full = []
    for k, v in projects.items():
        p_days = v["days"]
        active_day_count = sum(1 for pd in p_days.values() if pd["tokens"] > 0)
        last_active = max(p_days.keys()) if p_days else None

        p_last_30_tokens = 0
        p_last_30_cost_cents = 0.0
        weekly: dict[str, dict] = {}
        for day_str, day_v in p_days.items():
            if day_str >= cutoff_30:
                p_last_30_tokens += day_v["tokens"]
                p_last_30_cost_cents += day_v["cost_cents"]
            if day_str >= cutoff_84_str:
                wk = _week_key(day_str)
                if wk not in weekly:
                    weekly[wk] = {"tokens": 0, "cost_cents": 0.0}
                weekly[wk]["tokens"] += day_v["tokens"]
                weekly[wk]["cost_cents"] += day_v["cost_cents"]

        sparkline = [
            {
                "week": wk,
                "tokens": weekly.get(wk, {}).get("tokens", 0),
                "cost_cents": round(weekly.get(wk, {}).get("cost_cents", 0)),
            }
            for wk in week_order
        ]

        projects_full.append({
            "name": k,
            "tokens": v["tokens"],
            "cost_cents": round(v["cost_cents"]),
            "sessions": _sess_count(v),
            "active_days": active_day_count,
            "last_active": last_active,
            "last_30d_tokens": p_last_30_tokens,
            "last_30d_cost_cents": round(p_last_30_cost_cents),
            "sparkline": sparkline,
        })

    projects_list = sorted(
        projects_full, key=lambda x: (-x["cost_cents"], -x["tokens"], x["name"])
    )[:6]
    most_active_project = projects_list[0]["name"] if projects_list else None

    return {
        "days": days_list,
        "models": models_list,
        "projects": projects_list,
        "summary": {
            "total_tokens": total_tokens,
            "total_cost_cents": total_cost_cents,
            "total_sessions": total_sessions,
            "active_days": active_days,
            "streak": streak,
            "longest_streak": longest_streak,
            "first_active_day": first_active_day,
            "last_active_day": last_active_day,
            "most_active_project": most_active_project,
            "last_30_days": {
                "tokens": last_30_tokens,
                "cost_cents": round(last_30_cost_cents),
                "sessions": last_30_sessions,
                "active_days": last_30_active_days,
            },
        },
    }


def _snapshot_rows(scan: dict, now_iso: str) -> tuple[list[dict], list[dict]]:
    """Rows for claude_usage_days and claude_usage_breakdown_days from a scan."""
    def count(sessions) -> int:
        return len(sessions) if isinstance(sessions, set) else sessions

    day_rows = [
        {
            "date": d,
            "tokens": v["tokens"],
            "cost_cents": round(v["cost_cents"]),
            "sessions": count(v["sessions"]),
            "snapshotted_at": now_iso,
        }
        for d, v in scan["days"].items()
    ]

    # Per-project / per-model daily breakdowns (personal-site-57): summary
    # totals already survived JSONL pruning via ClaudeUsageDay; these rows let
    # sparklines/sessions/actives survive it too.
    breakdown_rows = []
    for kind, aggs in (("model", scan["models"]), ("project", scan["projects"])):
        for name, agg in aggs.items():
            for day_str, dv in agg.get("days", {}).items():
                breakdown_rows.append({
                    "date": day_str,
                    "kind": kind,
                    "name": name,
                    "tokens": dv["tokens"],
                    "cost_cents": round(dv["cost_cents"]),
                    "sessions": count(dv["sessions"]),
                    "snapshotted_at": now_iso,
                })
    return day_rows, breakdown_rows


def _merge_history(scan: dict, day_rows, breakdown_rows) -> tuple[dict, dict, dict]:
    """Add the days the database remembers and the scan no longer covers.

    `day_rows` are all ClaudeUsageDay rows; `breakdown_rows` the
    ClaudeUsageBreakdownDay rows for dates missing from the scan. Returns
    (days, models, projects) ready for `_build_result`; the scan's own model
    and project dicts are updated in place.
    """
    models_agg = scan["models"]
    projects = scan["projects"]

    merged_days = dict(scan["days"])  # start with live data
    for row in day_rows:
        if row.date not in merged_days:
            # Historical day no longer in JSONL — restore from DB
            merged_days[row.date] = {
                "tokens": row.tokens,
                "cost_cents": row.cost_cents,
                "sessions": row.sessions,  # int, not set
            }

    # Merge restored per-model/per-project history so breakdowns (sparklines,
    # sessions, active days, last-30d) match the restored summary totals.
    for r in breakdown_rows:
        if r.kind == "model":
            m = models_agg.setdefault(
                r.name, {"tokens": 0, "cost_cents": 0.0, "sessions": set(), "last_active": None, "days": {}}
            )
            m["tokens"] += r.tokens
            m["cost_cents"] += r.cost_cents
            m["extra_sessions"] = m.get("extra_sessions", 0) + r.sessions
            if m["last_active"] is None or r.date > m["last_active"]:
                m["last_active"] = r.date
        else:
            p = projects.setdefault(
                r.name, {"tokens": 0, "cost_cents": 0.0, "sessions": set(), "days": {}}
            )
            p["tokens"] += r.tokens
            p["cost_cents"] += r.cost_cents
            p["extra_sessions"] = p.get("extra_sessions", 0) + r.sessions
            pd = p["days"].setdefault(r.date, {"tokens": 0, "cost_cents": 0.0, "sessions": set()})
            pd["tokens"] += r.tokens
            pd["cost_cents"] += r.cost_cents

    return merged_days, models_agg, projects


def _home_users_in_history(labels: set[str]) -> set[str]:
    """Account names, worked out from saved project labels alone.

    Used only while no scan has ever been stored (between the deploy that took
    the transcripts away from this container and the host job's first push):
    the history tables do not record which labels are account names. A session
    started in the home directory is saved under the bare account name, and a
    project one level below it as `<account>-<project>`, so a label that
    prefixes another one that way is taken to be an account."""
    return {a for a in labels if any(b.startswith(f"{a}-") for b in labels)}


@router.get("/usage")
async def claude_usage():
    cached = await cache.get("claude:usage")
    if cached is not None:
        return cached

    async with AsyncSessionLocal() as session:
        stored = (await session.execute(
            select(models.ClaudeUsageScan).where(models.ClaudeUsageScan.id == 1)
        )).scalar_one_or_none()
        # Until the host job's first push there is no stored scan, and every
        # day comes from the history tables.
        scan = payload_to_scan(stored.payload) if stored else empty_scan()

        result = await session.execute(select(models.ClaudeUsageDay))
        db_rows = result.scalars().all()

        restored_dates = [row.date for row in db_rows if row.date not in scan["days"]]
        breakdown_rows = []
        if restored_dates:
            bres = await session.execute(
                select(models.ClaudeUsageBreakdownDay).where(
                    models.ClaudeUsageBreakdownDay.date.in_(restored_dates)
                )
            )
            breakdown_rows = bres.scalars().all()

    home_users = scan["home_users"]
    if stored is None:
        home_users = _home_users_in_history({r.name for r in breakdown_rows if r.kind == "project"})
    merged_days, models_agg, projects = _merge_history(scan, db_rows, breakdown_rows)
    result_data = _build_result(merged_days, models_agg, projects, home_users)
    await cache.set("claude:usage", result_data, ttl=CACHE_TTL)
    return result_data


# ── the host job's push ──────────────────────────────────────────────────────

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def _check_dates(days: dict) -> dict:
    for d in days:
        if not _DATE_RE.match(d):
            raise ValueError(f"not a YYYY-MM-DD date: {d!r}")
    return days


class _Counts(BaseModel):
    """Counts and nothing else: an unknown field is refused, so a push cannot
    carry transcript text into the database."""
    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(ge=0)
    cost_cents: float = Field(ge=0)
    sessions: int = Field(ge=0)


class _ModelScan(_Counts):
    last_active: Optional[str] = None
    days: dict[str, _Counts]

    _dates = field_validator("days")(_check_dates)


class _ProjectScan(BaseModel):
    model_config = ConfigDict(extra="forbid")

    tokens: int = Field(ge=0)
    cost_cents: float = Field(ge=0)
    days: dict[str, _Counts]

    _dates = field_validator("days")(_check_dates)


class _ProjectSessions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    projects: list[str] = Field(min_length=1)
    sessions: int = Field(ge=0)


class UsageScan(BaseModel):
    """What app/claude_usage_scan.py `scan_to_payload` builds."""
    model_config = ConfigDict(extra="forbid")

    version: int
    generated_at: str = Field(max_length=40)
    home_users: list[str]
    days: dict[str, _Counts] = Field(min_length=1)  # an empty scan would wipe the section
    models: dict[str, _ModelScan]
    projects: dict[str, _ProjectScan]
    project_sessions: list[_ProjectSessions]

    _dates = field_validator("days")(_check_dates)


@router.post("/usage", dependencies=[Depends(_verify_health_ingest_key)])
async def receive_usage_scan(body: UsageScan):
    """Store the host job's scan and add its days to the history tables."""
    if body.version != SCAN_VERSION:
        raise HTTPException(
            status_code=409,
            detail=f"scan version {body.version}, this server takes {SCAN_VERSION}: "
                   "reinstall the host job from the deployed commit",
        )

    payload = body.model_dump()
    now_iso = datetime.now(timezone.utc).isoformat()
    day_rows, breakdown_rows = _snapshot_rows(payload_to_scan(payload), now_iso)

    async with AsyncSessionLocal() as session:
        sstmt = pg_insert(models.ClaudeUsageScan).values(id=1, payload=payload, received_at=now_iso)
        sstmt = sstmt.on_conflict_do_update(
            index_elements=["id"],
            set_={"payload": sstmt.excluded.payload, "received_at": sstmt.excluded.received_at},
        )
        await session.execute(sstmt)

        stmt = pg_insert(models.ClaudeUsageDay)
        stmt = stmt.on_conflict_do_update(
            index_elements=["date"],
            set_={
                "tokens": stmt.excluded.tokens,
                "cost_cents": stmt.excluded.cost_cents,
                "sessions": stmt.excluded.sessions,
                "snapshotted_at": stmt.excluded.snapshotted_at,
            },
        )
        await session.execute(stmt, day_rows)
        if breakdown_rows:
            bstmt = pg_insert(models.ClaudeUsageBreakdownDay)
            bstmt = bstmt.on_conflict_do_update(
                index_elements=["date", "kind", "name"],
                set_={
                    "tokens": bstmt.excluded.tokens,
                    "cost_cents": bstmt.excluded.cost_cents,
                    "sessions": bstmt.excluded.sessions,
                    "snapshotted_at": bstmt.excluded.snapshotted_at,
                },
            )
            await session.execute(bstmt, breakdown_rows)
        await session.commit()

    # Bust cache so next GET reflects the new scan
    await cache.delete("claude:usage")
    return {"ok": True, "days": len(day_rows), "breakdown_rows": len(breakdown_rows)}
