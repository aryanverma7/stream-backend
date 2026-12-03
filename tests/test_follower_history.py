from unittest.mock import AsyncMock

import pytest

from core import db
from stream import follower_history as fh
from stream import stream_stats

T0 = 1_790_000_000
H = 3600


@pytest.fixture(autouse=True)
def _db(tmp_path):
    db.use_path_for_tests(tmp_path / "t.db")


def put(value, at, platform="twitch"):
    return fh.update({platform: {fh.PLATFORMS[platform]: value}}, now=at)[platform]


def rows(platform="twitch"):
    return [(r["at"], r["value"]) for r in
            db.get().execute("SELECT at, value FROM follower_history WHERE platform=? ORDER BY at", (platform,))]


def test_one_row_per_platform_every_ten_minutes():
    for at in (0, 30, 599, 600, 630):
        put(100 + at, T0 + at)
    put(5, T0 + 30, "kick")
    assert rows() == [(T0, 100), (T0 + 600, 700)] and rows("kick") == [(T0 + 30, 5)]


def test_null_is_never_stored():
    assert put(None, T0) is None and rows() == []
    put(100, T0)
    assert put(None, T0 + H) is None and rows() == [(T0, 100)]


def test_no_history_then_partial_then_the_row_closest_to_a_day_ago():
    assert put(100, T0) is None
    assert put(103, T0 + H) == {"change_24h": 3, "since": T0}
    put(110, T0 + 5 * H)
    assert put(95, T0 + 24 * H) == {"change_24h": -5, "since": T0}
    assert put(120, T0 + 28 * H) == {"change_24h": 10, "since": T0 + 5 * H}


def test_after_days_away_a_row_from_minutes_ago_is_not_the_day_ago_value():
    put(100, T0)
    put(150, T0 + 72 * H)
    assert put(151, T0 + 73 * H) == {"change_24h": 51, "since": T0}


def test_rows_older_than_eight_days_go():
    put(100, T0)
    put(101, T0 + 24 * H)
    put(102, T0 + 8 * 24 * H + H)
    assert [v for _, v in rows()] == [101, 102]


def test_rows_from_a_clock_that_ran_ahead_do_not_stop_recording():
    put(100, T0 + 24 * H)
    assert put(101, T0) is None
    assert (T0, 101) in rows()


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", [False, True])
async def test_the_broadcast_carries_growth_for_any_stats_socket(monkeypatch, broken):
    sent = AsyncMock()
    monkeypatch.setattr(stream_stats.widget_hub, "connected_count", lambda tag=None: int(tag == "stats"))
    monkeypatch.setattr(stream_stats.widget_hub, "broadcast", sent)
    monkeypatch.setattr(stream_stats, "snapshot", AsyncMock(return_value={"type": "stream_stats", "twitch": {"followers": 10}}))
    if broken:
        monkeypatch.setattr(fh.db, "get", lambda: 1 / 0)
    else:
        put(7, 1_000_000_000)  # long pruned-out history: no growth, and no crash
    await stream_stats.tick()
    (payload,), _ = sent.await_args
    assert payload["growth"] == {"twitch": None, "youtube": None, "kick": None}
