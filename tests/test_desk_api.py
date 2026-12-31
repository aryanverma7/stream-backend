import copy
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aioresponses import aioresponses

from core import db
from core.config import config
from stream import desk_api, spotify, widget_hub

KEY = "a-long-desk-key-123"
H = {"X-Desk-Key": KEY}
API = "https://api.spotify.com/v1/me/player"
W = {"used": 41.5, "resets_at": 1800000000}
ROLE = {"five_hour": W, "seven_day": {"used": 0, "resets_at": None}, "forecast": {"runs_out_at": 1800000000, "lasts": False},
        "signed_out": False}
USAGE = {"sent_at": 1790000000, "roles": {"primary": ROLE, "secondary": ROLE}, "mode": "team"}
GEMINI = {"requests_today": 12, "day_resets_at": 1798012800, "today_usd": 0.04, "month_usd": 0.31, "left_usd": 9.69,
          "credit_usd": 10, "refresh_at": 1800000000, "blocked_at": None}


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "t.db")
    monkeypatch.setattr(config, "_data", {"desk_control_key": KEY})
    monkeypatch.setattr(desk_api, "_usage", None)
    monkeypatch.setattr(spotify, "CONTROL_SETTLE_SECONDS", 0)
    monkeypatch.setattr(spotify, "access_token", AsyncMock(return_value="t"))
    monkeypatch.setattr(widget_hub.widget_hub, "broadcast", AsyncMock())
    app = web.Application()
    desk_api.register_routes(app)
    async with TestClient(TestServer(app)) as c:
        yield c


def spotify_web():
    return aioresponses(passthrough=["http://127.0.0.1"])


@pytest.mark.asyncio
@pytest.mark.parametrize("method,path", [("POST", "spotify/play"), ("POST", "spotify/pause"), ("POST", "spotify/next"),
                                         ("POST", "spotify/previous"), ("POST", "spotify/volume"), ("GET", "spotify/queue"),
                                         ("POST", "claude-usage"), ("GET", "claude-usage")])
async def test_every_route_needs_the_key(client, method, path):
    for headers in ({}, {"X-Desk-Key": "wrong"}):
        assert (await client.request(method, f"/api/desk/{path}", headers=headers, json=USAGE)).status == 403
    assert desk_api._usage is None and widget_hub.widget_hub.broadcast.await_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("action,method", [("play", "PUT"), ("pause", "PUT"), ("next", "POST"), ("previous", "POST")])
async def test_a_control_calls_spotify_and_pushes_now_playing(client, action, method):
    with spotify_web() as m:
        m.add(f"{API}/{action}", method=method, status=204)
        m.get(f"{API}/currently-playing", payload={"item": {"name": "Song", "uri": "u"}, "is_playing": action != "play"})
        r = await client.post(f"/api/desk/spotify/{action}", headers=H)
    assert r.status == 200
    (payload,), kw = widget_hub.widget_hub.broadcast.await_args
    assert kw == {"tag": "spotify"} and payload["track"]["title"] == "Song"
    if action in ("play", "pause"):  # Spotify still reported the old state
        assert payload["playing"] is (action == "play")


@pytest.mark.asyncio
@pytest.mark.parametrize("now,delta,want", [(50, 5, 55), (98, 5, 100), (3, -5, 0)])
async def test_volume_is_clamped(client, now, delta, want):
    with spotify_web() as m:
        m.get(API, payload={"device": {"volume_percent": now}})
        m.put(f"{API}/volume?volume_percent={want}", status=204)
        m.get(f"{API}/currently-playing", status=204)
        r = await client.post("/api/desk/spotify/volume", json={"delta": delta}, headers=H)
    assert r.status == 200 and (await r.json())["volume"] == want


@pytest.mark.asyncio
@pytest.mark.parametrize("delta", [None, "5", 1.5, True, 101])
async def test_a_bad_volume_delta_is_refused(client, delta):
    assert (await client.post("/api/desk/spotify/volume", json={"delta": delta}, headers=H)).status == 400


@pytest.mark.asyncio
@pytest.mark.parametrize("status,error,words", [
    (404, {"reason": "NO_ACTIVE_DEVICE"}, "No active device"),
    (403, {"reason": "PREMIUM_REQUIRED"}, "Premium"),
    (429, {}, "rate-limiting"),
])
async def test_spotify_errors_come_back_in_words(client, status, error, words):
    with spotify_web() as m:
        m.put(f"{API}/play", status=status, payload={"error": error})
        r = await client.post("/api/desk/spotify/play", headers=H)
    assert r.status == 409 and words in (await r.json())["reason"]


@pytest.mark.asyncio
async def test_volume_with_nothing_playing_says_no_device(client):
    with spotify_web() as m:
        m.get(API, status=204)
        r = await client.post("/api/desk/spotify/volume", json={"delta": 5}, headers=H)
    assert r.status == 409 and "No active device" in (await r.json())["reason"]


@pytest.mark.asyncio
async def test_the_queue_is_the_next_three(client):
    spotify.remember_requester("u1", "viewer")
    with spotify_web() as m:
        m.get(f"{API}/queue", payload={"queue": [{"name": f"S{i}", "uri": f"u{i}", "artists": [{"name": "A"}]} for i in range(5)]})
        q = (await (await client.get("/api/desk/spotify/queue", headers=H)).json())["queue"]
    spotify.forget_requesters()
    assert [x["title"] for x in q] == ["S0", "S1", "S2"]
    assert q[1] == {"title": "S1", "artists": "A", "requested_by": "viewer"} and q[0]["requested_by"] is None


# ---------- Claude usage ----------

@pytest.mark.asyncio
async def test_usage_is_kept_broadcast_and_survives_a_restart(client, tmp_path):
    assert (await (await client.get("/api/desk/claude-usage", headers=H)).json())["usage"] is None
    assert (await client.post("/api/desk/claude-usage", json=USAGE, headers=H)).status == 200
    (payload,), kw = widget_hub.widget_hub.broadcast.await_args
    assert kw == {"tag": "claude"} and payload == {"type": "claude_usage_changed"}  # public socket: no usage in it
    desk_api._usage = None
    db.use_path_for_tests(tmp_path / "t.db")
    back = (await (await client.get("/api/desk/claude-usage", headers=H)).json())["usage"]
    assert back["roles"] == USAGE["roles"] and back["mode"] == "team" and 0 <= back["age_seconds"] < 60
    assert "claude" in widget_hub.KNOWN_TAGS


def _changed(path, value):
    body = copy.deepcopy(USAGE)
    at = body
    for k in path[:-1]:
        at = at[k]
    if value is KeyError:
        del at[path[-1]]
    else:
        at[path[-1]] = value
    return body


P = ("roles", "primary")


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    [], "x", None, {},
    _changed(("sent_at",), KeyError), _changed(("sent_at",), "now"), _changed(("sent_at",), True), _changed(("sent_at",), float("nan")),
    _changed(("extra",), 1), _changed(("mode",), "trio"), _changed(("mode",), []),
    _changed(("roles",), {}), _changed(("roles",), []), _changed(("roles", "third"), ROLE), _changed(P, KeyError), _changed(P, 5),
    _changed(P + ("five_hour",), KeyError), _changed(P + ("five_hour", "used"), 101), _changed(P + ("five_hour", "used"), -1),
    _changed(P + ("five_hour", "used"), "40"), _changed(P + ("five_hour", "used"), None),
    _changed(P + ("seven_day", "resets_at"), "Sat"), _changed(P + ("seven_day", "resets_at"), 1e12),
    _changed(P + ("forecast", "lasts"), 1), _changed(P + ("forecast", "runs_out_at"), {}), _changed(P + ("signed_out",), None),
])
async def test_bad_usage_is_refused(client, body):
    assert (await client.post("/api/desk/claude-usage", json=body, headers=H)).status == 400
    assert desk_api._usage is None


@pytest.mark.asyncio
async def test_unreadable_and_oversize_bodies(client):
    for raw in (b"{", b"\xff\xfe", b"", b"[" * 8000):
        assert (await client.post("/api/desk/claude-usage", data=raw, headers=H)).status == 400
    assert (await client.post("/api/desk/claude-usage", data=b" " * 8193, headers=H)).status == 413


@pytest.mark.asyncio
async def test_gemini_is_optional_and_comes_back(client):
    unset = {**GEMINI, "left_usd": None, "credit_usd": None, "refresh_at": None, "blocked_at": 1797000000}
    for gemini in (GEMINI, None, unset):
        assert (await client.post("/api/desk/claude-usage", json={**USAGE, "gemini": gemini}, headers=H)).status == 200
        assert (await (await client.get("/api/desk/claude-usage", headers=H)).json())["usage"]["gemini"] == gemini


@pytest.mark.parametrize("gemini", [
    [], 5, {}, {**GEMINI, "extra": 1}, {k: v for k, v in GEMINI.items() if k != "blocked_at"},
    {**GEMINI, "requests_today": None}, {**GEMINI, "requests_today": 1000001}, {**GEMINI, "requests_today": True},
    {**GEMINI, "today_usd": -1}, {**GEMINI, "month_usd": None}, {**GEMINI, "month_usd": float("nan")},
    {**GEMINI, "left_usd": "9"}, {**GEMINI, "credit_usd": 100001}, {**GEMINI, "day_resets_at": "soon"},
    {**GEMINI, "refresh_at": 1e12}, {**GEMINI, "blocked_at": False},
])
def test_bad_gemini_is_refused(gemini):
    with pytest.raises(desk_api.BadUsage):
        desk_api.validate_usage({**USAGE, "gemini": gemini})


CHAT = {"checks_5h": 2, "checks_week": 9, "used_5h_pct": 35, "used_week_pct": 60, "set_at": 1798000000}


@pytest.mark.asyncio
async def test_gemini_chat_is_optional_and_comes_back(client):
    for chat in (CHAT, None, {**CHAT, "used_5h_pct": None, "used_week_pct": None, "set_at": None}):
        body = {**USAGE, "gemini": GEMINI, "gemini_chat": chat}
        assert (await client.post("/api/desk/claude-usage", json=body, headers=H)).status == 200
        assert (await (await client.get("/api/desk/claude-usage", headers=H)).json())["usage"]["gemini_chat"] == chat
    assert desk_api.validate_usage({**USAGE, "gemini_chat": CHAT})  # without the API numbers


@pytest.mark.parametrize("chat", [
    [], 5, {}, {**CHAT, "extra": 1}, {k: v for k, v in CHAT.items() if k != "set_at"},
    {**CHAT, "checks_5h": None}, {**CHAT, "checks_5h": -1}, {**CHAT, "checks_week": 1000001}, {**CHAT, "checks_week": True},
    {**CHAT, "used_5h_pct": 101}, {**CHAT, "used_5h_pct": 35.5}, {**CHAT, "used_week_pct": "60"},
    {**CHAT, "used_week_pct": False}, {**CHAT, "set_at": "now"}, {**CHAT, "set_at": 1e12},
])
def test_bad_gemini_chat_is_refused(chat):
    with pytest.raises(desk_api.BadUsage):
        desk_api.validate_usage({**USAGE, "gemini": GEMINI, "gemini_chat": chat})


AGY = {"used_5h_pct": 5, "used_week_pct": 1, "reset_5h_at": 1798556748, "reset_week_at": 1799143548, "at": 1798545948}


@pytest.mark.asyncio
async def test_antigravity_is_optional_and_comes_back(client):
    for agy in (AGY, None, dict.fromkeys(AGY), {**AGY, "forecast": None}, {**AGY, "forecast": ROLE["forecast"]}):
        assert (await client.post("/api/desk/claude-usage", json={**USAGE, "antigravity": agy}, headers=H)).status == 200
        assert (await (await client.get("/api/desk/claude-usage", headers=H)).json())["usage"]["antigravity"] == agy
    assert desk_api.validate_usage({**USAGE, "antigravity": AGY, "gemini": GEMINI, "gemini_chat": CHAT})


@pytest.mark.parametrize("agy", [
    [], 5, {}, {**AGY, "extra": 1}, {k: v for k, v in AGY.items() if k != "at"},
    {**AGY, "used_5h_pct": 101}, {**AGY, "used_5h_pct": 5.5}, {**AGY, "used_week_pct": -1}, {**AGY, "used_week_pct": True},
    {**AGY, "reset_5h_at": "soon"}, {**AGY, "reset_week_at": 1e12}, {**AGY, "at": False},
    {**AGY, "forecast": {}}, {**AGY, "forecast": {"runs_out_at": "soon", "lasts": False}},
    {**AGY, "forecast": {"runs_out_at": None, "lasts": 1}}, {**AGY, "forecast": {"runs_out_at": None, "lasts": True, "x": 1}},
])
def test_bad_antigravity_is_refused(agy):
    with pytest.raises(desk_api.BadUsage):
        desk_api.validate_usage({**USAGE, "antigravity": agy})


def test_a_signed_out_role_may_have_no_numbers():
    role = {"five_hour": None, "seven_day": None, "forecast": None, "signed_out": True}
    assert desk_api.validate_usage({"sent_at": 1, "roles": {"primary": role}, "mode": "solo"})
