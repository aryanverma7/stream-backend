import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import asyncio

import pytest
from aiohttp.test_utils import TestClient, TestServer

from core.config import config
from core.server import build_app
from stream import youtube_client as yt


def video(vid, duration="PT59S", views=0, likes=None, privacy="public", live="none"):
    stats = {"viewCount": str(views)}
    if likes is not None:
        stats["likeCount"] = str(likes)
    return {"id": vid, "contentDetails": {"duration": duration}, "statistics": stats,
            "status": {"privacyStatus": privacy},
            "snippet": {"title": vid, "publishedAt": "2026-01-01T00:00:00Z", "liveBroadcastContent": live,
                        "thumbnails": {"medium": {"url": "m"}, "high": {"url": "h"}}}}


class FakeApi:
    def __init__(self):
        self.pages = [[]]
        self.calls = []
        self.fail = False

    async def get(self, path, params):
        self.calls.append(path)
        await asyncio.sleep(0)
        if self.fail:
            raise yt.YouTubeError("HTTP 403")
        if path == "channels":
            return {"items": [{"contentDetails": {"relatedPlaylists": {"uploads": "UU1"}}}]}
        if path == "playlistItems":
            assert params["playlistId"] == "UU1"
            n = int(params.get("pageToken", 0))
            body = {"items": [{"contentDetails": {"videoId": v["id"]}} for v in self.pages[n]]}
            if n + 1 < len(self.pages):
                body["nextPageToken"] = str(n + 1)
            return body
        ids = params["id"].split(",")
        return {"items": [v for page in self.pages for v in page if v["id"] in ids]}


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(yt, "_get_page", fake.get)
    monkeypatch.setattr(yt, "_uploads", ("", ""))
    monkeypatch.setattr(yt, "_shorts", ("", 0.0, []))
    monkeypatch.setattr(yt, "_shorts_failing", False)
    monkeypatch.setattr(yt, "_shorts_lock", asyncio.Lock())
    monkeypatch.setitem(config._data, "youtube_api_key", "k")
    monkeypatch.setitem(config._data, "youtube_channel_id", "UC1")
    return fake


@pytest.mark.parametrize("iso,seconds", [
    ("PT59S", 59), ("PT1M30S", 90), ("PT3M", 180), ("PT3M1S", 181), ("PT1H", 3600), ("P0D", 0),
    ("P1DT1S", 86401), ("", None), ("junk", None)])
def test_duration_seconds(iso, seconds):
    assert yt.duration_seconds(iso) == seconds


@pytest.mark.asyncio
async def test_only_public_finished_videos_up_to_three_minutes_count(api):
    api.pages = [[video("a", "PT59S"), video("b", "PT1M30S"), video("c", "PT3M"), video("long", "PT3M1S"),
                  video("hour", "PT1H"), video("zero", "P0D"), video("priv", privacy="private"),
                  video("live", live="live"), video("soon", live="upcoming")]]
    assert [s["id"] for s in await yt.top_shorts(limit=9)] == ["a", "b", "c"]


@pytest.mark.asyncio
async def test_ranked_by_views_plus_20_likes_across_pages(api):
    api.pages = [[video("nolikes", views=1000), video("small", views=10, likes=1)],
                 [video("liked", views=100, likes=60)], [video("x")], [video("y")], [video("page5", views=10**6)]]
    top = await yt.top_shorts(limit=3)
    assert [s["id"] for s in top] == ["liked", "nolikes", "small"]
    assert top[1] == {"id": "nolikes", "title": "nolikes", "thumbnail": "h", "views": 1000, "likes": 0,
                      "published_at": "2026-01-01T00:00:00Z", "url": "https://www.youtube.com/shorts/nolikes"}
    assert api.calls.count("playlistItems") == 4


@pytest.mark.asyncio
async def test_cache_ttl_and_one_refresh_at_a_time(api):
    api.pages = [[video("a")]]
    await asyncio.gather(*(yt.top_shorts(now=100) for _ in range(3)))
    assert len(api.calls) == 3
    await yt.top_shorts(now=99 + yt.TOP_SHORTS_TTL)
    assert len(api.calls) == 3
    await yt.top_shorts(now=100 + yt.TOP_SHORTS_TTL)
    assert len(api.calls) == 5  # the playlist id stays cached


@pytest.mark.asyncio
async def test_failure_serves_the_last_good_list_logs_once_and_backs_off(api, monkeypatch):
    warnings = []
    monkeypatch.setattr(yt.log, "warning", warnings.append)
    api.pages = [[video("a")]]
    await yt.top_shorts(now=0)
    api.fail = True
    t = yt.TOP_SHORTS_TTL
    for now in (t, t + 1, t + yt.TOP_SHORTS_RETRY_SECONDS):
        assert [s["id"] for s in await yt.top_shorts(now=now)] == ["a"]
    assert len(warnings) == 1
    assert len(api.calls) == 5  # 3 good, then 2 failed tries: the one at t+1 waited


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["youtube_api_key", "youtube_channel_id"])
async def test_no_key_or_channel_is_empty(api, monkeypatch, missing):
    monkeypatch.setitem(config._data, missing, "")
    assert await yt.top_shorts() == []
    assert api.calls == []


@pytest.mark.asyncio
async def test_route_is_public_and_cacheable(api):
    api.pages = [[video("a", views=5)]]
    async with TestClient(TestServer(build_app())) as client:
        resp = await client.get("/api/public/shorts")
        assert resp.status == 200
        assert resp.headers["Cache-Control"] == "public, max-age=600"
        assert [s["id"] for s in (await resp.json())["shorts"]] == ["a"]
