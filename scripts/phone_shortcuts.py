#!/usr/bin/env python3
"""Generate the phone Shortcuts for the food log (backend/app/routers/food.py) and the
spiritual log (backend/app/routers/spiritual.py).

    FOOD_API_KEY=<HEALTH_INGEST_API_KEY> python3 scripts/phone_shortcuts.py OUT_DIR [NAME ...]
    for f in OUT_DIR/*.shortcut; do shortcuts sign -m anyone -i "$f" -o "${f%.shortcut}.signed.shortcut"; done
    open "OUT_DIR/Log Food.signed.shortcut"   # then "Add Shortcut"; iCloud syncs it to the iPhone

The key is never committed: it is read from the environment and baked into the
generated files only. Each Shortcut shows the endpoint's `summary` (on success) or
`detail` (on error), so Siri reads back the result either way.

Every request carries `at` = the phone's Current Date as ISO 8601 with its UTC offset;
the server derives the food day from that, so the phone's timezone wins. Log Food and
Scan Food also ask which meal it was.
"""

import os
import plistlib
import sys
import uuid

BASE = os.getenv("PHONE_API_BASE", "https://nathanblatter.com/api")
OBJ = "￼"  # Shortcuts' inline-variable placeholder character


def _uuid() -> str:
    return str(uuid.uuid4()).upper()


def _out(name: str, uid: str) -> dict:
    return {"OutputName": name, "OutputUUID": uid, "Type": "ActionOutput"}


def _text(*parts) -> dict:
    """Text token: plain strings and (name, uuid) action outputs, concatenated."""
    s, attachments = "", {}
    for p in parts:
        if isinstance(p, tuple):
            attachments[f"{{{len(s)}, 1}}"] = _out(*p)
            s += OBJ
        else:
            s += p
    value = {"string": s}
    if attachments:
        value["attachmentsByRange"] = attachments
    return {"Value": value, "WFSerializationType": "WFTextTokenString"}


def _attach(name: str, uid: str) -> dict:
    return {"Value": _out(name, uid), "WFSerializationType": "WFTextTokenAttachment"}


def _dict(fields: dict) -> dict:
    return {"Value": {"WFDictionaryFieldValueItems": [
        {"WFItemType": 0, "WFKey": _text(k), "WFValue": v if isinstance(v, dict) else _text(v)}
        for k, v in fields.items()
    ]}, "WFSerializationType": "WFDictionaryFieldValue"}


def _action(ident: str, **params) -> tuple[dict, str]:
    uid = _uuid()
    return {"WFWorkflowActionIdentifier": f"is.workflow.actions.{ident}",
            "WFWorkflowActionParameters": {"UUID": uid, **params}}, uid


def _timestamp() -> tuple[list[dict], tuple[str, str]]:
    """Current Date -> ISO 8601 with time + offset. Returns (actions, output ref)."""
    now, now_uid = _action("date", WFDateActionMode="Current Date")
    fmt, fmt_uid = _action("format.date", WFDateFormatStyle="ISO 8601", WFISO8601IncludeTime=True,
                           WFDate=_text(("Date", now_uid)))
    return [now, fmt], ("Formatted Date", fmt_uid)


def _pick_meal() -> tuple[list[dict], tuple[str, str]]:
    items, items_uid = _action("list", WFItems=["Breakfast", "Lunch", "Dinner", "Snack"])
    pick, pick_uid = _action("choosefromlist", WFChooseFromListActionPrompt="Which meal?",
                             WFInput=_attach("List", items_uid))
    return [items, pick], ("Chosen Item", pick_uid)


def _request(key: str, method: str, path, body: dict | None = None) -> tuple[dict, str]:
    """`path` is a str or a tuple of _text() parts (to splice variables into the URL)."""
    url = _text(BASE, *path) if isinstance(path, tuple) else f"{BASE}{path}"
    params = {"ShowHeaders": True, "WFHTTPMethod": method, "WFURL": url,
              "WFHTTPHeaders": _dict({"X-API-KEY": key})}
    if body is not None:
        params["WFJSONValues"] = _dict(body)
    return _action("downloadurl", **params)


def _show_reply(req_uid: str) -> list[dict]:
    summary, s_uid = _action("getvalueforkey", WFGetDictionaryValueType="Value",
                             WFDictionaryKey="summary", WFInput=_attach("Contents of URL", req_uid))
    detail, d_uid = _action("getvalueforkey", WFGetDictionaryValueType="Value",
                            WFDictionaryKey="detail", WFInput=_attach("Contents of URL", req_uid))
    show, _ = _action("showresult", Text=_text(("Dictionary Value", s_uid), ("Dictionary Value", d_uid)))
    return [summary, detail, show]


def log_food(key: str) -> list[dict]:
    ask, ask_uid = _action("ask", WFInputType="Text", WFAskActionPrompt="What did you eat?")
    meal, meal_ref = _pick_meal()
    ts, ts_ref = _timestamp()
    req, req_uid = _request(key, "POST", "/food/log", {
        "text": _text(("Provided Input", ask_uid)),
        "meal": _text(meal_ref),
        "at": _text(ts_ref),
    })
    return [ask, *meal, *ts, req, *_show_reply(req_uid)]


def scan_food(key: str) -> list[dict]:
    scan, scan_uid = _action("scanbarcode")
    ask, ask_uid = _action("ask", WFInputType="Text", WFAskActionPrompt="How many servings?",
                           WFAskActionDefaultAnswer="1")
    meal, meal_ref = _pick_meal()
    ts, ts_ref = _timestamp()
    req, req_uid = _request(key, "POST", "/food/barcode", {
        "barcode": _text(("QR/Bar Code", scan_uid)),
        "servings": _text(("Provided Input", ask_uid)),
        "meal": _text(meal_ref),
        "at": _text(ts_ref),
    })
    return [scan, ask, *meal, *ts, req, *_show_reply(req_uid)]


def food_today(key: str) -> list[dict]:
    ts, ts_ref = _timestamp()
    req, req_uid = _request(key, "GET", ("/food/today?at=", ts_ref))
    return [*ts, req, *_show_reply(req_uid)]


def save_food(key: str) -> list[dict]:
    """Save a recipe or usual order once; Log Food then uses its exact numbers."""
    name, name_uid = _action("ask", WFInputType="Text",
                             WFAskActionPrompt="Name it (e.g. Mom's fairy rolls, My Chipotle bowl)")
    desc, desc_uid = _action("ask", WFInputType="Text", WFAllowsMultilineText=True,
                             WFAskActionPrompt="Paste the recipe (ingredients + amounts) or describe the order")
    srv, srv_uid = _action("ask", WFInputType="Text", WFAskActionDefaultAnswer="1",
                           WFAskActionPrompt="How many servings does it make? (1 for an order)")
    req, req_uid = _request(key, "POST", "/food/saved", {
        "name": _text(("Provided Input", name_uid)),
        "description": _text(("Provided Input", desc_uid)),
        "servings": _text(("Provided Input", srv_uid)),
    })
    return [name, desc, srv, req, *_show_reply(req_uid)]


def delete_food(key: str) -> list[dict]:
    """Pick one or more of today's/yesterday's entries (newest first) and delete them."""
    ts, ts_ref = _timestamp()
    get, get_uid = _request(key, "GET", ("/food/choices?at=", ts_ref))
    labels, labels_uid = _action("getvalueforkey", WFGetDictionaryValueType="Value",
                                 WFDictionaryKey="choices",
                                 WFInput=_attach("Contents of URL", get_uid))
    pick, pick_uid = _action("choosefromlist", WFChooseFromListActionPrompt="Delete which?",
                             WFChooseFromListActionSelectMultiple=True,
                             WFInput=_attach("Dictionary Value", labels_uid))
    req, req_uid = _request(key, "POST", "/food/delete", {
        "choice": _text(("Chosen Item", pick_uid)),
        "at": _text(ts_ref),
    })
    return [*ts, get, labels, pick, req, *_show_reply(req_uid)]


def church(key: str) -> list[dict]:
    """Sunday -> church; any other day -> a church activity (the server decides by the phone's date)."""
    ts, ts_ref = _timestamp()
    req, req_uid = _request(key, "POST", "/spiritual/church", {"at": _text(ts_ref)})
    return [*ts, req, *_show_reply(req_uid)]


def start_scripture(key: str) -> list[dict]:
    ts, ts_ref = _timestamp()
    req, req_uid = _request(key, "POST", "/spiritual/scripture/start", {"at": _text(ts_ref)})
    return [*ts, req, *_show_reply(req_uid)]


def end_scripture(key: str) -> list[dict]:
    ask, ask_uid = _action("ask", WFInputType="Text", WFAllowsMultilineText=True,
                           WFAskActionPrompt="What did you study? (e.g. Alma 32-34, faith)")
    ts, ts_ref = _timestamp()
    req, req_uid = _request(key, "POST", "/spiritual/scripture/end", {
        "notes": _text(("Provided Input", ask_uid)), "at": _text(ts_ref)})
    return [ask, *ts, req, *_show_reply(req_uid)]


def study_plan(key: str) -> list[dict]:
    """Show progress + today's reading, then optionally mark chapters read."""
    ts, ts_ref = _timestamp()
    get, get_uid = _request(key, "GET", ("/spiritual/plan?at=", ts_ref))
    summ, summ_uid = _action("getvalueforkey", WFGetDictionaryValueType="Value", WFDictionaryKey="summary",
                             WFInput=_attach("Contents of URL", get_uid))
    ask, ask_uid = _action("ask", WFInputType="Text", WFAskActionDefaultAnswer="",
                           WFAskActionPrompt=_text(("Dictionary Value", summ_uid),
                                                   "\n\nMark chapters read? (e.g. Alma 32-34). Leave blank to skip."))
    req, req_uid = _request(key, "POST", "/spiritual/plan/read", {
        "text": _text(("Provided Input", ask_uid)), "at": _text(ts_ref)})
    return [*ts, get, summ, ask, req, *_show_reply(req_uid)]


def new_study_plan(key: str) -> list[dict]:
    ask, ask_uid = _action("ask", WFInputType="Text", WFAskActionDefaultAnswer="90",
                           WFAskActionPrompt="Finish the Book of Mormon by? A date (Dec 31) or a number of days.")
    ts, ts_ref = _timestamp()
    req, req_uid = _request(key, "POST", "/spiritual/plan", {
        "finish": _text(("Provided Input", ask_uid)), "at": _text(ts_ref)})
    return [ask, *ts, req, *_show_reply(req_uid)]


def unlock_code(key: str) -> list[dict]:
    """Screen Time passcode time lock: first run starts a 20-min wait, a run after that reveals it."""
    req, req_uid = _request(key, "POST", "/timelock/screen-time")
    return [req, *_show_reply(req_uid)]


SHORTCUTS = {  # name -> (builder, icon color, glyph)
    "Log Food": (log_food, 4282601983, 59446),
    "Scan Food": (scan_food, 4282601983, 59511),
    "Food Today": (food_today, 4292093695, 59781),
    "Delete Food": (delete_food, 4271458815, 61440),
    "Save Food": (save_food, 463140863, 59784),
    "Church": (church, 2071128575, 59772),
    "Start Scripture": (start_scripture, 4251333119, 59511),
    "End Scripture": (end_scripture, 4251333119, 59446),
    "Study Plan": (study_plan, 2846468607, 59781),
    "New Study Plan": (new_study_plan, 2846468607, 61440),
    "Unlock Code": (unlock_code, 255, 59448),
}


def build(name: str, key: str) -> dict:
    builder, color, glyph = SHORTCUTS[name]
    return {
        "WFWorkflowActions": builder(key),
        "WFWorkflowClientVersion": "2607.0.2",
        "WFWorkflowIcon": {"WFWorkflowIconStartColor": color, "WFWorkflowIconGlyphNumber": glyph},
        "WFWorkflowImportQuestions": [],
        "WFWorkflowInputContentItemClasses": [],
        "WFWorkflowMinimumClientVersion": 900,
        "WFWorkflowMinimumClientVersionString": "900",
        "WFWorkflowOutputContentItemClasses": [],
        "WFWorkflowTypes": [],
        "WFWorkflowHasShortcutInputVariables": False,
    }


def main() -> None:
    key = os.getenv("FOOD_API_KEY")
    if not key or len(sys.argv) < 2:
        sys.exit(__doc__)
    out, names = sys.argv[1], sys.argv[2:] or list(SHORTCUTS)
    os.makedirs(out, exist_ok=True)
    for name in names:
        path = os.path.join(out, f"{name}.shortcut")
        with open(path, "wb") as f:
            plistlib.dump(build(name, key), f, fmt=plistlib.FMT_BINARY)
        print(path)


if __name__ == "__main__":
    main()
