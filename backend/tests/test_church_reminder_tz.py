"""The Sunday church reminder fires on Sunday evening where Nathan is (his latest
location fix), not on the mini's clock."""
import asyncio
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

import pytest

from app.routers import journal, kpi


def _freeze(monkeypatch, utc: datetime, zone: str):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return utc.astimezone(tz) if tz else utc.replace(tzinfo=None)

    async def tz():
        return ZoneInfo(zone)

    monkeypatch.setattr(kpi, "datetime", Frozen)
    monkeypatch.setattr(journal, "resolve_local_tz", tz)
    monkeypatch.setattr(kpi, "_last_church_reminder", None)
    # No secret configured: a call that passes the day/window checks stops here,
    # before any database or iMessage work.
    monkeypatch.setattr(kpi, "CHURCH_LINK_SECRET", "")


# Sunday 2026-12-20 17:30 in Brisbane is Sunday 00:30 in Denver.
BRISBANE_SUNDAY_EVENING = datetime(2026, 12, 20, 7, 30, tzinfo=timezone.utc)
# Sunday 2026-12-20 17:30 in Denver is Monday 10:30 in Brisbane.
DENVER_SUNDAY_EVENING = datetime(2026, 12, 21, 0, 30, tzinfo=timezone.utc)


@pytest.mark.parametrize("utc,zone,expected", [
    (BRISBANE_SUNDAY_EVENING, "Australia/Brisbane", "skip: no secret configured"),
    (BRISBANE_SUNDAY_EVENING, "America/Denver", "skip: outside send window"),
    (DENVER_SUNDAY_EVENING, "America/Denver", "skip: no secret configured"),
    (DENVER_SUNDAY_EVENING, "Australia/Brisbane", "skip: not sunday"),
])
def test_window_is_judged_in_the_resolved_zone(monkeypatch, utc, zone, expected):
    _freeze(monkeypatch, utc, zone)
    assert asyncio.run(kpi.send_church_reminder()) == expected
