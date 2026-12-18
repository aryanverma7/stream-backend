import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from aiohttp.test_utils import TestClient, TestServer

from core.config import config
from core.server import build_app
from stream import commands, roulette, streamerbot_client

EVERYTHING = {
    "spotify_refresh_token": "t", "spotify_song_requests_enabled": True,
    "henrik_api_key": "k", "riot_name": "n", "riot_tag": "t",
    "bets_enabled": True, "dares_enabled": True, "current_game": "valorant",
}


@pytest.fixture(autouse=True)
def _reset(monkeypatch):
    monkeypatch.setattr(config, "_data", dict(EVERYTHING))
    commands._cache[:] = [None, 0.0]
    yield
    commands._cache[:] = [None, 0.0]


def names(**kw):
    return [c["cmd"] for c in commands.available(**kw)]


def test_lists_only_what_works_now(monkeypatch):
    assert names() == ["song", "queue", "rank", "bet", "dare", "roulette", "points"]
    monkeypatch.setattr(config, "_data", {"bets_enabled": False, "dares_enabled": False, "current_game": "gta6"})
    assert names() == ["points"]


def test_roulette_only_while_valorant():
    assert "roulette" in names(game="valorant")
    assert "roulette" not in names(game="deadlock")


def test_points_only_where_there_is_a_wallet():
    assert "points" in names(platform="twitch")
    assert "points" not in names(platform="kick")  # no Cloudbot account for Kick listed


def test_bare_help_is_names_only_and_fits_one_youtube_message():
    reply = commands.help_reply("!help")
    assert reply == ("Commands: !song !queue !rank !bet !dare !roulette !points · !help <command> for details")
    assert len(reply) <= 200
    assert len(streamerbot_client.split_message(reply, 200)) == 1


@pytest.mark.parametrize("text", ["!help song", "!help !song", "!help SR", "!commands songrequest"])
def test_help_on_a_command_accepts_the_bang_and_aliases(text):
    assert commands.help_reply(text).startswith("Help: !song <name or link>")


def test_help_roulette_adds_the_weapon_spelling():
    reply = commands.help_reply("!help roulette")
    for weapon in roulette.WEAPONS:
        assert weapon in reply


def test_unknown_or_unavailable_command():
    assert commands.help_reply("!help nope") == "No command !nope; try !help"
    config._data["current_game"] = "gta6"
    assert commands.help_reply("!help roulette") == "No command !roulette; try !help"


@pytest.mark.asyncio
async def test_api_commands_is_public_and_cached(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(commands, "_clock", lambda: now[0])
    client = TestClient(TestServer(build_app()))
    await client.start_server()
    try:
        resp = await client.get("/api/commands")  # no session
        assert resp.status == 200
        assert resp.headers["Access-Control-Allow-Origin"] == "*"  # OBS screens load as local files
        body = await resp.json()
        assert body["game"] == "valorant"
        assert [c["cmd"] for c in body["commands"]][-2:] == ["roulette", "points"]
        assert set(body["commands"][0]) == {"cmd", "aliases", "what"}

        config._data["current_game"] = "gta6"
        now[0] += 10
        assert (await (await client.get("/api/commands")).json())["game"] == "valorant"  # cached
        now[0] += 25
        assert (await (await client.get("/api/commands")).json())["game"] == "gta6"
    finally:
        await client.close()
