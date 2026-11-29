"""Food log: pure parsing/summary helpers plus the routes with the DB and estimator stubbed."""

from datetime import time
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


# --- routes ------------------------------------------------------------------

@pytest.fixture
def client(monkeypatch):
    store: list[dict] = []

    async def fake_insert(items, meal, raw, barcode):
        store.extend({**i, "meal": meal, "id": len(store) + 1} for i in items)

    async def fake_rows(day):
        return list(store)

    async def fake_estimate(text):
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
    async def none(text):
        return []
    monkeypatch.setattr(food, "estimate", none)
    r = client.post("/api/food/log", json={"text": "hello"}, headers={"X-API-KEY": "k"})
    assert r.status_code == 422
