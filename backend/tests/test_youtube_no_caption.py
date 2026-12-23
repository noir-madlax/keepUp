import os
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

# Settings is constructed at import time; tests do not use real secrets.
_TEST_ENV = {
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
}
os.environ.update(_TEST_ENV)

from app.services.transcript.text_utils import strip_inner_timestamps, build_youtube_content

_VIDEO_URL = "https://www.youtube.com/watch?v=toRqAY3xp4A"
_SUPADATA_TRANSCRIPT_URL = "https://api.supadata.ai/v1/transcript"


def _http_response(status_code: int, payload=None, text: str = "") -> MagicMock:
    response = MagicMock(status_code=status_code, text=text)
    response.json.return_value = {} if payload is None else payload
    return response


def _limit_response(details: str) -> MagicMock:
    return _http_response(
        429,
        {
            "error": "limit-exceeded",
            "message": "Limit Exceeded",
            "details": details,
        },
        text='{"error":"limit-exceeded"}',
    )


def _transcript_response(text: str) -> MagicMock:
    return _http_response(
        200,
        {"content": [{"text": text, "offset": 0, "duration": 1000}]},
        text="",
    )


def _queued(job_id: str) -> MagicMock:
    return _http_response(202, {"jobId": job_id}, text="")


def _completed(text: str) -> MagicMock:
    return _http_response(
        200,
        {"status": "completed", "content": [{"text": text, "offset": 0, "duration": 500}]},
        text="",
    )


def _sent_keys(get_mock) -> list[str]:
    return [call.kwargs["headers"]["x-api-key"] for call in get_mock.call_args_list]


class StripInnerTimestampsTest(unittest.TestCase):
    def test_strips_tencent_slice_prefix(self):
        raw = "[0:0.000,1:0.300]  大家好，我是布鲁斯"
        self.assertEqual(strip_inner_timestamps(raw), "大家好，我是布鲁斯")

    def test_keeps_plain_sentence(self):
        self.assertEqual(strip_inner_timestamps("深蹲时骨盆后倾"), "深蹲时骨盆后倾")

    def test_empty(self):
        self.assertEqual(strip_inner_timestamps(""), "")
        self.assertEqual(strip_inner_timestamps(None), "")  # type: ignore[arg-type]


class BuildYoutubeContentTest(unittest.TestCase):
    def test_returns_none_without_transcript(self):
        self.assertIsNone(build_youtube_content("title", {"name": "a"}, "desc", None))
        self.assertIsNone(build_youtube_content("title", {"name": "a"}, "desc", "   "))

    def test_includes_transcript_marker(self):
        content = build_youtube_content("T", {"name": "A"}, "D", "[00:00:00] hello")
        self.assertIsNotNone(content)
        self.assertIn("标题: T", content)
        self.assertIn("描述: D", content)
        self.assertIn("转录内容: [00:00:00] hello", content)


class MsToHhmmssTest(unittest.TestCase):
    def test_zero(self):
        from app.services.transcript.text_utils import ms_to_hhmmss

        self.assertEqual(ms_to_hhmmss(0), "00:00:00")

    def test_minutes_and_seconds(self):
        from app.services.transcript.text_utils import ms_to_hhmmss

        self.assertEqual(ms_to_hhmmss(8150), "00:00:08")
        self.assertEqual(ms_to_hhmmss(75_000), "00:01:15")


class SupadataTranscriptClientTest(unittest.TestCase):
    def test_chunks_to_bracketed(self):
        from app.services.transcript.supadata import SupadataTranscriptClient

        text = SupadataTranscriptClient.to_bracketed_transcript(
            [
                {"text": "hello", "offset": 0, "duration": 1000},
                {"text": "world", "offset": 8150, "duration": 1200},
            ]
        )
        self.assertEqual(text, "[00:00:00] hello\n[00:00:08] world")

    def test_plain_string_content(self):
        from app.services.transcript.supadata import SupadataTranscriptClient

        text = SupadataTranscriptClient.to_bracketed_transcript("hello world")
        self.assertEqual(text, "[00:00:00] hello world")

    def test_empty_content(self):
        from app.services.transcript.supadata import SupadataTranscriptClient

        self.assertEqual(SupadataTranscriptClient.to_bracketed_transcript([]), "")
        self.assertEqual(SupadataTranscriptClient.to_bracketed_transcript(""), "")

    def test_missing_key_returns_none(self):
        from app.services.transcript.supadata import SupadataTranscriptClient

        client = SupadataTranscriptClient()
        client.api_key = None
        self.assertIsNone(client.transcribe("https://www.youtube.com/watch?v=toRqAY3xp4A"))

    def test_mode_auto_immediate_200(self):
        from app.services.transcript.supadata import SupadataTranscriptClient

        client = SupadataTranscriptClient()
        client.api_key = "test-key"
        payload = {
            "content": [{"text": "深蹲", "offset": 0, "duration": 1200, "lang": "zh"}],
            "lang": "zh",
        }
        with patch("app.services.transcript.supadata.requests.get") as get:
            get.return_value = MagicMock(status_code=200, json=lambda: payload, text="")
            result = client.transcribe("https://www.youtube.com/watch?v=toRqAY3xp4A", "auto")
        self.assertEqual(result, "[00:00:00] 深蹲")
        args, kwargs = get.call_args
        self.assertIn("/transcript", args[0])
        self.assertEqual(kwargs["params"]["mode"], "auto")
        self.assertEqual(kwargs["params"]["text"], "false")

    def test_polls_202_job_until_completed(self):
        from app.services.transcript.supadata import SupadataTranscriptClient

        client = SupadataTranscriptClient()
        client.api_key = "test-key"
        client.poll_interval = 0
        queued = MagicMock(status_code=202, json=lambda: {"jobId": "job-1"}, text="")
        pending = MagicMock(status_code=200, json=lambda: {"status": "active"}, text="")
        done = MagicMock(
            status_code=200,
            json=lambda: {
                "status": "completed",
                "content": [{"text": "hello", "offset": 1000, "duration": 500}],
            },
            text="",
        )
        with patch("app.services.transcript.supadata.requests.get", side_effect=[queued, pending, done]):
            result = client.transcribe("https://www.youtube.com/watch?v=xxqFoBHD9UE")
        self.assertEqual(result, "[00:00:01] hello")

    def _assert_sent_keys(self, get_mock, expected: list[str]) -> None:
        actual = _sent_keys(get_mock)
        allowed = set(expected)
        if any(key not in allowed for key in actual):
            self.fail(f"request used {len(actual)} keys outside the test pool")
        self.assertEqual(actual, expected)

    def _assert_logs_omit_keys(self, text: str, *keys: str) -> None:
        for key in keys:
            self.assertNotIn(key, text)
        self.assertNotIn("x-api-key", text)

    def test_limit_exceeded_retries_same_request_with_next_key(self):
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        for details in (
            "Plan usage limit was exceeded.",
        ):
            with self.subTest(details=details):
                pool = SupadataKeyPool(["test-key-1", "test-key-2"])
                client = SupadataTranscriptClient(pool=pool)
                with patch(
                    "app.services.transcript.supadata.requests.get",
                    side_effect=[_limit_response(details), _transcript_response("ok")],
                ) as get:
                    with self.assertLogs("keepup", level="WARNING") as captured:
                        result = client.transcribe(_VIDEO_URL)
                self.assertEqual(result, "[00:00:00] ok")
                self._assert_sent_keys(get, ["test-key-1", "test-key-2"])
                self.assertEqual(get.call_args_list[0].args[0], get.call_args_list[1].args[0])
                self.assertEqual(get.call_args_list[1].kwargs["params"]["url"], _VIDEO_URL)
                self.assertEqual(get.call_args_list[1].kwargs["params"]["mode"], "auto")
                text = "\n".join(captured.output)
                self.assertIn("key #1", text)
                self.assertIn("Switching to key #2", text)
                self.assertIn(details, text)
                self._assert_logs_omit_keys(text, "test-key-1", "test-key-2")

                with patch(
                    "app.services.transcript.supadata.requests.get",
                    return_value=_transcript_response("again"),
                ) as get_again:
                    again = client.transcribe(_VIDEO_URL)
                self.assertEqual(again, "[00:00:00] again")
                self._assert_sent_keys(get_again, ["test-key-2"])

    def test_rate_limit_retries_same_key(self):
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        pool = SupadataKeyPool(["test-key-1", "test-key-2"])
        client = SupadataTranscriptClient(pool=pool)
        with patch(
            "app.services.transcript.supadata.requests.get",
            side_effect=[
                _limit_response("Request rate limit on current plan was exceeded."),
                _transcript_response("ok"),
            ],
        ) as get:
            with patch("app.services.transcript.supadata.time.sleep"):
                with self.assertLogs("keepup", level="WARNING") as captured:
                    result = client.transcribe(_VIDEO_URL)
        self.assertEqual(result, "[00:00:00] ok")
        self._assert_sent_keys(get, ["test-key-1", "test-key-1"])
        text = "\n".join(captured.output)
        self.assertIn("rate-limited", text)
        self.assertNotIn("Switching to key #2", text)
        self._assert_logs_omit_keys(text, "test-key-1", "test-key-2")

    def test_poll_plan_limit_does_not_start_another_job(self):
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        pool = SupadataKeyPool(["test-key-1", "test-key-2"])
        client = SupadataTranscriptClient(pool=pool)
        client.poll_interval = 0
        client._plan_poll_retries = 0
        with patch(
            "app.services.transcript.supadata.requests.get",
            side_effect=[
                _queued("job-old"),
                _limit_response("Plan usage limit was exceeded."),
            ],
        ) as get:
            with self.assertLogs("keepup", level="WARNING") as captured:
                result = client.transcribe(_VIDEO_URL)
        self.assertIsNone(result)
        self._assert_sent_keys(get, ["test-key-1", "test-key-1"])
        urls = [call.args[0] for call in get.call_args_list]
        self.assertEqual(urls[0], _SUPADATA_TRANSCRIPT_URL)
        self.assertEqual(urls[1], f"{_SUPADATA_TRANSCRIPT_URL}/job-old")
        text = "\n".join(captured.output)
        self.assertIn("Not starting another transcript job", text)
        self.assertNotIn("test-key-1", text)
        self.assertNotIn("test-key-2", text)
        with patch(
            "app.services.transcript.supadata.requests.get",
            return_value=_transcript_response("next"),
        ) as get_next:
            again = client.transcribe(_VIDEO_URL)
        self.assertEqual(again, "[00:00:00] next")
        self._assert_sent_keys(get_next, ["test-key-2"])

    def test_non_limit_errors_do_not_rotate(self):
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        invalid_json = MagicMock(status_code=429, text="not-json")
        invalid_json.json.side_effect = ValueError("no json")
        cases = {
            "206": _http_response(
                206,
                {"error": "transcript-unavailable"},
                text="transcript-unavailable",
            ),
            "502": _http_response(502, {"error": "bad-gateway"}, text="bad gateway"),
            "429-other": _http_response(429, {"error": "other", "details": "nope"}, text="other"),
            "429-invalid-json": invalid_json,
        }
        for name, response in cases.items():
            with self.subTest(name=name):
                pool = SupadataKeyPool(["test-key-1", "test-key-2"])
                client = SupadataTranscriptClient(pool=pool)
                with patch(
                    "app.services.transcript.supadata.requests.get",
                    return_value=response,
                ) as get:
                    with self.assertLogs("keepup", level="WARNING") as captured:
                        self.assertIsNone(client.transcribe(_VIDEO_URL))
                self.assertEqual(get.call_count, 1)
                self._assert_sent_keys(get, ["test-key-1"])
                text = "\n".join(captured.output)
                self.assertNotIn("Switching to key", text)
                self._assert_logs_omit_keys(text, "test-key-1", "test-key-2")

                with patch(
                    "app.services.transcript.supadata.requests.get",
                    return_value=_transcript_response("later"),
                ) as get_later:
                    later = client.transcribe(_VIDEO_URL)
                self.assertEqual(later, "[00:00:00] later")
                self._assert_sent_keys(get_later, ["test-key-1"])

    def test_poll_non_limit_does_not_rotate(self):
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        pool = SupadataKeyPool(["test-key-1", "test-key-2"])
        client = SupadataTranscriptClient(pool=pool)
        client.poll_interval = 0
        failed = _http_response(502, {"error": "bad-gateway"}, text="bad gateway")
        with patch(
            "app.services.transcript.supadata.requests.get",
            side_effect=[_queued("job-1"), failed],
        ) as get:
            with self.assertLogs("keepup", level="WARNING") as captured:
                self.assertIsNone(client.transcribe(_VIDEO_URL))
        self.assertEqual(get.call_count, 2)
        self._assert_sent_keys(get, ["test-key-1", "test-key-1"])
        self.assertEqual(get.call_args_list[1].args[0], f"{_SUPADATA_TRANSCRIPT_URL}/job-1")
        text = "\n".join(captured.output)
        self.assertNotIn("Switching to key", text)
        self.assertNotIn("Abandoning job", text)
        self._assert_logs_omit_keys(text, "test-key-1", "test-key-2")

    def test_network_error_does_not_rotate(self):
        import requests
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        pool = SupadataKeyPool(["test-key-1", "test-key-2"])
        client = SupadataTranscriptClient(pool=pool)
        with patch(
            "app.services.transcript.supadata.requests.get",
            side_effect=requests.ConnectionError("down"),
        ) as get:
            with self.assertRaises(requests.ConnectionError):
                client.transcribe(_VIDEO_URL)
        self.assertEqual(get.call_count, 1)
        self._assert_sent_keys(get, ["test-key-1"])

    def test_all_keys_exhausted_returns_none(self):
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        keys = ["test-key-1", "test-key-2", "test-key-3"]
        pool = SupadataKeyPool(keys)
        client = SupadataTranscriptClient(pool=pool)
        limited = _limit_response("Plan usage limit was exceeded.")
        with patch("app.services.transcript.supadata.requests.get", return_value=limited) as get:
            with self.assertLogs("keepup", level="WARNING") as captured:
                self.assertIsNone(client.transcribe(_VIDEO_URL))
        self._assert_sent_keys(get, keys)
        text = "\n".join(captured.output)
        self.assertIn("key #1", text)
        self.assertIn("key #2", text)
        self.assertIn("key #3", text)
        self.assertIn("No keys left", text)
        self._assert_logs_omit_keys(text, *keys)

        with patch("app.services.transcript.supadata.requests.get", return_value=limited) as get_again:
            with self.assertLogs("keepup", level="WARNING") as captured_again:
                self.assertIsNone(client.transcribe(_VIDEO_URL))
        self.assertEqual(get_again.call_count, 0)
        again = "\n".join(captured_again.output)
        self.assertIn("all keys exhausted", again)
        self._assert_logs_omit_keys(again, *keys)

    def test_default_client_uses_process_pool(self):
        from app.services.transcript.supadata import SupadataKeyPool, SupadataTranscriptClient

        pool = SupadataKeyPool(["test-key-1"])
        with patch("app.services.transcript.supadata.get_process_pool", return_value=pool):
            client = SupadataTranscriptClient()
            with patch(
                "app.services.transcript.supadata.requests.get",
                return_value=_transcript_response("hi"),
            ) as get:
                with self.assertLogs("keepup", level="INFO") as captured:
                    result = client.transcribe(_VIDEO_URL)
        self.assertEqual(result, "[00:00:00] hi")
        self._assert_sent_keys(get, ["test-key-1"])
        self._assert_logs_omit_keys("\n".join(captured.output), "test-key-1")


class SupadataKeyLoadingTest(unittest.TestCase):
    def _assert_key_order(self, actual: list[str], expected: list[str], allowed: set[str]) -> None:
        if any(key not in allowed for key in actual):
            self.fail(
                f"unexpected key material in pool (count={len(actual)}, expected={len(expected)})"
            )
        self.assertEqual(actual, expected)

    def test_merge_order_and_dedupe(self):
        from app.services.transcript.supadata import load_supadata_keys

        allowed = {"primary-key", "lower-key", "second-key", "third-key"}
        with patch.dict(
            os.environ,
            {
                "SUPERDATA_KEY": "primary-key",
                "superdata_KEY": "lower-key",
                "SUPERDATA_KEYS": " second-key , primary-key , third-key , second-key , ",
            },
            clear=False,
        ):
            actual = load_supadata_keys()
        self._assert_key_order(actual, ["primary-key", "second-key", "third-key"], allowed)

    def test_lowercase_primary_when_upper_empty(self):
        from app.services.transcript.supadata import load_supadata_keys

        allowed = {"lower-key", "extra-key"}
        with patch.dict(
            os.environ,
            {
                "SUPERDATA_KEY": "",
                "superdata_KEY": "lower-key",
                "SUPERDATA_KEYS": " extra-key , lower-key ",
            },
            clear=False,
        ):
            actual = load_supadata_keys()
        self._assert_key_order(actual, ["lower-key", "extra-key"], allowed)

    def test_only_comma_separated_list(self):
        from app.services.transcript.supadata import load_supadata_keys

        allowed = {"slot-a", "slot-b"}
        with patch.dict(
            os.environ,
            {
                "SUPERDATA_KEY": "",
                "superdata_KEY": "",
                "SUPERDATA_KEYS": "slot-a, slot-b",
            },
            clear=False,
        ):
            actual = load_supadata_keys()
        self._assert_key_order(actual, ["slot-a", "slot-b"], allowed)


class YoutubeFetchFailClosedTest(unittest.IsolatedAsyncioTestCase):
    async def test_fetch_uses_captions_and_skips_audio_asr(self):
        try:
            from app.services.content_fetcher.youtube import YouTubeFetcher
            from app.services.content_fetcher.base import VideoInfo
        except ImportError as e:
            self.skipTest(f"youtube fetcher deps missing: {e}")

        fetcher = YouTubeFetcher.__new__(YouTubeFetcher)
        video = VideoInfo.model_construct(
            title="t",
            description="d",
            author={"name": "a"},
            article=None,
        )
        fetcher.get_video_info = AsyncMock(return_value=video)
        fetcher._extract_video_id = MagicMock(return_value="IFvLorAL5-8")
        fetcher._get_transcript = AsyncMock(return_value="[00:00:00] caption text")
        fetcher._select_fallback_podcast_url = AsyncMock()

        with patch(
            "app.services.content_fetcher.youtube.SupadataTranscriptClient"
        ) as provider_cls:
            result = await fetcher.fetch("https://www.youtube.com/watch?v=IFvLorAL5-8")

        provider_cls.assert_not_called()
        fetcher._select_fallback_podcast_url.assert_not_called()
        self.assertIsNotNone(result)
        self.assertIn("转录内容: [00:00:00] caption text", result)

    async def test_fetch_returns_none_when_all_transcripts_fail(self):
        try:
            from app.services.content_fetcher.youtube import YouTubeFetcher
            from app.services.content_fetcher.base import VideoInfo
        except ImportError as e:
            self.skipTest(f"youtube fetcher deps missing: {e}")

        fetcher = YouTubeFetcher.__new__(YouTubeFetcher)
        video = VideoInfo.model_construct(
            title="t",
            description="d",
            author={"name": "a"},
            article=None,
        )
        fetcher.get_video_info = AsyncMock(return_value=video)
        fetcher._extract_video_id = MagicMock(return_value="toRqAY3xp4A")
        fetcher._get_transcript = AsyncMock(return_value=None)
        fetcher._select_fallback_podcast_url = AsyncMock(return_value=(None, None, ""))

        with patch(
            "app.services.content_fetcher.youtube.SupadataTranscriptClient"
        ) as provider_cls:
            provider_cls.return_value.transcribe = MagicMock(return_value=None)
            result = await fetcher.fetch("https://www.youtube.com/watch?v=toRqAY3xp4A")
        provider_cls.assert_called_once()
        self.assertIsNone(result)

    async def test_fetch_uses_supadata_whisper_when_captions_empty(self):
        try:
            from app.services.content_fetcher.youtube import YouTubeFetcher
            from app.services.content_fetcher.base import VideoInfo
        except ImportError as e:
            self.skipTest(f"youtube fetcher deps missing: {e}")

        fetcher = YouTubeFetcher.__new__(YouTubeFetcher)
        video = VideoInfo.model_construct(
            title="t",
            description="d",
            author={"name": "a"},
            article=None,
        )
        fetcher.get_video_info = AsyncMock(return_value=video)
        fetcher._extract_video_id = MagicMock(return_value="NESeTg2-9bk")
        fetcher._get_transcript = AsyncMock(return_value=None)
        fetcher._select_fallback_podcast_url = AsyncMock(return_value=(None, None, ""))

        with patch(
            "app.services.content_fetcher.youtube.SupadataTranscriptClient"
        ) as provider_cls:
            provider_cls.return_value.transcribe = MagicMock(
                return_value="[00:00:00] generated speech"
            )
            result = await fetcher.fetch("https://www.youtube.com/watch?v=NESeTg2-9bk")
        provider_cls.assert_called_once()
        self.assertIsNotNone(result)
        self.assertIn("转录内容: [00:00:00] generated speech", result)


class YoutubeAudioCommandTest(unittest.TestCase):
    def test_command_uses_visionos_web_not_removed_client(self):
        from app.services.transcript.youtube_audio import YouTubeAudioAsrProvider

        provider = YouTubeAudioAsrProvider.__new__(YouTubeAudioAsrProvider)
        provider.yt_dlp = "yt-dlp"
        provider.node = "/usr/bin/node"
        cmd = provider._base_cmd("/tmp/audio.%(ext)s")
        joined = " ".join(cmd)
        self.assertNotIn("tv_embedded", joined)
        self.assertNotIn("android_vr", joined)
        self.assertIn("youtube:player_client=visionos,web", cmd)
        self.assertIn("--js-runtimes", cmd)
        self.assertIn("node:/usr/bin/node", cmd)
        self.assertIn("--force-ipv4", cmd)


def _import_youtube_fetcher():
    """Import YouTubeFetcher even when the Tencent SDK is not installed.

    Native-caption rotation does not call Tencent ASR. The stub only satisfies
    the module import so the Supadata path can be tested.
    """
    import importlib.util
    import sys
    import types

    if "tencentcloud" not in sys.modules and importlib.util.find_spec("tencentcloud") is None:
        def ensure(name: str, package: bool = False):
            existing = sys.modules.get(name)
            if existing is not None:
                return existing
            module = types.ModuleType(name)
            if package:
                module.__path__ = []
                module.__package__ = name
            sys.modules[name] = module
            return module

        ensure("tencentcloud", package=True)
        common_pkg = ensure("tencentcloud.common", package=True)
        credential = ensure("tencentcloud.common.credential")
        common_pkg.credential = credential
        profile = ensure("tencentcloud.common.profile", package=True)
        client_profile = ensure("tencentcloud.common.profile.client_profile")
        http_profile = ensure("tencentcloud.common.profile.http_profile")
        client_profile.ClientProfile = type("ClientProfile", (), {})
        http_profile.HttpProfile = type("HttpProfile", (), {})
        profile.client_profile = client_profile
        profile.http_profile = http_profile
        ensure("tencentcloud.asr", package=True)
        asr_mod = ensure("tencentcloud.asr.v20190614")
        asr_mod.asr_client = types.SimpleNamespace(AsrClient=object)
        asr_mod.models = types.SimpleNamespace()

    from app.services.content_fetcher.youtube import YouTubeFetcher

    return YouTubeFetcher


class YoutubeNativeSupadataRotationTest(unittest.IsolatedAsyncioTestCase):
    def _assert_sent_keys(self, get_mock, expected: list[str]) -> None:
        actual = _sent_keys(get_mock)
        if any(key not in set(expected) for key in actual):
            self.fail(f"request used {len(actual)} keys outside the test pool")
        self.assertEqual(actual, expected)

    async def test_native_transcript_rotates_same_request_on_limit(self):
        try:
            YouTubeFetcher = _import_youtube_fetcher()
        except ImportError as e:
            self.skipTest(f"youtube fetcher deps missing: {e}")
        from app.services.transcript.supadata import SupadataKeyPool

        fetcher = YouTubeFetcher.__new__(YouTubeFetcher)
        pool = SupadataKeyPool(["test-key-1", "test-key-2"])
        ok = _http_response(200, {"content": "native caption"}, text="")
        with patch(
            "app.services.content_fetcher.youtube.get_process_pool",
            return_value=pool,
        ):
            with patch(
                "app.services.transcript.supadata.requests.get",
                side_effect=[
                    _limit_response("Plan usage limit was exceeded."),
                    ok,
                ],
            ) as get:
                with self.assertLogs("keepup", level="WARNING") as captured:
                    result = await fetcher._get_transcript_supadata("dQw4w9WgXcQ")
        self.assertEqual(result, "native caption")
        self._assert_sent_keys(get, ["test-key-1", "test-key-2"])
        self.assertEqual(get.call_args_list[0].args[0], get.call_args_list[1].args[0])
        self.assertIn("/youtube/transcript", get.call_args_list[0].args[0])
        self.assertEqual(get.call_args_list[0].kwargs["params"]["videoId"], "dQw4w9WgXcQ")
        self.assertEqual(get.call_args_list[1].kwargs["params"]["text"], "true")
        text = "\n".join(captured.output)
        self.assertIn("Switching to key #2", text)
        self.assertNotIn("test-key-1", text)
        self.assertNotIn("test-key-2", text)

    async def test_native_transcript_does_not_rotate_on_other_errors(self):
        try:
            YouTubeFetcher = _import_youtube_fetcher()
        except ImportError as e:
            self.skipTest(f"youtube fetcher deps missing: {e}")
        from app.services.transcript.supadata import SupadataKeyPool

        fetcher = YouTubeFetcher.__new__(YouTubeFetcher)
        pool = SupadataKeyPool(["test-key-1", "test-key-2"])
        failed = _http_response(206, {"error": "transcript-unavailable"}, text="transcript-unavailable")
        with patch(
            "app.services.content_fetcher.youtube.get_process_pool",
            return_value=pool,
        ):
            with patch(
                "app.services.transcript.supadata.requests.get",
                return_value=failed,
            ) as get:
                result = await fetcher._get_transcript_supadata("dQw4w9WgXcQ")
        self.assertIsNone(result)
        self.assertEqual(get.call_count, 1)
        self._assert_sent_keys(get, ["test-key-1"])


if __name__ == "__main__":
    unittest.main()
