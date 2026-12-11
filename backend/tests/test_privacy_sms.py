from app.routers import privacy


def _sms(sections):
    return next((s for s in sections if s["id"] == "sms"), None)


def test_sms_section_hidden_without_number(monkeypatch):
    monkeypatch.delenv("SMS_PROGRAM_NUMBER", raising=False)
    sections = privacy._build_sections()
    assert _sms(sections) is None
    third = next(s for s in sections if s["id"] == "third-parties")
    assert all(link["name"] != "Twilio" for link in third["links"])


def test_sms_section_has_carrier_disclosures(monkeypatch):
    monkeypatch.setenv("SMS_PROGRAM_NUMBER", "+1 (925) 420-7967")
    sections = privacy._build_sections()
    sms = _sms(sections)
    assert sms is not None
    text = " ".join(sms["paragraphs"] + sms["bullets"] + [sms["footnote"]])
    assert "+1 (925) 420-7967" in text
    for phrase in ("STOP", "HELP", "Message frequency varies", "Message and data rates may apply",
                   "never sold or shared with third parties"):
        assert phrase in text
    third = next(s for s in sections if s["id"] == "third-parties")
    assert any(link["name"] == "Twilio" for link in third["links"])
