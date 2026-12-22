"""/resume.pdf compiles once per content version (portfolio-site-135).

The cache key is a hash of the renderer's inputs, so these tests drive the real
route function against fake rows and count how often the LaTeX step runs.
"""
import asyncio
import threading
from types import SimpleNamespace

import pytest

from app import models, resume_cache, resume_pdf, resume_tex
from app.auth import create_token
from app.routers import seo


class FakeCache:
    """Stands in for app.cache.cache (Redis)."""

    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ttl=300):
        self.store[key] = value


class DownCache:
    """Redis unreachable: app.cache swallows the error, so reads miss and writes vanish."""

    async def get(self, key):
        return None

    async def set(self, key, value, ttl=300):
        return None


class Result:
    def __init__(self, rows):
        self.rows = rows

    def scalars(self):
        return self

    def all(self):
        return list(self.rows)

    def scalar_one_or_none(self):
        return self.rows[0] if self.rows else None


class FakeDB:
    """Answers the route's seven selects from in-memory rows."""

    def __init__(self):
        self.about = SimpleNamespace(id=1, bio_paragraphs=["Builder.", "Second."], gpa="3.9")
        self.experience = [
            SimpleNamespace(id=1, title="Engineer", subtitle="Acme", year="2026", description="• Shipped", kind="work",
                            on_resume=True, active=False, sort_order=0),
        ]
        self.skills = [SimpleNamespace(name="Python", category="Languages")]
        self.projects = [
            SimpleNamespace(title="Alpha", summary="• web", description="long", tags=["web"], year="2026", link=None, metrics=[]),
            SimpleNamespace(title="Beta", summary="• ai", description="long", tags=["ai"], year="2026", link=None, metrics=[]),
        ]
        self.coursework = [SimpleNamespace(name="Databases")]
        self.variants = [
            SimpleNamespace(key="general", is_default=True, headline="Engineer", summary="General summary", emphasis_tags=[]),
            SimpleNamespace(key="ai", is_default=False, headline="AI Engineer", summary="Tailored summary", emphasis_tags=["ai"]),
        ]
        self.extras = SimpleNamespace(key="resume", data={"achievements": ["Won a thing"]})

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        if entity is models.About:
            return Result([self.about] if self.about else [])
        if entity is models.Experience:
            return Result(self.experience)
        if entity is models.Skill:
            return Result(self.skills)
        if entity is models.Project:
            return Result(self.projects)
        if entity is models.Coursework:
            return Result(self.coursework)
        if entity is models.SiteContent:
            return Result([self.extras])
        if entity is models.ResumeVariant:
            params = stmt.compile().params
            wanted = [v for v in params.values() if isinstance(v, str)]
            if wanted:  # WHERE key = :key
                return Result([v for v in self.variants if v.key == wanted[0]])
            return Result([v for v in self.variants if v.is_default])
        raise AssertionError(f"unexpected query for {entity}")


@pytest.fixture
def compiles(monkeypatch):
    """Replace the LaTeX step with a counter; the 'PDF' is a function of its input."""
    calls = []

    def fake_latex(about, experience, skills, projects, coursework, variant=None):
        calls.append((about, variant))
        return ("%PDF-fake " + repr((about, experience, skills, projects, coursework, variant))).encode()

    monkeypatch.setattr(resume_tex, "generate_resume_pdf_latex", fake_latex)
    monkeypatch.setattr(resume_cache, "cache", FakeCache())
    resume_cache.reset()
    yield calls
    resume_cache.reset()


async def get_pdf(db, variant="", auth_token=None, if_none_match=None):
    return await seo.resume_pdf(variant=variant, auth_token=auth_token, if_none_match=if_none_match, db=db)


@pytest.mark.asyncio
async def test_second_request_does_not_compile_and_is_byte_identical(compiles):
    db = FakeDB()
    first = await get_pdf(db)
    second = await get_pdf(db)
    assert len(compiles) == 1
    assert first.body == second.body and first.body.startswith(b"%PDF")
    assert first.headers["etag"] == second.headers["etag"]


@pytest.mark.asyncio
async def test_hit_comes_from_redis_when_process_memory_is_empty(compiles):
    """A restarted process (or another worker) reuses the stored PDF."""
    db = FakeDB()
    first = await get_pdf(db)
    resume_cache._memory.clear()
    second = await get_pdf(db)
    assert len(compiles) == 1
    assert second.body == first.body


@pytest.mark.asyncio
async def test_process_memory_serves_hits_while_redis_is_down(compiles, monkeypatch):
    monkeypatch.setattr(resume_cache, "cache", DownCache())
    db = FakeDB()
    first = await get_pdf(db)
    second = await get_pdf(db)
    assert len(compiles) == 1
    assert second.body == first.body


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [
    lambda db: setattr(db.about, "gpa", "4.0"),
    lambda db: setattr(db.about, "bio_paragraphs", ["Rewritten."]),
    lambda db: setattr(db.experience[0], "description", "• Shipped more"),
    lambda db: setattr(db.experience[0], "on_resume", False),
    lambda db: setattr(db.skills[0], "name", "Rust"),
    lambda db: setattr(db.projects[0], "summary", "• rewritten"),
    lambda db: setattr(db.coursework[0], "name", "Networks"),
    lambda db: setattr(db.variants[0], "summary", "New default summary"),
    lambda db: setattr(db.extras, "data", {"achievements": ["Won another"]}),
], ids=["about-gpa", "about-bio", "experience-text", "experience-hidden", "skill", "project", "coursework", "default-variant", "resume-extras"])
async def test_an_edit_recompiles_on_the_next_request(compiles, edit):
    db = FakeDB()
    before = await get_pdf(db)
    edit(db)
    after = await get_pdf(db)
    assert len(compiles) == 2
    assert after.body != before.body
    assert after.headers["etag"] != before.headers["etag"]
    # Reverting the edit is a hit on the earlier entry, not a third compile.
    assert (await get_pdf(FakeDB())).body == before.body
    assert len(compiles) == 2


@pytest.mark.asyncio
async def test_renderer_change_recompiles(compiles, monkeypatch):
    """A deploy that changes the template or tectonic must not reuse old output."""
    db = FakeDB()
    await get_pdf(db)
    monkeypatch.setattr(resume_cache, "_renderer_fingerprint", "another-build")
    await get_pdf(db)
    assert len(compiles) == 2


@pytest.mark.asyncio
async def test_failed_latex_serves_the_fallback_but_caches_nothing(compiles, monkeypatch):
    attempts = []

    def broken(*args, **kwargs):
        attempts.append(1)
        raise RuntimeError("tectonic failed")

    monkeypatch.setattr(resume_tex, "generate_resume_pdf_latex", broken)
    monkeypatch.setattr(resume_pdf, "generate_resume_pdf", lambda *a, **k: b"%PDF-reportlab")
    db = FakeDB()

    first = await get_pdf(db)
    assert first.body == b"%PDF-reportlab"
    assert "etag" not in first.headers
    assert "no-store" in first.headers["cache-control"]
    assert resume_cache.cache.store == {} and not resume_cache._memory

    await get_pdf(db)
    assert len(attempts) == 2  # LaTeX is retried, not skipped

    # Once LaTeX works again the real PDF is served and stored.
    monkeypatch.setattr(resume_tex, "generate_resume_pdf_latex", lambda *a, **k: b"%PDF-latex")
    assert (await get_pdf(db)).body == b"%PDF-latex"
    assert len(resume_cache.cache.store) == 1


@pytest.mark.asyncio
async def test_both_renderers_failing_raises_and_caches_nothing(compiles, monkeypatch):
    def broken(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(resume_tex, "generate_resume_pdf_latex", broken)
    monkeypatch.setattr(resume_pdf, "generate_resume_pdf", broken)
    with pytest.raises(RuntimeError):
        await get_pdf(FakeDB())
    assert resume_cache.cache.store == {} and not resume_cache._memory and not resume_cache._inflight


@pytest.mark.asyncio
async def test_concurrent_first_requests_compile_once(compiles, monkeypatch):
    started = threading.Event()
    release = threading.Event()
    count = []

    def slow(*args, **kwargs):
        count.append(1)
        started.set()
        assert release.wait(5)
        return b"%PDF-slow"

    monkeypatch.setattr(resume_tex, "generate_resume_pdf_latex", slow)
    requests = [asyncio.create_task(get_pdf(FakeDB())) for _ in range(8)]
    await asyncio.to_thread(started.wait, 5)
    await asyncio.sleep(0.05)  # let every request reach the shared build
    release.set()
    responses = await asyncio.gather(*requests)
    assert len(count) == 1
    assert {r.body for r in responses} == {b"%PDF-slow"}
    assert not resume_cache._inflight


@pytest.mark.asyncio
async def test_visitor_variant_param_gets_the_default_pdf(compiles):
    db = FakeDB()
    default = await get_pdf(db)
    visitor = await get_pdf(db, variant="ai")  # signed out
    assert visitor.body == default.body
    assert len(compiles) == 1
    assert visitor.headers["content-disposition"] == 'inline; filename="NathanBlatter_Resume.pdf"'


@pytest.mark.asyncio
async def test_admin_variant_is_never_stored_under_the_public_key(compiles):
    db = FakeDB()
    admin = await get_pdf(db, variant="ai", auth_token=create_token("owner"))  # first, so it fills the cache
    public = await get_pdf(db)
    visitor = await get_pdf(db, variant="ai")
    assert len(compiles) == 2
    assert b"Tailored summary" in admin.body
    assert b"Tailored summary" not in public.body and b"General summary" in public.body
    assert visitor.body == public.body
    assert admin.headers["etag"] != public.headers["etag"]
    assert admin.headers["content-disposition"] == 'inline; filename="NathanBlatter_Resume_ai.pdf"'


@pytest.mark.asyncio
async def test_headers_keep_shared_caches_out_and_let_the_browser_revalidate(compiles):
    db = FakeDB()
    response = await get_pdf(db)
    assert response.media_type == "application/pdf"
    assert response.headers["cache-control"] == "private, no-cache"
    assert response.headers["cdn-cache-control"] == "no-store"
    etag = response.headers["etag"]

    for header in (etag, f"W/{etag}", f'"other", {etag}'):
        not_modified = await get_pdf(db, if_none_match=header)
        assert not_modified.status_code == 304 and not_modified.body == b""
        assert not_modified.headers["etag"] == etag

    db.about.gpa = "4.0"  # after an edit the old validator no longer matches
    changed = await get_pdf(db, if_none_match=etag)
    assert changed.status_code == 200 and changed.body.startswith(b"%PDF")


@pytest.mark.asyncio
async def test_missing_about_row_is_404(compiles):
    from fastapi import HTTPException

    db = FakeDB()
    db.about = None
    with pytest.raises(HTTPException) as exc:
        await get_pdf(db)
    assert exc.value.status_code == 404
    assert compiles == []


def test_key_is_stable_across_dict_ordering():
    resume_cache.reset()
    a = resume_cache.pdf_cache_key({"about": {"gpa": "4.0", "contact": {}}, "variant": None})
    b = resume_cache.pdf_cache_key({"variant": None, "about": {"contact": {}, "gpa": "4.0"}})
    assert a == b
    assert a != resume_cache.pdf_cache_key({"about": {"gpa": "3.9", "contact": {}}, "variant": None})
