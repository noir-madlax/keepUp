"""X (Twitter) 抓取与额度监控 API 路由。

所有接口均在响应中返回 `quota` 字段，方便每次调用直接掌握各数据源剩余额度。
"""
from __future__ import annotations

import asyncio
from typing import Optional

from fastapi import APIRouter, HTTPException, Query

from app.services.x_crawler import (
    SECURITY_SEARCH_TEMPLATES,
    SECURITY_X_PRESETS,
    get_x_crawler,
    is_x_url,
)

router = APIRouter(prefix="/x", tags=["X Crawler"])


@router.get("/quota")
async def get_x_quota(refresh: bool = Query(default=True, description="是否跳过缓存实时查询上游剩余额度")):
    """查看 FxTwitter/VxTwitter/Supadata/SerpAPI 当前剩余额度与多 Key 池状态。"""
    crawler = get_x_crawler()
    quota = await asyncio.to_thread(crawler.quota.snapshot, refresh)
    return {"success": True, "quota": quota}


@router.get("/post")
async def fetch_x_post(
    url: str = Query(..., description="X/Twitter 推文链接，如 https://x.com/zachxbt/status/..."),
    include_thread: bool = Query(default=True, description="是否自动展开 Thread 串推"),
    include_video_transcript: bool = Query(default=True, description="含视频时是否走 Supadata 转写"),
    refresh_quota: bool = Query(default=False, description="是否强制刷新上游额度缓存"),
):
    """抓取单条 X 推文 / Thread / X Article / 内嵌视频转写，并返回当前额度。"""
    if not is_x_url(url):
        raise HTTPException(status_code=400, detail="不支持的 X/Twitter 推文链接格式")

    crawler = get_x_crawler()
    post = await asyncio.to_thread(
        crawler.fetch_post,
        url,
        include_thread=include_thread,
        include_video_transcript=include_video_transcript,
    )
    quota = await asyncio.to_thread(crawler.quota.snapshot, refresh_quota)

    if post is None:
        raise HTTPException(
            status_code=502,
            detail={"message": "无法抓取该 X 推文（可能已删除、私密或上游暂不可用）", "quota": quota},
        )

    return {
        "success": True,
        "provider_used": post.provider,
        "data": post.to_dict(),
        "content_text": post.to_content_text(),
        "quota": quota,
    }


@router.get("/profile/{handle}/posts")
async def fetch_x_profile_posts(
    handle: str,
    count: int = Query(default=10, ge=1, le=50, description="拉取条数（1~50）"),
    cursor: Optional[str] = Query(default=None, description="分页游标"),
    fallback_search: bool = Query(default=True, description="FxTwitter 时间线失败时是否降级用 SerpAPI"),
    refresh_quota: bool = Query(default=False, description="是否强制刷新上游额度缓存"),
):
    """拉取指定公开 X 账号的近期推文列表，并返回当前额度。"""
    crawler = get_x_crawler()
    try:
        result = await asyncio.to_thread(
            crawler.fetch_profile_posts,
            handle,
            count=count,
            cursor=cursor,
            fallback_search=fallback_search,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    quota = await asyncio.to_thread(crawler.quota.snapshot, refresh_quota)
    return {"success": True, **result, "quota": quota}


@router.get("/search")
async def search_x_posts(
    q: str = Query(default="", description="搜索关键词，如 Binance EIP-7702 OR Arkea"),
    accounts: Optional[str] = Query(default=None, description="限定账号列表，逗号分隔，如 zachxbt,SlowMist_Team"),
    preset: Optional[str] = Query(
        default=None,
        description="使用内置安全情报大 V 分组：onchain_forensics / chain_intel_firms / apt_tradfi_redteam / all",
    ),
    since: Optional[str] = Query(default=None, description="起始日期 YYYY-MM-DD，如 2026-10-01"),
    limit: int = Query(default=10, ge=1, le=20, description="最多返回条数（1~20）"),
    hydrate: bool = Query(default=True, description="是否用免费 FxTwitter/VxTwitter 补全完整正文和 Thread"),
    refresh_quota: bool = Query(default=False, description="是否强制刷新上游额度缓存"),
):
    """按关键词 / 安全预设账号搜索 X 推文并补全全文，每次返回当前额度。"""
    if not (q.strip() or accounts or preset):
        raise HTTPException(status_code=400, detail="请至少提供 q、accounts 或 preset 之一")

    account_list = [a.strip() for a in accounts.split(",") if a.strip()] if accounts else None
    crawler = get_x_crawler()
    try:
        result = await asyncio.to_thread(
            crawler.search_posts,
            q,
            accounts=account_list,
            preset=preset,
            since=since,
            limit=limit,
            hydrate=hydrate,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    quota = await asyncio.to_thread(crawler.quota.snapshot, refresh_quota)
    return {"success": True, **result, "quota": quota}


@router.get("/presets/security")
async def list_security_presets():
    """获取内置的安全渗透/盗币 X 情报大 V 分组与检索模板。"""
    return {
        "success": True,
        "presets": SECURITY_X_PRESETS,
        "search_templates": SECURITY_SEARCH_TEMPLATES,
    }
