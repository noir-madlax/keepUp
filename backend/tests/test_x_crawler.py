"""X (Twitter) 免费优先抓取、多 Key 池轮换与实时额度返回测试。"""
import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# Settings is constructed at import time when importing app.routers; tests do not use real secrets.
for _k, _v in {
    "log_level": "INFO",
    "SUPABASE_URL": "https://example.supabase.co",
    "SUPABASE_SERVICE_ROLE_KEY": "test-service-role",
    "WEBSHARE_API_TOKEN": "x",
    "COZE_API_TOKEN": "x",
    "COZE_WORKFLOW_ID_ZH": "x",
    "COZE_WORKFLOW_ID_EN": "x",
    "COZE_POLISH_WORKFLOW_ID_ZH": "x",
    "COZE_POLISH_WORKFLOW_ID_EN": "x",
    "COZE_DETAILED_WORKFLOW_ID_ZH": "x",
    "COZE_DETAILED_WORKFLOW_ID_EN": "x",
    "COZE_WEB_SUMMARY_ID_ZH": "x",
    "COZE_WEB_SUMMARY_ID_EN": "x",
    "COZE_FILE_SUMMARY_ID_ZH": "x",
    "COZE_FILE_SUMMARY_ID_EN": "x",
    "ASSEMBLYAI_API_KEY": "x",
    "SERPAPI_KEY": "x",
    "DEEPSEEK_API_KEY": "x",
    "OPENROUTER_API_KEY": "x",
    "DAJIALA_KEY": "x",
    "DAJIALA_VERIFYCODE": "x",
    "AWS_ACCESS_KEY_ID": "x",
    "AWS_SECRET_ACCESS_KEY": "x",
    "USE_PROXY": "false",
}.items():
    os.environ.setdefault(_k, _v)

from fastapi import FastAPI
from fastapi.testclient import TestClient
import importlib.util

def _load_x_router():
    spec = importlib.util.spec_from_file_location(
        "app_x_crawler_router",
        BACKEND_ROOT / "app" / "routers" / "x_crawler.py",
    )
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod

_x_router_mod = _load_x_router()
x_router = _x_router_mod.router
from app.services.content_fetcher.x import XFetcher
from app.services.platform_parser.x import XParser
from app.services.transcript.supadata import SupadataKeyPool
from app.services.x_crawler import (
    QuotaTracker,
    SerpAPIKeyPool,
    XCrawlerService,
    is_x_url,
    load_serpapi_keys,
    parse_x_status_url,
    render_x_article_blocks,
)


def _mock_response(status_code: int, payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.json.return_value = payload
    resp.text = str(payload)
    return resp


class XUrlParsingTest(unittest.TestCase):
    def test_valid_urls_and_canonicalization(self):
        cases = [
            ("https://x.com/zachxbt/status/2128832171704213716", ("zachxbt", "2128832171704213716", "https://x.com/zachxbt/status/2128832171704213716")),
            ("https://twitter.com/SlowMist_Team/status/1234567890?s=20&t=abc", ("SlowMist_Team", "1234567890", "https://x.com/SlowMist_Team/status/1234567890")),
            ("https://mobile.x.com/PeckShieldAlert/statuses/987654321", ("PeckShieldAlert", "987654321", "https://x.com/PeckShieldAlert/status/987654321")),
            ("https://fxtwitter.com/jack/status/20", ("jack", "20", "https://x.com/jack/status/20")),
            ("https://vxtwitter.com/i/web/status/42", ("i", "42", "https://x.com/i/status/42")),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                self.assertTrue(is_x_url(raw))
                self.assertEqual(parse_x_status_url(raw), expected)

    def test_invalid_urls_rejected(self):
        for raw in [
            "https://x.com/zachxbt",
            "https://youtube.com/watch?v=abc",
            "https://evil-x.com/jack/status/20",
            "",
        ]:
            with self.subTest(raw=raw):
                self.assertFalse(is_x_url(raw))


class XArticleRenderTest(unittest.TestCase):
    def test_render_draftjs_blocks(self):
        article = {
            "title": "Binance EIP-7702 Post-Mortem",
            "cover_media": {"media_info": {"original_img_url": "https://pbs.twimg.com/cover.jpg"}},
            "content": {
                "blocks": [
                    {"type": "header-two", "text": "Root Cause"},
                    {"type": "unstyled", "text": "Compromised DevOps deployment token."},
                    {"type": "unordered-list-item", "text": "50 sequential EIP-7702 authorizations"},
                ]
            },
        }
        title, body, cover = render_x_article_blocks(article)
        self.assertEqual(title, "Binance EIP-7702 Post-Mortem")
        self.assertEqual(cover, "https://pbs.twimg.com/cover.jpg")
        self.assertIn("## Root Cause", body)
        self.assertIn("- 50 sequential EIP-7702 authorizations", body)


class SerpAPIKeyPoolTest(unittest.TestCase):
    def test_load_keys_dedup_order(self):
        with patch.dict(os.environ, {"SERPAPI_KEY": "k1", "SERPAPI_KEYS": "k2, k1 , k3, ,k2"}, clear=False):
            self.assertEqual(load_serpapi_keys(), ["k1", "k2", "k3"])

    def test_load_keys_mixed_case_env(self):
        env = {k: v for k, v in os.environ.items() if k.lower() not in ("serpapi_key", "serpapi_keys")}
        env["serpAPI_KEY"] = "mixed-k1"
        env["serpAPI_KEYS"] = "mixed-k2,mixed-k1"
        with patch.dict(os.environ, env, clear=True):
            self.assertEqual(load_serpapi_keys(), ["mixed-k1", "mixed-k2"])

    def test_rotates_on_exhausted_key_and_never_leaks_key_in_repr(self):
        pool = SerpAPIKeyPool(["secret-key-1", "secret-key-2"])
        self.assertNotIn("secret-key-1", repr(pool))

        exhausted_resp = _mock_response(429, {"error": "Your account has run out of searches."})
        ok_resp = _mock_response(200, {"organic_results": [{"link": "https://x.com/zachxbt/status/100"}]})

        with patch("app.services.x_crawler.requests.get", side_effect=[exhausted_resp, ok_resp]) as mock_get:
            res = pool.search({"engine": "google", "q": "site:x.com/*/status heist"})

        self.assertIsNotNone(res)
        key_idx, payload = res
        self.assertEqual(key_idx, 2)
        self.assertEqual(len(payload["organic_results"]), 1)
        self.assertEqual(mock_get.call_count, 2)
        self.assertEqual(pool.first_available()[0], 2)


class XCrawlerFallbackAndQuotaTest(unittest.TestCase):
    def test_fxtwitter_thread_and_article_parsing(self):
        fx_payload = {
            "code": 200,
            "status": {
                "id": "1001",
                "url": "https://x.com/zachxbt/status/1001",
                "text": "1/ Investigation into $133M French bank heist.",
                "raw_text": {"text": "1/ Investigation into $133M French bank heist."},
                "author": {
                    "name": "ZachXBT",
                    "screen_name": "zachxbt",
                    "avatar_url": "https://pbs.twimg.com/avatar.jpg",
                },
                "created_at": "Fri Dec 04 12:41:56 +0000 2026",
                "created_timestamp": 1796388116,
                "likes": 5000,
                "reposts": 1200,
                "replies": 300,
                "views": 250000,
                "media": {"photos": [{"url": "https://pbs.twimg.com/img1.jpg"}]},
                "quote": {
                    "id": "999",
                    "url": "https://x.com/arkea/status/999",
                    "author": {"name": "Arkea", "screen_name": "arkea"},
                    "text": "Official statement.",
                },
            },
            "thread": [
                {"id": "1001", "author": {"screen_name": "zachxbt"}, "text": "1/ Investigation into $133M French bank heist."},
                {"id": "1002", "author": {"screen_name": "zachxbt"}, "text": "2/ Funds bridged to ETH via UniswapX."},
            ],
        }
        crawler = XCrawlerService(
            supadata_pool=SupadataKeyPool([]),
            serpapi_pool=SerpAPIKeyPool([]),
        )
        with patch("app.services.x_crawler.requests.get", return_value=_mock_response(200, fx_payload)):
            post = crawler.fetch_post("https://x.com/zachxbt/status/1001")

        self.assertIsNotNone(post)
        self.assertEqual(post.provider, "fxtwitter")
        self.assertEqual(len(post.thread_posts), 2)
        self.assertEqual(post.quoted_post["author_handle"], "arkea")
        text = post.to_content_text()
        self.assertIn("Thread 串推完整上下文", text)
        self.assertIn("2/ Funds bridged to ETH via UniswapX.", text)
        self.assertIn("引用推文 (@arkea", text)

    def test_fallback_to_vxtwitter_and_video_transcript_via_supadata(self):
        vx_payload = {
            "tweetID": "2002",
            "tweetURL": "https://x.com/SlowMist_Team/status/2002",
            "text": "Exploit breakdown video attached.",
            "user_name": "SlowMist",
            "user_screen_name": "SlowMist_Team",
            "user_profile_image_url": "https://pbs.twimg.com/sm.jpg",
            "date": "Mon Dec 14 08:00:00 +0000 2026",
            "date_epoch": 1797235200,
            "likes": 888,
            "retweets": 222,
            "replies": 44,
            "media_extended": [
                {"type": "video", "url": "https://video.twimg.com/demo.mp4", "thumbnail_url": "https://pbs.twimg.com/thumb.jpg"}
            ],
        }
        supadata_pool = SupadataKeyPool(["supa-test-key"])
        crawler = XCrawlerService(
            supadata_pool=supadata_pool,
            serpapi_pool=SerpAPIKeyPool([]),
        )

        # FxTwitter /2/thread 与 /2/status 均 500，降级到 VxTwitter 200
        with patch(
            "app.services.x_crawler.requests.get",
            side_effect=[
                _mock_response(500, {"code": 500}),
                _mock_response(500, {"code": 500}),
                _mock_response(200, vx_payload),
            ],
        ), patch(
            "app.services.x_crawler.SupadataTranscriptClient.transcribe",
            return_value="[00:00:00] Attackers abused the signing service.",
        ) as mock_transcribe:
            post = crawler.fetch_post("https://x.com/SlowMist_Team/status/2002")

        self.assertIsNotNone(post)
        self.assertEqual(post.provider, "vxtwitter")
        self.assertTrue(post.has_video)
        self.assertIn("Attackers abused the signing service.", post.video_transcript)
        self.assertIn("内嵌视频转录内容:", post.to_content_text())
        mock_transcribe.assert_called_once()

    def test_quota_snapshot_aggregates_multi_key_pools(self):
        supa_pool = SupadataKeyPool(["sk-1", "sk-2"])
        serp_pool = SerpAPIKeyPool(["sp-1", "sp-2"])
        tracker = QuotaTracker(supadata_pool=supa_pool, serpapi_pool=serp_pool, cache_ttl=60.0)
        tracker.record_call("fxtwitter")

        def fake_get(url, headers=None, params=None, timeout=8):
            if "api.supadata.ai/v1/me" in url:
                if headers["x-api-key"] == "sk-1":
                    return _mock_response(200, {"plan": "Free", "maxCredits": 100, "usedCredits": 40})
                return _mock_response(200, {"plan": "Free", "maxCredits": 100, "usedCredits": 10})
            if "serpapi.com/account" in url:
                if params["api_key"] == "sp-1":
                    return _mock_response(200, {"plan_name": "Free Plan", "searches_per_month": 100, "this_month_usage": 25, "total_searches_left": 75})
                return _mock_response(200, {"plan_name": "Free Plan", "searches_per_month": 100, "this_month_usage": 0, "total_searches_left": 100})
            raise AssertionError(f"unexpected url: {url}")

        with patch("app.services.x_crawler.requests.get", side_effect=fake_get):
            snap = tracker.snapshot(refresh=True)

        self.assertEqual(snap["fxtwitter"]["session_calls"], 1)
        self.assertEqual(snap["supadata"]["configured_keys"], 2)
        self.assertEqual(snap["supadata"]["total_remaining_credits"], 150)
        self.assertEqual(snap["serpapi"]["configured_keys"], 2)
        self.assertEqual(snap["serpapi"]["total_remaining_searches"], 175)
        # 确保响应中绝不包含明文 key
        self.assertNotIn("sk-1", str(snap))
        self.assertNotIn("sp-1", str(snap))

    def test_search_posts_via_serpapi_and_hydrate(self):
        serp_pool = SerpAPIKeyPool(["sp-1"])
        crawler = XCrawlerService(
            supadata_pool=SupadataKeyPool([]),
            serpapi_pool=serp_pool,
        )
        serp_resp = _mock_response(
            200,
            {
                "organic_results": [
                    {
                        "title": "ZachXBT on Arkea",
                        "link": "https://x.com/zachxbt/status/3003",
                        "snippet": "French bank heist update",
                    }
                ]
            },
        )
        fx_resp = _mock_response(
            200,
            {
                "status": {
                    "id": "3003",
                    "url": "https://x.com/zachxbt/status/3003",
                    "text": "Full hydrated Arkea heist post.",
                    "author": {"name": "ZachXBT", "screen_name": "zachxbt"},
                }
            },
        )
        with patch("app.services.x_crawler.requests.get", side_effect=[serp_resp, fx_resp]):
            res = crawler.search_posts("Arkea heist", preset="onchain_forensics", since="2026-10-01", limit=5)

        self.assertEqual(res["total"], 1)
        self.assertEqual(res["hydrated_count"], 1)
        self.assertIn("site:x.com/zachxbt/status", res["query"])
        self.assertIn("after:2026-10-01", res["query"])
        self.assertEqual(res["posts"][0]["text"], "Full hydrated Arkea heist post.")


class XParserFetcherAndRouterTest(unittest.TestCase):
    def test_parser_and_fetcher_integration(self):
        parser = XParser()
        self.assertTrue(parser.can_handle("https://twitter.com/zachxbt/status/20"))
        resolved = asyncio.run(parser.parse("https://twitter.com/zachxbt/status/20?s=20"))
        self.assertEqual(resolved, ("x", "https://x.com/zachxbt/status/20", "https://twitter.com/zachxbt/status/20?s=20"))

        crawler = XCrawlerService(supadata_pool=SupadataKeyPool([]), serpapi_pool=SerpAPIKeyPool([]))
        fetcher = XFetcher(crawler=crawler)
        fx_payload = {
            "status": {
                "id": "20",
                "url": "https://x.com/jack/status/20",
                "text": "just setting up my twttr",
                "author": {"name": "jack", "screen_name": "jack", "avatar_url": "https://pbs.twimg.com/a.jpg"},
                "created_at": "Tue Mar 21 20:50:14 +0000 2006",
            }
        }
        with patch("app.services.x_crawler.requests.get", return_value=_mock_response(200, fx_payload)) as mock_get:
            info = asyncio.run(fetcher.get_video_info("https://x.com/jack/status/20"))
            content = asyncio.run(fetcher.fetch("https://x.com/jack/status/20"))

        self.assertIsNotNone(info)
        self.assertEqual(info.article.channel, "X")
        self.assertIn("just setting up my twttr", content)
        # get_video_info + fetch 命中实例缓存，不重复请求上游
        self.assertEqual(mock_get.call_count, 1)

    def test_router_always_returns_quota(self):
        app = FastAPI()
        app.include_router(x_router)
        client = TestClient(app)

        fake_crawler = XCrawlerService(supadata_pool=SupadataKeyPool([]), serpapi_pool=SerpAPIKeyPool([]))
        fx_payload = {
            "status": {
                "id": "20",
                "url": "https://x.com/jack/status/20",
                "text": "just setting up my twttr",
                "author": {"name": "jack", "screen_name": "jack"},
            }
        }
        with patch.object(_x_router_mod, "get_x_crawler", return_value=fake_crawler), patch(
            "app.services.x_crawler.requests.get",
            return_value=_mock_response(200, fx_payload),
        ):
            r_quota = client.get("/x/quota")
            self.assertEqual(r_quota.status_code, 200)
            self.assertIn("quota", r_quota.json())

            r_post = client.get("/x/post", params={"url": "https://x.com/jack/status/20"})
            self.assertEqual(r_post.status_code, 200)
            body = r_post.json()
            self.assertTrue(body["success"])
            self.assertEqual(body["provider_used"], "fxtwitter")
            self.assertIn("quota", body)
            self.assertEqual(body["quota"]["fxtwitter"]["session_calls"], 1)

            r_presets = client.get("/x/presets/security")
            self.assertEqual(r_presets.status_code, 200)
            self.assertIn("onchain_forensics", r_presets.json()["presets"])


if __name__ == "__main__":
    unittest.main()
