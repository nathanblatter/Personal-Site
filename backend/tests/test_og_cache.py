"""OG cards are cached by content and the cache is bounded (portfolio-site-142).

These drive the real route functions against fake rows and count how often the
card is drawn.
"""
import io
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from PIL import Image

from app import main, models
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
    async def get(self, key):
        return None

    async def set(self, key, value, ttl=300):
        return None


class Result:
    def __init__(self, row):
        self.row = row

    def scalar_one_or_none(self):
        return self.row


class FakeDB:
    def __init__(self):
        self.post = SimpleNamespace(slug="hello", title="Hello world", subtitle="A first post", tags=["python", "ai"])
        self.project = SimpleNamespace(project_id="alpha", title="Alpha", description="A **case** study.", tags=["web"])

    async def execute(self, stmt):
        entity = stmt.column_descriptions[0]["entity"]
        wanted = [v for v in stmt.compile().params.values() if isinstance(v, str)]
        if entity is models.BlogPost:
            return Result(self.post if self.post and wanted == [self.post.slug] else None)
        if entity is models.Project:
            return Result(self.project if self.project and wanted == [self.project.project_id] else None)
        raise AssertionError(f"unexpected query for {entity}")


@pytest.fixture
def draws(monkeypatch):
    """Count calls to the real drawing function."""
    calls = []
    real = seo._generate_og_image

    def counting(title, tags, subtitle=""):
        calls.append(title)
        return real(title, tags, subtitle)

    # The fingerprint is taken first so that it hashes the real function's source.
    seo._og_cache.reset()
    seo.og_fingerprint()
    monkeypatch.setattr(seo, "_generate_og_image", counting)
    monkeypatch.setattr(seo, "cache", FakeCache())
    yield calls
    seo._og_cache.reset()


async def blog_card(db, slug="hello", if_none_match=None):
    return await seo.og_image(slug=slug, if_none_match=if_none_match, db=db)


async def project_card(db, project_id="alpha", if_none_match=None):
    return await seo.project_og_image(project_id=project_id, if_none_match=if_none_match, db=db)


@pytest.mark.asyncio
async def test_card_is_a_png_drawn_once(draws):
    db = FakeDB()
    first = await blog_card(db)
    second = await blog_card(db)
    assert len(draws) == 1
    assert first.body == second.body
    assert first.media_type == "image/png"
    assert Image.open(io.BytesIO(first.body)).size == (1200, 630)


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [
    lambda db: setattr(db.post, "title", "Hello again"),
    lambda db: setattr(db.post, "subtitle", "Rewritten"),
    lambda db: setattr(db.post, "tags", ["python"]),
], ids=["title", "subtitle", "tags"])
async def test_editing_a_post_changes_the_card_on_the_next_request(draws, edit):
    db = FakeDB()
    before = await blog_card(db)
    edit(db)
    after = await blog_card(db)
    assert len(draws) == 2
    assert after.body != before.body
    assert after.headers["etag"] != before.headers["etag"]
    # Reverting the edit is a hit on the earlier entry, not a third drawing.
    assert (await blog_card(FakeDB())).body == before.body
    assert len(draws) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("edit", [
    lambda db: setattr(db.project, "title", "Alpha 2"),
    lambda db: setattr(db.project, "description", "Something else."),
    lambda db: setattr(db.project, "tags", ["web", "ai"]),
], ids=["title", "description", "tags"])
async def test_editing_a_project_changes_the_card_on_the_next_request(draws, edit):
    db = FakeDB()
    before = await project_card(db)
    edit(db)
    after = await project_card(db)
    assert len(draws) == 2
    assert after.body != before.body


@pytest.mark.asyncio
async def test_process_memory_is_bounded_and_evicts_the_least_recently_used(draws, monkeypatch):
    monkeypatch.setattr(seo, "cache", DownCache())  # memory is the only store
    monkeypatch.setattr(seo._og_cache, "memory_entries", 3)
    db = FakeDB()
    for n in range(5):
        db.post.title = f"Post {n}"
        await blog_card(db)
    assert len(seo._og_cache.memory) == 3
    assert len(draws) == 5

    db.post.title = "Post 4"  # still held
    await blog_card(db)
    assert len(draws) == 5
    db.post.title = "Post 0"  # evicted, drawn again
    await blog_card(db)
    assert len(draws) == 6
    assert len(seo._og_cache.memory) == 3


def test_default_memory_bound_is_small():
    assert 0 < seo._og_cache.memory_entries <= 128


@pytest.mark.asyncio
async def test_hit_comes_from_redis_when_process_memory_is_empty(draws):
    """A restarted process reuses the stored card."""
    db = FakeDB()
    first = await blog_card(db)
    seo._og_cache.memory.clear()
    second = await blog_card(db)
    assert len(draws) == 1
    assert second.body == first.body
    assert all(key.startswith("og:png:") for key in seo.cache.store)


@pytest.mark.asyncio
async def test_damaged_redis_value_is_redrawn(draws):
    db = FakeDB()
    first = await blog_card(db)
    seo._og_cache.memory.clear()
    for key in seo.cache.store:
        seo.cache.store[key] = {"b64": "bm90IGEgcG5n"}  # "not a png"
    second = await blog_card(db)
    assert len(draws) == 2
    assert second.body == first.body


@pytest.mark.asyncio
async def test_drawing_code_change_redraws(draws, monkeypatch):
    """A deploy that changes the card's look must not reuse old cards."""
    db = FakeDB()
    before = await blog_card(db)
    monkeypatch.setattr(seo, "_og_fingerprint", "another-build")
    after = await blog_card(db)
    assert len(draws) == 2
    assert after.headers["etag"] != before.headers["etag"]


@pytest.mark.asyncio
async def test_post_project_and_page_cards_do_not_collide(draws, monkeypatch):
    """Same slug in all three routes: each is keyed on what it draws, not its name."""
    db = FakeDB()
    db.post.slug = db.project.project_id = "blog"
    post = await blog_card(db, slug="blog")
    project = await project_card(db, project_id="blog")
    page = await seo.page_og_image(slug="blog", if_none_match=None)
    assert len({post.body, project.body, page.body}) == 3
    assert len(draws) == 3


@pytest.mark.asyncio
async def test_headers_and_conditional_requests(draws):
    db = FakeDB()
    response = await blog_card(db)
    assert response.headers["cache-control"] == "public, max-age=86400"
    etag = response.headers["etag"]

    for header in (etag, f"W/{etag}"):
        not_modified = await blog_card(db, if_none_match=header)
        assert not_modified.status_code == 304 and not_modified.body == b""
        assert not_modified.headers["etag"] == etag

    db.post.title = "Edited"  # the old validator no longer matches
    changed = await blog_card(db, if_none_match=etag)
    assert changed.status_code == 200 and changed.body.startswith(b"\x89PNG")


@pytest.mark.asyncio
async def test_unknown_or_deleted_content_is_404_even_after_a_hit(draws):
    db = FakeDB()
    await blog_card(db)
    db.post = None  # deleted: the old slug-keyed dict kept serving the card
    with pytest.raises(HTTPException) as exc:
        await blog_card(db)
    assert exc.value.status_code == 404
    with pytest.raises(HTTPException):
        await project_card(db, project_id="missing")
    with pytest.raises(HTTPException):
        await seo.page_og_image(slug="missing", if_none_match=None)


def test_og_image_url_carries_the_content_hash():
    post = SimpleNamespace(slug="hello", title="Hello world", subtitle="A first post", tags=["python"])
    before = seo.og_image_url("/og/hello.png", seo.blog_og_inputs(post))
    assert before.startswith("https://nathanblatter.com/og/hello.png?v=")
    assert before == seo.og_image_url("/og/hello.png", seo.blog_og_inputs(post))
    post.title = "Hello again"
    assert seo.og_image_url("/og/hello.png", seo.blog_og_inputs(post)) != before


INDEX_HTML = """<html><head><title>x</title>
    <!-- Open Graph -->
    <meta property="og:image" content="https://nathanblatter.com/headshot.webp" />
    <!-- Twitter Card -->
    <meta name="twitter:image" content="https://nathanblatter.com/headshot.webp" />
</head><body></body></html>"""


def test_static_page_html_points_at_the_versioned_card():
    html = main._static_og_html("blog", INDEX_HTML)
    expected = seo.og_image_url("/og/page/blog.png", seo.page_og_inputs("blog"))
    assert html.count(f'content="{expected}"') == 2  # og:image and twitter:image
    # Home keeps the headshot, with no version parameter.
    assert 'content="https://nathanblatter.com/headshot.webp"' in main._static_og_html("", INDEX_HTML)
