from typing import Optional, Tuple

from app.services.x_crawler import parse_x_status_url
from app.utils.logger import logger
from .base import PlatformParser


class XParser(PlatformParser):
    """X (Twitter) 推文 / Thread / X Articles 链接解析器"""

    def can_handle(self, url: str) -> bool:
        return parse_x_status_url(url) is not None

    async def parse(self, url: str) -> Optional[Tuple[str, str, str]]:
        parsed = parse_x_status_url(url)
        if not parsed:
            return None
        _, _, canonical_url = parsed
        logger.info(f"解析 X URL: {url} -> {canonical_url}")
        return ("x", canonical_url, url)
