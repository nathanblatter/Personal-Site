"""Earlier versions of a journal entry: what a redo replaced, and the way back."""

import json
import uuid

import asyncpg

_CREATE_ENTRY_VERSIONS = """
CREATE TABLE IF NOT EXISTS entry_versions (
    id           UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    entry_id     UUID NOT NULL REFERENCES entries(id) ON DELETE CASCADE,
    narrative    TEXT,
    final_text   TEXT,
    drift_score  DOUBLE PRECISION,
    drift_flags  JSONB,
    transcripts  JSONB NOT NULL,   -- [{recording_id, raw_text, source}]
    reason       TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
"""


async def ensure_schema(conn: asyncpg.Connection) -> None:
    """Idempotent, and run by both the API and the worker at start. The lock keeps two
    simultaneous starts from racing on CREATE TABLE."""
    async with conn.transaction():
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('journal_versions_ddl'))")
        await conn.execute("ALTER TABLE transcripts ADD COLUMN IF NOT EXISTS source TEXT")
        # NULL | running | failed
        await conn.execute("ALTER TABLE entries ADD COLUMN IF NOT EXISTS redo_state TEXT")
        await conn.execute("ALTER TABLE entries ADD COLUMN IF NOT EXISTS redo_requested_at TIMESTAMPTZ")
        await conn.execute(_CREATE_ENTRY_VERSIONS)


async def save_current(conn: asyncpg.Connection, entry_id: uuid.UUID, reason: str) -> None:
    await conn.execute(
        "INSERT INTO entry_versions "
        "(entry_id, narrative, final_text, drift_score, drift_flags, transcripts, reason) "
        "SELECT e.id, e.narrative, e.final_text, e.drift_score, e.drift_flags, "
        "  COALESCE((SELECT jsonb_agg(jsonb_build_object('recording_id', t.recording_id, "
        "    'raw_text', t.raw_text, 'source', t.source) ORDER BY r.sequence) "
        "    FROM transcripts t JOIN recordings r ON r.id = t.recording_id "
        "    WHERE r.entry_id = e.id), '[]'::jsonb), $2 "
        "FROM entries e WHERE e.id = $1",
        entry_id, reason,
    )


async def swap_with_latest(conn: asyncpg.Connection, entry_id: uuid.UUID) -> bool:
    """Trade the entry's text for its latest saved version. The text it had becomes the
    saved version, so doing it twice changes nothing. False if there is none."""
    async with conn.transaction():
        await conn.fetchval("SELECT id FROM entries WHERE id = $1 FOR UPDATE", entry_id)
        old = await conn.fetchrow(
            "SELECT * FROM entry_versions WHERE entry_id = $1 ORDER BY created_at DESC LIMIT 1", entry_id
        )
        if old is None:
            return False
        await save_current(conn, entry_id, "before switching back")
        await conn.execute(
            "UPDATE entries SET narrative = $2, final_text = $3, drift_score = $4, "
            "drift_flags = $5::jsonb, redo_state = NULL WHERE id = $1",
            entry_id, old["narrative"], old["final_text"], old["drift_score"], old["drift_flags"],
        )
        for t in json.loads(old["transcripts"]):
            await conn.execute(
                "UPDATE transcripts SET raw_text = $2, source = $3 WHERE recording_id = $1",
                uuid.UUID(t["recording_id"]), t["raw_text"], t["source"],
            )
        await conn.execute("DELETE FROM entry_versions WHERE id = $1", old["id"])
    return True
