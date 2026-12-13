"""Terms & Conditions, assembled like the privacy policy (see privacy.py).

Carriers reviewing the A2P 10DLC campaign need a Terms page with the SMS program
terms (frequency, rates, STOP/HELP, carrier liability, no sharing of consent).
The SMS section appears only when SMS_PROGRAM_NUMBER is set, so the page never
describes a program the deployment doesn't run.

Admin overrides live in the SiteContent row keyed "terms" (optional): `overview`
replaces the default and `extra_sections` is appended, the same shape as privacy.
"""

import os

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import models
from app.cache import cache
from app.database import get_db
from app.routers.privacy import DEFAULT_CONTACT_URL, DEFAULT_OWNER, DEFAULT_SITE, _effective_date

router = APIRouter(prefix="/terms", tags=["terms"])

CACHE_KEY = "page:terms"
CACHE_TTL = 900


def _build_sections() -> list[dict]:
    sections: list[dict] = []

    sms_number = (os.getenv("SMS_PROGRAM_NUMBER") or "").strip()
    if sms_number:
        sections.append({
            "id": "sms",
            "heading": "Text Messaging (SMS) Terms",
            "paragraphs": [
                f"{DEFAULT_OWNER}, a sole-proprietor software consultant, sends and "
                f"receives text messages from {sms_number}, sometimes through an "
                "automated assistant acting on his behalf. Messages include replies to "
                "people who text the number first; follow-ups to businesses that asked "
                "for them during a call, such as confirmations or requested details; "
                "appointment, invoice, payment and project updates for consulting "
                "clients; and personal messages to friends, family and contacts who "
                "agreed to texts from this number. There is no marketing and no "
                "purchased lists.",
                "You receive texts only after you agree to them: by texting the number "
                "first, by agreeing during a call from this number, or by giving your "
                "mobile number and agreeing to texts. Consent is not a condition of any "
                "purchase.",
            ],
            "bullets": [
                "Message frequency varies.",
                "Message and data rates may apply.",
                "Reply STOP at any time to stop receiving texts. You will get one "
                "confirmation message and no further texts.",
                "Reply HELP for help, or reach out through the contact page.",
                "Mobile carriers are not liable for delayed or undelivered messages.",
                "Mobile phone numbers and text-messaging consent are never sold or "
                "shared with third parties or affiliates for marketing or promotional "
                "purposes.",
            ],
            "footnote": "How phone numbers and messages are handled is described in "
                        f"the Privacy Policy at https://{DEFAULT_SITE}/privacy#sms.",
        })

    sections.append({
        "id": "site",
        "heading": "Use of the Site",
        "paragraphs": [
            "The content on this site is provided for general information, as is and "
            "without warranties of any kind. Consulting work is governed by the "
            "separate agreement signed for each engagement.",
        ],
    })
    sections.append({
        "id": "changes",
        "heading": "Changes",
        "paragraphs": [
            "These terms may be updated from time to time. The date at the top of this "
            "page shows when they were last reviewed.",
        ],
    })
    return sections


async def _assemble(db: AsyncSession) -> dict:
    overrides: dict = {}
    try:
        row = await db.execute(
            select(models.SiteContent).where(models.SiteContent.key == "terms")
        )
        rec = row.scalar_one_or_none()
        if rec and isinstance(rec.data, dict):
            overrides = rec.data
    except Exception:
        overrides = {}

    sections = _build_sections()
    extra = overrides.get("extra_sections")
    if isinstance(extra, list):
        sections.extend(s for s in extra if isinstance(s, dict) and s.get("heading"))

    return {
        "title": "Terms & Conditions",
        "effective_date": _effective_date(),
        "owner": DEFAULT_OWNER,
        "site": DEFAULT_SITE,
        "contact_url": DEFAULT_CONTACT_URL,
        "overview": overrides.get("overview") or (
            f"These terms cover your use of {DEFAULT_SITE} and the text messaging "
            f"program run by {DEFAULT_OWNER}. By using the site or agreeing to receive "
            "texts, you agree to these terms."
        ),
        "sections": sections,
    }


@router.get("")
async def get_terms(db: AsyncSession = Depends(get_db)):
    cached = await cache.get(CACHE_KEY)
    if cached is not None:
        return cached
    data = await _assemble(db)
    await cache.set(CACHE_KEY, data, ttl=CACHE_TTL)
    return data
