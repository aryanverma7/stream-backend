import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from core import auth, db, server
from core.config import config
from prep import prep_api


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "prep.db")
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    (out / "index.html").write_text("<p>hi</p>")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "editor_github_username": "cutguy",
                                          "site_out_dir": str(out), "flats_open_login": True})


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def H(user):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, auth.role_for_username(user))}"}


@pytest.mark.asyncio
async def test_empty_then_round_trip_then_stale_rev(client):
    h = H("aryan")
    r = await client.get("/api/prep", headers=h)
    assert r.status == 200 and await r.json() == {"rev": 0, "data": {}, "canEdit": True}
    r = await client.put("/api/prep", json={"rev": 0, "data": {"done": [1, 2]}}, headers=h)
    assert r.status == 200 and await r.json() == {"rev": 1}
    assert await (await client.get("/api/prep", headers=h)).json() == {"rev": 1, "data": {"done": [1, 2]}, "canEdit": True}
    r = await client.put("/api/prep", json={"rev": 0, "data": {"other": True}}, headers=h)
    assert r.status == 409
    body = await r.json()
    assert body["rev"] == 1 and body["data"] == {"done": [1, 2]} and body["error"]
    r = await client.put("/api/prep", json={"rev": 1, "data": {"x": 1}}, headers=h)
    assert await r.json() == {"rev": 2}


@pytest.mark.asyncio
async def test_bad_shape_and_size_are_400(client):
    h = H("aryan")
    for body in ([1], {"rev": 0, "data": [1]}, {"rev": "0", "data": {}}, {"data": {}}, {"rev": True, "data": {}}):
        assert (await client.put("/api/prep", json=body, headers=h)).status == 400
    big = {"s": "x" * prep_api.MAX_BYTES}
    assert (await client.put("/api/prep", json={"rev": 0, "data": big}, headers=h)).status == 400
    assert (await client.put("/api/prep", data="not json", headers=h)).status == 400
    assert (await (await client.get("/api/prep", headers=h)).json())["rev"] == 0


@pytest.mark.asyncio
async def test_anyone_reads_only_the_admin_writes(client):
    assert await (await client.put("/api/prep", json={"rev": 0, "data": {"done": [1]}}, headers=H("aryan"))).json() == {"rev": 1}
    for h in ({}, H("cutguy"), H("stranger")):
        r = await client.get("/api/prep", headers=h)
        assert r.status == 200 and await r.json() == {"rev": 1, "data": {"done": [1]}, "canEdit": False}
    assert (await (await client.get("/api/prep", headers=H("aryan"))).json())["canEdit"] is True
    for user in ("cutguy", "stranger"):
        assert (await client.put("/api/prep", json={"rev": 1, "data": {}}, headers=H(user))).status == 403
    assert (await client.put("/api/prep", json={"rev": 1, "data": {}})).status == 401
    assert (await client.get("/prep")).status != 401  # the page itself needs no sign-in
