"""Booking action links and admin sessions share a signing key, so each
verifier must reject the other kind of token (a cancel link emailed to a
visitor must never work as an `auth_token` cookie)."""
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from fastapi import HTTPException

from app.auth import (
    ALGORITHM,
    SECRET_KEY,
    create_action_token,
    create_token,
    is_admin_token,
    require_auth,
    verify_action_token,
)


def _signed(payload: dict) -> str:
    exp = datetime.now(timezone.utc) + timedelta(hours=1)
    return jwt.encode({**payload, "exp": exp}, SECRET_KEY, algorithm=ALGORITHM)


@pytest.mark.parametrize("action", ["accept", "decline", "cancel"])
def test_action_token_is_not_a_session(action):
    token = create_action_token(action, 42, hours=168)
    assert not is_admin_token(token)
    with pytest.raises(HTTPException) as exc:
        require_auth(token)
    assert exc.value.status_code == 401


def test_session_token_is_accepted():
    token = create_token("owner")
    assert is_admin_token(token)
    assert require_auth(token) is None


@pytest.mark.parametrize(
    "payload",
    [
        {},  # signed, but no claims at all
        {"sub": ""},
        {"sub": 7},
        {"sub": "owner", "action": "cancel", "booking_id": 1},  # mixed kinds
    ],
)
def test_signed_token_without_a_clean_session_shape_is_rejected(payload):
    token = _signed(payload)
    assert not is_admin_token(token)
    with pytest.raises(HTTPException):
        require_auth(token)


def test_missing_cookie_is_401():
    with pytest.raises(HTTPException) as exc:
        require_auth(None)
    assert exc.value.status_code == 401


def test_action_token_round_trips():
    payload = verify_action_token(create_action_token("cancel", 42))
    assert payload["action"] == "cancel"
    assert payload["booking_id"] == 42


def test_session_token_is_not_an_action_link():
    with pytest.raises(HTTPException) as exc:
        verify_action_token(create_token("owner"))
    assert exc.value.status_code == 400
