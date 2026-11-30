"""Food log: pure parsing/summary helpers plus the routes with the DB and estimator stubbed."""

from datetime import datetime, time, timezone, timedelta
from decimal import Decimal

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers import food


# --- parsing -----------------------------------------------------------------

def test_parse_llm_items_tolerates_fences_and_strings():
    reply = """```json
{"items": [{"name": "Scrambled eggs", "quantity": "2 large", "calories": "180 kcal",
  "protein_g": 12.6, "carbs_g": "1.2g", "fat_g": 13.4},
 {"name": "", "calories": 50}]}
```"""
    items = food.parse_llm_items(reply, "claude")
    assert len(items) == 1  # nameless item dropped
    egg = items[0]
    assert egg["calories"] == 180
    assert egg["carbs_g"] == Decimal("1.2")
    assert egg["source"] == "claude"


def test_parse_llm_items_garbage_is_empty():
    assert food.parse_llm_items("I can't help with that", "claude") == []
    assert food.parse_llm_items('{"items": "nope"}', "claude") == []
    assert food.parse_llm_items('{"items": [', "claude") == []


def test_normalize_caps_and_clamps():
    item = food.normalize_item({"name": "x", "calories": 99999, "protein_g": -5}, "claude")
    assert item["calories"] == food.MAX_ITEM_KCAL
    assert item["protein_g"] == Decimal("0.0")


def test_off_prefers_serving_and_scales():
    product = {"brands": "Fairlife, Coca-Cola", "product_name": "Core Power",
               "serving_size": "414 ml",
               "nutriments": {"energy-kcal_serving": 230, "proteins_serving": 42,
                              "carbohydrates_serving": 9, "fat_serving": 3.5,
                              "energy-kcal_100g": 55}}
    item = food.off_product_to_item(product, 2)
    assert item["name"] == "Fairlife Core Power"
    assert item["calories"] == 460
    assert item["protein_g"] == Decimal("84.0")
    assert item["quantity"] == "2 × 414 ml"


def test_off_falls_back_to_100g_and_rejects_empty():
    item = food.off_product_to_item(
        {"product_name": "Oats", "nutriments": {"energy-kcal_100g": 379, "proteins_100g": 13}}, 1)
    assert (item["calories"], item["quantity"]) == (379, "100 g")
    assert food.off_product_to_item({"product_name": "Mystery", "nutriments": {}}, 1) is None


def test_meal_inference():
    assert food.infer_meal(time(7, 0)) == "breakfast"
    assert food.infer_meal(time(12, 0)) == "lunch"
    assert food.infer_meal(time(15, 30)) == "snack"
    assert food.infer_meal(time(19, 0)) == "dinner"
    assert food.clean_meal("Dinner", time(8, 0)) == "dinner"
    assert food.clean_meal("brunch", time(8, 0)) == "breakfast"


def test_summaries():
    rows = [{"meal": "breakfast", "name": "Eggs", "quantity": "2", "calories": 180,
             "protein_g": Decimal("12.6"), "carbs_g": Decimal("1"), "fat_g": Decimal("13")}]
    day = food.totals(rows)
    assert day == {"calories": 180, "protein_g": 12.6, "carbs_g": 1.0, "fat_g": 13.0}
    s = food.today_summary(rows, day)
    assert "Breakfast — 180 kcal" in s and f"{food.GOAL_KCAL - 180} kcal left" in s
    assert "Nothing logged" in food.today_summary([], food.totals([]))
    assert "Eggs (2): 180 kcal" in food.logged_summary(rows, day)


# --- phone timestamps ----------------------------------------------------------

SERVER_NOW = datetime(2026, 11, 29, 0, 5, tzinfo=timezone(timedelta(hours=-7)))  # MST


def test_client_time_keeps_phone_offset_for_the_day():
    at = food.parse_client_time("2026-11-28T23:05:00-08:00", SERVER_NOW)
    assert at.date().isoformat() == "2026-11-28"  # Pacific night, not Mountain tomorrow
    assert food.infer_meal(at.time()) == "dinner"


def test_client_time_fallbacks_and_repairs():
    assert food.parse_client_time(None, SERVER_NOW) is SERVER_NOW
    assert food.parse_client_time("", SERVER_NOW) is SERVER_NOW
    z = food.parse_client_time("2026-11-29T07:05:00Z", SERVER_NOW)
    assert z.utcoffset() == timedelta(0)
    plus = food.parse_client_time("2026-11-29T12:35:00 05:30", SERVER_NOW)  # '+' lost in a query
    assert plus.utcoffset() == timedelta(hours=5, minutes=30)
    naive = food.parse_client_time("2026-11-29T00:01:00", SERVER_NOW)
    assert naive.tzinfo is not None


def test_client_time_rejects_garbage_and_skew():
    from fastapi import HTTPException
    for bad in ("yesterday-ish", "2026-11-01T12:00:00-07:00"):
        with pytest.raises(HTTPException):
            food.parse_client_time(bad, SERVER_NOW)


# --- routes ------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    store: list[dict] = []

    async def fake_insert(items, meal, raw, barcode, at):
        store.extend({**i, "meal": meal, "id": len(store) + 1, "at": at} for i in items)

    async def fake_rows(day):
        return [r for r in store if r["at"].date() == day]

    async def fake_saved():
        return {}

    monkeypatch.setattr(food, "_load_saved", fake_saved)

    async def fake_estimate(text, saved=None):
        return [food.normalize_item({"name": "Banana", "calories": 105, "carbs_g": 27}, "claude")]

    monkeypatch.setenv("HEALTH_INGEST_API_KEY", "k")
    monkeypatch.setattr(food, "_insert", fake_insert)
    monkeypatch.setattr(food, "_day_rows", fake_rows)
    monkeypatch.setattr(food, "estimate", fake_estimate)
    app = FastAPI()
    app.include_router(food.router, prefix="/api")
    return TestClient(app)


def test_log_requires_key(client):
    assert client.post("/api/food/log", json={"text": "banana"}).status_code == 401


def test_log_then_today(client):
    h = {"X-API-KEY": "k"}
    r = client.post("/api/food/log", json={"text": "a banana", "meal": "snack"}, headers=h)
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["meal"] == "snack"
    assert body["today"]["calories"] == 105
    assert body["summary"].startswith("Logged 105 kcal")

    t = client.get("/api/food/today", headers=h).json()
    assert t["totals"]["calories"] == 105
    assert "Snack — 105 kcal" in t["summary"]


def test_log_no_food_is_422(client, monkeypatch):
    async def none(text, saved=None):
        return []
    monkeypatch.setattr(food, "estimate", none)
    r = client.post("/api/food/log", json={"text": "hello"}, headers={"X-API-KEY": "k"})
    assert r.status_code == 422


def test_phone_day_is_used_end_to_end(client, monkeypatch):
    monkeypatch.setattr(food, "_now_local", lambda: SERVER_NOW)
    h = {"X-API-KEY": "k"}
    r = client.post("/api/food/log", headers=h,
                    json={"text": "chips", "at": "2026-11-28T23:05:00-08:00"}).json()
    assert (r["date"], r["meal"]) == ("2026-11-28", "dinner")
    # Server's own "today" (Nov 29 MST) is empty; the phone's Nov 28 has the chips.
    assert client.get("/api/food/today", headers=h).json()["totals"]["calories"] == 0
    t = client.get("/api/food/today", headers=h, params={"at": "2026-11-28T23:06:00-08:00"}).json()
    assert t["totals"]["calories"] == 105


# --- pick-to-delete ----------------------------------------------------------

def test_choice_labels_round_trip_ids():
    from datetime import date
    today = date(2026, 11, 29)
    a = food.choice_label({"id": 3, "date": today, "meal": "dinner",
                           "name": "Burger #1 combo", "calories": 670}, today)
    b = food.choice_label({"id": 12, "date": date(2026, 11, 28), "meal": "snack",
                           "name": "x" * 80, "calories": 150}, today)
    assert a == "Today dinner · Burger #1 combo · 670 kcal  #3"
    assert b.startswith("Yesterday snack · ") and "…" in b
    assert food.parse_choice_ids(a) == [3]                 # '#1' inside the name is ignored
    assert food.parse_choice_ids(a + "\n" + b) == [3, 12]  # multi-select joins with newlines
    assert food.parse_choice_ids(food.NOTHING_TO_DELETE) == []
    assert food.parse_choice_ids("") == []


def test_delete_with_nothing_picked_is_a_noop(client):
    r = client.post("/api/food/delete", headers={"X-API-KEY": "k"},
                    json={"choice": food.NOTHING_TO_DELETE})
    assert r.status_code == 200 and r.json()["summary"] == "Nothing deleted."


# --- saved foods ---------------------------------------------------------------

ROLLS = {"id": 7, "name": "Mom's fairy rolls", "servings": Decimal("24"),
         "serving_desc": "1 roll", "calories": 180, "protein_g": Decimal("4.0"),
         "carbs_g": Decimal("27.0"), "fat_g": Decimal("6.0")}


def test_saved_reference_uses_stored_numbers_scaled():
    reply = '{"items": [{"saved_id": 7, "servings": 2}, {"name": "Turkey", "calories": 200}]}'
    rolls, turkey = food.parse_llm_items(reply, "claude", {7: ROLLS})
    assert (rolls["name"], rolls["calories"], rolls["source"]) == ("Mom's fairy rolls", 360, "saved")
    assert rolls["protein_g"] == Decimal("8.0") and rolls["quantity"] == "2 × 1 roll"
    assert turkey["source"] == "claude"


def test_unknown_saved_id_falls_back_to_estimate():
    reply = '{"items": [{"saved_id": 99, "name": "Roll", "calories": 150}]}'
    (item,) = food.parse_llm_items(reply, "claude", {7: ROLLS})
    assert (item["name"], item["calories"], item["source"]) == ("Roll", 150, "claude")


def test_saved_prompt_lists_ids():
    block = food.saved_prompt_block({7: ROLLS})
    assert "id 7: Mom's fairy rolls: 1 serving = 1 roll (180 kcal)" in block
    assert food.saved_prompt_block({}) == ""


# --- barcode hardening (first real day, 2026-11-29) ----------------------------

def test_parse_servings_forms():
    assert food.parse_servings("1") == 1
    assert food.parse_servings("1/2") == 0.5
    assert food.parse_servings("1 1/2") == 1.5
    assert food.parse_servings("half") == 0.5
    assert food.parse_servings("½") == 0.5
    assert food.parse_servings(2) == 2
    assert food.parse_servings(None) == 1 and food.parse_servings("") == 1
    import pytest as _p
    from fastapi import HTTPException
    for bad in ("lots", "0", "999"):
        with _p.raises(HTTPException):
            food.parse_servings(bad)


def test_store_barcodes_detected():
    assert food.is_store_barcode("0000020292010")   # the Costco bagel (EAN-8 2xxxxxxx)
    assert food.is_store_barcode("212345678905")    # UPC-A random-weight
    assert food.is_store_barcode("2012345678901")   # EAN-13 in-store
    assert not food.is_store_barcode("0811620022118")  # fairlife
    assert not food.is_store_barcode("3017620422003")  # Nutella
    assert not food.is_store_barcode("012000001291")   # Pepsi-style UPC


def test_macro_consistency_check():
    bad = {"calories": 300, "protein_g": Decimal("0.9"), "carbs_g": Decimal("4.5"), "fat_g": Decimal("1.1")}
    good = {"calories": 150, "protein_g": Decimal("30"), "carbs_g": Decimal("4"), "fat_g": Decimal("2.5")}
    zero = {"calories": 0, "protein_g": Decimal("0"), "carbs_g": Decimal("0"), "fat_g": Decimal("0")}
    assert food.macros_disagree(bad)
    assert not food.macros_disagree(good) and not food.macros_disagree(zero)
