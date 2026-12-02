import asyncio

import pytest
from aiohttp import WSServerHandshakeError, web
from aiohttp.test_utils import TestClient, TestServer

from stream import widget_hub as wh


class FakeWS:
    def __init__(self, behaviour=None):
        self.sent, self.behaviour, self.closed = [], behaviour, False

    async def send_json(self, m):
        if self.behaviour == "raise":
            raise RuntimeError("closing transport")
        if self.behaviour == "hang":
            await asyncio.sleep(60)
        self.sent.append(m)

    async def close(self):
        self.closed = True


@pytest.mark.asyncio
async def test_a_failing_or_stalled_client_is_dropped_and_the_rest_still_get_it(monkeypatch):
    monkeypatch.setattr(wh, "SEND_TIMEOUT_SECONDS", 0.05)
    hub = wh.WidgetHub()
    good, bad, slow, other = FakeWS(), FakeWS("raise"), FakeWS("hang"), FakeWS()
    hub._clients = {"g": (good, "roulette"), "b": (bad, "roulette"), "s": (slow, "roulette"), "o": (other, "chat")}
    await hub.broadcast({"x": 1}, tag="roulette")
    assert good.sent == [{"x": 1}] and other.sent == []
    assert set(hub._clients) == {"g", "o"}


@pytest.mark.asyncio
async def test_a_client_leaving_mid_broadcast_does_not_break_it():
    hub = wh.WidgetHub()

    class Leaver(FakeWS):
        async def send_json(self, m):
            hub._clients.pop("l", None)  # what handle_connection's finally does
            await asyncio.sleep(0)

    keep = FakeWS()
    hub._clients = {"l": (Leaver(), "t"), "k": (keep, "t")}
    await hub.broadcast({"y": 2})
    assert keep.sent == [{"y": 2}]


@pytest.mark.asyncio
async def test_the_close_task_is_held_until_it_finishes():
    hub = wh.WidgetHub()
    bad = FakeWS("raise")
    hub._clients = {"b": (bad, "t")}
    await hub.broadcast({"z": 3})
    assert len(wh._closing) == 1  # referenced, so it cannot be collected mid-close
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    assert bad.closed and wh._closing == set()


async def hub_client():
    hub = wh.WidgetHub()
    app = web.Application()
    app.router.add_get("/ws", hub.handle_connection)
    client = TestClient(TestServer(app))
    await client.start_server()
    return hub, client


async def refused(client, url="/ws?widget=chat", ip="1.1.1.1"):
    try:
        ws = await client.ws_connect(url, headers={"CF-Connecting-IP": ip})
    except WSServerHandshakeError as e:
        return e.status == 503
    await ws.close()
    return False


@pytest.mark.asyncio
async def test_sockets_are_capped_per_client_and_in_total_and_freed_on_close(monkeypatch):
    monkeypatch.setattr(wh, "MAX_WIDGET_SOCKETS", 3, raising=False)
    monkeypatch.setattr(wh, "MAX_SOCKETS_PER_CLIENT", 2, raising=False)
    hub, client = await hub_client()
    mine = [await client.ws_connect("/ws?widget=chat", headers={"CF-Connecting-IP": "1.1.1.1"}) for _ in range(2)]
    assert await refused(client)                       # this address is full
    other = await client.ws_connect("/ws?widget=chat", headers={"CF-Connecting-IP": "2.2.2.2"})
    assert await refused(client, ip="3.3.3.3")         # everything is full
    for ws in (*mine, other):
        await ws.close()
    for _ in range(100):
        if not hub._sockets:
            break
        await asyncio.sleep(0.01)
    assert not hub._sockets
    assert not await refused(client)
    await client.close()


@pytest.mark.asyncio
async def test_unknown_tags_are_refused_and_served_ones_are_not():
    _, client = await hub_client()
    assert await refused(client, "/ws")
    assert await refused(client, "/ws?widget=junk")
    for tag in ("roulette", "badge", "spotify", "chat", "break", "title", "stats", "pcstats"):
        assert not await refused(client, f"/ws?widget={tag}", ip=tag), tag
    await client.close()


@pytest.mark.asyncio
async def test_an_oversized_message_closes_the_socket():
    _, client = await hub_client()
    ws = await client.ws_connect("/ws?widget=chat")
    await ws.send_str("x" * 5000)
    msg = await asyncio.wait_for(ws.receive(), 5)
    assert msg.data == 1009
    await client.close()


def test_one_obs_with_both_themes_fits_under_the_per_client_cap():
    # ~15 backend-fed overlays in one OBS (Persona + GTA), the desk panel's 2 sockets, and reconnect overlap
    assert wh.MAX_SOCKETS_PER_CLIENT >= 40 and wh.MAX_WIDGET_SOCKETS >= 2 * wh.MAX_SOCKETS_PER_CLIENT
