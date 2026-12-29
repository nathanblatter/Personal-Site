"""Shared-key endpoints must fail closed: an unset key rejects everything,
including a request that sends no header at all (None == None used to pass)."""
import pytest
from fastapi import HTTPException

from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app import main
from app.auth import api_key_matches
from app.routers import food, kpi, spiritual, status as status_router, timelock

CHECKS = [
    (kpi._verify_health_ingest_key, "HEALTH_INGEST_API_KEY"),
    (kpi.verify_kpi_key, "KPI_API_KEY"),
    (status_router._verify_dev_status_key, "DEV_STATUS_API_KEY"),
    (timelock._verify_timelock_admin_key, "TIMELOCK_ADMIN_API_KEY"),
]
GUARDS = dict(CHECKS)
HEADER = {"KPI_API_KEY": "X-KPI-API-KEY"}  # every other key travels in X-API-KEY
ALL_KEYS = sorted(set(GUARDS.values()))

# Every route behind a shared key, and the variable that guards it. A new keyed
# route has to be added here, which is the point: the list is the review.
KEYED_ROUTES = {
    ("POST", "/api/v1/status/dev"): "DEV_STATUS_API_KEY",
    ("GET", "/api/v1/kpi"): "KPI_API_KEY",
    ("POST", "/api/v1/kpi/church/test-reminder"): "KPI_API_KEY",
    ("POST", "/api/v1/kpi/weight/test-reminder"): "KPI_API_KEY",
    ("POST", "/api/health-ingest"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/shortcut-ingest"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/instagram-pickup"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/workout"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/temple"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/prayer"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/location"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/food/log"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/food/barcode"): "HEALTH_INGEST_API_KEY",
    ("GET", "/api/food/today"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/food/saved"): "HEALTH_INGEST_API_KEY",
    ("GET", "/api/food/saved"): "HEALTH_INGEST_API_KEY",
    ("GET", "/api/food/choices"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/food/delete"): "HEALTH_INGEST_API_KEY",
    ("DELETE", "/api/food/last"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/spiritual/church"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/spiritual/scripture/start"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/spiritual/scripture/end"): "HEALTH_INGEST_API_KEY",
    ("GET", "/api/spiritual/plan"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/spiritual/plan"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/spiritual/plan/read"): "HEALTH_INGEST_API_KEY",
    ("POST", "/api/timelock/{name}"): "HEALTH_INGEST_API_KEY",
    ("PUT", "/api/timelock/{name}"): "TIMELOCK_ADMIN_API_KEY",
    ("POST", "/api/v1/claude/usage"): "HEALTH_INGEST_API_KEY",  # the host's usage counts
}


@pytest.mark.parametrize("check,env", CHECKS)
@pytest.mark.parametrize("configured", [None, ""])
@pytest.mark.parametrize("sent", [None, "", "anything"])
def test_unset_key_rejects_every_request(monkeypatch, check, env, configured, sent):
    if configured is None:
        monkeypatch.delenv(env, raising=False)
    else:
        monkeypatch.setenv(env, configured)
    with pytest.raises(HTTPException) as exc:
        check(sent)
    assert exc.value.status_code == 401


@pytest.mark.parametrize("check,env", CHECKS)
def test_configured_key(monkeypatch, check, env):
    monkeypatch.setenv(env, "s3cret-value")
    assert check("s3cret-value") is None
    for wrong in (None, "", "s3cret-valu", "s3cret-value "):
        with pytest.raises(HTTPException):
            check(wrong)


def test_helper_handles_non_ascii(monkeypatch):
    monkeypatch.setenv("SOME_KEY", "kéy")
    assert api_key_matches("kéy", "SOME_KEY")
    assert not api_key_matches("key", "SOME_KEY")


# --- every keyed route, over HTTP -------------------------------------------

def _walk(routes, prefix=""):
    for r in routes:
        if isinstance(r, APIRoute):
            yield prefix + r.path, r
        elif hasattr(r, "include_context"):  # an include_router() entry
            ctx = r.include_context
            yield from _walk(ctx.included_router.routes, prefix + (ctx.prefix or ""))


def _guard_calls(dependant):
    for dep in dependant.dependencies:
        if dep.call in GUARDS:
            yield dep.call
        yield from _guard_calls(dep)


def _mounted_keyed_routes() -> dict:
    found = {}
    for path, route in _walk(main.app.routes):
        envs = {GUARDS[c] for c in _guard_calls(route.dependant)}
        for method in route.methods:
            if envs:
                assert len(envs) == 1, (method, path, envs)
                found[(method, path)] = envs.pop()
    return found


def test_keyed_route_table_matches_the_app():
    assert _mounted_keyed_routes() == KEYED_ROUTES


def test_phone_shortcut_routers_have_no_unkeyed_route():
    """The Shortcut routers are keyed route by route; a new route must not forget it."""
    for router in (kpi.health_ingest_router, food.router, spiritual.router, timelock.router):
        for path, route in _walk(router.routes):
            assert list(_guard_calls(route.dependant)), f"{sorted(route.methods)} {path} has no key check"


client = TestClient(main.app)  # no lifespan: a rejected request never reaches a database


def _call(method: str, path: str, key: str | None, env: str):
    headers = {HEADER.get(env, "X-API-KEY"): key} if key is not None else {}
    return client.request(method, path.replace("{name}", "screen-time"), headers=headers)


@pytest.mark.parametrize("route", sorted(KEYED_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
@pytest.mark.parametrize("configured", [None, ""])
@pytest.mark.parametrize("sent", [None, "", "anything"])
def test_unset_key_is_401_on_every_keyed_route(monkeypatch, route, configured, sent):
    for name in ALL_KEYS:
        if configured is None:
            monkeypatch.delenv(name, raising=False)
        else:
            monkeypatch.setenv(name, configured)
    assert _call(*route, sent, KEYED_ROUTES[route]).status_code == 401


@pytest.mark.parametrize("route", sorted(KEYED_ROUTES), ids=lambda r: f"{r[0]} {r[1]}")
def test_wrong_or_other_key_is_401_on_every_keyed_route(monkeypatch, route):
    for name in ALL_KEYS:
        monkeypatch.setenv(name, f"value-of-{name}")
    env = KEYED_ROUTES[route]
    for sent in [None, "", "wrong"] + [f"value-of-{n}" for n in ALL_KEYS if n != env]:
        assert _call(*route, sent, env).status_code == 401, sent


# --- the time lock: the phone can start a countdown, only the Mac can set the code ---

class _FakePool:
    """Stands in for the KPI pool: records statements, returns no rows."""

    def __init__(self):
        self.executed = []

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    async def fetchrow(self, sql, *args):
        return None


@pytest.fixture
def timelock_keys(monkeypatch):
    monkeypatch.setenv("HEALTH_INGEST_API_KEY", "phone-shortcut-key")
    monkeypatch.setenv("TIMELOCK_ADMIN_API_KEY", "mac-only-key")
    pool = _FakePool()
    monkeypatch.setattr(kpi, "_KPI_POOL", pool)
    return pool


def _put(key):
    return client.put("/api/timelock/screen-time", json={"secret": "0000"},
                      headers={"X-API-KEY": key} if key is not None else {})


def test_timelock_put_refuses_the_shortcut_key(timelock_keys):
    assert _put("phone-shortcut-key").status_code == 401
    assert _put(None).status_code == 401
    assert _put("wrong").status_code == 401
    assert timelock_keys.executed == []


def test_timelock_put_accepts_the_admin_key(timelock_keys):
    assert _put("mac-only-key").status_code == 200
    assert len(timelock_keys.executed) == 1


@pytest.mark.parametrize("configured", [None, ""])
def test_timelock_put_is_closed_until_the_admin_key_is_set(monkeypatch, timelock_keys, configured):
    if configured is None:
        monkeypatch.delenv("TIMELOCK_ADMIN_API_KEY")
    else:
        monkeypatch.setenv("TIMELOCK_ADMIN_API_KEY", configured)
    for sent in (None, "", "anything", "phone-shortcut-key"):
        assert _put(sent).status_code == 401
    assert timelock_keys.executed == []


def test_timelock_put_refuses_a_key_shared_with_the_phone(monkeypatch, timelock_keys):
    """Both variables set to the same value must not hand the phone the PUT."""
    monkeypatch.setenv("TIMELOCK_ADMIN_API_KEY", "phone-shortcut-key")
    assert _put("phone-shortcut-key").status_code == 401
    assert timelock_keys.executed == []


def test_timelock_unlock_still_takes_the_shortcut_key(timelock_keys):
    """The Unlock Code Shortcut's contract is unchanged (404 here: the fake has no row)."""
    assert client.post("/api/timelock/screen-time", headers={"X-API-KEY": "phone-shortcut-key"}).status_code == 404
    assert client.post("/api/timelock/screen-time", headers={"X-API-KEY": "mac-only-key"}).status_code == 401
