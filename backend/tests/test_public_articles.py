"""公开只读接口：只暴露网站首页本就可见的内容。"""
import os
import re
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

# Settings is constructed at import time when importing app.routers; tests do not use real secrets.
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

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.repositories.supabase import SupabaseService
from app.routers import public_articles

VIDEO = "https://www.youtube.com/watch?v=abc_def-123"


def article(article_id, title, *, private=False, visible=True):
    return {
        "id": article_id, "title": title, "channel": "web", "original_link": f"https://e.com/{article_id}",
        "publish_date": None, "created_at": "2026-12-01", "content": f"body {article_id}",
        "user_id": "owner-uuid", "private_slug": "slug", "is_private": private, "is_visible": visible,
    }


def request_row(request_id, url, *, platform="web", article_id=None):
    return {
        "id": request_id, "status": "processed", "platform": platform, "article_id": article_id,
        "original_url": url, "user_id": "owner-uuid", "error_message": "secret trace",
    }


TABLES = {
    "keep_articles": [
        article(1, "Public 100% report"),
        article(2, "Private report", private=True),
        article(3, "Hidden report", visible=False),
        article(4, "Public 1000 report"),
    ],
    "keep_article_sections": [
        {"article_id": 1, "section_type": "总结", "language": "zh", "content": "B", "sort_order": 2},
        {"article_id": 1, "section_type": "原文字幕", "language": "zh", "content": "A", "sort_order": 1},
        {"article_id": 2, "section_type": "总结", "language": "zh", "content": "private", "sort_order": 1},
    ],
    "keep_article_requests": [
        request_row(10, VIDEO, article_id=1),
        request_row(11, "https://e.com/private", platform="private", article_id=2),
        request_row(12, "https://e.com/page/", article_id=4),
    ],
}


def like_to_regex(pattern):
    parts = re.findall(r"\\.|%|_|[^\\%_]+", pattern)
    return "".join(
        ".*" if p == "%" else "." if p == "_" else re.escape(p[1] if p.startswith("\\") else p) for p in parts
    )


class FakeQuery:
    def __init__(self, rows):
        self.rows, self.columns = list(rows), []

    def select(self, columns):
        self.columns = columns.split(",")
        return self

    def eq(self, column, value):
        self.rows = [r for r in self.rows if r[column] == value]
        return self

    def in_(self, column, values):
        self.rows = [r for r in self.rows if r[column] in values]
        return self

    def ilike(self, column, pattern):
        regex = like_to_regex(pattern)
        self.rows = [r for r in self.rows if re.fullmatch(regex, r[column], re.I)]
        return self

    def order(self, column, desc=False):
        self.rows.sort(key=lambda r: r[column], reverse=desc)
        return self

    def limit(self, count):
        self.rows = self.rows[:count]
        return self

    def execute(self):
        self.data = [{c: r[c] for c in self.columns} for r in self.rows]
        return self


class FakeClient:
    def table(self, name):
        return FakeQuery(TABLES[name])


class PublicArticlesTest(unittest.TestCase):
    def setUp(self):
        patcher = patch.object(SupabaseService, "get_client", return_value=FakeClient())
        patcher.start()
        self.addCleanup(patcher.stop)
        app = FastAPI()
        app.include_router(public_articles.router)
        self.client = TestClient(app)

    def test_search_returns_only_public_visible_articles(self):
        body = self.client.get("/public/articles", params={"keyword": "report"}).json()
        self.assertEqual([a["id"] for a in body["articles"]], [4, 1])

    def test_search_treats_wildcards_literally(self):
        body = self.client.get("/public/articles", params={"keyword": "100%"}).json()
        self.assertEqual([a["id"] for a in body["articles"]], [1])

    def test_search_rejects_empty_keyword_and_large_limit(self):
        self.assertEqual(self.client.get("/public/articles", params={"keyword": ""}).status_code, 422)
        self.assertEqual(
            self.client.get("/public/articles", params={"keyword": "a", "limit": 500}).status_code, 422
        )

    def test_article_has_ordered_sections_and_no_owner_fields(self):
        result = self.client.get("/public/articles/1").json()["article"]
        self.assertEqual([s["content"] for s in result["sections"]], ["A", "B"])
        self.assertEqual(result["content"], "body 1")
        self.assertFalse({"user_id", "private_slug"} & set(result))

    def test_private_hidden_and_missing_articles_are_404(self):
        for article_id in (2, 3, 999):
            self.assertEqual(self.client.get(f"/public/articles/{article_id}").status_code, 404, article_id)

    def test_request_status_exposes_no_owner_url_or_error(self):
        result = self.client.get("/public/requests/10").json()["request"]
        self.assertEqual(result, {"id": 10, "status": "processed", "platform": "web", "article_id": 1})

    def test_private_request_is_404(self):
        self.assertEqual(self.client.get("/public/requests/11").status_code, 404)

    def lookup(self, url):
        return [r["id"] for r in self.client.get("/public/requests", params={"url": url}).json()["requests"]]

    def test_lookup_matches_youtube_by_video_id(self):
        self.assertEqual(self.lookup("https://youtu.be/abc_def-123"), [10])

    def test_lookup_tolerates_trailing_slash(self):
        self.assertEqual(self.lookup("https://e.com/page"), [12])

    def test_lookup_never_returns_private_requests(self):
        self.assertEqual(self.lookup("https://e.com/private"), [])

    def test_lookup_rejects_non_http_input(self):
        response = self.client.get("/public/requests", params={"url": "%%%%%%%%%%"})
        self.assertEqual(response.status_code, 422)


if __name__ == "__main__":
    unittest.main()
