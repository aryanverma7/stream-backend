import time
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


MIDNIGHT = 1_790_015_400  # 2026-09-22 00:00 in India (2026-09-21 18:30 UTC)


@pytest.fixture
def india(monkeypatch):
    with monkeypatch.context() as m:
        m.setenv("TZ", "Asia/Kolkata")
        time.tzset()
        yield
    time.tzset()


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


def test_today_is_compared_with_the_last_row_before_midnight(india):
    put(90, MIDNIGHT - 5 * H)
    put(100, MIDNIGHT - 300)
    put(104, MIDNIGHT + 300)
    assert put(112, MIDNIGHT + 9 * H) == {"change_today": 12, "since": MIDNIGHT - 300}
    assert put(95, MIDNIGHT + 24 * H - 1) == {"change_today": -5, "since": MIDNIGHT - 300}


def test_a_row_exactly_at_midnight_is_the_start_of_the_day(india):
    put(90, MIDNIGHT - 600)
    put(100, MIDNIGHT)
    assert put(103, MIDNIGHT + H) == {"change_today": 3, "since": MIDNIGHT}


def test_no_history_then_history_that_starts_mid_day(india):
    assert put(100, MIDNIGHT + 14 * H) is None
    put(101, MIDNIGHT + 15 * H)
    assert put(112, MIDNIGHT + 20 * H) == {"change_today": 12, "since": MIDNIGHT + 14 * H}


def test_a_new_day_starts_from_zero(india):
    put(100, MIDNIGHT + H)
    assert put(150, MIDNIGHT + 24 * H - 60) == {"change_today": 50, "since": MIDNIGHT + H}
    assert put(150, MIDNIGHT + 24 * H) == {"change_today": 0, "since": MIDNIGHT + 24 * H - 60}
    assert put(151, MIDNIGHT + 25 * H) == {"change_today": 1, "since": MIDNIGHT + 24 * H - 60}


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
