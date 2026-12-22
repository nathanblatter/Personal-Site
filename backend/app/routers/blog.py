from datetime import datetime, timezone
from typing import List, Union
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import func, select
from app.database import get_db
from app import models, schemas
from app.auth import require_auth
from app.cache import cache

router = APIRouter(prefix="/blog", tags=["blog"])


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _substring_search(base, q: str):
    """Fallback: case-insensitive substring match, newest first."""
    return base.where(
        func.lower(models.BlogPost.title).contains(q.lower())
        | func.lower(models.BlogPost.content).contains(q.lower())
        | func.lower(models.BlogPost.excerpt).contains(q.lower())
    ).order_by(models.BlogPost.published_at.desc())


LIST_CACHE_KEY = "page:blog:list"  # dropped by the delete_prefix("page:blog") on every write
LIST_CACHE_TTL = 300

_LIST_FIELDS = (
    "id", "slug", "title", "subtitle", "excerpt", "cover_image_url", "tags",
    "published", "published_at", "created_at", "updated_at", "view_count",
)


def read_minutes(content: str | None) -> int:
    """Minutes at 200 words a minute, at least 1.

    Must give the same number as ``readTime`` in frontend/src/lib/blogUtils.ts,
    which the post page still uses, so a card and its post never disagree. JS
    ``Math.round`` rounds halves up; Python's ``round`` does not.
    """
    text = (content or "").strip()
    words = len(text.split()) if text else 1  # JS: "".split(/\s+/) is [""]
    return max(1, (words + 100) // 200)


def list_item(post, with_content: bool = False) -> dict:
    """A blog row as the list returns it: no body unless it was asked for."""
    item = {field: getattr(post, field) for field in _LIST_FIELDS}
    item["tags"] = item["tags"] or []
    item["view_count"] = item["view_count"] or 0
    item["read_minutes"] = read_minutes(post.content)
    if with_content:
        item["content"] = post.content
    return item


@router.get("", response_model=List[Union[schemas.BlogPostListItemWithContent, schemas.BlogPostListItem]])
async def list_published_posts(
    q: str = Query(None, min_length=1, max_length=200),
    include: str = Query(None, pattern="^content$", description="`content` adds each post's full body"),
    db: AsyncSession = Depends(get_db),
):
    """Published posts, newest first (or by relevance with ``q``).

    Rows carry no body: the list page shows a title, an excerpt and a read time,
    and the bodies were 90% of the response. A caller that needs them asks with
    ``?include=content``; one post's body is at ``GET /blog/{slug}``. Search
    still matches against the full body either way.
    """
    with_content = include == "content"
    base = select(models.BlogPost).where(models.BlogPost.published == True)  # noqa: E712

    if not q:
        if not with_content:
            cached = await cache.get(LIST_CACHE_KEY)
            if cached is not None:
                return cached
        result = await db.execute(base.order_by(models.BlogPost.published_at.desc()))
        items = [list_item(p, with_content) for p in result.scalars().all()]
        if not with_content:
            await cache.set(LIST_CACHE_KEY, items, ttl=LIST_CACHE_TTL)
        return items

    # Full-text search with relevance ranking (Postgres). Falls back to a
    # substring match if FTS finds nothing (e.g. partial/prefix terms) or errors.
    try:
        doc = func.to_tsvector(
            "english",
            func.concat_ws(
                " ",
                models.BlogPost.title,
                models.BlogPost.subtitle,
                models.BlogPost.excerpt,
                models.BlogPost.content,
            ),
        )
        ts_query = func.plainto_tsquery("english", q)
        ranked = (
            base.where(doc.op("@@")(ts_query))
            .order_by(func.ts_rank(doc, ts_query).desc(), models.BlogPost.published_at.desc())
        )
        result = await db.execute(ranked)
        rows = result.scalars().all()
        if rows:
            return [list_item(p, with_content) for p in rows]
    except Exception:
        pass

    result = await db.execute(_substring_search(base, q))
    return [list_item(p, with_content) for p in result.scalars().all()]


@router.get("/admin", response_model=List[schemas.BlogPostResponse])
async def list_all_posts(db: AsyncSession = Depends(get_db), _: None = Depends(require_auth)):
    result = await db.execute(
        select(models.BlogPost).order_by(models.BlogPost.created_at.desc())
    )
    return result.scalars().all()


@router.post("", response_model=schemas.BlogPostResponse, status_code=status.HTTP_201_CREATED)
async def create_post(
    payload: schemas.BlogPostCreate,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_auth),
):
    now = _now()
    post = models.BlogPost(
        **payload.model_dump(),
        created_at=now,
        updated_at=now,
        published_at=now if payload.published else None,
    )
    db.add(post)
    await db.commit()
    await db.refresh(post)
    await cache.delete_prefix("page:blog")
    return post


@router.put("/{post_id}", response_model=schemas.BlogPostResponse)
async def update_post(
    post_id: int,
    payload: schemas.BlogPostUpdate,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_auth),
):
    result = await db.execute(select(models.BlogPost).where(models.BlogPost.id == post_id))
    post = result.scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")

    data = payload.model_dump(exclude_unset=True)
    if data.get("published") and not post.published:
        data["published_at"] = _now()

    for key, value in data.items():
        setattr(post, key, value)
    post.updated_at = _now()

    await db.commit()
    await db.refresh(post)
    await cache.delete_prefix("page:blog")
    return post


@router.delete("/{post_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_post(
    post_id: int,
    db: AsyncSession = Depends(get_db),
    _: None = Depends(require_auth),
):
    result = await db.execute(select(models.BlogPost).where(models.BlogPost.id == post_id))
    post = result.scalar_one_or_none()
    if not post:
        raise HTTPException(status_code=404, detail="Post not found")
    await db.delete(post)
    await db.commit()
    await cache.delete_prefix("page:blog")


@router.get("/{slug}", response_model=schemas.BlogPostResponse)
async def get_post_by_slug(slug: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(models.BlogPost).where(models.BlogPost.slug == slug)
    )
    post = result.scalar_one_or_none()
    if not post or not post.published:
        raise HTTPException(status_code=404, detail="Post not found")
    return post


@router.post("/{slug}/view", status_code=status.HTTP_204_NO_CONTENT)
async def increment_view(slug: str, db: AsyncSession = Depends(get_db)):
    result = await db.execute(
        select(models.BlogPost).where(models.BlogPost.slug == slug)
    )
    post = result.scalar_one_or_none()
    if not post or not post.published:
        raise HTTPException(status_code=404, detail="Post not found")
    post.view_count = (post.view_count or 0) + 1
    await db.commit()
