"""Kick: chat in, replies out, no points, greeter, viewers."""
import asyncio
import json
import sys
import types
from pathlib import Path
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from aioresponses import aioresponses

from core.config import config
from core.config_schema import FIELDS
from stream import greeter, kick_client, points, points_cloudbot, roulette, spotify, stream_stats
from stream import streamerbot_client, valorant_rank
from stream.streamerbot_client import parse_chat_message, streamerbot


def kick(text="hi", user="viewer"):
    return {"event": {"source": "Kick", "type": "ChatMessage"},
            "data": {"user": {"login": user, "name": user, "id": "7"}, "text": text}}


def parse(data, type_="ChatMessage"):
    return parse_chat_message({"event": {"source": "Kick", "type": type_}, "data": data})


# ---------- chat in ----------

@pytest.mark.parametrize("data", [
    {"user": {"login": "viewer", "id": "7"}, "text": "hi"},
    {"user": {"name": "viewer", "id": 7}, "message": "hi"},
    {"user": {"name": "viewer", "id": 7}, "message": {"message": "hi"}},
    {"message": {"username": "viewer", "userId": "7", "message": "hi"}},
    {"sender": {"username": "viewer", "user_id": 7}, "content": "hi"},
    {"sender": {"username": "viewer", "id": 7}, "text": "hi"},
])
def test_kick_payload_shapes(data):
    chat = parse(data)
    assert (chat["platform"], chat["username"], chat["display_name"], chat["text"], chat["user_id"]) == (
        "kick", "viewer", "viewer", "hi", "7")


@pytest.mark.parametrize("data", [None, [], "x", {}, {"user": "viewer", "text": 5}, {"sender": {"username": "v"}},
                                  {"text": "hi"}, {"user": {"login": "v"}, "parts": [1]}])
def test_unknown_kick_shape_is_none(data):
    assert parse(data) is None


def test_null_envelope_is_none():
    assert parse_chat_message({"event": None, "data": {}}) is None


def test_emote_tags_become_names_with_browser_offsets():
    chat = parse({"user": {"login": "v"}, "text": "😀 [emote:1:kekw][emote:22:pogU] gg"})
    assert chat["text"] == "😀 kekwpogU gg"
    assert chat["emotes"] == [
        {"name": "kekw", "url": "https://files.kick.com/emotes/1/fullsize", "start": 3, "end": 6},
        {"name": "pogU", "url": "https://files.kick.com/emotes/22/fullsize", "start": 7, "end": 10},
    ]
    utf16 = chat["text"].encode("utf-16-le")
    for e in chat["emotes"]:
        assert utf16[e["start"] * 2:(e["end"] + 1) * 2].decode("utf-16-le") == e["name"]


def test_emote_parts_are_read_when_the_text_has_no_tags():
    chat = parse({"user": {"login": "v"}, "text": "gg kekw", "parts": [
        {"type": "text", "text": "gg "}, {"type": "emote", "text": "kekw", "imageUrl": "https://x/k.png"}]})
    assert [(e["name"], e["url"]) for e in chat["emotes"]] == [("kekw", "https://x/k.png")]


def test_a_kick_emote_id_never_becomes_a_twitch_url():
    chat = parse({"user": {"login": "v"}, "text": "kekw", "emotes": [{"id": "1", "name": "kekw"}]})
    assert chat["emotes"] == []


def test_a_tag_in_twitch_chat_is_plain_text():
    event = kick("[emote:1:kekw]")
    event["event"]["source"] = "Twitch"
    assert parse_chat_message(event)["text"] == "[emote:1:kekw]"


@pytest.mark.asyncio
async def test_own_reply_echoed_on_kick_is_badged_and_not_dispatched():
    msgs = [types.SimpleNamespace(type=streamerbot_client.aiohttp.WSMsgType.TEXT, data=json.dumps(kick(t)))
            for t in ("@viewer Diamond 1", "hi")]

    class Ws:
        send_json = AsyncMock()

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def __aiter__(self):
            return self

        async def __anext__(self):
            if not msgs:
                raise StopAsyncIteration
            return msgs.pop(0)

    client = streamerbot_client.StreamerBotClient()
    client._session = types.SimpleNamespace(ws_connect=lambda *a, **kw: Ws())
    client._ws = Ws()
    assert await client.send_chat_message("@viewer Diamond 1", platform="kick")
    assert Ws.send_json.await_args.args[0]["platform"] == "kick"
    dispatched = []
    client._dispatch = dispatched.append
    with patch("stream.streamerbot_client.widget_hub") as hub:
        hub.broadcast = AsyncMock()
        await client._connect_and_listen()
        await asyncio.gather(*client._listener_tasks)
    sent = [c.args[0] for c in hub.broadcast.await_args_list]
    assert [(m["platform"], m["message"], m["bot"]) for m in sent] == [("kick", "@viewer Diamond 1", True)]
    assert [p["data"]["text"] for p in dispatched] == ["hi"]


def test_kick_message_limit():
    assert streamerbot_client.message_limit("kick") == 500


# ---------- replies and points ----------

@pytest.fixture
def send(monkeypatch):
    mock = AsyncMock(return_value=True)
    monkeypatch.setattr(streamerbot, "send_chat_message", mock)
    return mock


@pytest.fixture
def spend(monkeypatch):
    mock = AsyncMock(return_value=(True, None))
    for module in (roulette, spotify, points_cloudbot):
        monkeypatch.setattr(module, "try_spend", mock)
    return mock


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    monkeypatch.setattr(config, "_data", {"spotify_refresh_token": "r", "spotify_client_id": "i",
                                          "spotify_client_secret": "s", "spotify_request_cost": 100})
    monkeypatch.setattr(roulette, "_state", roulette.RouletteState())
    greeter.reset()
    yield
    greeter.reset()


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("text,command", [("!song some track", "song"), ("!sr", "song"), ("!roulette", "roulette"),
                                          ("!vandal", "vandal"), ("!points", "points")])
async def test_points_commands_on_kick_answer_once_and_never_charge(send, spend, text, command, active):
    roulette._state.is_active = active
    for handler in (roulette.handle_chat_command, spotify.handle_chat_command, valorant_rank.handle_chat_command):
        await handler(kick(text))
    send.assert_awaited_once_with(f"@viewer Points live on Twitch & YouTube - use !{command} there", platform="kick")
    spend.assert_not_awaited()


@pytest.mark.asyncio
async def test_points_functions_refuse_kick(spend, send):
    for call in (points.try_spend, points.grant_points, points.subtract_points):
        with pytest.raises(points.NoWallet):
            await call("viewer", 100, platform="Kick")
    with pytest.raises(points.NoWallet):
        await points.get_user_points("viewer", platform="kick")
    spend.assert_not_awaited()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_points_command_elsewhere_is_left_to_cloudbot(send):
    event = kick("!points")
    event["event"]["source"] = "Twitch"
    await roulette.handle_chat_command(event)
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_free_commands_answer_on_kick(send, monkeypatch):
    monkeypatch.setattr(valorant_rank, "current_rank", AsyncMock(return_value={}))
    monkeypatch.setattr(valorant_rank, "describe", lambda rank: "Diamond 1")
    monkeypatch.setattr(spotify, "queue", AsyncMock(return_value=[]))
    await valorant_rank.handle_chat_command(kick("!rank"))
    await spotify.handle_chat_command(kick("!songqueue"))
    await roulette.handle_chat_command(kick("!help"))
    assert [c.kwargs["platform"] for c in send.await_args_list] == ["kick"] * 3
    assert "Diamond 1" in send.await_args_list[0].args[0]


# ---------- greeter ----------

@pytest.mark.asyncio
async def test_greeter_greets_a_new_kick_chatter_once(send, monkeypatch, tmp_path):
    monkeypatch.setattr(config, "_data", {"greeter_enabled": True, "discord_invite_url": "https://discord.gg/x",
                                          "greeter_cooldown_seconds": 0,
                                          "greeter_seen_file": str(tmp_path / "seen.json")})
    greeter.remember("twitch", "viewer")  # the same name elsewhere is someone else
    await greeter.handle_chat_command(kick())
    await greeter.handle_chat_command(kick())
    send.assert_awaited_once()
    assert send.await_args.kwargs["platform"] == "kick"
    assert greeter.has_seen("kick", "viewer")


# ---------- viewers ----------

CHANNEL_URL = kick_client.CHANNELS_URL + "?slug=dualbladex"


@pytest.fixture
def kick_api(monkeypatch):
    monkeypatch.setattr(config, "_data", {"kick_channel": "DualBladeX", "kick_client_id": "kid",
                                          "kick_client_secret": "ksecret"})
    monkeypatch.setattr(kick_client, "_token", None)
    monkeypatch.setattr(kick_client, "_token_expiry", 0)
    monkeypatch.setattr(kick_client, "_failing", False)
    with aioresponses() as m:
        yield m


def live(n, is_live=True):
    return {"data": [{"stream": {"is_live": is_live, "viewer_count": n}}]}


@pytest.mark.asyncio
async def test_viewers_and_token_cache(kick_api):
    kick_api.post(kick_client.TOKEN_URL, payload={"access_token": "t", "expires_in": 3600})  # once only
    kick_api.get(CHANNEL_URL, payload=live(12))
    kick_api.get(CHANNEL_URL, payload=live(5, is_live=False))
    assert await kick_client.live_viewers() == 12
    assert await kick_client.live_viewers() == 0
    calls = {k[0]: v for k, v in kick_api.requests.items()}
    assert len(calls["POST"]) == 1
    assert calls["POST"][0].kwargs["data"]["grant_type"] == "client_credentials"
    assert calls["GET"][0].kwargs["headers"]["Authorization"] == "Bearer t"


@pytest.mark.asyncio
async def test_an_expired_token_is_fetched_again(kick_api):
    for _ in range(2):
        kick_api.post(kick_client.TOKEN_URL, payload={"access_token": "t", "expires_in": 30})
        kick_api.get(CHANNEL_URL, payload=live(1))
        assert await kick_client.live_viewers() == 1
    assert sum(len(v) for k, v in kick_api.requests.items() if k[0] == "POST") == 2


@pytest.mark.asyncio
async def test_failures_are_null_and_logged_once_per_outage(kick_api, monkeypatch):
    warnings = []
    monkeypatch.setattr(kick_client.log, "warning", warnings.append)
    kick_api.post(kick_client.TOKEN_URL, status=500)
    assert await kick_client.live_viewers() is None
    kick_api.post(kick_client.TOKEN_URL, payload={"access_token": "t", "expires_in": 3600})
    kick_api.get(CHANNEL_URL, status=401)
    assert await kick_client.live_viewers() is None
    assert kick_client._token is None
    kick_api.post(kick_client.TOKEN_URL, payload={"access_token": "t", "expires_in": 3600})
    for payload in ({"data": []}, {"data": "junk"}, []):
        kick_api.get(CHANNEL_URL, payload=payload)
        assert await kick_client.live_viewers() is None
    assert len(warnings) == 1
    kick_api.get(CHANNEL_URL, payload=live(3))
    assert await kick_client.live_viewers() == 3
    kick_api.get(CHANNEL_URL, status=503)
    assert await kick_client.live_viewers() is None
    assert len(warnings) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["kick_channel", "kick_client_id", "kick_client_secret"])
async def test_missing_config_is_null_without_a_request(kick_api, missing):
    config._data[missing] = ""
    assert await kick_client.live_viewers() is None
    assert not kick_api.requests


@pytest.mark.asyncio
async def test_stats_payload_carries_kick_viewers(monkeypatch):
    monkeypatch.setattr(kick_client, "live_viewers", AsyncMock(return_value=9))
    assert (await stream_stats.snapshot())["kick_viewers"] == 9


FOLLOWERS = "https://kick.com/api/v2/channels/dualbladex"


@pytest.fixture
def fresh_followers(monkeypatch):
    monkeypatch.setattr(kick_client, "_followers", (0.0, None))
    monkeypatch.setattr(kick_client, "_followers_failing", False)


@pytest.mark.asyncio
async def test_followers_are_read_and_asked_at_most_every_10_minutes(fresh_followers, monkeypatch):
    monkeypatch.setattr(config, "_data", {"kick_channel": "DualBladeX"})
    with aioresponses() as m:
        m.get(FOLLOWERS, payload={"followers_count": 1234, "slug": "dualbladex"})
        assert await kick_client.follower_count(now=100.0) == 1234
        assert await kick_client.follower_count(now=100.0 + kick_client.FOLLOWERS_EVERY_SECONDS - 1) == 1234
        assert sum(len(v) for v in m.requests.values()) == 1


@pytest.mark.parametrize("body,count", [
    ({"followersCount": 321, "followers_count": None}, 321),
    ({"followers_count": "45"}, 45),
    ({"followersCount": "1200"}, 1200),
])
def test_the_follower_count_is_read_from_either_field(body, count):
    assert kick_client._followers_from(body) == count


def test_a_null_follower_count_is_an_error_not_zero():
    with pytest.raises(kick_client.KickError):
        kick_client._followers_from({"followers_count": None})


@pytest.mark.asyncio
async def test_a_refused_follower_read_keeps_the_last_count_and_logs_once(fresh_followers, monkeypatch):
    monkeypatch.setattr(config, "_data", {"kick_channel": "dualbladex"})
    warnings = []
    monkeypatch.setattr(kick_client.log, "warning", warnings.append)
    with aioresponses() as m:
        m.get(FOLLOWERS, payload={"followers_count": 50})
        m.get(FOLLOWERS, status=403)
        m.get(FOLLOWERS, body="<html>just a moment</html>")
        assert await kick_client.follower_count(now=100.0) == 50
        assert await kick_client.follower_count(now=800.0) == 50
        assert await kick_client.follower_count(now=1500.0) == 50
    assert len(warnings) == 1


@pytest.mark.asyncio
async def test_no_channel_means_no_follower_request(fresh_followers, monkeypatch):
    monkeypatch.setattr(config, "_data", {"kick_channel": ""})
    with aioresponses() as m:
        assert await kick_client.follower_count() is None
        assert not m.requests


@pytest.mark.asyncio
async def test_stats_payload_carries_kick_followers(monkeypatch):
    monkeypatch.setattr(kick_client, "live_viewers", AsyncMock(return_value=9))
    monkeypatch.setattr(kick_client, "follower_count", AsyncMock(return_value=77))
    snap = await stream_stats.snapshot()
    assert snap["kick"] == {"viewers": 9, "followers": 77} and snap["kick_viewers"] == 9


def test_the_kick_secret_is_masked():
    assert FIELDS["kick_client_secret"]["type"] == "secret"
