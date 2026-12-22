"""The public blog list carries no post bodies (portfolio-site-136)."""
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main, schemas
from app.database import get_db
from app.routers import blog

BODY_A = "word " * 1000  # 5 minutes at 200 wpm
BODY_B = "## Heading\n\nA short post."


def post(id, slug, content, **over):
    row = dict(
        id=id, slug=slug, title=f"Title {id}", subtitle="Sub", content=content, excerpt=f"Excerpt {id}",
        cover_image_url=None, tags=["ai"], published=True, published_at="2026-12-01T00:00:00+00:00",
        created_at="2026-11-30T00:00:00+00:00", updated_at="2026-12-01T00:00:00+00:00", view_count=7,
    )
    row.update(over)
    return SimpleNamespace(**row)


class FakeDB:
    def __init__(self, posts):
        self.posts = posts
        self.queries = 0

    async def execute(self, stmt):
        self.queries += 1
        rows = self.posts
        return SimpleNamespace(
            scalars=lambda: SimpleNamespace(all=lambda: list(rows)),
            scalar_one_or_none=lambda: rows[0] if rows else None,
        )

    async def commit(self):
        pass

    async def refresh(self, obj):
        pass

    def add(self, obj):
        pass


class FakeCache:
    def __init__(self):
        self.store = {}

    async def get(self, key):
        return self.store.get(key)

    async def set(self, key, value, ttl=300):
        self.store[key] = value

    async def delete_prefix(self, prefix):
        for key in [k for k in self.store if k.startswith(prefix)]:
            del self.store[key]


@pytest.fixture
def site(monkeypatch):
    """The blog router over HTTP, so the response_model serialization is exercised."""
    cache = FakeCache()
    monkeypatch.setattr(blog, "cache", cache)
    db = FakeDB([post(1, "long", BODY_A), post(2, "short", BODY_B, subtitle=None, tags=None, view_count=None)])
    app = FastAPI()
    app.include_router(blog.router, prefix="/api/v1")

    async def _db():
        yield db

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[blog.require_auth] = lambda: None
    return SimpleNamespace(client=TestClient(app), db=db, cache=cache)


LIST_PAGE_FIELDS = {"id", "slug", "title", "subtitle", "excerpt", "cover_image_url", "tags", "published_at", "view_count", "read_minutes"}


def test_list_has_no_body_and_everything_the_page_renders(site):
    rows = site.client.get("/api/v1/blog").json()
    assert [r["slug"] for r in rows] == ["long", "short"]
    for row in rows:
        assert "content" not in row
        assert LIST_PAGE_FIELDS <= row.keys()
    assert rows[0]["read_minutes"] == 5 and rows[0]["excerpt"] == "Excerpt 1" and rows[0]["view_count"] == 7
    assert rows[1]["read_minutes"] == 1 and rows[1]["tags"] == [] and rows[1]["view_count"] == 0
    assert BODY_A.strip() not in site.client.get("/api/v1/blog").text


def test_search_results_are_lean_too(site):
    rows = site.client.get("/api/v1/blog", params={"q": "word"}).json()
    assert rows and all("content" not in r and "read_minutes" in r for r in rows)


def test_include_content_is_the_explicit_way_to_get_bodies(site):
    rows = site.client.get("/api/v1/blog", params={"include": "content"}).json()
    assert [r["content"] for r in rows] == [BODY_A, BODY_B]
    assert rows[0]["read_minutes"] == 5
    searched = site.client.get("/api/v1/blog", params={"include": "content", "q": "word"}).json()
    assert searched[0]["content"] == BODY_A
    assert site.client.get("/api/v1/blog", params={"include": "everything"}).status_code == 422


def test_bodies_are_never_written_to_the_list_cache(site):
    site.client.get("/api/v1/blog", params={"include": "content"})
    assert site.cache.store == {}
    site.client.get("/api/v1/blog")
    assert "content" not in str(site.cache.store)
    # ...and a cached lean list is not what an include=content caller gets back.
    assert site.client.get("/api/v1/blog", params={"include": "content"}).json()[0]["content"] == BODY_A


def test_single_post_still_has_the_body(site):
    body = site.client.get("/api/v1/blog/long").json()
    assert body["content"] == BODY_A and body["slug"] == "long"


def test_admin_list_keeps_full_posts(site):
    site.db.posts[1].tags, site.db.posts[1].view_count = [], 0  # that route's schema takes no nulls
    rows = site.client.get("/api/v1/blog/admin").json()
    assert rows[0]["content"] == BODY_A


def test_list_is_cached_and_a_write_drops_it(site):
    site.client.get("/api/v1/blog")
    before = site.db.queries
    assert site.client.get("/api/v1/blog").json()[0]["title"] == "Title 1"
    assert site.db.queries == before  # served from the cache

    site.db.posts[0].title = "Retitled"
    updated = site.client.put("/api/v1/blog/1", json={"title": "Retitled"})
    assert updated.status_code == 200
    assert site.cache.store == {}
    assert site.client.get("/api/v1/blog").json()[0]["title"] == "Retitled"


@pytest.mark.asyncio
async def test_blog_page_preload_is_the_lean_list(site, monkeypatch):
    class Session:
        async def __aenter__(self):
            return site.db

        async def __aexit__(self, *exc):
            return False

    monkeypatch.setattr(main, "AsyncSessionLocal", Session)
    payload = await main._preload_payload("blog")
    assert list(payload) == ["/blog"]
    assert all("content" not in r and r["read_minutes"] >= 1 for r in payload["/blog"])
    main._preload_script(payload)  # serializes

    single = await main._preload_payload("blog/long")
    assert single["/blog/long"]["content"] == BODY_A


@pytest.mark.parametrize("words,minutes", [(0, 1), (1, 1), (299, 1), (300, 2), (499, 2), (500, 3), (1000, 5), (1100, 6)])
def test_read_minutes_matches_the_frontend_formula(words, minutes):
    """frontend/src/lib/blogUtils.ts: Math.max(1, Math.round(words / 200)); halves round up."""
    assert blog.read_minutes(" ".join(["w"] * words)) == minutes


def test_read_minutes_handles_missing_body_and_odd_whitespace():
    assert blog.read_minutes(None) == 1
    assert blog.read_minutes("  a\n\nb\tc  ") == 1


def test_list_schema_has_no_content_field():
    assert "content" not in schemas.BlogPostListItem.model_fields
    assert "content" in schemas.BlogPostResponse.model_fields
