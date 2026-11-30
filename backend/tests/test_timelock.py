from datetime import datetime, timedelta, timezone

from app.routers import timelock as tl

T0 = datetime(2026, 11, 29, 3, 0, tzinfo=timezone.utc)
D = timedelta(minutes=20)


def test_lock_state_lifecycle():
    assert tl.lock_state(None, D, T0) == "idle"
    assert tl.lock_state(T0, D, T0 + timedelta(minutes=5)) == "waiting"
    assert tl.lock_state(T0, D, T0 + timedelta(minutes=19, seconds=59)) == "waiting"
    assert tl.lock_state(T0, D, T0 + timedelta(minutes=20)) == "open"
    assert tl.lock_state(T0, D, T0 + timedelta(minutes=34)) == "open"
    assert tl.lock_state(T0, D, T0 + timedelta(minutes=35)) == "idle"   # window closed -> restart
