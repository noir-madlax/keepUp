"""统一访问控制：团队 key 或登录用户可用，其余一律拒绝。"""
import base64
import json
import os
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

for _k in (
    "SUPABASE_SERVICE_ROLE_KEY", "WEBSHARE_API_TOKEN", "COZE_API_TOKEN",
    "COZE_WORKFLOW_ID_ZH", "COZE_WORKFLOW_ID_EN",
    "COZE_POLISH_WORKFLOW_ID_ZH", "COZE_POLISH_WORKFLOW_ID_EN",
    "COZE_DETAILED_WORKFLOW_ID_ZH", "COZE_DETAILED_WORKFLOW_ID_EN",
    "COZE_WEB_SUMMARY_ID_ZH", "COZE_WEB_SUMMARY_ID_EN",
    "COZE_FILE_SUMMARY_ID_ZH", "COZE_FILE_SUMMARY_ID_EN",
    "ASSEMBLYAI_API_KEY", "SERPAPI_KEY", "DEEPSEEK_API_KEY", "OPENROUTER_API_KEY",
    "DAJIALA_KEY", "DAJIALA_VERIFYCODE", "AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY",
):
    os.environ.setdefault(_k, "x")
os.environ.setdefault("SUPABASE_URL", "https://example.supabase.co")
os.environ.setdefault("log_level", "INFO")
os.environ.setdefault("USE_PROXY", "false")

from fastapi import FastAPI, Request, UploadFile
from fastapi.responses import StreamingResponse
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from app.config import settings
from app.main import app as real_app
from app.utils.api_auth import USER_PATHS, ApiAuthMiddleware, AuthServiceUnavailable, TokenVerifier

KEY = "unit-test-team-key"
SITE_ORIGIN = "https://keep-up-nine.vercel.app"
SITE_PATHS = {
    "/workflow/process", "/workflow/upload", "/workflow/append", "/workflow/private-upload",
    "/chat/{session_id}/stream", "/article-views/record", "/fetch-content", "/parse",
}


def jwt(**overrides):
    claims = {"role": "authenticated", "exp": time.time() + 3600, **overrides}
    body = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{body}.signature"


def bearer(token):
    return {"Authorization": f"Bearer {token}"}


class AuthTestCase(unittest.TestCase):
    mode = "enforce"

    def setUp(self):
        for name, value in (("API_AUTH_MODE", self.mode), ("KEEPUP_API_KEY", KEY)):
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

        self.verifier = TokenVerifier()
        self.supabase = AsyncMock(return_value=True)
        self.verifier._supabase_accepts = self.supabase
        self.reached = []

        app = FastAPI()
        app.add_middleware(ApiAuthMiddleware, verifier=self.verifier)

        @app.post("/workflow/process")
        async def process(request: Request):
            self.reached.append(await request.body())
            return {"success": True}

        @app.post("/workflow/upload")
        async def upload(file: UploadFile):
            return {"size": len(await file.read())}

        @app.post("/chat/{session_id}/stream")
        async def stream(session_id: str):
            return StreamingResponse((f"data: {i}\n\n" for i in range(3)), media_type="text/event-stream")

        @app.get("/x/quota")
        async def quota():
            return {"ok": True}

        self.client = TestClient(app)

    def submit(self, headers=None):
        return self.client.post("/workflow/process", json={}, headers=headers or {}).status_code


class EnforceTests(AuthTestCase):
    def test_anonymous_and_bad_credentials_are_rejected(self):
        self.supabase.return_value = False
        rejected = {
            "没有凭据": {},
            "错误 key": {"X-KeepUp-Key": "wrong"},
            "空 key": {"X-KeepUp-Key": ""},
            "非 ASCII key": {"X-KeepUp-Key": "é".encode("latin-1")},
            "不是 JWT": bearer("abc"),
            "内容无法解析": bearer("a.!!!.c"),
            "网站公开 key": bearer(jwt(role="anon")),
            "service_role": bearer(jwt(role="service_role")),
            "匿名用户": bearer(jwt(is_anonymous=True)),
            "已过期": bearer(jwt(exp=time.time() - 1)),
            "没有过期时间": bearer(jwt(exp=None)),
            "伪造签名": bearer(jwt()),
            "非 Bearer": {"Authorization": f"Basic {jwt()}"},
        }
        for name, headers in rejected.items():
            with self.subTest(name):
                self.assertEqual(self.submit(headers), 401)
        self.assertEqual(self.reached, [])
        # 只有“伪造签名”需要问 Supabase，其余在本地就被排除。
        self.assertEqual(self.supabase.await_count, 1)

    def test_empty_server_key_never_matches(self):
        with patch.object(settings, "KEEPUP_API_KEY", ""):
            self.assertEqual(self.submit({"X-KeepUp-Key": ""}), 401)
            self.assertEqual(self.submit(), 401)

    def test_team_key_opens_everything(self):
        self.assertEqual(self.submit({"X-KeepUp-Key": KEY}), 200)
        self.assertEqual(self.client.get("/x/quota", headers={"X-KeepUp-Key": KEY}).status_code, 200)
        self.supabase.assert_not_awaited()

    def test_logged_in_user_opens_site_paths_only(self):
        self.assertEqual(self.submit(bearer(jwt())), 200)
        self.assertEqual(self.client.get("/x/quota", headers=bearer(jwt())).status_code, 401)

    def test_supabase_outage_is_503_not_401(self):
        self.supabase.side_effect = AuthServiceUnavailable("ConnectTimeout")
        self.assertEqual(self.submit(bearer(jwt())), 503)
        self.assertEqual(self.reached, [])

    def test_valid_token_is_cached_but_rejection_is_not(self):
        token = jwt()
        self.submit(bearer(token)), self.submit(bearer(token))
        self.assertEqual(self.supabase.await_count, 1)
        self.assertNotIn(token, str(self.verifier._valid_until))

        self.supabase.return_value = False
        other = jwt(sub="other")
        self.submit(bearer(other)), self.submit(bearer(other))
        self.assertEqual(self.supabase.await_count, 3)

    def test_cache_never_outlives_token(self):
        self.submit(bearer(jwt(exp=time.time() + 5)))
        self.assertLessEqual(max(self.verifier._valid_until.values()), time.time() + 5)

    def test_streaming_and_large_upload(self):
        stream = self.client.post("/chat/abc/stream", headers=bearer(jwt()))
        self.assertEqual(stream.text, "data: 0\n\ndata: 1\n\ndata: 2\n\n")
        content = b"x" * (20 * 1024 * 1024)
        upload = self.client.post("/workflow/upload", files={"file": ("a.pdf", content)}, headers=bearer(jwt()))
        self.assertEqual(upload.json(), {"size": len(content)})

    def test_credentials_never_logged(self):
        with self.assertLogs("keepup", "INFO") as logs:
            self.submit({"X-KeepUp-Key": KEY})
            token = jwt()
            self.submit(bearer(token))
        self.assertNotIn(KEY, str(logs.output))
        self.assertNotIn(token, str(logs.output))


class ObserveTests(AuthTestCase):
    mode = "observe"

    def test_nothing_is_blocked_but_it_is_recorded(self):
        with self.assertLogs("keepup", "INFO") as logs:
            self.assertEqual(self.submit(), 200)
        self.assertIn("would_block caller=anonymous", str(logs.output))
        self.supabase.side_effect = AuthServiceUnavailable("ConnectTimeout")
        self.assertEqual(self.submit(bearer(jwt())), 200)


class OffTests(AuthTestCase):
    mode = "off"

    def test_nothing_is_checked(self):
        self.assertEqual(self.submit(bearer(jwt())), 200)
        self.supabase.assert_not_awaited()


class SupabaseStatusTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_mapping(self):
        verifier = TokenVerifier()
        for status, expected in ((200, True), (401, False), (403, False), (404, False), (429, None), (500, None)):
            with self.subTest(status):
                verifier._client = httpx.AsyncClient(
                    transport=httpx.MockTransport(lambda request, s=status: httpx.Response(s)))
                if expected is None:
                    with self.assertRaises(AuthServiceUnavailable):
                        await verifier._supabase_accepts("t")
                else:
                    self.assertIs(await verifier._supabase_accepts("t"), expected)

    async def test_network_error_is_unavailable(self):
        def fail(request):
            raise httpx.ConnectTimeout("slow")
        verifier = TokenVerifier()
        verifier._client = httpx.AsyncClient(transport=httpx.MockTransport(fail))
        with self.assertRaises(AuthServiceUnavailable):
            await verifier._supabase_accepts("t")


class RealAppTests(unittest.TestCase):
    """对真实应用遍历全部接口，防止漏锁。"""

    def setUp(self):
        for name, value in (("API_AUTH_MODE", "enforce"), ("KEEPUP_API_KEY", KEY)):
            patcher = patch.object(settings, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.client = TestClient(real_app)

    def test_every_route_rejects_anonymous(self):
        checked = 0
        for route in real_app.routes:
            path = route.path.replace("{", "").replace("}", "")
            for method in route.methods - {"OPTIONS"}:
                with self.subTest(f"{method} {path}"):
                    self.assertEqual(self.client.request(method, path).status_code, 401)
                    checked += 1
        self.assertGreater(checked, 20)

    def test_user_paths_match_what_the_site_calls(self):
        api_paths = {r.path for r in real_app.routes if isinstance(r, APIRoute)}
        self.assertLessEqual(SITE_PATHS, api_paths)
        self.assertEqual({p for p in api_paths if USER_PATHS.fullmatch(p)}, SITE_PATHS)

    def test_cors_preflight_and_rejection_headers(self):
        preflight = self.client.options("/workflow/process", headers={
            "Origin": SITE_ORIGIN, "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "authorization,content-type",
        })
        self.assertEqual(preflight.status_code, 200)
        rejected = self.client.post("/workflow/process", headers={"Origin": SITE_ORIGIN})
        self.assertEqual(rejected.status_code, 401)
        self.assertEqual(rejected.headers["access-control-allow-origin"], SITE_ORIGIN)


if __name__ == "__main__":
    unittest.main()
