from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from core import auth, db
from core.config import config
from stream import bets, dares, minigames_api, minigames_common

KEY = "a-long-desk-key-123"


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "t.db")
    bets._state = bets.BetState()
    dares._state = dares.DareState()
    monkeypatch.setattr(config, "_data", {"desk_control_key": KEY})
    monkeypatch.setattr(bets.widget_hub, "broadcast", AsyncMock())
    monkeypatch.setattr(minigames_common, "announce", AsyncMock())
    monkeypatch.setattr(minigames_common, "reply_in_chat", AsyncMock())
    monkeypatch.setattr(minigames_common, "grant_points", AsyncMock())
    app = web.Application()
    minigames_api.register_routes(app)
    async with TestClient(TestServer(app)) as c:
        yield c
    bets._clear()


@pytest.mark.asyncio
async def test_desk_needs_the_key(client):
    assert (await client.get("/api/desk/minigames")).status == 403
    assert (await client.get("/api/desk/minigames", headers={"X-Desk-Key": "wrong"})).status == 403
    r = await client.get("/api/desk/minigames", headers={"X-Desk-Key": KEY})
    assert r.status == 200 and "deaths" in (await r.json())["bets"]["presets"]


@pytest.mark.asyncio
async def test_short_key_is_never_accepted(client):
    config._data["desk_control_key"] = "short"
    assert (await client.get("/api/desk/minigames", headers={"X-Desk-Key": "short"})).status == 403


@pytest.mark.asyncio
async def test_desk_runs_a_counted_bet(client):
    h = {"X-Desk-Key": KEY}
    r = await client.post("/api/desk/bets/open", json={"preset": "deaths"}, headers=h)
    assert r.status == 200 and bets._state.counter["line"] == 2.5
    assert (await client.post("/api/desk/bets/counter", json={"delta": 1}, headers=h)).status == 200
    assert bets._state.counter["value"] == 1
    assert (await client.post("/api/desk/bets/counter", json={"delta": 5}, headers=h)).status == 400
    assert (await client.post("/api/desk/bets/finish", headers=h)).status == 200
    assert bets._state.last_result["winner"] == "under"


@pytest.mark.asyncio
async def test_custom_bet_from_dashboard(client):
    r = await client.post("/api/bets/open", json={"question": "Top 3?", "options": ["yes", "no"]})
    assert r.status == 200 and bets._state.options == ["yes", "no"]
    assert (await client.post("/api/bets/open", json={"preset": "win"})).status == 409


def test_desk_api_skips_the_login_but_admin_api_does_not():
    assert any(auth.path_matches("/api/desk/bets/open", p) for p in auth.OPEN_PATHS if p != "/")
    assert not any(auth.path_matches("/api/bets/open", p) for p in auth.OPEN_PATHS if p != "/")


@pytest.mark.asyncio
async def test_custom_bet_without_options_is_not_read_as_a_preset(client):
    r = await client.post("/api/bets/open", json={"question": "win", "options": []})
    assert r.status == 400 and bets._state.phase is None
    r = await client.post("/api/bets/open", json={"question": "Top 3 | top 5?", "options": ["yes", "no"]})
    assert r.status == 400 and bets._state.phase is None


@pytest.mark.asyncio
async def test_current_game_switch(client, monkeypatch):
    monkeypatch.setattr(config, "save", lambda: None)
    assert await (await client.get("/api/game")).json() == {"game": "valorant"}
    assert (await client.post("/api/game", json={"game": "gta6"})).status == 200
    assert config.get("current_game") == "gta6"
    assert (await (await client.get("/api/minigames")).json())["game"] == "gta6"
    for bad in ({"game": "fortnite"}, {"game": None}, {}):
        assert (await client.post("/api/game", json=bad)).status == 400
    assert await (await client.get("/api/game")).json() == {"game": "gta6"}
    assert not any(auth.path_matches("/api/game", p) for p in auth.OPEN_PATHS if p != "/")


@pytest.mark.asyncio
async def test_desk_game_switch_needs_the_key(client, monkeypatch):
    monkeypatch.setattr(config, "save", lambda: None)
    h = {"X-Desk-Key": KEY}
    assert (await client.get("/api/desk/game")).status == 403
    assert (await client.post("/api/desk/game", json={"game": "deadlock"})).status == 403
    assert config.get("current_game") is None
    assert (await client.post("/api/desk/game", json={"game": "nope"}, headers=h)).status == 400
    r = await client.post("/api/desk/game", json={"game": "deadlock"}, headers=h)
    assert r.status == 200 and await r.json() == {"game": "deadlock"}
    assert await (await client.get("/api/desk/game", headers=h)).json() == {"game": "deadlock"}
    assert (await (await client.get("/api/desk/minigames", headers=h)).json())["game"] == "deadlock"


@pytest.mark.asyncio
async def test_heartbeat_tells_the_agent_the_game(monkeypatch):
    import json

    from aiohttp.test_utils import make_mocked_request

    from stream import credit_ocr

    monkeypatch.setattr(config, "_data", {"ocr_agent_secret": "s" * 16, "current_game": "deadlock"})
    request = make_mocked_request("POST", "/api/ocr/heartbeat", headers={"X-Agent-Secret": "s" * 16})
    assert json.loads((await credit_ocr.handle_heartbeat(request)).body)["game"] == "deadlock"
