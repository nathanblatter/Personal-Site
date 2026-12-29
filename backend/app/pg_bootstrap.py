"""Open a pool on one of the mini's databases (KPI, journal) without needing
rights on any other database.

Startup used to connect to the `postgres` database first, every time, to see
whether the target database existed and create it if not. That only works for
a role that may connect to `postgres` and CREATE DATABASE, which is what kept
the api on the superuser (portfolio-site-115). Now the target is opened
directly; the create step runs only when the server says the database does
not exist (a fresh local or dev Postgres), with the rights the DSN's role has.
"""
from urllib.parse import urlparse, urlunparse

import asyncpg


async def open_pool(dsn: str, default_db: str) -> asyncpg.Pool:
    try:
        return await asyncpg.create_pool(dsn)
    except asyncpg.InvalidCatalogNameError:
        pass

    parsed = urlparse(dsn)
    db_name = parsed.path.lstrip("/") or default_db
    conn = await asyncpg.connect(urlunparse(parsed._replace(path="/postgres")))
    try:
        exists = await conn.fetchval("SELECT 1 FROM pg_database WHERE datname = $1", db_name)
        if not exists:
            await conn.execute(f'CREATE DATABASE "{db_name}"')
    finally:
        await conn.close()
    return await asyncpg.create_pool(dsn)
