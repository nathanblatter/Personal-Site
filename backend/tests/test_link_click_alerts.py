"""A tracked-link click texts Nathan only when it does not come from a data center."""
import asyncio
from types import SimpleNamespace

import httpx
import pytest

from app import imessage_service
from app.routers import links


@pytest.mark.parametrize("geo, texted", [
    ({"city": "Provo", "regionName": "Utah", "country": "United States", "hosting": False}, True),
    ({"city": "Council Bluffs", "regionName": "Iowa", "country": "United States", "hosting": True}, False),
    ({}, True),  # looked up, nothing known: rather a text too many
    (None, True),  # lookup failed
])
def test_data_center_clicks_are_not_texted(monkeypatch, geo, texted):
    async def get(url, **_):
        if geo is None:
            raise httpx.ConnectError("down")
        return httpx.Response(200, json=geo)

    sent = []

    async def send_alert(message):
        sent.append(message)

    monkeypatch.setattr(imessage_service, "_client", SimpleNamespace(get=get))
    monkeypatch.setattr(imessage_service, "send_alert", send_alert)
    request = SimpleNamespace(headers={"user-agent": "Chrome Windows"}, client=SimpleNamespace(host="192.0.2.1"))
    link = SimpleNamespace(slug="x", label="X", clicks=3)
    asyncio.run(links._send_visitor_alert(request, link))
    assert bool(sent) is texted
    if geo and texted:
        assert "Provo, Utah, United States" in sent[0]
