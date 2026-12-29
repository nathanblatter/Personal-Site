import logging
import os
import secrets
import jwt
from datetime import datetime, timedelta, timezone
from fastapi import Cookie, HTTPException, status

log = logging.getLogger(__name__)

SECRET_KEY = os.getenv("JWT_SECRET", "change-me")
ALGORITHM = "HS256"
EXPIRE_DAYS = int(os.getenv("JWT_EXPIRE_DAYS", "7"))
COOKIE_SECURE = os.getenv("COOKIE_SECURE", "false").lower() == "true"
ENVIRONMENT = os.getenv("ENVIRONMENT", "development").lower()

# Values that must never be used in production.
_INSECURE_VALUES = {"", "change-me", "minioadmin", "minioadmin123"}


def assert_secure_secrets() -> None:
    """Refuse to boot in production with default/empty secrets. Warns in dev.

    Called at startup. A leaked or unchanged JWT_SECRET is a full compromise, so
    in production we fail closed rather than serve with defaults.
    """
    checks = {
        "JWT_SECRET": SECRET_KEY,
        "MINIO_SECRET_KEY": os.getenv("MINIO_SECRET_KEY") or os.getenv("MINIO_ROOT_PASSWORD", ""),
    }
    insecure = [name for name, val in checks.items() if (val or "").strip().lower() in _INSECURE_VALUES]
    if not insecure:
        return
    msg = f"Insecure default/empty secrets: {', '.join(insecure)}"
    if ENVIRONMENT == "production":
        raise RuntimeError(f"Refusing to start in production — {msg}. Set them in .env.prod.")
    log.warning("%s (allowed because ENVIRONMENT=%s)", msg, ENVIRONMENT)


def api_key_matches(provided: str | None, env_name: str) -> bool:
    """True only when `env_name` is set and `provided` equals it.

    Fails closed: an unset or empty key rejects every request (a plain
    `header != os.getenv(...)` lets a request with no header through whenever
    the variable is missing, because None == None). Constant-time compare.
    """
    expected = os.getenv(env_name) or ""
    if not expected:
        log.error("%s is not set: rejecting the request", env_name)
        return False
    if not provided:
        return False
    return secrets.compare_digest(provided.encode(), expected.encode())


def _session_claims(token: str | None) -> dict | None:
    """Payload of a valid admin *session* JWT, else None.

    Booking action links (`create_action_token`) are signed with the same key
    and emailed to visitors, so a good signature alone must never count as a
    login: a session token carries `sub` and no `action`; an action token is
    the reverse.
    """
    if not token:
        return None
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        return None
    sub = payload.get("sub")
    if not isinstance(sub, str) or not sub or "action" in payload:
        return None
    return payload


def is_admin_token(token: str | None) -> bool:
    """True when `token` is a valid admin session JWT. For endpoints that stay
    public but unlock extra behaviour for the signed-in admin."""
    return _session_claims(token) is not None


def create_token(sub: str) -> str:
    """Mint the admin session JWT. `sub` is the Squawk subject: `usr:…` for a
    provisioned account, `owner` for the owner passkey. There is no other way in."""
    exp = datetime.now(timezone.utc) + timedelta(days=EXPIRE_DAYS)
    return jwt.encode({"sub": sub, "exp": exp}, SECRET_KEY, algorithm=ALGORITHM)


def require_auth(auth_token: str | None = Cookie(default=None)):
    if auth_token is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    if _session_claims(auth_token) is None:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Invalid token")


def create_action_token(action: str, booking_id: int, hours: int = 72) -> str:
    """Create a short-lived JWT for a specific booking action (accept/decline/cancel)."""
    exp = datetime.now(timezone.utc) + timedelta(hours=hours)
    return jwt.encode(
        {"action": action, "booking_id": booking_id, "exp": exp},
        SECRET_KEY, algorithm=ALGORITHM,
    )


def verify_action_token(token: str) -> dict:
    """Verify and return payload from an action token. Raises on invalid/expired."""
    try:
        payload = jwt.decode(token, SECRET_KEY, algorithms=[ALGORITHM])
    except jwt.PyJWTError:
        raise HTTPException(status_code=400, detail="Invalid or expired link")
    # A session cookie is not a booking link (see _session_claims).
    if "action" not in payload or "booking_id" not in payload or "sub" in payload:
        raise HTTPException(status_code=400, detail="Invalid or expired link")
    return payload
