"""公开文章的只读接口。

只返回网站首页本就对访客可见的内容（可见且非私密），不写任何数据。
"""
import re
from typing import Any, Dict, List

from fastapi import APIRouter, HTTPException, Path, Query

from ..repositories.supabase import SupabaseService

router = APIRouter(prefix="/public", tags=["Public Read"])

ARTICLE_FIELDS = "id,title,channel,original_link,publish_date,created_at"
SECTION_FIELDS = "section_type,language,content,sort_order"
REQUEST_FIELDS = "id,status,platform,article_id"
MAX_ID = 2**63 - 1

_YOUTUBE_ID = re.compile(r"(?:youtube\.com/(?:watch\?(?:\S*&)?v=|live/|embed/|shorts/)|youtu\.be/)([\w-]{11})")
_X_STATUS_ID = re.compile(r"(?:x|twitter)\.com/[^/]+/status/(\d+)")


def _escape_like(value: str) -> str:
    return value.replace("\\", "\\\\").replace("%", r"\%").replace("_", r"\_")


def _public_articles(columns: str):
    query = SupabaseService.get_client().table("keep_articles").select(columns)
    return query.eq("is_private", False).eq("is_visible", True)


def _requests():
    return SupabaseService.get_client().table("keep_article_requests").select(REQUEST_FIELDS)


def _without_private(rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return [row for row in rows if row.get("platform") != "private"]


@router.get("/articles")
def search_articles(
    keyword: str = Query(..., min_length=1, max_length=100),
    limit: int = Query(20, ge=1, le=50),
):
    """按标题搜索公开文章。"""
    rows = (
        _public_articles(ARTICLE_FIELDS)
        .ilike("title", f"%{_escape_like(keyword)}%")
        .order("id", desc=True)
        .limit(limit)
        .execute()
        .data
    )
    return {"articles": rows}


@router.get("/articles/{article_id}")
def get_article(article_id: int = Path(..., ge=1, le=MAX_ID)):
    """读取一篇公开文章及其总结、原文和分段。"""
    rows = _public_articles(f"{ARTICLE_FIELDS},content").eq("id", article_id).execute().data
    if not rows:
        raise HTTPException(status_code=404, detail="article not found")
    sections = (
        SupabaseService.get_client()
        .table("keep_article_sections")
        .select(SECTION_FIELDS)
        .eq("article_id", article_id)
        .order("sort_order")
        .execute()
        .data
    )
    return {"article": {**rows[0], "sections": sections}}


@router.get("/requests/{request_id}")
def get_request(request_id: int = Path(..., ge=1, le=MAX_ID)):
    """查询处理状态。"""
    rows = _without_private(_requests().eq("id", request_id).execute().data)
    if not rows:
        raise HTTPException(status_code=404, detail="request not found")
    return {"request": rows[0]}


@router.get("/requests")
def find_requests(url: str = Query(..., min_length=8, max_length=2048, pattern=r"^https?://")):
    """按原始链接查已有记录；YouTube 与 X 按内容 ID 匹配。"""
    match = _YOUTUBE_ID.search(url) or _X_STATUS_ID.search(url)
    if match:
        query = _requests().ilike("original_url", f"%{_escape_like(match.group(1))}%")
    else:
        trimmed = url.rstrip("/")
        query = _requests().in_("original_url", list(dict.fromkeys([url, trimmed, f"{trimmed}/"])))
    return {"requests": _without_private(query.order("id", desc=True).limit(20).execute().data)}
