#!/usr/bin/env python3
"""Generate the phone Shortcuts for the food log (backend/app/routers/food.py).

    FOOD_API_KEY=<HEALTH_INGEST_API_KEY> python3 scripts/food_shortcuts.py OUT_DIR
    for f in OUT_DIR/*.shortcut; do shortcuts sign -m anyone -i "$f" -o "${f%.shortcut}.signed.shortcut"; done
    open "OUT_DIR/Log Food.signed.shortcut"   # then "Add Shortcut"; iCloud syncs it to the iPhone

The key is never committed: it is read from the environment and baked into the
generated files only. Each Shortcut shows the endpoint's `summary` (on success) or
`detail` (on error), so Siri reads back the result either way.
"""

import os
import plistlib
import sys
import uuid

BASE = os.getenv("FOOD_API_BASE", "https://nathanblatter.com/api/food")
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


def _request(key: str, method: str, path: str, body: dict | None = None) -> tuple[dict, str]:
    params = {"ShowHeaders": True, "WFHTTPMethod": method, "WFURL": f"{BASE}{path}",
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
    req, req_uid = _request(key, "POST", "/log", {"text": _text(("Provided Input", ask_uid))})
    return [ask, req, *_show_reply(req_uid)]


def scan_food(key: str) -> list[dict]:
    scan, scan_uid = _action("scanbarcode")
    ask, ask_uid = _action("ask", WFInputType="Text", WFAskActionPrompt="How many servings?",
                           WFAskActionDefaultAnswer="1")
    req, req_uid = _request(key, "POST", "/barcode", {
        "barcode": _text(("QR/Bar Code", scan_uid)),
        "servings": _text(("Provided Input", ask_uid)),
    })
    return [scan, ask, req, *_show_reply(req_uid)]


def food_today(key: str) -> list[dict]:
    req, req_uid = _request(key, "GET", "/today")
    return [req, *_show_reply(req_uid)]


def undo_food(key: str) -> list[dict]:
    req, req_uid = _request(key, "DELETE", "/last")
    return [req, *_show_reply(req_uid)]


SHORTCUTS = {  # name -> (builder, icon color, glyph)
    "Log Food": (log_food, 4282601983, 59446),
    "Scan Food": (scan_food, 4282601983, 59511),
    "Food Today": (food_today, 4292093695, 59781),
    "Undo Food": (undo_food, 4271458815, 59448),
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
    if not key or len(sys.argv) != 2:
        sys.exit(__doc__)
    out = sys.argv[1]
    os.makedirs(out, exist_ok=True)
    for name in SHORTCUTS:
        path = os.path.join(out, f"{name}.shortcut")
        with open(path, "wb") as f:
            plistlib.dump(build(name, key), f, fmt=plistlib.FMT_BINARY)
        print(path)


if __name__ == "__main__":
    main()
