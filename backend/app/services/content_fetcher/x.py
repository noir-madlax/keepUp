"""X (Twitter) 内容获取器。

参照 YouTubeFetcher 规范接入 KeepUp 主链路：
- 免费优先：FxTwitter v2 (支持单推/长推/Thread/X Articles) -> VxTwitter -> Supadata metadata
- 推文内嵌视频：自动复用现有 Supadata 多 Key 池进行字幕/Whisper 转写
"""
from __future__ import annotations

import asyncio
from typing import Dict, Optional

from app.models.article import ArticleCreate
from app.models.author import AuthorInfo
from app.models.request import FetchRequest
from app.services.x_crawler import XCrawlerService, XPostData, get_x_crawler, is_x_url
from app.utils.logger import logger
from .base import ContentFetcher, VideoInfo


class XFetcher(ContentFetcher):
    """X (Twitter) 推文、串推与 X Articles 内容获取器"""

    def __init__(self, crawler: Optional[XCrawlerService] = None):
        super().__init__()
        self.platform = "X"
        self._crawler = crawler or get_x_crawler()
        self._cache: Dict[str, XPostData] = {}

    def can_handle(self, url: str) -> bool:
        return is_x_url(url)

    async def _load_post(self, url: str, *, include_video_transcript: bool) -> Optional[XPostData]:
        cached = self._cache.get(url)
        if cached is not None and (not include_video_transcript or not cached.has_video or cached.video_transcript is not None):
            return cached
        post = await asyncio.to_thread(
            self._crawler.fetch_post,
            url,
            include_thread=True,
            include_video_transcript=include_video_transcript,
        )
        if post is not None:
            self._cache[url] = post
        return post

    async def get_video_info(self, url: str) -> Optional[VideoInfo]:
        try:
            logger.info(f"开始获取 X 推文元信息: {url}")
            post = await self._load_post(url, include_video_transcript=False)
            if not post:
                logger.error(f"无法获取 X 推文信息: {url}")
                return None

            tags = ["X", "推文"]
            if post.article_body:
                tags.append("X Article")
            if len(post.thread_posts) > 1:
                tags.append("Thread")
            if post.has_video:
                tags.append("视频")

            author_dict = {
                "name": f"{post.author_name} (@{post.author_handle})" if post.author_handle else post.author_name,
                "icon": post.author_avatar,
                "channel_id": post.author_handle,
            }

            description = post.text[:300] if post.text else post.article_title
            article = ArticleCreate(
                title=post.display_title,
                content=post.article_body or post.text,
                channel="X",
                tags=tags,
                original_link=url,
                publish_date=post.publish_date,
                cover_image_url=post.cover_image_url,
            )

            logger.info(f"成功获取 X 推文元信息: provider={post.provider}, title={post.display_title[:60]}")
            return VideoInfo(
                title=post.display_title,
                description=description,
                author=author_dict,
                article=article,
            )
        except Exception as exc:
            logger.error(f"获取 X 推文元信息失败: {exc}", exc_info=True)
            return None

    async def fetch(self, url: str, request: Optional[FetchRequest] = None) -> Optional[str]:
        try:
            logger.info(f"开始获取 X 推文完整内容: {url}")
            post = await self._load_post(url, include_video_transcript=True)
            if not post:
                logger.error(f"无法获取 X 推文内容: {url}")
                return None

            content = post.to_content_text()
            if not content.strip():
                logger.error(f"X 推文内容为空: {url}")
                return None

            logger.info(
                f"成功获取 X 推文内容: provider={post.provider}, length={len(content)}, "
                f"thread={len(post.thread_posts)}, article={bool(post.article_body)}, "
                f"video_transcript={bool(post.video_transcript)}"
            )
            return content
        except Exception as exc:
            logger.error(f"获取 X 推文内容失败: {exc}", exc_info=True)
            return None

    async def get_author_info(self, url: str) -> Optional[AuthorInfo]:
        try:
            post = await self._load_post(url, include_video_transcript=False)
            if not post:
                return None
            return AuthorInfo(
                name=f"{post.author_name} (@{post.author_handle})" if post.author_handle else post.author_name,
                icon=post.author_avatar,
                platform="X",
            )
        except Exception as exc:
            logger.error(f"获取 X 作者信息失败: {exc}")
            return None

    async def get_chapters(self, url: str) -> Optional[str]:
        return None
