"""Food log — Nathan's self-hosted MyFitnessPal replacement (flightdeck: food-tracker).

Internal rider, not part of the recruiting site. The phone talks to it through iOS
Shortcuts ("Log Food", "Scan Food", "Food Today", "Undo Food"), authenticated with
the same X-API-KEY as the other health Shortcuts (HEALTH_INGEST_API_KEY).

    POST   /api/food/log      {"text": "two eggs and toast", "meal"?: "breakfast", "at"?: ISO}
    POST   /api/food/barcode  {"barcode": "0123...", "servings"?: 1, "meal"?: ..., "at"?: ISO}
    GET    /api/food/today?at=ISO  -> that day's entries + totals
    DELETE /api/food/last?at=ISO   -> undo the most recent log (all items it created)
    GET    /api/food/choices?at=ISO -> pick-list labels for today + yesterday, newest first
    POST   /api/food/delete   {"choice": "<one or more labels, newline-separated>", "at"?: ISO}

`at` is the phone's clock with its UTC offset (Shortcuts "Current Date" formatted ISO
8601, e.g. 2026-11-28T23:01:00-08:00). The food day is the calendar date in *that*
offset, so travelling doesn't push a late snack into tomorrow. Without `at` the server
falls back to its own clock in kpi.LOCAL_TZ.

Free text is turned into per-item nutrition by an LLM (FOOD_PROVIDER=claude|ollama,
default claude on FOOD_MODEL). Barcodes go to Open Food Facts, which is free and
exact for packaged food. Every response carries a `summary` string the Shortcut
shows (and Siri reads) as-is.

Rows live in the KPI database next to kpi_daily_log, so the daily health ontology
can join on date.
"""

from __future__ import annotations

import json
import logging
import os
import re
import uuid
from datetime import date as date_type, datetime, time as time_type, timedelta
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

import httpx
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.routers import kpi

log = logging.getLogger("food")

router = APIRouter(prefix="/food", tags=["food"])

FOOD_PROVIDER = os.getenv("FOOD_PROVIDER", "claude").lower()
FOOD_MODEL = os.getenv("FOOD_MODEL", "claude-haiku-5-5")
FOOD_OLLAMA_MODEL = os.getenv("FOOD_OLLAMA_MODEL", "llama3.2:3b")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://host.docker.internal:11434")
GOAL_KCAL = int(os.getenv("FOOD_GOAL_KCAL", "2200"))
GOAL_PROTEIN_G = int(os.getenv("FOOD_GOAL_PROTEIN_G", "160"))

MEALS = ("breakfast", "lunch", "dinner", "snack")
MAX_CLOCK_SKEW = timedelta(hours=36)  # reject phone times this far from the server's
MAX_ITEM_KCAL = 5000  # sanity cap: one LLM hallucination shouldn't wreck a day
OFF_URL = "https://world.openfoodfacts.org/api/v2/product/{code}.json"
OFF_FIELDS = "product_name,brands,serving_size,nutriments"

CREATE_SQL = """
CREATE TABLE IF NOT EXISTS food_log (
    id          BIGSERIAL PRIMARY KEY,
    batch_id    UUID NOT NULL,
    logged_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    date        DATE NOT NULL,
    meal        TEXT NOT NULL,
    name        TEXT NOT NULL,
    quantity    TEXT,
    calories    INTEGER NOT NULL,
    protein_g   NUMERIC NOT NULL DEFAULT 0,
    carbs_g     NUMERIC NOT NULL DEFAULT 0,
    fat_g       NUMERIC NOT NULL DEFAULT 0,
    source      TEXT NOT NULL,
    raw_input   TEXT,
    barcode     TEXT
);
CREATE INDEX IF NOT EXISTS food_log_date_idx ON food_log (date);
CREATE INDEX IF NOT EXISTS food_log_logged_at_idx ON food_log (logged_at);
"""


async def init_food_db() -> None:
    """Called from the app lifespan after kpi.init_kpi_db() has built the pool."""
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.execute(CREATE_SQL)


# ---------------------------------------------------------------------------
# Pure helpers (unit-tested)
# ---------------------------------------------------------------------------

def _num(raw) -> float:
    """Forgiving non-negative number: 12, "12", "12.5g", "~300 kcal" -> float."""
    if isinstance(raw, bool) or raw is None:
        return 0.0
    if isinstance(raw, (int, float)):
        return max(0.0, float(raw))
    m = re.search(r"\d+(?:\.\d+)?", str(raw))
    return float(m.group()) if m else 0.0


def _grams(raw) -> Decimal:
    return Decimal(str(_num(raw))).quantize(Decimal("0.1"), rounding=ROUND_HALF_UP)


def normalize_item(raw: dict, source: str) -> Optional[dict]:
    """One model/API item -> a row dict, or None if it has no usable name."""
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("name") or "").strip()[:200]
    if not name:
        return None
    qty = raw.get("quantity")
    return {
        "name": name,
        "quantity": str(qty).strip()[:100] if qty not in (None, "") else None,
        "calories": int(round(min(_num(raw.get("calories")), MAX_ITEM_KCAL))),
        "protein_g": _grams(raw.get("protein_g")),
        "carbs_g": _grams(raw.get("carbs_g")),
        "fat_g": _grams(raw.get("fat_g")),
        "source": source,
    }


def parse_llm_items(text: str, source: str) -> list[dict]:
    """Pull the items list out of a model reply, tolerating code fences or prose."""
    if not text:
        return []
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return []
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return []
    raw_items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return []
    return [i for i in (normalize_item(r, source) for r in raw_items) if i]


def off_product_to_item(product: dict, servings: float) -> Optional[dict]:
    """Open Food Facts product -> item. Prefers per-serving values, falls back to 100 g."""
    n = product.get("nutriments") or {}
    name = " ".join(
        p for p in (str(product.get("brands") or "").split(",")[0].strip(),
                    str(product.get("product_name") or "").strip()) if p
    )
    if not name:
        return None
    if n.get("energy-kcal_serving") is not None:
        suffix, unit = "_serving", product.get("serving_size") or "1 serving"
    elif n.get("energy-kcal_100g") is not None:
        suffix, unit = "_100g", "100 g"
    else:
        return None
    s = servings if servings > 0 else 1.0
    qty = unit if s == 1 else f"{s:g} × {unit}"
    return normalize_item({
        "name": name,
        "quantity": qty,
        "calories": _num(n.get(f"energy-kcal{suffix}")) * s,
        "protein_g": _num(n.get(f"proteins{suffix}")) * s,
        "carbs_g": _num(n.get(f"carbohydrates{suffix}")) * s,
        "fat_g": _num(n.get(f"fat{suffix}")) * s,
    }, "openfoodfacts")


def parse_client_time(raw: Optional[str], server_now: datetime) -> datetime:
    """Phone timestamp -> aware datetime in the phone's own offset.

    Naive times are read as kpi.LOCAL_TZ; '+' that arrived as a space in a query
    string is repaired. Empty -> server_now. Garbage or wild skew -> 400.
    """
    if raw is None or not str(raw).strip():
        return server_now
    s = str(raw).strip()
    if "T" in s:  # a '+05:30' offset decoded from a query string arrives as ' 05:30'
        s = s.replace(" ", "+")
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        at = datetime.fromisoformat(s)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"Bad timestamp: {raw!r}")
    if at.tzinfo is None:
        at = at.replace(tzinfo=kpi.LOCAL_TZ)
    if abs(at - server_now) > MAX_CLOCK_SKEW:
        raise HTTPException(status_code=400, detail=f"Timestamp {raw!r} is too far from now.")
    return at


def infer_meal(now: time_type) -> str:
    if now < time_type(10, 30):
        return "breakfast"
    if now < time_type(14, 30):
        return "lunch"
    if now < time_type(17, 0):
        return "snack"
    return "dinner"


def clean_meal(meal: Optional[str], now: time_type) -> str:
    m = (meal or "").strip().lower()
    return m if m in MEALS else infer_meal(now)


def totals(rows: list[dict]) -> dict:
    return {
        "calories": sum(int(r["calories"]) for r in rows),
        "protein_g": round(sum(float(r["protein_g"]) for r in rows), 1),
        "carbs_g": round(sum(float(r["carbs_g"]) for r in rows), 1),
        "fat_g": round(sum(float(r["fat_g"]) for r in rows), 1),
    }


NOTHING_TO_DELETE = "Nothing logged today or yesterday"


def choice_label(row: dict, today: date_type) -> str:
    """'Today dinner · Double-Double · 670 kcal  #3'. The trailing #id is what
    /delete parses back, so names may contain anything (even '#')."""
    when = "Today" if row["date"] == today else "Yesterday"
    name = row["name"] if len(row["name"]) <= 42 else row["name"][:41] + "…"
    return f"{when} {row['meal']} · {name} · {row['calories']} kcal  #{row['id']}"


def parse_choice_ids(choice: str) -> list[int]:
    """Ids from one or many picked labels (Shortcuts joins a multi-pick with newlines)."""
    return sorted({int(m) for m in re.findall(r"#(\d+)\s*$", choice or "", re.M)})


def _macro_line(t: dict) -> str:
    return f"{t['calories']} kcal · P {t['protein_g']:g}g · C {t['carbs_g']:g}g · F {t['fat_g']:g}g"


def day_line(day: dict) -> str:
    left = GOAL_KCAL - day["calories"]
    budget = f"{left} kcal left" if left >= 0 else f"{-left} kcal over"
    return (f"Today: {day['calories']} / {GOAL_KCAL} kcal ({budget}) · "
            f"protein {day['protein_g']:g} / {GOAL_PROTEIN_G}g")


def logged_summary(items: list[dict], day: dict) -> str:
    lines = [f"• {i['name']}" + (f" ({i['quantity']})" if i.get("quantity") else "")
             + f": {i['calories']} kcal" for i in items]
    return "\n".join(["Logged " + _macro_line(totals(items)), *lines, "", day_line(day)])


def today_summary(rows: list[dict], day: dict) -> str:
    if not rows:
        return "Nothing logged yet today. " + day_line(day)
    out = [day_line(day), f"C {day['carbs_g']:g}g · F {day['fat_g']:g}g"]
    for meal in MEALS:
        group = [r for r in rows if r["meal"] == meal]
        if group:
            out += ["", f"{meal.title()} — {totals(group)['calories']} kcal"]
            out += [f"• {r['name']}: {r['calories']}" for r in group]
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Estimation
# ---------------------------------------------------------------------------

SYSTEM_PROMPT = """You are a nutrition estimator for a personal calorie log.
The user describes what they ate, often by voice dictation. Split it into individual
foods and estimate realistic nutrition for the stated or typical US portion. Prefer
USDA reference values; for restaurant or chain items use the chain's published numbers
when you know them. If a quantity is missing, assume one normal adult serving and say
so in "quantity".

Reply with ONLY this JSON, no prose:
{"items": [{"name": "Scrambled eggs", "quantity": "2 large", "calories": 180,
  "protein_g": 12.6, "carbs_g": 1.2, "fat_g": 13.4}]}
If the text is not food, reply {"items": []}."""


async def _claude(user: str) -> str:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": FOOD_MODEL, "max_tokens": 1024, "system": SYSTEM_PROMPT,
                  "messages": [{"role": "user", "content": user}]},
        )
        resp.raise_for_status()
        return "".join(b.get("text", "") for b in resp.json().get("content", []))


async def _ollama(user: str) -> str:
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(f"{OLLAMA_URL}/api/chat", json={
            "model": FOOD_OLLAMA_MODEL, "stream": False, "format": "json",
            "messages": [{"role": "system", "content": SYSTEM_PROMPT},
                         {"role": "user", "content": user}],
        })
        resp.raise_for_status()
        return resp.json().get("message", {}).get("content", "")


async def estimate(text: str) -> list[dict]:
    provider = "ollama" if FOOD_PROVIDER == "ollama" else "claude"
    try:
        reply = await (_ollama(text) if provider == "ollama" else _claude(text))
    except Exception as exc:  # network / auth / model errors -> 502 to the Shortcut
        log.exception("food estimate failed")
        raise HTTPException(status_code=502, detail=f"Estimator unavailable: {exc}") from exc
    return parse_llm_items(reply, provider)


async def lookup_barcode(code: str, servings: float) -> dict:
    async with httpx.AsyncClient(timeout=15.0, headers={"User-Agent": "PersonalFoodLog/1.0"}) as client:
        resp = await client.get(OFF_URL.format(code=code), params={"fields": OFF_FIELDS})
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=f"Barcode {code} not in Open Food Facts. Try Log Food and describe it.")
    resp.raise_for_status()
    data = resp.json()
    item = off_product_to_item(data.get("product") or {}, servings) if data.get("status") == 1 else None
    if not item:
        raise HTTPException(status_code=404, detail=f"No nutrition data for barcode {code}. Try Log Food and describe it.")
    return item


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

_ROW_COLS = "id, meal, name, quantity, calories, protein_g, carbs_g, fat_g, source"


def _now_local() -> datetime:
    return datetime.now(kpi.LOCAL_TZ)


async def _insert(items: list[dict], meal: str, raw: str, barcode: Optional[str],
                  at: datetime) -> None:
    now = at
    batch = uuid.uuid4()
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.executemany(
            """INSERT INTO food_log (batch_id, logged_at, date, meal, name, quantity, calories,
                                     protein_g, carbs_g, fat_g, source, raw_input, barcode)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)""",
            [(batch, now, now.date(), meal, i["name"], i["quantity"], i["calories"],
              i["protein_g"], i["carbs_g"], i["fat_g"], i["source"], raw, barcode) for i in items],
        )


async def _day_rows(day: date_type) -> list[dict]:
    async with kpi._KPI_POOL.acquire() as conn:
        rows = await conn.fetch(
            f"SELECT {_ROW_COLS} FROM food_log WHERE date = $1 ORDER BY logged_at, id", day)
    return [dict(r) for r in rows]


def _row_out(r: dict) -> dict:
    return {**r, "protein_g": float(r["protein_g"]), "carbs_g": float(r["carbs_g"]),
            "fat_g": float(r["fat_g"])}


# ---------------------------------------------------------------------------
# Routes (mounted at /api, beside the other Shortcut ingest routes)
# ---------------------------------------------------------------------------

class LogRequest(BaseModel):
    text: str = Field(min_length=1, max_length=2000)
    meal: Optional[str] = None
    at: Optional[str] = None


class BarcodeRequest(BaseModel):
    barcode: str = Field(min_length=6, max_length=32)
    servings: float = Field(default=1.0, gt=0, le=50)
    meal: Optional[str] = None
    at: Optional[str] = None


async def _respond_logged(items: list[dict], meal: str, at: datetime) -> dict:
    rows = await _day_rows(at.date())
    day = totals(rows)
    return {"status": "ok", "date": at.date().isoformat(), "meal": meal, "items": [_row_out(i) for i in items],
            "today": day, "summary": logged_summary(items, day)}


@router.post("/log")
async def log_food(body: LogRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    text = body.text.strip()
    if not text:
        raise HTTPException(status_code=400, detail="Say what you ate.")
    items = await estimate(text)
    if not items:
        raise HTTPException(status_code=422, detail=f"Couldn't find any food in: {text!r}")
    at = parse_client_time(body.at, _now_local())
    meal = clean_meal(body.meal, at.time())
    await _insert(items, meal, text, None, at)
    log.info("food log %s %s: %d item(s), %d kcal", at.isoformat(), meal, len(items),
             totals(items)["calories"])
    return await _respond_logged(items, meal, at)


@router.post("/barcode")
async def log_barcode(body: BarcodeRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    code = re.sub(r"\D", "", body.barcode)
    if len(code) < 6:
        raise HTTPException(status_code=400, detail="That doesn't look like a barcode.")
    at = parse_client_time(body.at, _now_local())
    item = await lookup_barcode(code, body.servings)
    meal = clean_meal(body.meal, at.time())
    await _insert([item], meal, f"barcode {code} × {body.servings:g}", code, at)
    return await _respond_logged([item], meal, at)


@router.get("/today")
async def food_today(at: Optional[str] = None,
                     _: None = Depends(kpi._verify_health_ingest_key)):
    today = parse_client_time(at, _now_local()).date()
    rows = await _day_rows(today)
    day = totals(rows)
    return {"date": today.isoformat(), "goal_kcal": GOAL_KCAL, "goal_protein_g": GOAL_PROTEIN_G,
            "totals": day, "entries": [_row_out(r) for r in rows],
            "summary": today_summary(rows, day)}


@router.get("/choices")
async def delete_choices(at: Optional[str] = None,
                         _: None = Depends(kpi._verify_health_ingest_key)):
    today = parse_client_time(at, _now_local()).date()
    async with kpi._KPI_POOL.acquire() as conn:
        rows = await conn.fetch(
            "SELECT id, date, meal, name, calories FROM food_log WHERE date IN ($1, $2) "
            "ORDER BY logged_at DESC, id DESC", today, today - timedelta(days=1))
    labels = [choice_label(dict(r), today) for r in rows]
    return {"choices": labels or [NOTHING_TO_DELETE]}


class DeleteRequest(BaseModel):
    choice: str = Field(max_length=20000)
    at: Optional[str] = None


@router.post("/delete")
async def delete_entries(body: DeleteRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    day_of = parse_client_time(body.at, _now_local()).date()
    ids = parse_choice_ids(body.choice)
    removed = []
    if ids:
        async with kpi._KPI_POOL.acquire() as conn:
            removed = await conn.fetch(
                "DELETE FROM food_log WHERE id = ANY($1::bigint[]) RETURNING name, calories", ids)
    day = totals(await _day_rows(day_of))
    if not removed:
        return {"status": "empty", "removed": [], "today": day, "summary": "Nothing deleted."}
    lines = [f"• {r['name']} ({r['calories']} kcal)" for r in removed]
    return {"status": "ok", "removed": [dict(r) for r in removed], "today": day,
            "summary": "\n".join(["Deleted:", *lines, "", day_line(day)])}


@router.delete("/last")
async def undo_last(at: Optional[str] = None,
                    _: None = Depends(kpi._verify_health_ingest_key)):
    day_of = parse_client_time(at, _now_local()).date()
    async with kpi._KPI_POOL.acquire() as conn:
        removed = await conn.fetch(
            """DELETE FROM food_log WHERE batch_id = (
                   SELECT batch_id FROM food_log ORDER BY logged_at DESC, id DESC LIMIT 1)
               RETURNING name, calories""")
    rows = await _day_rows(day_of)
    day = totals(rows)
    if not removed:
        return {"status": "empty", "removed": [], "today": day, "summary": "Nothing to undo."}
    names = ", ".join(r["name"] for r in removed)
    kcal = sum(r["calories"] for r in removed)
    return {"status": "ok", "removed": [dict(r) for r in removed], "today": day,
            "summary": f"Removed {names} ({kcal} kcal).\n{day_line(day)}"}
