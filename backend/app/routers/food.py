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
    POST   /api/food/saved    {"name": "Mom's fairy rolls", "description": recipe/order, "servings"?: 24}
    GET    /api/food/saved    -> saved foods (per-serving nutrition)

Saved foods are recipes and usual orders whose per-serving nutrition is worked out
once, at save time. /log hands the list to the model, which answers
{"saved_id", "servings"} for anything that matches; the numbers then come from the
DB (scaled), not from a fresh guess.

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
from typing import Optional, Union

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
CREATE TABLE IF NOT EXISTS food_saved (
    id           BIGSERIAL PRIMARY KEY,
    name         TEXT NOT NULL,
    description  TEXT NOT NULL,
    servings     NUMERIC NOT NULL DEFAULT 1,
    serving_desc TEXT NOT NULL,
    calories     INTEGER NOT NULL,
    protein_g    NUMERIC NOT NULL DEFAULT 0,
    carbs_g      NUMERIC NOT NULL DEFAULT 0,
    fat_g        NUMERIC NOT NULL DEFAULT 0,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE UNIQUE INDEX IF NOT EXISTS food_saved_name_idx ON food_saved (lower(name));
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


def _json_obj(text: str) -> Optional[dict]:
    """First {...} object in a model reply, tolerating code fences or prose."""
    if not text:
        return None
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end <= start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def saved_item(food: dict, servings) -> dict:
    """A saved food scaled to `servings` -> a log item with the stored numbers."""
    n = _num(servings) or 1.0
    unit = food["serving_desc"]
    return normalize_item({
        "name": food["name"],
        "quantity": unit if n == 1 else f"{n:g} × {unit}",
        "calories": food["calories"] * n,
        "protein_g": float(food["protein_g"]) * n,
        "carbs_g": float(food["carbs_g"]) * n,
        "fat_g": float(food["fat_g"]) * n,
    }, "saved")


def parse_llm_items(text: str, source: str, saved: Optional[dict] = None) -> list[dict]:
    """Pull the items list out of a model reply, tolerating code fences or prose.
    Items of the form {"saved_id": 3, "servings": 2} resolve against `saved`
    ({id: row}); an unknown saved_id falls back to whatever numbers came with it."""
    data = _json_obj(text)
    raw_items = data.get("items") if isinstance(data, dict) else None
    if not isinstance(raw_items, list):
        return []
    out = []
    for r in raw_items:
        sid = r.get("saved_id") if isinstance(r, dict) else None
        try:
            food = (saved or {}).get(int(sid)) if sid is not None else None
        except (TypeError, ValueError):
            food = None
        item = saved_item(food, r.get("servings", 1)) if food else normalize_item(r, source)
        if item:
            out.append(item)
    return out


_WORD_SERVINGS = {"half": 0.5, "quarter": 0.25, "third": 1 / 3, "one": 1, "two": 2,
                  "three": 3, "four": 4, "a": 1, "an": 1, "½": 0.5, "¼": 0.25, "¾": 0.75}


def parse_servings(raw) -> float:
    """'1', '0.5', '1/2', '1 1/2', 'half', '½', 2 -> float in (0, 50]. Bad -> 400."""
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return 1.0
    if isinstance(raw, (int, float)) and not isinstance(raw, bool):
        n = float(raw)
    else:
        txt = str(raw).strip().lower()
        n = 0.0
        for tok in txt.replace("-", " ").split():
            if re.fullmatch(r"\d+/\d+", tok):
                a, b = tok.split("/")
                n += int(a) / int(b) if int(b) else 0
            elif re.fullmatch(r"\d*\.?\d+", tok):
                n += float(tok)
            elif tok in _WORD_SERVINGS:
                n += _WORD_SERVINGS[tok]
    if not 0 < n <= 50:
        raise HTTPException(status_code=400, detail=f"Servings like 1, 0.5, 1/2 or half, not {raw!r}.")
    return n


def is_store_barcode(code: str) -> bool:
    """In-store / random-weight codes (UPC-A or EAN starting with 2, EAN-8 starting
    with 2) are reused by different stores for different things, so Open Food Facts
    data for them is unreliable (a Costco bagel came back as sea-buckthorn juice)."""
    digits = code.lstrip("0")
    return bool(digits) and digits[0] == "2" and len(digits) in (8, 12, 13)


def macros_disagree(item: dict) -> bool:
    """Stated kcal vs 4/4/9 from the macros. Off by 35% (and 40+ kcal) -> bad data."""
    kcal = item["calories"]
    from_macros = 4 * float(item["protein_g"]) + 4 * float(item["carbs_g"]) + 9 * float(item["fat_g"])
    return abs(kcal - from_macros) > max(40.0, 0.35 * kcal)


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


async def _claude(user: str, system: str = SYSTEM_PROMPT) -> str:
    key = os.getenv("ANTHROPIC_API_KEY", "")
    if not key:
        raise RuntimeError("ANTHROPIC_API_KEY not set")
    async with httpx.AsyncClient(timeout=45.0) as client:
        resp = await client.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            # Haiku 5.5 thinks by default and thinking counts against max_tokens:
            # at 1024 it truncated the JSON about half the time (2026-11-29).
            # Low effort plus headroom keeps it quick and complete.
            json={"model": FOOD_MODEL, "max_tokens": 8000, "system": system,
                  "output_config": {"effort": "low"},
                  "messages": [{"role": "user", "content": user}]},
        )
        resp.raise_for_status()
        data = resp.json()
        if data.get("stop_reason") in ("max_tokens", "refusal"):
            raise RuntimeError(f"model stopped early ({data.get('stop_reason')})")
        return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


async def _ollama(user: str, system: str = SYSTEM_PROMPT) -> str:
    async with httpx.AsyncClient(timeout=120.0) as client:
        resp = await client.post(f"{OLLAMA_URL}/api/chat", json={
            "model": FOOD_OLLAMA_MODEL, "stream": False, "format": "json",
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
        })
        resp.raise_for_status()
        return resp.json().get("message", {}).get("content", "")


SAVED_PROMPT_HEADER = """Saved foods (recipes and usual orders) with exact per-serving nutrition.
When the text refers to one of these (even loosely: "one of mom's rolls", "my usual
Chipotle"), output {"saved_id": <id>, "servings": <how many servings eaten>} for that
item instead of estimating it. Everything else, estimate normally."""


def saved_prompt_block(saved: dict) -> str:
    if not saved:
        return ""
    lines = [f"- id {f['id']}: {f['name']}: 1 serving = {f['serving_desc']} "
             f"({f['calories']} kcal)" for f in saved.values()]
    return SAVED_PROMPT_HEADER + "\n" + "\n".join(lines)


async def _llm(user: str, system: str) -> tuple[str, str]:
    provider = "ollama" if FOOD_PROVIDER == "ollama" else "claude"
    try:
        reply = await (_ollama(user, system) if provider == "ollama" else _claude(user, system))
    except Exception as exc:  # network / auth / model errors -> 502 to the Shortcut
        log.exception("food LLM call failed")
        raise HTTPException(status_code=502, detail=f"Estimator unavailable: {exc}") from exc
    return reply, provider


async def estimate(text: str, saved: Optional[dict] = None) -> list[dict]:
    block = saved_prompt_block(saved or {})
    user = f"{block}\n\nWhat I ate: {text}" if block else text
    reply, provider = await _llm(user, SYSTEM_PROMPT)
    return parse_llm_items(reply, provider, saved)


SAVE_PROMPT = """You compute nutrition for a saved food in a personal calorie log.
You get a name, a description (a home recipe with ingredients and amounts, or a
restaurant order with its build), and how many servings it makes. For recipes, total
every ingredient using USDA values, then divide by servings. For restaurant orders,
use the chain's published per-ingredient numbers when you know them (e.g. Chipotle),
counting "double" items twice.

Reply with ONLY this JSON (numbers are PER SERVING):
{"serving_desc": "1 roll (about 60 g)", "calories": 180, "protein_g": 5.1,
 "carbs_g": 28.0, "fat_g": 5.5, "note": "one short sentence on assumptions"}"""


async def compute_saved(name: str, description: str, servings: float) -> dict:
    reply, _ = await _llm(
        f"Name: {name}\nServings it makes: {servings:g}\nDescription:\n{description}", SAVE_PROMPT)
    data = _json_obj(reply)
    item = normalize_item({**(data or {}), "name": name}, "saved") if data else None
    if not item or item["calories"] <= 0:
        log.warning("compute_saved: unusable reply for %r: %.500s", name, reply)
        raise HTTPException(status_code=422, detail="Couldn't work out nutrition for that. Add amounts?")
    item["serving_desc"] = str((data or {}).get("serving_desc") or "1 serving")[:100]
    item["note"] = str((data or {}).get("note") or "")[:300]
    return item


async def lookup_barcode(code: str, servings: float) -> dict:
    if is_store_barcode(code):
        raise HTTPException(status_code=422, detail=(
            "That's a store-label barcode (bakery, deli, meat counter), so the public database "
            "can't be trusted for it. Use Log Food and describe it instead."))
    async with httpx.AsyncClient(timeout=15.0, headers={"User-Agent": "PersonalFoodLog/1.0"}) as client:
        resp = await client.get(OFF_URL.format(code=code), params={"fields": OFF_FIELDS})
    if resp.status_code == 404:
        raise HTTPException(status_code=404, detail=f"Barcode {code} not in Open Food Facts. Try Log Food and describe it.")
    resp.raise_for_status()
    data = resp.json()
    item = off_product_to_item(data.get("product") or {}, servings) if data.get("status") == 1 else None
    if not item:
        raise HTTPException(status_code=404, detail=f"No nutrition data for barcode {code}. Try Log Food and describe it.")
    if macros_disagree(item):
        log.warning("barcode %s: inconsistent OFF data %s", code, item)
        raise HTTPException(status_code=422, detail=(
            f"The database entry for this barcode looks wrong ({item['name']}: {item['calories']} kcal, "
            "but the macros don't add up). Use Log Food and describe it instead."))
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


_SAVED_COLS = "id, name, servings, serving_desc, calories, protein_g, carbs_g, fat_g"


async def _load_saved() -> dict:
    async with kpi._KPI_POOL.acquire() as conn:
        rows = await conn.fetch(f"SELECT {_SAVED_COLS} FROM food_saved ORDER BY name")
    return {r["id"]: dict(r) for r in rows}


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
    servings: Union[float, str, None] = None  # Shortcut sends text: "1", "1/2", "half"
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
    items = await estimate(text, await _load_saved())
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
    servings = parse_servings(body.servings)
    item = await lookup_barcode(code, servings)
    meal = clean_meal(body.meal, at.time())
    await _insert([item], meal, f"barcode {code} × {servings:g}", code, at)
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


class SaveRequest(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(min_length=1, max_length=8000)
    servings: Optional[str] = None  # Shortcut text; "24", "about 2 dozen" -> 24


def saved_summary(name: str, item: dict, servings: float) -> str:
    per = (f"1 serving = {item['serving_desc']}: {item['calories']} kcal · "
           f"P {float(item['protein_g']):g}g · C {float(item['carbs_g']):g}g · F {float(item['fat_g']):g}g")
    makes = f" (recipe makes {servings:g})" if servings != 1 else ""
    note = f"\n{item['note']}" if item.get("note") else ""
    return f"Saved {name}{makes}.\n{per}{note}\n\nLog it with Log Food, e.g. “one {name}”."


@router.post("/saved")
async def save_food(body: SaveRequest, _: None = Depends(kpi._verify_health_ingest_key)):
    name = body.name.strip()
    servings = _num(body.servings) if body.servings else 1.0
    if servings <= 0 or servings > 500:
        servings = 1.0
    item = await compute_saved(name, body.description.strip(), servings)
    async with kpi._KPI_POOL.acquire() as conn:
        await conn.execute(
            """INSERT INTO food_saved (name, description, servings, serving_desc, calories,
                                       protein_g, carbs_g, fat_g)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
               ON CONFLICT ((lower(name))) DO UPDATE SET
                 name = EXCLUDED.name, description = EXCLUDED.description,
                 servings = EXCLUDED.servings, serving_desc = EXCLUDED.serving_desc,
                 calories = EXCLUDED.calories, protein_g = EXCLUDED.protein_g,
                 carbs_g = EXCLUDED.carbs_g, fat_g = EXCLUDED.fat_g, updated_at = NOW()""",
            name, body.description.strip(), Decimal(str(servings)), item["serving_desc"],
            item["calories"], item["protein_g"], item["carbs_g"], item["fat_g"])
    log.info("food saved %r: %s kcal/serving", name, item["calories"])
    return {"status": "ok", "name": name, "per_serving": _row_out(item),
            "summary": saved_summary(name, item, servings)}


@router.get("/saved")
async def list_saved(_: None = Depends(kpi._verify_health_ingest_key)):
    saved = await _load_saved()
    lines = [f"• {f['name']}: {f['serving_desc']} = {f['calories']} kcal" for f in saved.values()]
    return {"saved": [_row_out(f) for f in saved.values()],
            "summary": "\n".join(["Saved foods:", *lines]) if lines else "No saved foods yet."}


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
