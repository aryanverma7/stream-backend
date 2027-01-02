"""The nightly numbers of every posted reel. Temporary, like reel_review/nightly.py: docs/REELS.md says how to remove both."""
import pytest

from reel_review import nightly, post_stats, posting
from tests.test_posting import AGENT, H, at
from tests.test_posting_platforms import HOUR, LIVE, client, dms, net, posted  # noqa: F401  (client, net: fixtures)

ASK = nightly._ASK  # the `net` fixture switches it off


@pytest.fixture(autouse=True)
def nights(net, monkeypatch):  # noqa: F811
    monkeypatch.setattr(post_stats, "AGES", ())
    monkeypatch.setattr(nightly, "_ASK", ASK)
    nightly._asked.clear()


def kept(platform):
    return {n["day"]: n for n in posting.posts(snapshots=True)[0]["platforms"][platform]["nightly"]}


def insights(net):  # noqa: F811
    return len([c for c in net.calls if c[1].endswith("/insights")])


@pytest.mark.asyncio
async def test_every_night_once_for_a_new_and_an_old_post(net):  # noqa: F811
    posted(youtube="vid12345678", instagram="m1")
    c = posting._c()
    c.execute("INSERT INTO reel_posts VALUES (99,'old','Old','Game',1)")
    for platform, remote in (("youtube", "old12345678"), ("instagram", "m1")):
        c.execute("INSERT INTO reel_post_platforms (post_id, platform, state, version, title, text, hashtags, ai_made, cover_s, "
                  "cover_x, cover_by, cover_id, next_at, started_at, updated_at, remote_id, posted_at) "
                  "VALUES (99,?,'done',1,'','','[]',0,0,0,'','',0,0,0,?,?)", (platform, remote, at("10:00") - 60 * 86400))
    net.stats, t = {"viewCount": "1213", "commentCount": "0"}, at("23:00")  # the likes are hidden
    await post_stats.work(t - 60)
    assert net.calls == []
    for later in (0, 30, HOUR, 5 * HOUR):  # over midnight: still the same night
        await post_stats.work(t + later)
    assert net.asked == [["old12345678", "vid12345678"]] and insights(net) == 2 * 3
    for p in posting.posts(snapshots=True):
        yt, ig = (p["platforms"][x]["nightly"] for x in ("youtube", "instagram"))
        assert yt == [{"day": "2026-12-30", "taken_at": t, "values": {"views": 1213, "likes": None, "comments": 0}}]
        assert ig[0]["values"]["views"] == 0 and ig[0]["values"]["follows"] is None and len(ig[0]["values"]) == 12
        assert p["platforms"]["youtube"]["snapshots"] == []
    await post_stats.work(t + 24 * HOUR)
    assert list(kept("youtube")) == list(kept("instagram")) == ["2026-12-30", "2026-12-31"]


@pytest.mark.asyncio
@pytest.mark.parametrize("h, days", ((22.99, []), (23, ["2026-12-30"]), (24, ["2026-12-30"]), (28.99, ["2026-12-30"]), (29, [])))
async def test_the_hub_was_off_at_eleven(net, h, days):  # noqa: F811
    posted(youtube="vid12345678", instagram="m1")
    net.stats = LIVE
    await post_stats.work(at("00:00") + h * HOUR)
    assert list(kept("youtube")) == list(kept("instagram")) == days


@pytest.mark.asyncio
async def test_a_post_after_midnight_begins_the_next_evening(net):  # noqa: F811
    posted(youtube="vid12345678", instagram="m1")
    posting._c().execute("UPDATE reel_post_platforms SET posted_at=?", (at("00:10", 31),))
    await post_stats.work(at("01:00", 31))
    assert net.calls == []


@pytest.mark.asyncio
async def test_no_answer_stays_missing_and_is_asked_every_hour_until_five(net):  # noqa: F811
    posted(youtube="vid12345678", instagram="m1")
    net.say, t = {"/insights": [(503, {})] * 9999}, at("23:00")  # and YouTube does not know the video
    for m in range(0, 23 * 60, 10):
        await post_stats.work(t + m * 60)
    assert kept("youtube") == kept("instagram") == {}
    assert len(net.asked) == 6 and insights(net) == 6 * 3


@pytest.mark.asyncio
async def test_part_of_an_answer_is_kept_and_only_the_rest_asked_again(net):  # noqa: F811
    posted(youtube="vid12345678", instagram="m1")
    net.stats, net.gone, t = LIVE, {"vid12345678"}, at("23:00")
    net.say = {"/insights": [(200, {"data": [{"name": "views", "values": [{"value": 5}]}]}), (429, {}), None]}
    await post_stats.work(t)
    assert kept("youtube") == {} and kept("instagram")["2026-12-30"]["values"] == {"views": 5, "follows": None}
    net.gone = set()
    await post_stats.work(t + HOUR)
    assert kept("youtube")["2026-12-30"]["taken_at"] == t + HOUR
    v = kept("instagram")["2026-12-30"]["values"]
    assert len(v) == 12 and v["views"] == 5 and v["reach"] == 0 and v["reposts"] is None
    calls = len(net.calls)
    await post_stats.work(t + 2 * HOUR)
    assert len(net.calls) == calls


@pytest.mark.asyncio
async def test_refusal_and_lost_login(net):  # noqa: F811
    posted(youtube="vid12345678", instagram="m1")
    net.stats, t = LIVE, at("23:00")
    net.say = {"/token": [(400, {})], "/insights": [(400, {"error": {"code": 100, "message": "gone"}})] * 9999}
    await post_stats.work(t)
    assert kept("youtube") == {} and "posting_login:youtube:" in str(dms())
    assert set(kept("instagram")["2026-12-30"]["values"].values()) == {None}  # settled, as in the snapshots
    calls = insights(net)
    await post_stats.work(t + HOUR)
    assert kept("youtube")["2026-12-30"]["values"]["views"] == 1213 and insights(net) == calls


@pytest.mark.asyncio
async def test_youtube_is_asked_fifty_at_a_time(net):  # noqa: F811
    post_id = posted(youtube="vid12345678")
    rows = [{"post_id": post_id, "platform": "youtube", "remote_id": f"v{i}", "url": None, "so_far": None} for i in range(51)]
    await nightly._youtube("2026-12-30", rows, at("23:00"))
    assert [len(ids) for ids in net.asked] == [50, 1]


@pytest.mark.asyncio
async def test_a_silent_instagram_is_left_alone_after_three_posts(net):  # noqa: F811
    post_id = posted(instagram="m1")
    net.say = {"/insights": [(503, {})] * 9999}
    rows = [{"post_id": post_id, "platform": "instagram", "remote_id": "m1", "url": None, "so_far": None, "posted_at": 1}] * 9
    await nightly._instagram("2026-12-30", rows, at("23:00"))
    assert insights(net) == 3 * 3


@pytest.mark.asyncio
async def test_both_statistics_routes_give_them_oldest_first(client):  # noqa: F811
    post_id = posted()
    for day, t in (("2026-12-31", 8), ("2026-12-30", 7)):
        nightly._c().execute("INSERT INTO reel_nightly VALUES (?,?,'youtube',?,'{\"views\": 2}')", (day, post_id, t))
    got = await (await client.get("/api/reels-agent/statistics", headers=AGENT)).json()
    assert got["posts"][0]["platforms"]["youtube"]["nightly"] == [
        {"day": "2026-12-30", "taken_at": 7, "values": {"views": 2}}, {"day": "2026-12-31", "taken_at": 8, "values": {"views": 2}}]
    assert got["posts"][0]["platforms"]["instagram"]["nightly"] == []
    assert got == await (await client.get("/api/reels/posting/statistics", headers=H())).json()
