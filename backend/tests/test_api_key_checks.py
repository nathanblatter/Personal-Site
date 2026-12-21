"""Shared-key endpoints must fail closed: an unset key rejects everything,
including a request that sends no header at all (None == None used to pass)."""
import pytest
from fastapi import HTTPException

from app.auth import api_key_matches
from app.routers import kpi, status as status_router

CHECKS = [
    (kpi._verify_health_ingest_key, "HEALTH_INGEST_API_KEY"),
    (kpi.verify_kpi_key, "KPI_API_KEY"),
    (status_router._verify_dev_status_key, "DEV_STATUS_API_KEY"),
]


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
