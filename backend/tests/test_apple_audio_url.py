import unittest

from app.services.content_fetcher.apple_audio import (
    audio_url_from_itunes_results,
    extract_apple_podcast_ids,
    itunes_episode_lookup_url,
    resolve_apple_audio_url,
)


class ExtractApplePodcastIdsTest(unittest.TestCase):
    def test_extracts_podcast_and_episode_ids(self):
        url = "https://podcasts.apple.com/us/podcast/allscale-shawn-pang/id1843721631?i=1000729774801"
        self.assertEqual(
            extract_apple_podcast_ids(url),
            ("1843721631", "1000729774801"),
        )

    def test_extracts_ids_when_title_is_percent_encoded(self):
        url = "https://podcasts.apple.com/us/podcast/how-automation-liquidity-scaled-openfx-to-%2445b-w-prabhakar/id1837743368?i=1000751740959"
        self.assertEqual(
            extract_apple_podcast_ids(url),
            ("1837743368", "1000751740959"),
        )


class ItunesLookupUrlTest(unittest.TestCase):
    def test_looks_up_podcast_episodes_not_episode_id_alone(self):
        url = itunes_episode_lookup_url("1843721631")
        self.assertIn("id=1843721631", url)
        self.assertIn("entity=podcastEpisode", url)
        self.assertIn("limit=200", url)


class AudioUrlFromItunesResultsTest(unittest.TestCase):
    def test_prefers_episode_url_for_matching_track(self):
        results = [
            {"kind": "podcast", "trackId": 1843721631},
            {
                "kind": "podcast-episode",
                "trackId": 1000729774801,
                "episodeUrl": "https://cdn.example.com/full.mp3",
                "previewUrl": "https://cdn.example.com/preview.mp3",
            },
            {
                "kind": "podcast-episode",
                "trackId": 999,
                "episodeUrl": "https://cdn.example.com/other.mp3",
            },
        ]
        self.assertEqual(
            audio_url_from_itunes_results(results, "1000729774801"),
            "https://cdn.example.com/full.mp3",
        )

    def test_falls_back_to_preview_url(self):
        results = [
            {
                "kind": "podcast-episode",
                "trackId": 1000729774801,
                "previewUrl": "https://cdn.example.com/preview.mp3",
            }
        ]
        self.assertEqual(
            audio_url_from_itunes_results(results, "1000729774801"),
            "https://cdn.example.com/preview.mp3",
        )

    def test_returns_none_when_episode_missing(self):
        results = [{"kind": "podcast-episode", "trackId": 1, "episodeUrl": "https://x.mp3"}]
        self.assertIsNone(audio_url_from_itunes_results(results, "1000729774801"))


class ResolveAppleAudioUrlTest(unittest.TestCase):
    def test_uses_itunes_lookup_instead_of_html_stream_url(self):
        captured = {}

        def fake_get(url: str):
            captured["url"] = url
            return {
                "resultCount": 2,
                "results": [
                    {"kind": "podcast", "trackId": 1843721631},
                    {
                        "kind": "podcast-episode",
                        "trackId": 1000729774801,
                        "episodeUrl": "https://cdn.example.com/episode.mp3",
                    },
                ],
            }

        audio_url = resolve_apple_audio_url(
            "https://podcasts.apple.com/us/podcast/allscale-shawn-pang/id1843721631?i=1000729774801",
            http_get=fake_get,
        )

        self.assertEqual(audio_url, "https://cdn.example.com/episode.mp3")
        self.assertIn("itunes.apple.com/lookup", captured["url"])
        self.assertIn("id=1843721631", captured["url"])
        self.assertIn("entity=podcastEpisode", captured["url"])


if __name__ == "__main__":
    unittest.main()
