"""X (Twitter) 免费优先抓取服务与多 Key 额度管理。

设计原则（与 KeepUp 现有 YouTube/Supadata 架构保持一致）：
1. 单条推文 / 长推（Note Tweet）/ Thread 串推 / X Articles 长文：
   - 首层：FxTwitter v2 API（完全免费、免 API Key，支持 `/2/thread/{id}` 与 `/2/status/{id}`）
   - 兜底 1：VxTwitter API（完全免费、免 API Key）
   - 兜底 2：Supadata `/v1/metadata`（复用现有 `SUPERDATA_KEY` + `SUPERDATA_KEYS` 多 Key 池）
2. 推文内嵌视频转写：
   - 复用现有 `SupadataTranscriptClient`（`/v1/transcript?mode=auto`，多 Key 自动轮换）
3. 博主时间线与全网关键词搜 X：
   - 博主时间线：优先免费 `FxTwitter /2/profile/{handle}/statuses`，若对方返回 404/500 则降级走 SerpAPI `site:x.com/{handle}/status` + FxTwitter 正文补全
   - 关键词搜 X：SerpAPI 多 Key 池（`SERPAPI_KEY` + `SERPAPI_KEYS`）执行 Google `site:x.com/*/status` 发现链接，再由免费 FxTwitter/VxTwitter 拉取完整推文/Thread/长文
4. 额度透明：
   - 每次调用均附带 `quota` 快照，实时查询 Supadata `GET /v1/me` 与 SerpAPI `GET /account`（带短 TTL 缓存），绝不泄露明文 API Key。
"""
from __future__ import annotations

import os
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import requests

try:
    from dotenv import load_dotenv
except ImportError:  # pragma: no cover
    def load_dotenv(*_args, **_kwargs):
        return False

from app.services.transcript.supadata import (
    SupadataKeyPool,
    SupadataTranscriptClient,
    get_process_pool as get_supadata_pool,
)

try:
    from app.utils.logger import logger
except Exception:  # pragma: no cover
    import logging

    logger = logging.getLogger(__name__)


X_ALLOWED_HOSTS = {
    "x.com",
    "www.x.com",
    "mobile.x.com",
    "twitter.com",
    "www.twitter.com",
    "mobile.twitter.com",
    "fxtwitter.com",
    "www.fxtwitter.com",
    "vxtwitter.com",
    "www.vxtwitter.com",
    "fixupx.com",
    "www.fixupx.com",
}

_STATUS_PATH_RE = re.compile(
    r"^/(?:i/web|(?P<handle>[A-Za-z0-9_]{1,30}))/status(?:es)?/(?P<tweet_id>\d{1,25})(?:/.*)?$",
    re.IGNORECASE,
)

_HANDLE_CLEAN_RE = re.compile(r"^[A-Za-z0-9_]{1,30}$")

# 针对安全渗透 / 交易所盗币 / 银行支付劫案 / 供应链攻击的 X 情报预设分组
SECURITY_X_PRESETS: Dict[str, Dict[str, Any]] = {
    "onchain_forensics": {
        "label": "链上取证与盗币追踪",
        "accounts": [
            "zachxbt",
            "PeckShieldAlert",
            "SlowMist_Team",
            "EvilCos",
            "Phalcon_xyz",
            "BlockSecTeam",
            "CertiKAlert",
            "CyversAlerts",
            "tayvano_",
            "samczsun",
            "SEAL_911",
            "RektHQ",
        ],
    },
    "chain_intel_firms": {
        "label": "链上情报与执法溯源机构",
        "accounts": [
            "arkham",
            "elliptic",
            "trmlabs",
            "chainalysis",
        ],
    },
    "apt_tradfi_redteam": {
        "label": "传统金融劫案 / APT 渗透 / 供应链与移动端漏洞",
        "accounts": [
            "BleepinComputer",
            "TheRecord_Media",
            "briankrebs",
            "vxunderground",
            "Mandiant",
            "CISAgov",
            "citizenlab",
            "ChaofanShou",
            "OfficerCIA",
        ],
    },
}

SECURITY_SEARCH_TEMPLATES: List[Dict[str, str]] = [
    {
        "name": "交易所/钱包渗透与盗币复盘",
        "query": '(hack OR exploit OR drained OR heist OR "post-mortem" OR "root cause") (exchange OR wallet OR hot wallet OR EIP-7702 OR signer)',
    },
    {
        "name": "银行/支付公司/跨境金融科技劫案",
        "query": '(bank OR fintech OR payment OR payout OR "maker-checker" OR SWIFT) (heist OR hack OR breach OR stolen OR fraud)',
    },
    {
        "name": "朝鲜 APT / 假招聘 / 供应链 / 内部 AI 工具渗透",
        "query": '(Lazarus OR TraderTraitor OR DPRK OR "fake interview" OR "supply chain" OR "hardware implant") (crypto OR wallet OR exchange OR stealer)',
    },
    {
        "name": "iOS / 浏览器 / 第三方脚本盗密链",
        "query": '(DarkSword OR Coruna OR Optimizely OR infostealer OR "0-day") (wallet OR iOS OR seed OR drainer)',
    },
]


def is_x_url(url: str) -> bool:
    """判断是否为受支持的 X / Twitter 推文 URL。"""
    return parse_x_status_url(url) is not None


def parse_x_status_url(url: str) -> Optional[Tuple[str, str, str]]:
    """解析 X/Twitter 推文 URL，返回 (handle, tweet_id, canonical_url)。"""
    if not url or not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw.startswith(("http://", "https://")):
        raw = "https://" + raw
    try:
        parsed = urlparse(raw)
    except Exception:
        return None
    host = (parsed.hostname or "").lower()
    if host not in X_ALLOWED_HOSTS:
        return None
    match = _STATUS_PATH_RE.match(parsed.path or "")
    if not match:
        return None
    handle = match.group("handle") or "i"
    tweet_id = match.group("tweet_id")
    canonical = f"https://x.com/{handle}/status/{tweet_id}"
    return handle, tweet_id, canonical


def normalize_handle(handle: str) -> str:
    cleaned = (handle or "").strip().lstrip("@")
    if not _HANDLE_CLEAN_RE.match(cleaned):
        raise ValueError(f"非法的 X 用户名: {handle}")
    return cleaned


def _parse_created_at(created_at: Optional[str], created_timestamp: Optional[int] = None) -> Optional[datetime]:
    if created_timestamp:
        try:
            return datetime.fromtimestamp(int(created_timestamp), tz=timezone.utc).replace(tzinfo=None)
        except Exception:
            pass
    if not created_at:
        return None
    try:
        dt = parsedate_to_datetime(created_at)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        pass
    try:
        iso = created_at.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is not None:
            dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
        return dt
    except Exception:
        return None


def render_x_article_blocks(article: Optional[Dict[str, Any]]) -> Tuple[str, str, str]:
    """解析 X Articles 对象，返回 (title, body_text, cover_url)。"""
    if not isinstance(article, dict):
        return "", "", ""

    title = str(article.get("title") or "").strip()
    cover_url = ""
    cover_media = article.get("cover_media") or {}
    if isinstance(cover_media, dict):
        media_info = cover_media.get("media_info") or {}
        if isinstance(media_info, dict):
            cover_url = str(media_info.get("original_img_url") or media_info.get("url") or "").strip()
        if not cover_url:
            cover_url = str(cover_media.get("url") or "").strip()

    content = article.get("content")
    paragraphs: List[str] = []
    if isinstance(content, dict):
        blocks = content.get("blocks") or []
        if isinstance(blocks, list):
            for blk in blocks:
                if not isinstance(blk, dict):
                    continue
                txt = str(blk.get("text") or "").strip()
                if not txt:
                    continue
                btype = str(blk.get("type") or "")
                if btype == "header-one":
                    paragraphs.append(f"# {txt}")
                elif btype == "header-two":
                    paragraphs.append(f"## {txt}")
                elif btype == "header-three":
                    paragraphs.append(f"### {txt}")
                elif btype in ("unordered-list-item", "ordered-list-item"):
                    paragraphs.append(f"- {txt}")
                elif btype == "blockquote":
                    paragraphs.append(f"> {txt}")
                else:
                    paragraphs.append(txt)
    elif isinstance(content, str) and content.strip():
        paragraphs.append(content.strip())

    if not paragraphs:
        preview = str(article.get("preview_text") or "").strip()
        if preview:
            paragraphs.append(preview)

    return title, "\n\n".join(paragraphs), cover_url


# ---------------------------------------------------------------------------
# SerpAPI 多 Key 池（与 SupadataKeyPool 同款轮换机制）
# ---------------------------------------------------------------------------

def _getenv_case_insensitive(*names: str) -> str:
    for name in names:
        val = (os.getenv(name) or "").strip()
        if val:
            return val
    lowered = {k.lower(): v for k, v in os.environ.items()}
    for name in names:
        val = (lowered.get(name.lower()) or "").strip()
        if val:
            return val
    return ""


def load_serpapi_keys() -> List[str]:
    """SERPAPI_KEY（兼容 serpAPI_KEY 等大小写）优先，再拼接 SERPAPI_KEYS（逗号分隔，去重保序）。"""
    primary = _getenv_case_insensitive("SERPAPI_KEY", "serpAPI_KEY")
    if not primary:
        try:
            from app.config import settings

            primary = (getattr(settings, "SERPAPI_KEY", None) or "").strip()
        except Exception:
            primary = ""
    extras_raw = _getenv_case_insensitive("SERPAPI_KEYS", "serpAPI_KEYS")
    ordered: List[str] = []
    seen: set[str] = set()

    def add(value: str) -> None:
        key = value.strip()
        if not key or key in seen:
            return
        seen.add(key)
        ordered.append(key)

    if primary:
        add(primary)
    for part in extras_raw.split(","):
        add(part)
    return ordered


def _is_serpapi_quota_exhausted(response: requests.Response) -> bool:
    if response.status_code == 429:
        return True
    try:
        body = response.json()
    except Exception:
        body = None
    if isinstance(body, dict):
        err = str(body.get("error") or "").lower()
        if any(k in err for k in ("run out of searches", "out of searches", "limit", "exceeded")):
            return True
    return False


class SerpAPIKeyPool:
    """SerpAPI 多 Key 轮换池：单把 Key 月度额度耗尽时自动切到下一把。"""

    SEARCH_URL = "https://serpapi.com/search"
    ACCOUNT_URL = "https://serpapi.com/account"

    def __init__(self, keys: List[str]) -> None:
        self._keys = list(keys)
        self._exhausted: set[int] = set()
        self._lock = threading.Lock()

    def __repr__(self) -> str:
        with self._lock:
            exhausted = sorted(i + 1 for i in self._exhausted)
        return f"SerpAPIKeyPool(count={len(self._keys)}, exhausted={exhausted})"

    @property
    def configured_count(self) -> int:
        return len(self._keys)

    def keys_snapshot(self) -> List[Tuple[int, str, bool]]:
        with self._lock:
            return [(idx + 1, key, idx in self._exhausted) for idx, key in enumerate(self._keys)]

    def first_available(self) -> Optional[Tuple[int, str]]:
        with self._lock:
            for offset, key in enumerate(self._keys):
                if offset not in self._exhausted:
                    return offset + 1, key
        return None

    def mark_exhausted(self, key_index: int) -> None:
        with self._lock:
            offset = key_index - 1
            if 0 <= offset < len(self._keys):
                self._exhausted.add(offset)

    def search(self, params: Dict[str, Any], timeout: int = 20) -> Optional[Tuple[int, Dict[str, Any]]]:
        """执行 SerpAPI /search 请求，超额时自动切换到下一把 Key。"""
        while True:
            picked = self.first_available()
            if picked is None:
                if self._keys:
                    logger.warning("[X SerpAPI] all configured keys exhausted")
                return None
            key_index, api_key = picked
            req_params = dict(params)
            req_params["api_key"] = api_key
            response = requests.get(self.SEARCH_URL, params=req_params, timeout=timeout)
            if _is_serpapi_quota_exhausted(response):
                self.mark_exhausted(key_index)
                logger.warning(f"[X SerpAPI] key #{key_index} quota exhausted, rotating to next key")
                continue
            if response.status_code != 200:
                logger.warning(f"[X SerpAPI] key #{key_index} failed: HTTP {response.status_code}")
                return None
            data = response.json()
            if isinstance(data, dict) and data.get("error"):
                err = str(data.get("error"))
                if any(k in err.lower() for k in ("run out of searches", "out of searches", "limit")):
                    self.mark_exhausted(key_index)
                    logger.warning(f"[X SerpAPI] key #{key_index} error={err}, rotating")
                    continue
                logger.warning(f"[X SerpAPI] key #{key_index} error={err}")
                return None
            return key_index, data if isinstance(data, dict) else {}


_serpapi_pool: Optional[SerpAPIKeyPool] = None
_serpapi_pool_lock = threading.Lock()


def get_serpapi_pool() -> SerpAPIKeyPool:
    global _serpapi_pool
    if _serpapi_pool is not None:
        return _serpapi_pool
    with _serpapi_pool_lock:
        if _serpapi_pool is None:
            load_dotenv()
            _serpapi_pool = SerpAPIKeyPool(load_serpapi_keys())
        return _serpapi_pool


# ---------------------------------------------------------------------------
# 数据结构
# ---------------------------------------------------------------------------

@dataclass
class XPostData:
    tweet_id: str
    url: str
    author_name: str
    author_handle: str
    author_avatar: str = ""
    text: str = ""
    created_at: Optional[str] = None
    publish_date: Optional[datetime] = None
    likes: Optional[int] = None
    reposts: Optional[int] = None
    replies: Optional[int] = None
    views: Optional[int] = None
    quotes: Optional[int] = None
    lang: Optional[str] = None
    is_note_tweet: bool = False
    article_title: str = ""
    article_body: str = ""
    thread_posts: List[Dict[str, Any]] = field(default_factory=list)
    quoted_post: Optional[Dict[str, Any]] = None
    image_urls: List[str] = field(default_factory=list)
    video_urls: List[str] = field(default_factory=list)
    has_video: bool = False
    video_transcript: Optional[str] = None
    cover_image_url: str = ""
    provider: str = ""

    @property
    def display_title(self) -> str:
        if self.article_title:
            return self.article_title
        snippet = " ".join((self.text or "").split())
        if snippet:
            short = snippet[:80] + ("..." if len(snippet) > 80 else "")
            return f"@{self.author_handle}: {short}" if self.author_handle else short
        return f"X Post {self.tweet_id}"

    def to_content_text(self) -> str:
        """构建给 KeepUp LLM 总结使用的结构化正文。"""
        parts: List[str] = [
            f"标题: {self.display_title}",
            f"作者: {self.author_name} (@{self.author_handle})" if self.author_handle else f"作者: {self.author_name}",
            f"原文链接: {self.url}",
        ]
        if self.created_at:
            parts.append(f"发布时间: {self.created_at}")

        stats_bits = []
        if self.views is not None:
            stats_bits.append(f"浏览 {self.views}")
        if self.likes is not None:
            stats_bits.append(f"点赞 {self.likes}")
        if self.reposts is not None:
            stats_bits.append(f"转发 {self.reposts}")
        if self.replies is not None:
            stats_bits.append(f"回复 {self.replies}")
        if stats_bits:
            parts.append("互动数据: " + " | ".join(stats_bits))

        if self.article_body:
            parts.append(f"X Article 长文正文:\n{self.article_body}")
        elif self.text:
            parts.append(f"推文正文:\n{self.text}")

        if len(self.thread_posts) > 1:
            thread_lines = []
            for idx, item in enumerate(self.thread_posts, 1):
                t = (item.get("text") or "").strip()
                if t:
                    thread_lines.append(f"[{idx}/{len(self.thread_posts)}] {t}")
            if thread_lines:
                parts.append("Thread 串推完整上下文:\n" + "\n\n".join(thread_lines))

        if self.quoted_post:
            q_author = self.quoted_post.get("author_handle") or self.quoted_post.get("author_name") or "unknown"
            q_text = (self.quoted_post.get("text") or "").strip()
            q_url = self.quoted_post.get("url") or ""
            if q_text:
                parts.append(f"引用推文 (@{q_author} {q_url}):\n{q_text}")

        if self.video_transcript:
            parts.append(f"内嵌视频转录内容:\n{self.video_transcript}")

        return "\n\n".join(p for p in parts if p)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tweet_id": self.tweet_id,
            "url": self.url,
            "title": self.display_title,
            "author": {
                "name": self.author_name,
                "handle": self.author_handle,
                "avatar_url": self.author_avatar,
            },
            "text": self.text,
            "created_at": self.created_at,
            "publish_date": self.publish_date.isoformat() if self.publish_date else None,
            "stats": {
                "views": self.views,
                "likes": self.likes,
                "reposts": self.reposts,
                "replies": self.replies,
                "quotes": self.quotes,
            },
            "lang": self.lang,
            "is_note_tweet": self.is_note_tweet,
            "article": (
                {"title": self.article_title, "body": self.article_body}
                if (self.article_title or self.article_body)
                else None
            ),
            "thread_count": len(self.thread_posts),
            "thread_posts": self.thread_posts,
            "quoted_post": self.quoted_post,
            "media": {
                "images": self.image_urls,
                "videos": self.video_urls,
                "has_video": self.has_video,
                "cover_image_url": self.cover_image_url,
            },
            "video_transcript": self.video_transcript,
            "provider": self.provider,
        }


# ---------------------------------------------------------------------------
# 额度查询器（每次请求返回各源剩余额度）
# ---------------------------------------------------------------------------

class QuotaTracker:
    """追踪进程内免费源调用次数，并实时查询 Supadata / SerpAPI 各 Key 剩余额度。"""

    def __init__(
        self,
        supadata_pool: Optional[SupadataKeyPool] = None,
        serpapi_pool: Optional[SerpAPIKeyPool] = None,
        cache_ttl: float = 30.0,
    ) -> None:
        self._supadata_pool = supadata_pool
        self._serpapi_pool = serpapi_pool
        self._cache_ttl = cache_ttl
        self._lock = threading.Lock()
        self._session_calls: Dict[str, int] = {
            "fxtwitter": 0,
            "vxtwitter": 0,
            "supadata": 0,
            "serpapi": 0,
        }
        self._supadata_cache: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)
        self._serpapi_cache: Tuple[float, Optional[Dict[str, Any]]] = (0.0, None)

    def record_call(self, provider: str) -> None:
        with self._lock:
            self._session_calls[provider] = self._session_calls.get(provider, 0) + 1
            if provider == "supadata":
                self._supadata_cache = (0.0, None)
            elif provider == "serpapi":
                self._serpapi_cache = (0.0, None)

    def _get_supadata_pool(self) -> SupadataKeyPool:
        return self._supadata_pool if self._supadata_pool is not None else get_supadata_pool()

    def _get_serpapi_pool(self) -> SerpAPIKeyPool:
        return self._serpapi_pool if self._serpapi_pool is not None else get_serpapi_pool()

    def _query_supadata_quota(self, refresh: bool = False) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            ts, cached = self._supadata_cache
            if not refresh and cached is not None and (now - ts) < self._cache_ttl:
                return cached

        pool = self._get_supadata_pool()
        keys_info: List[Dict[str, Any]] = []
        total_max = 0
        total_used = 0
        total_remaining = 0

        # 读取 pool 内 key（不暴露明文）
        with pool._lock:
            key_entries = [(i + 1, k, i in pool._exhausted) for i, k in enumerate(pool._keys)]

        def _fetch_one(item: Tuple[int, str, bool]) -> Dict[str, Any]:
            key_index, api_key, exhausted = item
            entry: Dict[str, Any] = {
                "key_index": key_index,
                "exhausted_in_process": exhausted,
            }
            try:
                resp = requests.get(
                    "https://api.supadata.ai/v1/me",
                    headers={"x-api-key": api_key},
                    timeout=8,
                )
                if resp.status_code == 200:
                    data = resp.json() or {}
                    max_c = int(data.get("maxCredits") or 0)
                    used_c = int(data.get("usedCredits") or 0)
                    rem_c = max(0, max_c - used_c)
                    entry.update(
                        {
                            "status": "ok",
                            "plan": data.get("plan"),
                            "max_credits": max_c,
                            "used_credits": used_c,
                            "remaining_credits": rem_c,
                        }
                    )
                else:
                    entry.update({"status": f"http_{resp.status_code}"})
            except Exception as exc:
                entry.update({"status": "error", "error": str(exc)[:120]})
            return entry

        if len(key_entries) > 1:
            with ThreadPoolExecutor(max_workers=min(8, len(key_entries))) as executor:
                keys_info = list(executor.map(_fetch_one, key_entries))
        else:
            keys_info = [_fetch_one(item) for item in key_entries]

        for entry in keys_info:
            if entry.get("status") == "ok":
                total_max += int(entry.get("max_credits") or 0)
                total_used += int(entry.get("used_credits") or 0)
                total_remaining += int(entry.get("remaining_credits") or 0)

        result = {
            "provider": "supadata",
            "purpose": "X 视频语音转写 & 元数据兜底（免费档每 Key 100 credits/月）",
            "env_vars": ["SUPERDATA_KEY", "SUPERDATA_KEYS"],
            "configured_keys": len(key_entries),
            "available_keys": sum(1 for _, _, ex in key_entries if not ex),
            "total_max_credits": total_max,
            "total_used_credits": total_used,
            "total_remaining_credits": total_remaining,
            "session_calls": self._session_calls.get("supadata", 0),
            "keys": keys_info,
        }
        with self._lock:
            self._supadata_cache = (time.time(), result)
        return result

    def _query_serpapi_quota(self, refresh: bool = False) -> Dict[str, Any]:
        now = time.time()
        with self._lock:
            ts, cached = self._serpapi_cache
            if not refresh and cached is not None and (now - ts) < self._cache_ttl:
                return cached

        pool = self._get_serpapi_pool()
        key_entries = pool.keys_snapshot()
        keys_info: List[Dict[str, Any]] = []
        total_monthly = 0
        total_used = 0
        total_remaining = 0

        for key_index, api_key, exhausted in key_entries:
            entry: Dict[str, Any] = {
                "key_index": key_index,
                "exhausted_in_process": exhausted,
            }
            try:
                resp = requests.get(
                    SerpAPIKeyPool.ACCOUNT_URL,
                    params={"api_key": api_key},
                    timeout=8,
                )
                if resp.status_code == 200:
                    data = resp.json() or {}
                    monthly = int(data.get("searches_per_month") or 0)
                    used = int(data.get("this_month_usage") or 0)
                    rem = int(
                        data.get("total_searches_left")
                        if data.get("total_searches_left") is not None
                        else data.get("plan_searches_left") or max(0, monthly - used)
                    )
                    entry.update(
                        {
                            "status": "ok",
                            "plan": data.get("plan_name"),
                            "searches_per_month": monthly,
                            "this_month_usage": used,
                            "remaining_searches": rem,
                        }
                    )
                    total_monthly += monthly
                    total_used += used
                    total_remaining += rem
                else:
                    entry.update({"status": f"http_{resp.status_code}"})
            except Exception as exc:
                entry.update({"status": "error", "error": str(exc)[:120]})
            keys_info.append(entry)

        result = {
            "provider": "serpapi",
            "purpose": "X 关键词全网检索 & 博主推文兜底发现（免费档每 Key 约 100~250 次/月）",
            "env_vars": ["SERPAPI_KEY", "SERPAPI_KEYS"],
            "configured_keys": len(key_entries),
            "available_keys": sum(1 for _, _, ex in key_entries if not ex),
            "total_searches_per_month": total_monthly,
            "total_used_this_month": total_used,
            "total_remaining_searches": total_remaining,
            "session_calls": self._session_calls.get("serpapi", 0),
            "keys": keys_info,
        }
        with self._lock:
            self._serpapi_cache = (time.time(), result)
        return result

    def snapshot(self, refresh: bool = False) -> Dict[str, Any]:
        with self._lock:
            calls = dict(self._session_calls)
        return {
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "fxtwitter": {
                "provider": "fxtwitter",
                "free": True,
                "auth_required": False,
                "quota": "unlimited (community ~1000 req/min)",
                "session_calls": calls.get("fxtwitter", 0),
            },
            "vxtwitter": {
                "provider": "vxtwitter",
                "free": True,
                "auth_required": False,
                "quota": "unlimited (community backup)",
                "session_calls": calls.get("vxtwitter", 0),
            },
            "supadata": self._query_supadata_quota(refresh=refresh),
            "serpapi": self._query_serpapi_quota(refresh=refresh),
        }


# ---------------------------------------------------------------------------
# 核心 X 抓取客户端
# ---------------------------------------------------------------------------

class XCrawlerService:
    """免费优先的 X 抓取服务：FxTwitter -> VxTwitter -> Supadata + SerpAPI 搜索。"""

    FXTWITTER_BASE = "https://api.fxtwitter.com"
    VXTWITTER_BASE = "https://api.vxtwitter.com"
    USER_AGENT = "KeepUp-XCrawler/1.0"

    def __init__(
        self,
        *,
        supadata_pool: Optional[SupadataKeyPool] = None,
        serpapi_pool: Optional[SerpAPIKeyPool] = None,
        quota_tracker: Optional[QuotaTracker] = None,
        timeout: int = 15,
    ) -> None:
        load_dotenv()
        self._supadata_pool = supadata_pool
        self._serpapi_pool = serpapi_pool
        self.quota = quota_tracker or QuotaTracker(
            supadata_pool=supadata_pool,
            serpapi_pool=serpapi_pool,
        )
        self.timeout = timeout

    def _headers(self) -> Dict[str, str]:
        return {"User-Agent": self.USER_AGENT, "Accept": "application/json"}

    # --- FxTwitter 解析 ---
    @staticmethod
    def _parse_fxtwitter_status(status: Dict[str, Any], thread: Optional[List[Dict[str, Any]]] = None) -> XPostData:
        author = status.get("author") or {}
        handle = str(author.get("screen_name") or "").strip()
        name = str(author.get("name") or handle or "Unknown").strip()
        avatar = str(author.get("avatar_url") or "").strip()
        tweet_id = str(status.get("id") or "").strip()
        url = str(status.get("url") or (f"https://x.com/{handle or 'i'}/status/{tweet_id}" if tweet_id else ""))

        raw_text_obj = status.get("raw_text") or {}
        text = str(raw_text_obj.get("text") or status.get("text") or "").strip()

        article_title, article_body, article_cover = render_x_article_blocks(status.get("article"))

        media = status.get("media") or {}
        photos = media.get("photos") or []
        videos = media.get("videos") or []
        image_urls = [str(p.get("url")) for p in photos if isinstance(p, dict) and p.get("url")]
        video_urls = [str(v.get("url")) for v in videos if isinstance(v, dict) and v.get("url")]
        video_thumbs = [
            str(v.get("thumbnail_url"))
            for v in videos
            if isinstance(v, dict) and v.get("thumbnail_url")
        ]
        has_video = bool(videos)

        cover_image_url = article_cover or (image_urls[0] if image_urls else "") or (video_thumbs[0] if video_thumbs else "") or avatar

        quoted_post: Optional[Dict[str, Any]] = None
        quote = status.get("quote")
        if isinstance(quote, dict) and quote.get("id"):
            q_author = quote.get("author") or {}
            q_raw = quote.get("raw_text") or {}
            quoted_post = {
                "tweet_id": str(quote.get("id")),
                "url": quote.get("url") or "",
                "author_name": q_author.get("name") or "",
                "author_handle": q_author.get("screen_name") or "",
                "text": str(q_raw.get("text") or quote.get("text") or "").strip(),
                "created_at": quote.get("created_at"),
            }

        thread_posts: List[Dict[str, Any]] = []
        if isinstance(thread, list):
            seen_ids: set[str] = set()
            for item in thread:
                if not isinstance(item, dict):
                    continue
                tid = str(item.get("id") or "")
                if tid and tid in seen_ids:
                    continue
                if tid:
                    seen_ids.add(tid)
                t_raw = item.get("raw_text") or {}
                t_author = item.get("author") or {}
                thread_posts.append(
                    {
                        "tweet_id": tid,
                        "url": item.get("url") or "",
                        "author_handle": t_author.get("screen_name") or handle,
                        "text": str(t_raw.get("text") or item.get("text") or "").strip(),
                        "created_at": item.get("created_at"),
                    }
                )

        created_at = status.get("created_at")
        publish_date = _parse_created_at(created_at, status.get("created_timestamp"))

        return XPostData(
            tweet_id=tweet_id,
            url=url,
            author_name=name,
            author_handle=handle,
            author_avatar=avatar,
            text=text,
            created_at=created_at,
            publish_date=publish_date,
            likes=status.get("likes"),
            reposts=status.get("reposts"),
            replies=status.get("replies"),
            views=status.get("views"),
            quotes=status.get("quotes"),
            lang=status.get("lang"),
            is_note_tweet=bool(status.get("is_note_tweet")),
            article_title=article_title,
            article_body=article_body,
            thread_posts=thread_posts,
            quoted_post=quoted_post,
            image_urls=image_urls,
            video_urls=video_urls,
            has_video=has_video,
            cover_image_url=cover_image_url,
            provider="fxtwitter",
        )

    def _fetch_fxtwitter(self, tweet_id: str, include_thread: bool = True) -> Optional[XPostData]:
        endpoints = (
            [f"{self.FXTWITTER_BASE}/2/thread/{tweet_id}", f"{self.FXTWITTER_BASE}/2/status/{tweet_id}"]
            if include_thread
            else [f"{self.FXTWITTER_BASE}/2/status/{tweet_id}"]
        )
        for endpoint in endpoints:
            try:
                self.quota.record_call("fxtwitter")
                resp = requests.get(endpoint, headers=self._headers(), timeout=self.timeout)
                if resp.status_code != 200:
                    logger.warning(f"[X FxTwitter] {endpoint} HTTP {resp.status_code}")
                    continue
                payload = resp.json() or {}
                status = payload.get("status") or payload.get("tweet")
                if not isinstance(status, dict) or not status.get("id"):
                    continue
                thread = payload.get("thread") if isinstance(payload.get("thread"), list) else None
                return self._parse_fxtwitter_status(status, thread=thread)
            except Exception as exc:
                logger.warning(f"[X FxTwitter] {endpoint} error: {exc}")
        return None

    # --- VxTwitter 免费兜底 ---
    def _fetch_vxtwitter(self, handle: str, tweet_id: str) -> Optional[XPostData]:
        url = f"{self.VXTWITTER_BASE}/{handle or 'i'}/status/{tweet_id}"
        try:
            self.quota.record_call("vxtwitter")
            resp = requests.get(url, headers=self._headers(), timeout=self.timeout)
            if resp.status_code != 200:
                logger.warning(f"[X VxTwitter] {url} HTTP {resp.status_code}")
                return None
            data = resp.json() or {}
            if not isinstance(data, dict) or not data.get("tweetID") and not data.get("text"):
                return None

            screen_name = str(data.get("user_screen_name") or handle or "").strip()
            user_name = str(data.get("user_name") or screen_name or "Unknown").strip()
            avatar = str(data.get("user_profile_image_url") or "").strip()
            tid = str(data.get("tweetID") or tweet_id)
            canonical = str(data.get("tweetURL") or f"https://x.com/{screen_name or 'i'}/status/{tid}")

            article_title, article_body, article_cover = render_x_article_blocks(data.get("article"))

            media_ext = data.get("media_extended") or []
            image_urls: List[str] = []
            video_urls: List[str] = []
            video_thumbs: List[str] = []
            for m in media_ext:
                if not isinstance(m, dict):
                    continue
                mtype = str(m.get("type") or "").lower()
                murl = str(m.get("url") or "")
                if mtype in ("video", "gif"):
                    if murl:
                        video_urls.append(murl)
                    if m.get("thumbnail_url"):
                        video_thumbs.append(str(m["thumbnail_url"]))
                elif murl:
                    image_urls.append(murl)
            if not image_urls and not video_urls:
                for u in data.get("mediaURLs") or []:
                    if isinstance(u, str) and u:
                        image_urls.append(u)

            quoted_post = None
            qrt = data.get("qrt")
            if isinstance(qrt, dict) and (qrt.get("text") or qrt.get("tweetID")):
                quoted_post = {
                    "tweet_id": str(qrt.get("tweetID") or ""),
                    "url": str(qrt.get("tweetURL") or ""),
                    "author_name": str(qrt.get("user_name") or ""),
                    "author_handle": str(qrt.get("user_screen_name") or ""),
                    "text": str(qrt.get("text") or "").strip(),
                    "created_at": qrt.get("date"),
                }

            created_at = data.get("date")
            publish_date = _parse_created_at(created_at, data.get("date_epoch"))
            cover = article_cover or (image_urls[0] if image_urls else "") or (video_thumbs[0] if video_thumbs else "") or avatar

            return XPostData(
                tweet_id=tid,
                url=canonical,
                author_name=user_name,
                author_handle=screen_name,
                author_avatar=avatar,
                text=str(data.get("text") or "").strip(),
                created_at=created_at,
                publish_date=publish_date,
                likes=data.get("likes"),
                reposts=data.get("retweets"),
                replies=data.get("replies"),
                views=None,
                quotes=None,
                lang=data.get("lang"),
                article_title=article_title,
                article_body=article_body,
                quoted_post=quoted_post,
                image_urls=image_urls,
                video_urls=video_urls,
                has_video=bool(video_urls),
                cover_image_url=cover,
                provider="vxtwitter",
            )
        except Exception as exc:
            logger.warning(f"[X VxTwitter] error: {exc}")
            return None

    # --- Supadata 元数据兜底（仅当 FxTwitter 和 VxTwitter 均不可用时消耗 1 credit）---
    def _fetch_supadata_metadata(self, canonical_url: str, handle: str, tweet_id: str) -> Optional[XPostData]:
        pool = self._supadata_pool if self._supadata_pool is not None else get_supadata_pool()
        if pool.configured_count == 0:
            return None
        try:
            self.quota.record_call("supadata")
            attempt = pool.request(
                "https://api.supadata.ai/v1/metadata",
                params={"url": canonical_url},
                timeout=20,
            )
            resp = attempt.response
            if resp is None or resp.status_code != 200:
                return None
            data = resp.json() or {}
            author = data.get("author") or {}
            stats = data.get("stats") or {}
            media = data.get("media") or {}
            mtype = str(data.get("type") or "").lower()
            has_video = mtype == "video"
            cover = str(media.get("thumbnailUrl") or media.get("url") or author.get("avatarUrl") or "")
            created_at = data.get("createdAt")
            return XPostData(
                tweet_id=str(data.get("id") or tweet_id),
                url=str(data.get("url") or canonical_url),
                author_name=str(author.get("displayName") or author.get("username") or handle or "Unknown"),
                author_handle=str(author.get("username") or handle or ""),
                author_avatar=str(author.get("avatarUrl") or ""),
                text=str(data.get("description") or data.get("title") or "").strip(),
                created_at=created_at,
                publish_date=_parse_created_at(created_at),
                likes=stats.get("likes"),
                reposts=stats.get("shares"),
                replies=stats.get("comments"),
                views=stats.get("views"),
                has_video=has_video,
                cover_image_url=cover,
                provider="supadata_metadata",
            )
        except Exception as exc:
            logger.warning(f"[X Supadata metadata] error: {exc}")
            return None

    # --- 公开能力 1：抓取单条推文 / Thread / X Article / 内嵌视频转写 ---
    def fetch_post(
        self,
        url: str,
        *,
        include_thread: bool = True,
        include_video_transcript: bool = True,
    ) -> Optional[XPostData]:
        parsed = parse_x_status_url(url)
        if not parsed:
            logger.warning(f"[X Crawler] unsupported X URL: {url}")
            return None
        handle, tweet_id, canonical_url = parsed

        post = self._fetch_fxtwitter(tweet_id, include_thread=include_thread)
        if post is None:
            post = self._fetch_vxtwitter(handle, tweet_id)
        if post is None:
            post = self._fetch_supadata_metadata(canonical_url, handle, tweet_id)
        if post is None:
            return None

        if include_video_transcript and post.has_video:
            pool = self._supadata_pool if self._supadata_pool is not None else get_supadata_pool()
            if pool.configured_count > 0:
                try:
                    self.quota.record_call("supadata")
                    client = SupadataTranscriptClient(pool=pool)
                    post.video_transcript = client.transcribe(post.url, mode="auto")
                except Exception as exc:
                    logger.warning(f"[X Crawler] video transcript failed for {post.url}: {exc}")

        return post

    # --- 公开能力 2：抓取指定博主最近推文 ---
    def fetch_profile_posts(
        self,
        handle: str,
        *,
        count: int = 10,
        cursor: Optional[str] = None,
        fallback_search: bool = True,
    ) -> Dict[str, Any]:
        clean_handle = normalize_handle(handle)
        count = max(1, min(int(count), 50))
        params: Dict[str, Any] = {"count": count}
        if cursor:
            params["cursor"] = cursor

        try:
            self.quota.record_call("fxtwitter")
            resp = requests.get(
                f"{self.FXTWITTER_BASE}/2/profile/{clean_handle}/statuses",
                params=params,
                headers=self._headers(),
                timeout=self.timeout,
            )
            if resp.status_code == 200:
                payload = resp.json() or {}
                results = payload.get("results") or []
                if isinstance(results, list) and results:
                    posts = [
                        self._parse_fxtwitter_status(item).to_dict()
                        for item in results[:count]
                        if isinstance(item, dict) and item.get("id")
                    ]
                    return {
                        "handle": clean_handle,
                        "provider_used": "fxtwitter",
                        "count": len(posts),
                        "cursor": payload.get("cursor"),
                        "posts": posts,
                    }
            else:
                logger.warning(
                    f"[X Crawler] FxTwitter profile statuses @{clean_handle} HTTP {resp.status_code}"
                )
        except Exception as exc:
            logger.warning(f"[X Crawler] FxTwitter profile statuses error: {exc}")

        if fallback_search:
            search_res = self.search_posts(
                query="",
                accounts=[clean_handle],
                limit=count,
                hydrate=True,
            )
            return {
                "handle": clean_handle,
                "provider_used": search_res.get("provider_used", "serpapi+fxtwitter"),
                "count": search_res.get("total", 0),
                "cursor": None,
                "posts": search_res.get("posts", []),
                "note": "FxTwitter 该账号时间线接口暂不可用，已自动降级通过 SerpAPI 检索并补全正文",
            }

        return {
            "handle": clean_handle,
            "provider_used": "none",
            "count": 0,
            "cursor": None,
            "posts": [],
        }

    # --- 公开能力 3：关键词 / 安全预设搜 X 推文并免费补全正文 ---
    def search_posts(
        self,
        query: str,
        *,
        accounts: Optional[List[str]] = None,
        preset: Optional[str] = None,
        since: Optional[str] = None,
        limit: int = 10,
        hydrate: bool = True,
    ) -> Dict[str, Any]:
        limit = max(1, min(int(limit), 20))
        target_accounts: List[str] = []
        if preset:
            if preset == "all":
                for grp in SECURITY_X_PRESETS.values():
                    target_accounts.extend(grp["accounts"])
            elif preset in SECURITY_X_PRESETS:
                target_accounts.extend(SECURITY_X_PRESETS[preset]["accounts"])
            else:
                raise ValueError(f"未知安全预设分组: {preset}，可选: {', '.join(SECURITY_X_PRESETS.keys())}, all")
        if accounts:
            for acc in accounts:
                if acc and acc.strip():
                    target_accounts.append(normalize_handle(acc))
        # 去重保序
        dedup_accounts = list(dict.fromkeys(target_accounts))

        q_parts: List[str] = []
        if dedup_accounts:
            # Google 搜索 query 长度有限，最多拼 8 个账号条件
            site_expr = " OR ".join(f"site:x.com/{acc}/status" for acc in dedup_accounts[:8])
            q_parts.append(f"({site_expr})" if len(dedup_accounts[:8]) > 1 else site_expr)
        else:
            q_parts.append("site:x.com/*/status")

        if query and query.strip():
            q_parts.append(query.strip())
        if since and re.match(r"^\d{4}-\d{2}-\d{2}$", since.strip()):
            q_parts.append(f"after:{since.strip()}")

        google_query = " ".join(q_parts)

        pool = self._serpapi_pool if self._serpapi_pool is not None else get_serpapi_pool()
        if pool.configured_count == 0:
            return {
                "query": google_query,
                "provider_used": "none",
                "total": 0,
                "posts": [],
                "error": "SERPAPI_KEY / SERPAPI_KEYS 未配置，无法执行全网关键词搜索；单条 X URL 与部分博主主页仍可直接免费抓取。",
            }

        self.quota.record_call("serpapi")
        search_result = pool.search(
            {
                "engine": "google",
                "q": google_query,
                "num": min(limit * 2, 20),
                "hl": "en",
            },
            timeout=20,
        )
        if not search_result:
            return {
                "query": google_query,
                "provider_used": "serpapi",
                "total": 0,
                "posts": [],
                "error": "SerpAPI 搜索失败或所有配置的 Key 额度已用尽",
            }

        key_index, data = search_result
        organic = data.get("organic_results") or []
        seen_ids: set[str] = set()
        candidates: List[Tuple[str, str, str, Dict[str, Any]]] = []

        for item in organic:
            if not isinstance(item, dict):
                continue
            link = str(item.get("link") or "")
            parsed = parse_x_status_url(link)
            if not parsed:
                continue
            handle, tid, canonical = parsed
            if tid in seen_ids:
                continue
            seen_ids.add(tid)
            candidates.append((handle, tid, canonical, item))
            if len(candidates) >= limit:
                break

        posts: List[Dict[str, Any]] = []
        hydrated_count = 0
        for handle, tid, canonical, item in candidates:
            if hydrate:
                post = self.fetch_post(
                    canonical,
                    include_thread=True,
                    include_video_transcript=False,
                )
                if post is not None:
                    hydrated_count += 1
                    posts.append(post.to_dict())
                    continue
            # 未开启补全或补全失败时保留 SerpAPI 摘要
            posts.append(
                {
                    "tweet_id": tid,
                    "url": canonical,
                    "title": item.get("title") or f"@{handle} status {tid}",
                    "author": {"name": handle, "handle": handle, "avatar_url": ""},
                    "text": item.get("snippet") or "",
                    "created_at": item.get("date"),
                    "provider": "serpapi_snippet",
                }
            )

        return {
            "query": google_query,
            "provider_used": f"serpapi(key#{key_index})+fxtwitter" if hydrated_count else f"serpapi(key#{key_index})",
            "total": len(posts),
            "hydrated_count": hydrated_count,
            "posts": posts,
        }


_default_x_crawler: Optional[XCrawlerService] = None
_default_x_crawler_lock = threading.Lock()


def get_x_crawler() -> XCrawlerService:
    global _default_x_crawler
    if _default_x_crawler is not None:
        return _default_x_crawler
    with _default_x_crawler_lock:
        if _default_x_crawler is None:
            _default_x_crawler = XCrawlerService()
        return _default_x_crawler
