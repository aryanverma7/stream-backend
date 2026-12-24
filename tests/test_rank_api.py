import asyncio
import re
from datetime import datetime, timedelta, timezone

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from aioresponses import aioresponses

from core.config import config
from core.server import build_app
from stream import valorant_rank

HISTORY = f"{valorant_rank.API_BASE}/v2/mmr-history/ap/pc/SecretName/tagx"
MATCH = f"{valorant_rank.API_BASE}/v4/match/ap/"
ANY_MATCH = re.compile(re.escape(MATCH))


def entry(match_id, change=20, hours_ago=1):
    date = (datetime.now(timezone.utc) - timedelta(hours=hours_ago)).isoformat().replace("+00:00", "Z")
    return {"match_id": match_id, "date": date, "tier": {"id": 18, "name": "Diamond 1"}, "rr": 84,
            "last_change": change}


def history(*entries):
    return {"status": 200, "data": {"history": list(entries)}}


def match(red, blue):
    return {"data": {
        "players": [{"name": "Other", "tag": "x", "team_id": "Blue"},
                    {"name": "secretNAME", "tag": "TAGX", "team_id": "Red"}],
        "teams": [{"team_id": "Red", "won": red}, {"team_id": "Blue", "won": blue}]}}


def public(*match_ids):
    return [valorant_rank._public_id(i) for i in match_ids]


def calls(mock, part):
    return sum(len(v) for (_, url), v in mock.requests.items() if part in str(url))


@pytest.fixture
def now(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(valorant_rank, "_clock", lambda: clock[0])
    return clock


@pytest.fixture
def upstream():
    with aioresponses(passthrough=["http://127.0.0.1"]) as mock:
        yield mock


@pytest_asyncio.fixture
async def client(monkeypatch, now):
    monkeypatch.setattr(config, "_data", {
        "henrik_api_key": "HDEV-secret", "riot_name": "SecretName", "riot_tag": "tagx"})
    monkeypatch.setattr(valorant_rank, "_lock", asyncio.Lock())
    valorant_rank.forget_overlay()
    async with TestClient(TestServer(build_app())) as c:
        yield c
    valorant_rank.forget_overlay()


async def ask(client, status=200):
    resp = await client.get("/api/rank")  # no session
    text = await resp.text()
    assert resp.status == status, text
    assert resp.headers["Access-Control-Allow-Origin"] == "*"
    assert resp.headers["Cache-Control"] == "no-store"
    for secret in ("hdev", "secretname", "tagx", "henrikdev"):
        assert secret not in text.lower()
    return await resp.json()


@pytest.mark.asyncio
async def test_win_loss_draw_and_one_lookup_per_match(client, upstream, now):
    rows = [entry("w", 20), entry("l", -15), entry("d", 0), entry("old", 9, hours_ago=30)]
    upstream.get(HISTORY, payload=history(*rows), repeat=True)
    upstream.get(MATCH + "w", payload=match(True, False), repeat=True)
    upstream.get(MATCH + "l", payload=match(False, True), repeat=True)
    upstream.get(MATCH + "d", payload=match(False, False), repeat=True)
    body = await ask(client)
    assert {k: body[k] for k in ("tier_id", "tier", "rr")} == {"tier_id": 18, "tier": "Diamond 1", "rr": 84}
    assert [(m["id"], m["result"], m["rr_change"]) for m in body["matches"]] == [
        (*public("w"), "win", 20), (*public("l"), "loss", -15), (*public("d"), "draw", 0)]
    assert body["matches"][0]["started_at"] == rows[0]["date"]
    now[0] += 61
    assert await ask(client) == body
    assert calls(upstream, "mmr-history") == 2
    assert calls(upstream, "/match/") == 3


@pytest.mark.asyncio
async def test_many_callers_share_one_refresh_per_minute(client, upstream, now):
    upstream.get(HISTORY, payload=history(entry("w")), repeat=True)
    upstream.get(ANY_MATCH, payload=match(True, False), repeat=True)
    await asyncio.gather(*(ask(client) for _ in range(5)))
    now[0] += 59
    await ask(client)
    assert calls(upstream, "mmr-history") == 1
    now[0] += 2
    await ask(client)
    assert calls(upstream, "mmr-history") == 2


@pytest.mark.asyncio
async def test_three_lookups_per_refresh_newest_first(client, upstream, now):
    upstream.get(HISTORY, payload=history(*(entry(f"m{i}") for i in range(12))), repeat=True)
    upstream.get(ANY_MATCH, payload=match(True, False), repeat=True)
    assert [m["id"] for m in (await ask(client))["matches"]] == public("m0", "m1", "m2")
    for _ in range(4):
        now[0] += 61
        body = await ask(client)
    assert [m["id"] for m in body["matches"]] == public(*(f"m{i}" for i in range(10)))


@pytest.mark.asyncio
async def test_an_unreadable_match_is_left_out_until_known(client, upstream, now):
    upstream.get(HISTORY, payload=history(entry("a"), entry("b")), repeat=True)
    upstream.get(MATCH + "a", status=500)
    upstream.get(MATCH + "b", payload={"data": {"players": [], "teams": []}})
    assert (await ask(client))["matches"] == []
    upstream.get(ANY_MATCH, payload=match(True, False), repeat=True)
    now[0] += 61
    assert [m["id"] for m in (await ask(client))["matches"]] == public("a", "b")


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [
    {"status": 401}, {"exception": OSError(HISTORY)}, {"exception": asyncio.TimeoutError()},
    {"payload": history()}, {"payload": {"data": None}}, {"body": "<html>"}])
async def test_a_failure_is_503_and_cached_for_20_seconds(client, upstream, now, bad):
    upstream.get(HISTORY, repeat=True, **bad)
    assert set(await ask(client, 503)) == {"error"}
    now[0] += 19
    await ask(client, 503)
    assert calls(upstream, "mmr-history") == 1
    now[0] += 2
    await ask(client, 503)
    assert calls(upstream, "mmr-history") == 2


@pytest.mark.asyncio
async def test_a_failure_serves_the_last_good_answer_for_ten_minutes(client, upstream, now):
    upstream.get(HISTORY, payload=history(entry("w", hours_ago=30)))
    upstream.get(HISTORY, status=500, repeat=True)
    good = await ask(client)
    now[0] += 599
    assert await ask(client) == good
    now[0] += 1
    await ask(client, 503)


@pytest.mark.asyncio
async def test_not_configured_is_503_without_a_call(client, upstream):
    config._data["henrik_api_key"] = ""
    await ask(client, 503)
    assert not upstream.requests


@pytest.mark.asyncio
async def test_the_real_match_id_never_leaves_and_the_opaque_one_is_stable(client, upstream):
    real = "5f3c1b7e-9a42-4d0e-8c11-2b6f0e7d9a35"
    upstream.get(HISTORY, payload=history(entry(real)), repeat=True)
    upstream.get(MATCH + real, payload=match(True, False), repeat=True)
    first = await ask(client)
    assert real not in str(first)
    assert re.fullmatch("[0-9a-f]{16}", first["matches"][0]["id"])
    valorant_rank.forget_overlay()  # as after a restart
    assert await ask(client) == first
    assert calls(upstream, "mmr-history") == 2


@pytest.mark.asyncio
async def test_another_riot_id_drops_the_old_answer_and_results(client, upstream):
    upstream.get(HISTORY, payload=history(entry("shared")))
    upstream.get(MATCH + "shared", payload=match(True, False))
    assert [m["result"] for m in (await ask(client))["matches"]] == ["win"]

    config._data["riot_name"] = "Other"
    config._data["riot_tag"] = "x"
    upstream.get(HISTORY.replace("SecretName/tagx", "Other/x"), payload=history(entry("shared", -20)))
    upstream.get(MATCH + "shared", payload=match(True, False))
    # Same minute, same match: asked again, and this player was on the losing team.
    assert [(m["result"], m["rr_change"]) for m in (await ask(client))["matches"]] == [("loss", -20)]
    assert calls(upstream, "/match/") == 2
