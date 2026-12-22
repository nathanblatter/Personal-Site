"""Bookings: a failing email, Zoom call or iMessage is logged and texted to Nathan,
and the booking still goes through (routers/bookings.py `_side_effect`).

Nothing here touches the network, Redis or Postgres: the senders, the alert
channel, Redis and the DB session are all fakes, and the route coroutines are
called directly.
"""
import logging
import re
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from app import database, imessage_service, models, schemas
from app.routers import bookings

VISITOR_EMAIL = "recruiter@example.com"
VISITOR_NAME = "Pat Recruiter"
START = datetime(2030, 1, 7, 17, 0, tzinfo=timezone.utc)


class FakeRedis:
    def __init__(self):
        self.keys = {}

    async def incr(self, key):
        self.keys[key] = int(self.keys.get(key, 0)) + 1
        return self.keys[key]

    async def expire(self, key, ttl):
        return True

    async def set(self, key, value, nx=False, ex=None):
        if nx and key in self.keys:
            return None
        self.keys[key] = value
        return True

    async def delete(self, key):
        self.keys.pop(key, None)


class BrokenRedis:
    async def set(self, *a, **kw):
        raise ConnectionError("redis down")

    async def delete(self, *a, **kw):
        raise ConnectionError("redis down")


class FakeDB:
    """Just enough of AsyncSession for the booking routes."""

    def __init__(self, *rows):
        self.rows = list(rows)
        self.deleted = []

    def add(self, obj):
        if isinstance(obj, models.Booking) and obj.id is None:
            obj.id = 41

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass

    async def delete(self, obj):
        self.deleted.append(obj)

    async def execute(self, _query):
        rows = self.rows
        scalars = SimpleNamespace(all=lambda: rows)
        return SimpleNamespace(
            scalar_one_or_none=lambda: rows[0] if rows else None,
            scalars=lambda: scalars,
        )


def make_booking(status=models.BookingStatus.pending, **kw):
    fields = dict(
        id=41, visitor_name=VISITOR_NAME, visitor_email=VISITOR_EMAIL, topic="Data role chat",
        start_at=START, duration_minutes=30, status=status,
        created_at=datetime.now(timezone.utc),
    )
    fields.update(kw)
    return models.Booking(**fields)


@pytest.fixture
def world(monkeypatch):
    """Every outside dependency of the booking routes, faked and recording."""
    w = SimpleNamespace(
        redis=FakeRedis(),
        sent=[],          # (effect name) of every side effect that ran
        texts=[],         # every message handed to imessage_service.send_alert
        fail={},          # effect name -> exception to raise, or False to return
        alert_result=True,
        alert_raises=None,
    )
    w.alerts = lambda: [t for t in w.texts if " failed (" in t]

    def sender(name, ok=True):
        async def send(*args, **kwargs):
            w.sent.append(name)
            outcome = w.fail.get(name, ok)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return send

    for name in ("send_booking_request_email", "send_booking_received_email",
                 "send_booking_confirmed_email", "send_booking_declined_email",
                 "send_booking_cancelled_email", "send_booking_reminder_email", "delete_meeting"):
        monkeypatch.setattr(bookings, name, sender(name))
    monkeypatch.setattr(bookings, "create_meeting", sender(
        "create_meeting", {"join_url": "https://zoom.example/j/1", "meeting_id": "1"}))

    async def fake_send_alert(message):
        w.texts.append(message)
        if " failed (" in message:                      # the failure alert itself
            if w.alert_raises:
                raise w.alert_raises
            return w.alert_result
        outcome = w.fail.get("imessage", True)           # the normal booking notices
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(imessage_service, "send_alert", fake_send_alert)
    monkeypatch.setattr(bookings, "get_redis", lambda: w.redis)
    visitors = iter(range(1, 250))  # a new address per request, so the per-IP limit stays out of the way
    monkeypatch.setattr(bookings, "get_client_ip", lambda request: f"203.0.113.{next(visitors)}")
    monkeypatch.setattr(bookings, "create_action_token", lambda *a, **kw: "SECRET-ACTION-TOKEN")
    monkeypatch.setattr(bookings, "_alert_fallback", {})

    settings = SimpleNamespace(enabled=True, timezone="America/Denver")

    async def fake_settings(db):
        return settings

    async def fake_slots(day, db):
        return [schemas.AvailableSlot(start=START.isoformat(),
                                      end=(START + timedelta(minutes=30)).isoformat(),
                                      durations=[15, 30])]

    async def fake_upsert(db, **kw):
        return SimpleNamespace(id="00000000-0000-0000-0000-0000000000c1")

    async def fake_log_activity(db, **kw):
        return None

    monkeypatch.setattr(bookings, "_get_settings", fake_settings)
    monkeypatch.setattr(bookings, "get_available_slots", fake_slots)
    monkeypatch.setattr(bookings.crm_utils, "upsert_contact_by_email", fake_upsert)
    monkeypatch.setattr(bookings.crm_utils, "log_activity", fake_log_activity)
    return w


async def request_booking():
    payload = schemas.BookingCreate(
        visitor_name=VISITOR_NAME, visitor_email=VISITOR_EMAIL, topic="Data role chat",
        start_at=START.isoformat(), duration_minutes=30,
    )
    return await bookings.create_booking(payload, request=None, db=FakeDB())


def failure_logs(caplog):
    return [r.getMessage() for r in caplog.records if "booking side effect failed" in r.getMessage()]


# ── The visitor's request survives each kind of failure ──────────────────────

@pytest.mark.asyncio
async def test_a_clean_request_sends_everything_and_alerts_nobody(world, caplog):
    caplog.set_level(logging.INFO)
    booking = await request_booking()
    assert booking.id == 41 and booking.status == models.BookingStatus.pending
    assert world.sent == ["send_booking_request_email", "send_booking_received_email"]
    assert len(world.texts) == 1 and world.texts[0].startswith("New booking request!")
    assert world.alerts() == [] and failure_logs(caplog) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("effect, outcome, label, reason", [
    ("send_booking_request_email", RuntimeError("smtp exploded"), "request email to Nathan", "RuntimeError"),
    ("send_booking_request_email", False, "request email to Nathan", "send not accepted"),
    ("send_booking_received_email", False, "request-received email to the visitor", "send not accepted"),
    ("send_booking_received_email", httpx.ConnectError("no route"), "request-received email to the visitor", "ConnectError"),
    ("imessage", False, "new-request iMessage", "send not accepted"),
    ("imessage", RuntimeError("relay exploded"), "new-request iMessage", "RuntimeError"),
])
async def test_request_succeeds_logs_and_alerts_once_when_a_side_effect_fails(
        world, caplog, effect, outcome, label, reason):
    caplog.set_level(logging.INFO)
    world.fail[effect] = outcome

    booking = await request_booking()

    # The booking is saved and returned as if nothing went wrong...
    assert booking.id == 41 and booking.status == models.BookingStatus.pending
    # ...the other side effects still ran...
    assert world.sent == ["send_booking_request_email", "send_booking_received_email"]
    assert sum(t.startswith("New booking request!") for t in world.texts) == 1
    # ...the failure is logged with enough to act on...
    logs = failure_logs(caplog)
    assert len(logs) == 1
    assert repr(label) in logs[0] and "booking_id=41" in logs[0] and reason in logs[0]
    # ...and Nathan gets exactly one text, with no visitor data or tokens in it.
    alerts = world.alerts()
    assert len(alerts) == 1
    assert "booking #41" in alerts[0] and label in alerts[0] and reason in alerts[0]
    for private in (VISITOR_EMAIL, VISITOR_NAME, "SECRET-ACTION-TOKEN", "Data role chat", "exploded", "no route"):
        assert private not in alerts[0]
    for private in (VISITOR_EMAIL, VISITOR_NAME, "SECRET-ACTION-TOKEN", "Data role chat"):
        assert private not in logs[0]


@pytest.mark.asyncio
async def test_token_creation_failing_is_covered_too(world, monkeypatch, caplog):
    def boom(*a, **kw):
        raise ValueError("no signing key")
    monkeypatch.setattr(bookings, "create_action_token", boom)

    booking = await request_booking()

    assert booking.id == 41
    # request email and the iMessage notice both need tokens: two logs, two channels, two texts.
    assert len(failure_logs(caplog)) == 2
    assert len(world.alerts()) == 2
    assert world.sent == ["send_booking_received_email"]


# ── Zoom and the admin / magic-link paths ────────────────────────────────────

@pytest.mark.asyncio
async def test_accept_confirms_without_a_link_when_zoom_creation_fails(world, caplog):
    world.fail["create_meeting"] = httpx.ReadTimeout("zoom timed out")
    booking = make_booking()

    result = await bookings.accept_booking(41, payload=None, db=FakeDB(booking), _=None)

    assert result.status == models.BookingStatus.confirmed
    assert result.zoom_join_url is None and result.zoom_meeting_id is None
    assert "send_booking_confirmed_email" in world.sent
    assert len(failure_logs(caplog)) == 1 and "ReadTimeout" in failure_logs(caplog)[0]
    assert len(world.alerts()) == 1 and "Zoom meeting creation failed (ReadTimeout)" in world.alerts()[0]


@pytest.mark.asyncio
async def test_accept_stores_the_zoom_link_and_stays_quiet_when_all_is_well(world, caplog):
    result = await bookings.accept_booking(41, payload=None, db=FakeDB(make_booking()), _=None)
    assert result.zoom_join_url == "https://zoom.example/j/1" and result.zoom_meeting_id == "1"
    assert world.alerts() == [] and failure_logs(caplog) == []


@pytest.mark.asyncio
async def test_zoom_not_configured_is_not_a_failure(world, caplog):
    world.fail["create_meeting"] = None  # what create_meeting returns without credentials
    result = await bookings.accept_booking(41, payload=None, db=FakeDB(make_booking()), _=None)
    assert result.status == models.BookingStatus.confirmed and result.zoom_join_url is None
    assert world.alerts() == [] and failure_logs(caplog) == []


@pytest.mark.asyncio
async def test_magic_link_accept_survives_a_failed_confirmation_email(world, monkeypatch, caplog):
    world.fail["send_booking_confirmed_email"] = False
    booking = make_booking()
    monkeypatch.setattr(bookings, "verify_action_token", lambda t: {"action": "accept", "booking_id": 41})

    page = await bookings.handle_action("tok", db=FakeDB(booking))

    assert "Booking Accepted" in page.body.decode()
    assert booking.status == models.BookingStatus.confirmed
    assert len(failure_logs(caplog)) == 1
    assert len(world.alerts()) == 1 and "confirmation email failed" in world.alerts()[0]


@pytest.mark.asyncio
async def test_visitor_cancel_survives_zoom_delete_and_email_failures(world, monkeypatch, caplog):
    world.fail["delete_meeting"] = False                      # Zoom answered with an error status
    world.fail["send_booking_cancelled_email"] = RuntimeError("boom")
    booking = make_booking(status=models.BookingStatus.confirmed, zoom_meeting_id="987")
    monkeypatch.setattr(bookings, "verify_action_token", lambda t: {"action": "cancel", "booking_id": 41})

    page = await bookings.handle_action("tok", db=FakeDB(booking))

    assert "Booking Cancelled" in page.body.decode()
    assert booking.status == models.BookingStatus.cancelled
    assert len(failure_logs(caplog)) == 2
    alerts = world.alerts()                                    # one per channel: zoom, email
    assert len(alerts) == 2
    assert "Zoom meeting deletion failed" in alerts[0] and "cancellation email failed" in alerts[1]


@pytest.mark.asyncio
async def test_admin_decline_and_admin_cancel_survive_email_failures(world, caplog):
    world.fail["send_booking_declined_email"] = False
    world.fail["send_booking_cancelled_email"] = False
    declined = await bookings.decline_booking(41, payload=None, db=FakeDB(make_booking()), _=None)
    assert declined.status == models.BookingStatus.declined

    db = FakeDB(make_booking(status=models.BookingStatus.confirmed))
    await bookings.cancel_booking(41, db=db, _=None)
    assert len(db.deleted) == 1

    assert len(failure_logs(caplog)) == 2
    assert len(world.alerts()) == 1        # both are email failures: the second is muted


@pytest.mark.asyncio
async def test_reminder_text_still_goes_out_when_the_reminder_email_fails(world, monkeypatch, caplog):
    world.fail["send_booking_reminder_email"] = RuntimeError("boom")
    booking = make_booking(status=models.BookingStatus.confirmed)
    db = FakeDB(booking)

    @asynccontextmanager
    async def session():
        yield db
    monkeypatch.setattr(database, "AsyncSessionLocal", session)

    assert await bookings.send_booking_reminders() == "1 reminders sent"

    assert booking.reminder_sent_at is not None
    assert sum(t.startswith("Reminder: Call in ~1 hour") for t in world.texts) == 1
    assert len(failure_logs(caplog)) == 1
    assert len(world.alerts()) == 1 and "reminder email failed" in world.alerts()[0]


# ── The alert itself: never breaks a booking, never bursts ───────────────────

@pytest.mark.asyncio
async def test_the_alert_raising_does_not_break_the_booking(world, caplog):
    world.fail["send_booking_received_email"] = False
    world.alert_raises = RuntimeError("relay exploded")

    booking = await request_booking()

    assert booking.id == 41 and booking.status == models.BookingStatus.pending
    assert any("booking alert raised" in r.getMessage() and "RuntimeError" in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_an_undelivered_alert_is_logged_and_retried_on_the_next_failure(world, caplog):
    world.fail["send_booking_received_email"] = False
    world.alert_result = False                     # the iMessage relay refused it

    assert (await request_booking()).id == 41
    assert any("booking alert not delivered" in r.getMessage() for r in caplog.records)
    assert len(world.alerts()) == 1

    world.alert_result = True                      # relay is back: the next failure gets through
    await request_booking()
    assert len(world.alerts()) == 2
    await request_booking()                        # and now the cooldown holds
    assert len(world.alerts()) == 2


@pytest.mark.asyncio
async def test_an_outage_sends_one_text_per_channel_not_one_per_failure(world, caplog):
    caplog.set_level(logging.INFO)
    world.fail["send_booking_request_email"] = False
    world.fail["send_booking_received_email"] = False

    for _ in range(5):
        assert (await request_booking()).id == 41

    assert len(failure_logs(caplog)) == 10         # every failure is still logged
    assert len(world.alerts()) == 1                # one text for the whole email outage
    assert sum("booking alert muted" in r.getMessage() for r in caplog.records) == 9

    world.fail["imessage"] = False                 # a different channel alerts on its own
    await request_booking()
    assert len(world.alerts()) == 2

    world.redis.keys.clear()                       # the hour passes (keys expire)
    await request_booking()
    assert len(world.alerts()) == 4                # one more each for email and imessage


@pytest.mark.asyncio
async def test_dedup_falls_back_to_process_memory_when_redis_is_down(world, monkeypatch):
    monkeypatch.setattr(bookings, "get_redis", lambda: BrokenRedis())
    clock = [1000.0]
    monkeypatch.setattr(bookings.time, "monotonic", lambda: clock[0])

    async def fail():
        return False

    for _ in range(3):
        assert await bookings._side_effect("email", "declined email", 7, fail) is None
    assert len(world.alerts()) == 1

    clock[0] += bookings.ALERT_COOLDOWN_SECONDS + 1
    await bookings._side_effect("email", "declined email", 8, fail)
    assert len(world.alerts()) == 2 and "booking #8" in world.alerts()[1]


@pytest.mark.asyncio
async def test_side_effect_returns_the_result_on_success(world):
    async def ok():
        return {"join_url": "u"}
    assert await bookings._side_effect("zoom", "Zoom meeting creation", 1, ok) == {"join_url": "u"}
    assert world.texts == []


def test_no_swallowed_exceptions_remain_in_the_bookings_router():
    source = (Path(bookings.__file__)).read_text()
    assert not re.search(r"except[^\n]*:\s*\n\s*pass\b", source)


# ── imessage_service.send_alert reports whether the text went out ────────────

def _relay(monkeypatch, handler):
    monkeypatch.setattr(imessage_service, "IMESSAGE_API_KEY", "k")
    monkeypatch.setattr(imessage_service, "ALERT_RECIPIENT", "+15555550100")
    monkeypatch.setattr(imessage_service, "_client",
                        httpx.AsyncClient(transport=httpx.MockTransport(handler)))


@pytest.mark.asyncio
async def test_send_alert_true_when_the_relay_accepts(monkeypatch):
    _relay(monkeypatch, lambda req: httpx.Response(200, json={"ok": True}))
    assert await imessage_service.send_alert("hi") is True


@pytest.mark.asyncio
async def test_send_alert_false_without_raising_on_an_error_status(monkeypatch):
    _relay(monkeypatch, lambda req: httpx.Response(503))
    assert await imessage_service.send_alert("hi") is False


@pytest.mark.asyncio
async def test_send_alert_false_without_raising_when_the_relay_is_unreachable(monkeypatch):
    def down(req):
        raise httpx.ConnectError("refused")
    _relay(monkeypatch, down)
    assert await imessage_service.send_alert("hi") is False


@pytest.mark.asyncio
async def test_send_alert_unconfigured_is_a_quiet_no_op(monkeypatch):
    def never(req):
        raise AssertionError("must not call the relay")
    _relay(monkeypatch, never)
    monkeypatch.setattr(imessage_service, "IMESSAGE_API_KEY", "")
    assert await imessage_service.send_alert("hi") is True
