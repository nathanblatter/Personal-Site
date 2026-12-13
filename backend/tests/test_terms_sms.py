import re

from app import main
from app.routers import terms


def _sms(sections):
    return next((s for s in sections if s["id"] == "sms"), None)


def test_sms_terms_hidden_without_number(monkeypatch):
    monkeypatch.delenv("SMS_PROGRAM_NUMBER", raising=False)
    assert _sms(terms._build_sections()) is None


def test_sms_terms_have_carrier_disclosures(monkeypatch):
    monkeypatch.setenv("SMS_PROGRAM_NUMBER", "+1 (925) 420-7967")
    sms = _sms(terms._build_sections())
    assert sms is not None
    text = " ".join(sms["paragraphs"] + sms["bullets"] + [sms["footnote"]])
    assert "+1 (925) 420-7967" in text
    for phrase in ("STOP", "HELP", "Message frequency varies", "Message and data rates may apply",
                   "not liable for delayed or undelivered", "never sold or shared",
                   "/privacy#sms"):
        assert phrase in text


def test_terms_is_a_known_spa_route():
    # An unknown path is served with a 404 status, which is what got the campaign rejected.
    assert main._SPA_ROUTES.match("terms")
    assert re.fullmatch(main._SPA_ROUTES, "privacy")
