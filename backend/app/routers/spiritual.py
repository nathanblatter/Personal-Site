"""Spiritual log — phone Shortcuts for church, scripture study and a reading plan.

Part of the KPI rider (it writes the existing church / scripture columns in
kpi_daily_log). Same X-API-KEY as the health Shortcuts. Every request carries
`at` (the phone's clock with its offset) so "today" and "Sunday" are the phone's.

    POST /api/spiritual/church            Sunday -> church=true; any other day -> church activity
    POST /api/spiritual/scripture/start   open a study session
    POST /api/spiritual/scripture/end     {notes} close it; scripture=true; marks plan chapters
    GET  /api/spiritual/plan?at=          plan progress + today's reading
    POST /api/spiritual/plan              {finish: "Dec 31" | "90"} start a Book of Mormon plan
    POST /api/spiritual/plan/read         {text: "Alma 32-34"} mark chapters read

Prayer stays on the existing /api/prayer (the "Pray" Shortcut).

Chapter references are parsed deterministically ("Alma 32-34", "1 Ne 3", "Helaman
5:12", "Words of Mormon"); only if that finds nothing in non-empty notes does the
food module's LLM helper get asked to pull references out of free text.
"""

from __future__ import annotations

import json
import logging
import math
import re
from datetime import date as date_type, datetime, timedelta
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.routers import food, kpi

log = logging.getLogger("spiritual")

router = APIRouter(prefix="/spiritual", tags=["spiritual"])

# Book of Mormon, in order: (name, chapters, aliases). 239 chapters.
BOOK_OF_MORMON = [
    ("1 Nephi", 22, ["1 ne", "1ne", "1st nephi", "first nephi", "i nephi"]),
    ("2 Nephi", 33, ["2 ne", "2ne", "2nd nephi", "second nephi", "ii nephi"]),
    ("Jacob", 7, ["jac"]),
    ("Enos", 1, []),
    ("Jarom", 1, []),
    ("Omni", 1, []),
    ("Words of Mormon", 1, ["w of m", "wom", "words of mormon"]),
    ("Mosiah", 29, ["mos"]),
    ("Alma", 63, []),
    ("Helaman", 16, ["hel", "hela"]),
    ("3 Nephi", 30, ["3 ne", "3ne", "3rd nephi", "third nephi", "iii nephi"]),
    ("4 Nephi", 1, ["4 ne", "4ne", "4th nephi", "fourth nephi", "iv nephi"]),
    ("Mormon", 9, ["morm"]),
    ("Ether", 15, ["eth"]),
    ("Moroni", 10, ["moro", "mni"]),
]
BOM_PLAN_NAME = "Book of Mormon"
BOM_CHAPTERS = [f"{b} {c}" for b, n, _ in BOOK_OF_MORMON for c in range(1, n + 1)]
_CHAPTER_COUNT = {b: n for b, n, _ in BOOK_OF_MORMON}

# alias -> canonical book; longest aliases first so "words of mormon" beats "mormon"
_ALIASES: dict[str, str] = {}
for _b, _n, _al in BOOK_OF_MORMON:
    for a in [_b.lower(), *_al]:
        _ALIASES[a] = _b
_ALIAS_RE = "|".join(sorted((re.escape(a).replace(r"\ ", r"\s*") for a in _ALIASES), key=len, reverse=True))
# "Alma 32", "Alma 32-34", "alma 32 to 34", "Alma 32:21", "Mosiah 4 and 5", "Alma 5, 7-9",
# or a bare one-chapter book ("Enos").
_RANGE = r"\d+(?::\d+)?(?:\s*(?:-|–|to|through|thru)\s*\d+(?::\d+)?)?"
_REF_RE = re.compile(
    # a list item can't be the number that starts "2 Nephi" / "3 Ne"
    rf"\b({_ALIAS_RE})\b\.?\s*((?:{_RANGE})(?:\s*(?:,|&|and)\s*{_RANGE}(?!\s*(?:nephi|ne)\b))*)?",
    re.IGNORECASE,
)
_PART_RE = re.compile(r"(\d+)(?::\d+)?(?:\s*(?:-|–|to|through|thru)\s*(\d+)(?::\d+)?)?")

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS spiritual_log (
    id          BIGSERIAL PRIMARY KEY,
    kind        TEXT NOT NULL,              -- church | church_activity | scripture
    date        DATE NOT NULL,
    started_at  TIMESTAMPTZ NOT NULL,
    ended_at    TIMESTAMPTZ,
    minutes     INTEGER,
    notes       TEXT
);
CREATE INDEX IF NOT EXISTS spiritual_log_date_idx ON spiritual_log (date);
CREATE TABLE IF NOT EXISTS study_plan (
    id          BIGSERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    start_date  DATE NOT NULL,
    end_date    DATE NOT NULL,
    chapters    JSONB NOT NULL,
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS study_plan_read (
    plan_id     BIGINT NOT NULL REFERENCES study_plan(id) ON DELETE CASCADE,
    chapter     TEXT NOT NULL,
    read_on     DATE NOT NULL,
    PRIMARY KEY (plan_id, chapter)
);
"""

MAX_SESSION = timedelta(hours=6)  # an unclosed "start" older than this is abandoned


async def init_spiritual_db() -> None:
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.execute(CREATE_SQL)
        await conn.execute("ALTER TABLE kpi_daily_log ADD COLUMN IF NOT EXISTS church_activity INTEGER")
        await conn.execute("ALTER TABLE kpi_daily_log ADD COLUMN IF NOT EXISTS scripture_minutes INTEGER")


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------

def parse_references(text: str) -> list[str]:
    """Free text -> canonical Book of Mormon chapters, in reading order, deduped.
    Out-of-range chapters are clamped away; a bare one-chapter book counts."""
    found: set[str] = set()
    for m in _REF_RE.finditer(text or ""):
        alias = re.sub(r"\s+", " ", m.group(1).lower()).strip()
        book = _ALIASES.get(alias) or _ALIASES.get(alias.replace(" ", ""))
        if not book:
            continue
        n = _CHAPTER_COUNT[book]
        if not m.group(2):
            if n == 1:
                found.add(f"{book} 1")
            continue
        for part in _PART_RE.finditer(m.group(2)):
            lo = int(part.group(1))
            hi = int(part.group(2)) if part.group(2) else lo
            if hi < lo:
                lo, hi = hi, lo
            for c in range(max(lo, 1), min(hi, n) + 1):
                found.add(f"{book} {c}")
    order = {ch: i for i, ch in enumerate(BOM_CHAPTERS)}
    return sorted(found, key=order.__getitem__)


def compress(chapters: list[str]) -> str:
    """['Alma 32','Alma 33','Alma 34','Ether 1'] -> 'Alma 32–34, Ether 1'."""
    out: list[str] = []
    i = 0
    while i < len(chapters):
        book, c = chapters[i].rsplit(" ", 1)
        start = end = int(c)
        while i + 1 < len(chapters):
            nb, nc = chapters[i + 1].rsplit(" ", 1)
            if nb == book and int(nc) == end + 1:
                end += 1
                i += 1
            else:
                break
        out.append(f"{book} {start}" if start == end else f"{book} {start}–{end}")
        i += 1
    return ", ".join(out)


def parse_finish(raw: str, today: date_type) -> date_type:
    """'90' / '90 days' / 'Dec 31' / '12/31' / '2027-03-01' -> a future date."""
    s = (raw or "").strip()
    m = re.fullmatch(r"(\d{1,4})\s*(d|days?)?", s, re.IGNORECASE)
    if m:
        days = int(m.group(1))
        if not 1 <= days <= 2000:
            raise HTTPException(status_code=400, detail="Pick between 1 and 2000 days.")
        return today + timedelta(days=days - 1)
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%b %d %Y", "%B %d %Y", "%b %d, %Y", "%B %d, %Y"):
        try:
            d = datetime.strptime(s, fmt).date()
            break
        except ValueError:
            d = None
    else:
        d = None
    if d is None:
        for fmt in ("%m/%d", "%b %d", "%B %d"):
            try:
                d = datetime.strptime(s, fmt).date().replace(year=today.year)
                if d < today:
                    d = d.replace(year=today.year + 1)
                break
            except ValueError:
                continue
    if d is None or d < today:
        raise HTTPException(status_code=400, detail=f"Couldn't read {raw!r}. Try a number of days or a date like Dec 31.")
    return d


def plan_progress(chapters: list[str], read: set[str], start: date_type, end: date_type,
                  today: date_type) -> dict:
    total = len(chapters)
    days = (end - start).days + 1
    elapsed = min(max((today - start).days + 1, 0), days)
    per_day = total / days
    expected = min(total, math.ceil(per_day * elapsed))
    done = sum(1 for c in chapters if c in read)
    unread = [c for c in chapters if c not in read]
    todays_n = max(expected - done, 0) if expected > done else max(math.ceil(per_day), 1)
    return {
        "total": total, "read": done, "expected": expected, "per_day": round(per_day, 2),
        "days_left": max((end - today).days + 1, 0), "behind": max(expected - done, 0),
        "ahead": max(done - expected, 0), "next": unread[:todays_n],
        "pct": round(100 * done / total) if total else 0,
    }


def progress_line(name: str, p: dict, end: date_type) -> str:
    pace = ("on pace" if not p["behind"] and not p["ahead"]
            else f"{p['ahead']} ahead" if p["ahead"] else f"{p['behind']} behind")
    head = f"{name}: {p['read']}/{p['total']} chapters ({p['pct']}%), {pace}. Finish by {end:%b} {end.day}."
    if p["read"] >= p["total"]:
        return f"{name}: all {p['total']} chapters read! 🎉"
    return f"{head}\nNext: {compress(p['next'])}" if p["next"] else head


# ---------------------------------------------------------------------------
# Plan storage
# ---------------------------------------------------------------------------

async def _active_plan(conn) -> Optional[dict]:
    row = await conn.fetchrow(
        "SELECT id, name, start_date, end_date, chapters FROM study_plan WHERE active ORDER BY id DESC LIMIT 1")
    if not row:
        return None
    plan = dict(row)
    plan["chapters"] = json.loads(plan["chapters"]) if isinstance(plan["chapters"], str) else plan["chapters"]
    read = await conn.fetch("SELECT chapter FROM study_plan_read WHERE plan_id = $1", plan["id"])
    plan["read"] = {r["chapter"] for r in read}
    return plan


async def _mark(conn, plan: dict, chapters: list[str], day: date_type) -> list[str]:
    new = [c for c in chapters if c in plan["chapters"] and c not in plan["read"]]
    if new:
        await conn.executemany(
            "INSERT INTO study_plan_read (plan_id, chapter, read_on) VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
            [(plan["id"], c, day) for c in new])
        plan["read"].update(new)
    return new


async def _extract(text: str) -> list[str]:
    """Deterministic parse; LLM only as a fallback for free-form notes."""
    refs = parse_references(text)
    if refs or not (text or "").strip():
        return refs
    try:
        reply, _ = await food._llm(
            text, "Extract Book of Mormon chapter references from the user's study notes. "
                  "Reply with ONLY JSON: {\"refs\": [\"Alma 32\", \"Alma 33-34\"]}. "
                  "Use full book names. If none, {\"refs\": []}.")
        data = food._json_obj(reply) or {}
        return parse_references("; ".join(str(r) for r in data.get("refs", [])))
    except HTTPException:
        return []


async def _mark_and_report(conn, text: str, day: date_type) -> str:
    plan = await _active_plan(conn)
    if not plan:
        return ""
    new = await _mark(conn, plan, await _extract(text), day)
    p = plan_progress(plan["chapters"], plan["read"], plan["start_date"], plan["end_date"], day)
    marked = f"Marked {compress(new)} read.\n" if new else ""
    return marked + progress_line(plan["name"], p, plan["end_date"])


async def _set_kpi(conn, day: date_type, sql_set: str, *args) -> None:
    await conn.execute("INSERT INTO kpi_daily_log (date) VALUES ($1) ON CONFLICT (date) DO NOTHING", day)
    await conn.execute(f"UPDATE kpi_daily_log SET {sql_set} WHERE date = $1", day, *args)


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------

class AtRequest(BaseModel):
    at: Optional[str] = None


class EndRequest(BaseModel):
    notes: str = Field(default="", max_length=4000)
    at: Optional[str] = None


class PlanRequest(BaseModel):
    finish: str = Field(min_length=1, max_length=40)
    at: Optional[str] = None


class ReadRequest(BaseModel):
    text: str = Field(default="", max_length=4000)
    at: Optional[str] = None


def _when(at: Optional[str]) -> datetime:
    return food.parse_client_time(at, datetime.now(kpi.LOCAL_TZ))


@router.post("/church")
async def church(body: AtRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    now = _when(body.at)
    day = now.date()
    sunday = day.weekday() == 6
    async with kpi._KPI_POOL.acquire() as conn:
        if sunday:
            await _set_kpi(conn, day, "church = TRUE")
        else:
            await _set_kpi(conn, day, "church_activity = COALESCE(church_activity, 0) + 1")
        await conn.execute(
            "INSERT INTO spiritual_log (kind, date, started_at) VALUES ($1, $2, $3)",
            "church" if sunday else "church_activity", day, now)
        week = await conn.fetchval(
            "SELECT count(*) FROM spiritual_log WHERE kind = 'church_activity' AND date > $1::date - 7 AND date <= $1::date", day)
    pretty = f"{day:%a %b} {day.day}"
    summary = (f"Logged church for Sunday, {day:%b} {day.day}. ⛪" if sunday
               else f"Logged a church activity ({pretty}). {week} this week.")
    return {"status": "ok", "kind": "church" if sunday else "church_activity",
            "date": day.isoformat(), "summary": summary}


@router.post("/scripture/start")
async def scripture_start(body: AtRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    now = _when(body.at)
    async with kpi._KPI_POOL.acquire() as conn:
        open_row = await conn.fetchrow(
            "SELECT started_at FROM spiritual_log WHERE kind = 'scripture' AND ended_at IS NULL "
            "AND started_at > $1 ORDER BY started_at DESC LIMIT 1", now - MAX_SESSION)
        if open_row:
            mins = int((now - open_row["started_at"]).total_seconds() // 60)
            return {"status": "already", "summary": f"Already studying ({mins} min so far). Run End Scripture when you're done."}
        await conn.execute(
            "INSERT INTO spiritual_log (kind, date, started_at) VALUES ('scripture', $1, $2)", now.date(), now)
        plan = await _active_plan(conn)
    nxt = ""
    if plan:
        p = plan_progress(plan["chapters"], plan["read"], plan["start_date"], plan["end_date"], now.date())
        if p["next"]:
            nxt = f"\nToday's reading: {compress(p['next'])}"
    return {"status": "ok", "summary": f"Scripture study started at {now:%-I:%M %p}. 📖{nxt}"}


@router.post("/scripture/end")
async def scripture_end(body: EndRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    now = _when(body.at)
    notes = body.notes.strip()
    async with kpi._KPI_POOL.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, started_at FROM spiritual_log WHERE kind = 'scripture' AND ended_at IS NULL "
            "AND started_at > $1 ORDER BY started_at DESC LIMIT 1", now - MAX_SESSION)
        if row:
            mins = max(int(round((now - row["started_at"]).total_seconds() / 60)), 1)
            day = row["started_at"].astimezone(now.tzinfo).date()
            await conn.execute(
                "UPDATE spiritual_log SET ended_at = $2, minutes = $3, notes = $4 WHERE id = $1",
                row["id"], now, mins, notes or None)
        else:  # no timer running: still count the study, just without a duration
            mins, day = 0, now.date()
            await conn.execute(
                "INSERT INTO spiritual_log (kind, date, started_at, ended_at, minutes, notes) "
                "VALUES ('scripture', $1, $2, $2, 0, $3)", day, now, notes or None)
        await _set_kpi(conn, day, "scripture = TRUE, scripture_minutes = COALESCE(scripture_minutes, 0) + $2", mins)
        plan_text = await _mark_and_report(conn, notes, day)
    head = f"Studied {mins} min. 📖" if mins else "Scripture study logged (no timer was running). 📖"
    return {"status": "ok", "minutes": mins, "summary": "\n".join(x for x in (head, plan_text) if x)}


@router.get("/plan")
async def plan_status(at: Optional[str] = None, _: None = Depends(kpi._verify_health_ingest_key)):
    today = _when(at).date()
    async with kpi._KPI_POOL.acquire() as conn:
        plan = await _active_plan(conn)
    if not plan:
        return {"status": "none", "summary": "No study plan yet. Run New Study Plan to start one."}
    p = plan_progress(plan["chapters"], plan["read"], plan["start_date"], plan["end_date"], today)
    return {"status": "ok", "progress": p, "summary": progress_line(plan["name"], p, plan["end_date"])}


@router.post("/plan")
async def plan_create(body: PlanRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    today = _when(body.at).date()
    end = parse_finish(body.finish, today)
    async with kpi._KPI_POOL.acquire() as conn:
        async with conn.transaction():
            await conn.execute("UPDATE study_plan SET active = FALSE WHERE active")
            await conn.execute(
                "INSERT INTO study_plan (name, start_date, end_date, chapters) VALUES ($1, $2, $3, $4::jsonb)",
                BOM_PLAN_NAME, today, end, json.dumps(BOM_CHAPTERS))
        plan = await _active_plan(conn)
    p = plan_progress(plan["chapters"], plan["read"], today, end, today)
    return {"status": "ok", "summary": (
        f"New plan: the Book of Mormon ({len(BOM_CHAPTERS)} chapters) by {end:%b} {end.day}, {end.year}. "
        f"That's about {p['per_day']:g} chapters a day.\nToday: {compress(p['next'])}")}


@router.post("/plan/read")
async def plan_read(body: ReadRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    today = _when(body.at).date()
    async with kpi._KPI_POOL.acquire() as conn:
        plan = await _active_plan(conn)
        if not plan:
            return {"status": "none", "summary": "No study plan yet. Run New Study Plan to start one."}
        text = body.text.strip()
        new = await _mark(conn, plan, await _extract(text), today) if text else []
    p = plan_progress(plan["chapters"], plan["read"], plan["start_date"], plan["end_date"], today)
    lead = (f"Marked {compress(new)} read.\n" if new
            else "Nothing new to mark.\n" if text else "")
    return {"status": "ok", "summary": lead + progress_line(plan["name"], p, plan["end_date"])}
