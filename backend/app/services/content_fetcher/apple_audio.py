from typing import Callable, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse


def extract_apple_podcast_ids(url: str) -> Tuple[Optional[str], Optional[str]]:
    """从 Apple Podcast URL 提取 podcast ID 和 episode ID。"""
    parsed = urlparse(url)
    podcast_id = next((part[2:] for part in parsed.path.split("/") if part.startswith("id")), None)
    episode_id = parse_qs(parsed.query).get("i", [None])[0]
    return podcast_id, episode_id


def itunes_episode_lookup_url(podcast_id: str, limit: int = 200) -> str:
    """按播客 ID 拉单集列表。单集 trackId 单独 lookup 会返回空。"""
    return (
        f"https://itunes.apple.com/lookup?id={podcast_id}"
        f"&entity=podcastEpisode&limit={limit}"
    )


def audio_url_from_itunes_results(results: List[dict], episode_id: str) -> Optional[str]:
    """从 iTunes lookup results 中取出对应单集的音频 URL。"""
    target = str(episode_id)
    for item in results or []:
        if str(item.get("trackId")) != target:
            continue
        return item.get("episodeUrl") or item.get("previewUrl") or None
    return None


def resolve_apple_audio_url(
    page_url: str,
    http_get: Optional[Callable[[str], dict]] = None,
) -> Optional[str]:
    """用 iTunes Lookup 解析 Apple Podcast 页面 URL 对应的音频地址。"""
    podcast_id, episode_id = extract_apple_podcast_ids(page_url)
    if not (podcast_id and episode_id):
        return None

    lookup_url = itunes_episode_lookup_url(podcast_id)
    if http_get is None:
        import requests

        response = requests.get(lookup_url, timeout=30)
        response.raise_for_status()
        payload = response.json() or {}
    else:
        payload = http_get(lookup_url) or {}

    return audio_url_from_itunes_results(payload.get("results") or [], episode_id)
