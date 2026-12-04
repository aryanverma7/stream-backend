from unittest.mock import MagicMock

import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from core.config import config
from stream import minigames_api

KEY = "a-long-desk-key-123"


@pytest_asyncio.fixture
async def client(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(config, "_data", {"desk_control_key": KEY})
    monkeypatch.setattr(minigames_api, "_clock", lambda: now[0])
    monkeypatch.setattr(minigames_api, "_wrong_keys", {})

    async def ok(request):
        return web.json_response({"ok": True})

    app = web.Application()
    app.router.add_get("/api/desk/x", minigames_api._desk(ok))
    async with TestClient(TestServer(app)) as c:
        c.now = now
        yield c


def get(c, key, ip="1.1.1.1"):
    return c.get("/api/desk/x", headers={"X-Desk-Key": key, "CF-Connecting-IP": ip})


@pytest.mark.asyncio
async def test_ten_wrong_keys_lock_out_the_address_even_with_the_right_key(client):
    for i in range(10):
        assert (await get(client, f"wrong{i}")).status == 403
    r = await get(client, KEY)
    assert r.status == 429 and await r.json() == {"ok": False, "reason": "too many wrong keys, wait"}
    assert (await get(client, KEY, ip="2.2.2.2")).status == 200  # another address is untouched


@pytest.mark.asyncio
async def test_lockout_ends_with_the_window(client):
    for i in range(10):
        await get(client, f"wrong{i}")
    client.now[0] += 599
    assert (await get(client, KEY)).status == 429
    client.now[0] += 2
    assert (await get(client, KEY)).status == 200


@pytest.mark.asyncio
async def test_right_key_does_not_reset_another_address(client):
    for i in range(9):
        await get(client, f"wrong{i}")
    assert (await get(client, KEY, ip="2.2.2.2")).status == 200
    await get(client, "wrong-tenth")
    assert (await get(client, KEY)).status == 429


@pytest.mark.asyncio
async def test_a_stale_key_polled_50_times_never_locks_out(client):
    for _ in range(50):
        assert (await get(client, "the-old-desk-key-1")).status == 403
        client.now[0] += 2
    assert (await get(client, KEY)).status == 200
    assert all(len(k) == 64 and "old" not in k for k in minigames_api._wrong_keys["1.1.1.1"])  # sha256, never the key


@pytest.mark.asyncio
async def test_missing_key_is_not_a_guess(client):
    for _ in range(20):
        assert (await client.get("/api/desk/x", headers={"CF-Connecting-IP": "1.1.1.1"})).status == 403
    assert (await get(client, KEY)).status == 200


async def direct(key, fake_ip, remote="192.168.1.50"):
    """A request straight to port 8765 from `remote`, not through cloudflared."""
    transport = MagicMock()
    transport.get_extra_info.side_effect = lambda name, default=None: (remote, 5000) if name == "peername" else default
    request = make_mocked_request("GET", "/api/desk/x", transport=transport,
                                  headers={"X-Desk-Key": key, "CF-Connecting-IP": fake_ip})
    return await minigames_api._desk(lambda r: _ok())(request)


async def _ok():
    return web.json_response({"ok": True})


@pytest.mark.asyncio
async def test_direct_request_cannot_dodge_the_limit_with_a_fake_header(client):
    for i in range(10):
        assert (await direct(f"wrong{i}", f"9.9.9.{i}")).status == 403
    assert (await direct(KEY, "9.9.9.99")).status == 429


@pytest.mark.asyncio
async def test_direct_request_cannot_lock_out_another_address(client):
    for i in range(10):
        await direct(f"wrong{i}", "1.1.1.1")
    assert (await get(client, KEY, ip="1.1.1.1")).status == 200  # the iPad, through the tunnel
    assert (await direct(KEY, "x", remote="192.168.1.60")).status == 200


def test_table_is_bounded(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(minigames_api, "_clock", lambda: now[0])
    monkeypatch.setattr(minigames_api, "_wrong_keys", {})
    for i in range(1500):
        minigames_api._note_wrong_key(f"a{i}", "k")
    assert len(minigames_api._wrong_keys) <= minigames_api.MAX_TRACKED_ADDRESSES
    now[0] = 601
    minigames_api._note_wrong_key("fresh", "k")
    assert list(minigames_api._wrong_keys) == ["fresh"]
