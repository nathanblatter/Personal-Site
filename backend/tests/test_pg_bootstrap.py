"""KPI and journal startup open their own database directly and never touch
the `postgres` database when it exists (portfolio-site-115): that is what lets
the api run as a role with no rights outside its two databases."""
import asyncio

import asyncpg
import pytest

from app import pg_bootstrap
from app.routers import journal, kpi

DSN = "postgresql://app:pw@db:5432/kpi"


class _Admin:
    def __init__(self, log, exists):
        self.log, self.exists = log, exists

    async def fetchval(self, sql, name):
        self.log.append(("exists?", name))
        return 1 if self.exists else None

    async def execute(self, sql):
        self.log.append(sql)

    async def close(self):
        self.log.append("closed")


def _patch(monkeypatch, *, missing_until_created, exists_in_catalog=False):
    log = []
    state = {"missing": missing_until_created}

    async def create_pool(dsn):
        log.append(("pool", dsn))
        if state["missing"]:
            raise asyncpg.InvalidCatalogNameError("no such database")
        return "POOL"

    async def connect(dsn):
        log.append(("connect", dsn))
        state["missing"] = False
        return _Admin(log, exists_in_catalog)

    monkeypatch.setattr(pg_bootstrap.asyncpg, "create_pool", create_pool)
    monkeypatch.setattr(pg_bootstrap.asyncpg, "connect", connect)
    return log


def test_existing_database_is_opened_without_the_admin_connection(monkeypatch):
    log = _patch(monkeypatch, missing_until_created=False)
    assert asyncio.run(pg_bootstrap.open_pool(DSN, "kpi")) == "POOL"
    assert log == [("pool", DSN)]


def test_missing_database_is_created_once_then_opened(monkeypatch):
    log = _patch(monkeypatch, missing_until_created=True)
    assert asyncio.run(pg_bootstrap.open_pool(DSN, "kpi")) == "POOL"
    assert log == [
        ("pool", DSN),
        ("connect", "postgresql://app:pw@db:5432/postgres"),
        ("exists?", "kpi"),
        'CREATE DATABASE "kpi"',
        "closed",
        ("pool", DSN),
    ]


def test_other_connection_errors_are_not_swallowed(monkeypatch):
    async def create_pool(dsn):
        raise asyncpg.InvalidPasswordError("bad password")

    monkeypatch.setattr(pg_bootstrap.asyncpg, "create_pool", create_pool)
    with pytest.raises(asyncpg.InvalidPasswordError):
        asyncio.run(pg_bootstrap.open_pool(DSN, "kpi"))


def test_kpi_and_journal_startup_use_it():
    import inspect
    for init in (kpi.init_kpi_db, journal.init_journal_db):
        src = inspect.getsource(init)
        assert "open_pool(" in src and "CREATE DATABASE" not in src and "asyncpg.connect" not in src
