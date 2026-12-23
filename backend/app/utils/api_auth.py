"""后端统一访问控制：团队 key 或网站登录用户，其余请求一律拒绝。

默认拒绝：没有列入 USER_PATHS 的接口只接受团队 key，新增接口不会因为忘记配置而公开。
"""
import base64
import binascii
import hashlib
import hmac
import json
import re
import time
from typing import Optional

import httpx
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.config import settings
from app.utils.logger import logger

# 网站前端会调用的接口，登录用户可用。
USER_PATHS = re.compile(
    r"/workflow/(process|upload|append|private-upload)"
    r"|/chat/[^/]+/stream"
    r"|/article-views/record"
    r"|/fetch-content"
    r"|/parse"
)

TOKEN_CACHE_SECONDS = 60
TOKEN_CACHE_MAX_ENTRIES = 1000
AUTH_TIMEOUT_SECONDS = 5


class AuthServiceUnavailable(Exception):
    """Supabase 暂时无法核对 Token，不能据此判定用户未登录。"""


def _decode_claims(token: str) -> Optional[dict]:
    """读取 JWT 内容但不验签，只用于提前排除明显无效的 Token。"""
    parts = token.split(".")
    if len(parts) != 3:
        return None
    try:
        padded = parts[1] + "=" * (-len(parts[1]) % 4)
        claims = json.loads(base64.urlsafe_b64decode(padded))
    except (binascii.Error, ValueError):
        return None
    return claims if isinstance(claims, dict) else None


class TokenVerifier:
    """向 Supabase 核对登录 Token，通过后短暂缓存；缓存只保存 Token 的哈希。"""

    def __init__(self) -> None:
        self._client: Optional[httpx.AsyncClient] = None
        self._valid_until: dict[str, float] = {}

    async def is_logged_in(self, token: str) -> bool:
        claims = _decode_claims(token)
        # 网站公开的 anon key 也是合法 JWT，但 role 不是 authenticated。
        if not claims or claims.get("role") != "authenticated" or claims.get("is_anonymous"):
            return False
        expires_at = claims.get("exp")
        now = time.time()
        if not isinstance(expires_at, (int, float)) or expires_at <= now:
            return False

        digest = hashlib.sha256(token.encode()).hexdigest()
        if self._valid_until.get(digest, 0) > now:
            return True
        if not await self._supabase_accepts(token):
            return False

        if len(self._valid_until) >= TOKEN_CACHE_MAX_ENTRIES:
            self._valid_until.clear()
        self._valid_until[digest] = min(now + TOKEN_CACHE_SECONDS, expires_at)
        return True

    async def _supabase_accepts(self, token: str) -> bool:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=AUTH_TIMEOUT_SECONDS)
        try:
            response = await self._client.get(
                f"{settings.SUPABASE_URL.rstrip('/')}/auth/v1/user",
                headers={
                    "apikey": settings.SUPABASE_SERVICE_ROLE_KEY,
                    "Authorization": f"Bearer {token}",
                },
            )
        except httpx.HTTPError as exc:
            raise AuthServiceUnavailable(type(exc).__name__) from exc
        if response.status_code == 200:
            return True
        if response.status_code in (401, 403, 404):
            return False
        raise AuthServiceUnavailable(f"HTTP {response.status_code}")


def _has_team_key(headers: Headers) -> bool:
    expected = settings.KEEPUP_API_KEY
    provided = headers.get("x-keepup-key", "")
    return bool(expected) and hmac.compare_digest(provided.encode(), expected.encode())


def _bearer_token(headers: Headers) -> str:
    scheme, _, token = headers.get("authorization", "").partition(" ")
    return token.strip() if scheme.lower() == "bearer" else ""


class ApiAuthMiddleware:
    """纯 ASGI 中间件：在读取请求体之前判定，也不缓冲流式响应。"""

    def __init__(self, app: ASGIApp, verifier: Optional[TokenVerifier] = None) -> None:
        self.app = app
        self.verifier = verifier or TokenVerifier()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        mode = settings.API_AUTH_MODE
        if scope["type"] != "http" or scope["method"] == "OPTIONS" or mode == "off":
            await self.app(scope, receive, send)
            return

        status, caller = await self._authorize(scope["path"], Headers(scope=scope))
        self._log(mode, status, caller, scope)

        if status == 200 or mode == "observe":
            await self.app(scope, receive, send)
            return
        detail = (
            "login service unavailable, please retry" if status == 503
            else "login or a valid X-KeepUp-Key is required"
        )
        await JSONResponse({"detail": detail}, status_code=status)(scope, receive, send)

    async def _authorize(self, path: str, headers: Headers) -> tuple[int, str]:
        """返回 (状态码, 调用方)；200 表示放行。"""
        if _has_team_key(headers):
            return 200, "key"
        if not USER_PATHS.fullmatch(path):
            return 401, "key_required"
        token = _bearer_token(headers)
        if not token:
            return 401, "anonymous"
        try:
            return (200, "user") if await self.verifier.is_logged_in(token) else (401, "invalid_token")
        except AuthServiceUnavailable as exc:
            logger.warning(f"api_auth 无法核对登录状态: {exc}")
            return 503, "unverified"

    @staticmethod
    def _log(mode: str, status: int, caller: str, scope: Scope) -> None:
        if status == 200:
            result = "allow"
        else:
            result = "would_block" if mode == "observe" else "block"
        # path 来自请求方，用 repr 避免换行符伪造日志。
        logger.info(f"api_auth {result} caller={caller} {scope['method']} {scope['path'][:200]!r}")
