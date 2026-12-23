import logging
import os

import httpx

log = logging.getLogger(__name__)

IMESSAGE_API_URL = os.getenv("IMESSAGE_API_URL", "http://100.79.61.79:8899")
IMESSAGE_API_KEY = os.getenv("IMESSAGE_API_KEY") or os.getenv("imessage_api_key", "")
ALERT_RECIPIENT = os.getenv("NATHAN_PHONE", "")

_client = httpx.AsyncClient(timeout=5.0)


async def send_alert(message: str) -> bool:
    """Send an iMessage alert to the configured recipient.

    Never raises. Returns False only when a send was attempted and did not go
    through (relay unreachable or a non-2xx answer); True when it was sent or
    when alerts are not configured (local dev, tests).
    """
    if not IMESSAGE_API_KEY or not ALERT_RECIPIENT:
        return True
    try:
        resp = await _client.post(
            f"{IMESSAGE_API_URL}/send",
            json={"recipient": ALERT_RECIPIENT, "message": message},
            headers={"X-API-Key": IMESSAGE_API_KEY, "Content-Type": "application/json"},
        )
    except httpx.HTTPError as e:
        log.warning("iMessage alert failed: %s", type(e).__name__)
        return False
    if resp.status_code >= 300:
        log.warning("iMessage alert failed: relay answered %s", resp.status_code)
        return False
    return True


async def geo_lookup(ip: str) -> tuple[str, bool]:
    """(location, whether the IP belongs to a hosting provider). ("", False) on failure."""
    try:
        geo = await _client.get(f"http://ip-api.com/json/{ip}?fields=city,regionName,country,hosting", timeout=3.0)
        if geo.status_code == 200:
            g = geo.json()
            parts = [p for p in (g.get("city"), g.get("regionName"), g.get("country")) if p]
            return f" | {', '.join(parts)}" if parts else "", bool(g.get("hosting"))
    except httpx.HTTPError:
        pass
    return "", False
