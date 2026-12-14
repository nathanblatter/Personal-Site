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


def test_sms_section_publishes_the_spoken_opt_in_scripts(monkeypatch):
    # Carriers require the spoken consent script word for word (Twilio error 30979). The call
    # script must match calling-agent's prompts.text_consent_question exactly.
    monkeypatch.setenv("SMS_PROGRAM_NUMBER", "+1 (925) 420-7967")
    text = " ".join(_sms(privacy._build_sections())["bullets"])
    assert (
        f"may {privacy.DEFAULT_OWNER}'s assistant send a text message to this number about this call? "
        "Message and data rates may apply, and you can reply STOP at any time to opt out." in text
    )
    assert "Is it okay if I text you from my business line, +1 (925) 420-7967?" in text
