"""Auto-posting: slots, choice, the running of a post through crashes, and the routes. No platform is called."""
import asyncio
import hashlib
import io
from datetime import datetime

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from core import auth, db, scheduler, server
from core.config import config
from editor import notify_outbox
from reel_review import posting, posting_api, reels_api
from reel_review.posting import Slots, Step

SECRET = "pipeline-secret-1"
AGENT = {"X-Reels-Secret": SECRET}
KEY = "2026-12-20-vod_3"
MANY, FEW = ["10:00", "14:00", "18:00", "22:00"], ["10:00", "18:00"]
S = Slots(MANY, FEW, 14)
VIDEO = b"\0\0\0\x18ftypisom" + bytes(range(256)) * 20
SHA = hashlib.sha256(VIDEO).hexdigest()


def at(text, day=30):
    h, m = map(int, text.split(":"))
    return datetime(2026, 12, day, h, m, tzinfo=posting.IST).timestamp()


def jpeg(size=(1080, 1920), colour="red", mode="RGB"):
    out = io.BytesIO()
    Image.new(mode, size, colour).save(out, "JPEG")
    return out.getvalue()


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "app.db")
    scheduler._reset_for_tests()
    monkeypatch.setattr(config, "_data", {
        "authorized_github_usernames": ["aryan"], "editor_github_username": "cutguy", "reel_reviewer_usernames": ["asha"],
        "reels_secret": SECRET, "posting_enabled": True, "public_base_url": "https://hub.example",
        "discord_notifications_enabled": True, "youtube_refresh_token": "r", "instagram_access_token": "t"})
    monkeypatch.setattr(config, "save", lambda: None)
    monkeypatch.setattr(posting, "_live", (float("inf"), False))  # never asks Twitch
    posting._tasks.clear()
    posting_api._receiving.clear()
    posting.set_step(None)
    yield
    posting.set_step(None)
    scheduler._reset_for_tests()


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def H(user="aryan", role="admin"):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, role)}"}


def add_version(key=KEY, n=1, created=1000.0, game="Valorant", verdict="approved", released=1.0):
    c = posting._c()
    c.execute("INSERT OR IGNORE INTO reels (key, title, type, created_at) VALUES (?,?,'x',?)", (key, "Pipeline " + key, created))
    c.execute("INSERT INTO reel_versions (reel_key, version, sha256, file, duration_s, size, what_changed, uploaded_at, "
              "released_at, verdict, game) VALUES (?,?,?,'x.mp4',30,9,'',?,?,?,?)", (key, n, f"s{n}", created, released, verdict, game))


def ready(key=KEY, n=1, title="A title", **kw):
    add_version(key, n, **kw)
    posting.set_fields(key, {"title": title, "cover_version": n, "cover_s": 1, "cover_x": 0.5, "cover_by": "antigravity",
                             "cover_id": "ab" * 8})
    posting._c().execute("INSERT INTO reel_files VALUES (?,?,?,?,?,1)", (key, n, SHA, len(VIDEO), len(VIDEO)))
    for path, raw in ((posting.cover_path(key, "ab" * 8), b"jpeg"), (posting.file_path(key, n, SHA), VIDEO)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)


def many(count, games=("Valorant", "GTA")):
    for i in range(count):
        ready(f"vod_{i:02}", created=1000.0 + i, game=games[i % len(games)])


async def nothing(platform, job, ask):
    return Step("running", wait_s=9e9)


def outcomes():
    return [r["outcome"] for r in posting._c().execute("SELECT outcome FROM reel_slots ORDER BY slot_at")]


def dms():
    notify_outbox.ensure_schema()
    return [r["dedupe_key"] for r in db.get().execute("SELECT dedupe_key FROM dm_outbox ORDER BY id")]


# --- slots and choice --------------------------------------------------------------------------

@pytest.mark.parametrize("left, used", [(15, MANY), (14, FEW), (0, FEW)])
def test_how_many_are_left_decides_the_slots(left, used):
    assert [t for t in MANY if posting.is_used(at(t), left, S)] == used


@pytest.mark.parametrize("now, slot", [
    ("09:59", None), ("10:00", "10:00"), ("11:30", "10:00"), ("11:31", None), ("14:05", "14:00"), ("23:30", "22:00")])
def test_a_slot_can_be_used_for_90_minutes(now, slot):
    assert posting.last_slot(at(now), S) == (slot and at(slot))


def test_a_late_slot_still_counts_after_midnight():
    assert posting.last_slot(at("00:20", 31), Slots(["23:30"], [], 14)) == at("23:30")


def test_the_newest_of_another_game_goes_first():
    a, b, c = ({"key": k, "game": g} for k, g in (("a", "GTA"), ("b", "gta"), ("c", "Valorant")))
    assert posting.choose([a, b, c], "GTA") is c and posting.choose([a, b, c], None) is a
    assert posting.choose([a, b], "GTA") is a  # one game left: post it anyway
    assert posting.choose([], "GTA") is None


def test_the_plan_goes_from_four_slots_to_two_and_ends_at_the_first_empty_one():
    reels = [{"key": str(i), "game": "GTA" if i % 2 else "Valorant"} for i in range(3)]
    got = posting.plan(at("09:00"), reels, 16, None, S)
    assert [(t, r and r["key"]) for t, r in got] == [
        (at("10:00"), "0"), (at("14:00"), "1"), (at("18:00"), "2"), (at("10:00", 31), None)]


# --- the slot decision -------------------------------------------------------------------------

@pytest.mark.parametrize("count, posted", [(15, 2), (14, 2), (0, 0)])
def test_a_day_of_slots(count, posted):
    posting.set_step(nothing)
    many(count)
    for t in MANY:
        posting.decide(at(t))
        posting.decide(at(t) + 30)  # decided once
    assert len(posting.posts()) == posted
    # 15 left: 10:00 posts, 14 are left, so 14:00 and 22:00 are not used.
    assert outcomes() == (["posted", "unused"] * 2 if count else ["empty", "unused"] * 2)
    if not count:
        assert dms() == [f"posting_empty:{at('10:00'):.0f}", f"posting_empty:{at('18:00'):.0f}"]


def test_sixteen_left_use_the_two_o_clock_slot():
    posting.set_step(nothing)
    many(16)
    posting.decide(at("10:00"))
    posting.decide(at("14:00"))
    first, second = reversed(posting.posts())
    assert (first["key"], second["key"]) == ("vod_15", "vod_14") and first["game"] != second["game"]


def test_a_missed_slot_is_skipped_and_never_caught_up():
    posting.set_step(nothing)
    many(3)
    posting.decide(at("12:00"))
    assert outcomes() == []
    posting.decide(at("19:25"))
    assert outcomes() == ["posted"] and posting.posts()[0]["slot_at"] == at("18:00")


def test_a_slot_that_passed_while_paused_is_gone(monkeypatch):
    posting.set_step(nothing)
    many(3)
    monkeypatch.setitem(config._data, "posting_enabled", False)
    posting.decide(at("10:00"))
    monkeypatch.setitem(config._data, "posting_enabled", True)
    posting.decide(at("10:30"))
    assert outcomes() == ["paused"] and posting.posts() == []


@pytest.mark.parametrize("on, missing", [
    (True, ["instagram"]), (True, ["youtube", "instagram"]), (True, []), (False, ["instagram"])])
def test_switched_on_without_a_login_tells_the_owner_once_a_day(monkeypatch, on, missing):
    posting.set_step(nothing if missing else None)  # without a step function slots are paused too, and no login is to blame
    many(3)
    monkeypatch.setitem(config._data, "posting_enabled", on)
    for platform in missing:
        key = "youtube_refresh_token" if platform == "youtube" else "instagram_access_token"
        monkeypatch.setitem(config._data, key, "")
    for t in ("10:00", "14:00", "18:00"):
        posting.decide(at(t))
    assert outcomes() == ["paused"] * 3
    told = missing if on else []
    assert dms() == [f"posting_login:{p}:2026-12-30" for p in told]
    posting.decide(at("10:00", 31))
    assert len(dms()) == 2 * len(told)


def test_few_titled_reels_left_tell_the_owner_once_a_day():
    posting.set_step(nothing)
    many(8)
    posting.decide(at("10:00"))
    posting.decide(at("18:00"))
    assert dms() == ["posting_low:2026-12-30"]


@pytest.mark.asyncio
async def test_nothing_is_posted_while_the_clock_is_in_the_past():
    posting.set_step(nothing)
    many(3)
    scheduler.register("reel_posting", posting.run)
    db.meta_set("clock_last_seen", str(at("10:00") + 86400 * 30))
    scheduler._internet_checked_mono = scheduler._monotonic()  # no internet check in a test
    assert await scheduler.tick(at("10:00")) is False
    assert outcomes() == [] and posting.posts() == []


@pytest.mark.parametrize("spoil, missing", [
    ("UPDATE reel_versions SET released_at=NULL", ["release"]), ("UPDATE reel_versions SET verdict='changes'", ["approval"]),
    ("UPDATE reel_posting SET title=''", ["title"]), ("UPDATE reel_files SET done_at=NULL", ["file"]),
    ("UPDATE reel_posting SET held=1", ["held"]),
    ("INSERT INTO reel_comments (version_id, client_id, text, created_at, updated_at) VALUES (1,'c','x',1,1)", ["comments"])])
def test_what_keeps_a_reel_out(spoil, missing):
    posting.set_step(nothing)
    ready()
    assert posting.waiting()[0]["ready"]
    posting._c().execute(spoil)
    assert posting.waiting()[0]["missing"] == missing
    posting.decide(at("10:00"))
    assert outcomes() == ["empty"]


def test_a_held_back_reel_is_not_left():
    posting.set_step(nothing)
    many(16)
    assert posting.overview(at("09:00"))["left"] == 16
    posting.set_fields("vod_00", {"held": 1})
    posting.set_fields("vod_01", {"held": 1})
    got = posting.overview(at("09:00"))
    assert (got["left"], got["titled"]) == (14, 14)
    posting.decide(at("14:00"))
    assert outcomes() == ["unused"]


def test_youtubes_title_ends_with_the_hashtags_that_fit():
    tags = ["deadlock", "potato", "x" * 90, "gaming"]
    assert posting.title_for("youtube", "Runaway", tags) == "Runaway #deadlock #potato #gaming"
    assert posting.title_for("youtube", "My #Potato", tags) == "My #Potato #deadlock #gaming"
    assert posting.title_for("youtube", "y" * 93, ["deadlock", "gaming"]) == "y" * 93
    assert posting.title_for("youtube", "y" * 92, ["gaming"]) == "y" * 92 + " #gaming"  # exactly 100
    assert posting.title_for("instagram", "Runaway", tags) == "Runaway"
    db.meta_set("reel_posting_texts", '{"hashtags": {"valorant": ["ace"]}}')
    posting.set_step(nothing)
    ready()
    plan = posting.overview(at("09:00"))["schedule"]
    assert (plan[0]["title"], plan[0]["youtube_title"], plan[1]["youtube_title"]) == ("A title", "A title #ace", None)
    posting.decide(at("10:00"))
    sent = posting.posts()[0]["platforms"]
    assert (sent["youtube"]["title"], sent["instagram"]["title"]) == ("A title #ace", "A title")


def test_a_new_version_loses_the_cover_and_the_file_but_not_the_title():
    ready()
    add_version(n=2, verdict="none", released=None)
    r = posting.waiting()[0]
    assert r["missing"] == ["release", "approval", "cover", "file"] and r["title"] == "A title" and r["cover"] is None
    assert r["good_to_go"]  # version 1 is still what the friends see


# --- running a post ----------------------------------------------------------------------------

class Platform:
    """A pretend platform with three calls: open, send, publish. `crash` breaks off one call, before or after it took effect."""

    def __init__(self, crash=None, after=False):
        self.crash, self.after, self.published, self.done, self.calls = crash, after, 0, set(), []

    async def __call__(self, platform, job, ask):
        self.calls.append(ask)
        at_ = job["data"].get("at", 0)
        if ask:
            if self.published:
                return Step("done", remote_id="r1", url="https://x/r1")
            return Step("running", {"at": 1 if 0 in self.done and at_ == 0 else 2 if 1 in self.done and at_ == 1 else at_})
        broken, self.crash = self.crash == at_, None if self.crash == at_ else self.crash
        if broken and not self.after:
            raise asyncio.CancelledError
        self.done.add(at_)
        self.published += at_ == 2
        if broken:
            raise asyncio.CancelledError
        return Step("done", remote_id="r1", url="https://x/r1") if at_ == 2 else Step("running", {"at": at_ + 1})


def begin():
    posting.set_step(nothing)
    ready()
    posting.decide(at("10:00"))
    return posting.posts()[0]["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("after", [False, True])
@pytest.mark.parametrize("crash", [0, 1, 2])
async def test_a_crash_at_any_call_asks_first_and_publishes_once(crash, after):
    post_id, p = begin(), Platform(crash, after)
    posting.set_step(p)
    clock = lambda: at("10:00") + 60  # noqa: E731
    with pytest.raises(asyncio.CancelledError):  # a killed process: nothing after the call runs
        while await posting.advance(post_id, "youtube", clock):
            pass
    calls = len(p.calls)
    while await posting.advance(post_id, "youtube", clock):
        pass
    assert p.calls[calls] is True and p.calls.count(True) == 1 and p.published == 1
    view = posting.post(post_id)["platforms"]
    assert (view["youtube"]["state"], view["youtube"]["remote_id"]) == ("done", "r1")
    assert view["instagram"]["state"] == "running"  # untouched by the other one


def test_a_crash_while_the_slot_is_settled_leaves_nothing_half_done(monkeypatch):
    posting.set_step(nothing)
    many(3)  # few titles: the DM is written last, inside the same transaction

    def boom(*a, **kw):
        raise RuntimeError
    with monkeypatch.context() as m:
        m.setattr(notify_outbox, "enqueue", boom)
        with pytest.raises(RuntimeError):
            posting.decide(at("10:00"))
    assert outcomes() == [] and posting.posts() == []
    posting.decide(at("10:01"))
    assert outcomes() == ["posted"] and len(posting.posts()) == 1


@pytest.mark.asyncio
async def test_a_platform_that_never_answers_ends_unsure_and_is_only_asked():
    post_id, now, asked = begin(), [at("10:00")], []

    async def dead(platform, job, ask):
        asked.append(ask)
        raise OSError("https://secret-token")
    posting.set_step(dead)
    for _ in range(20):
        await posting.advance(post_id, "instagram", lambda: now[0])
        now[0] += 3600
    assert asked == [False] + [True] * 5
    view = posting.post(post_id)["platforms"]["instagram"]
    assert view["state"] == "unsure" and "secret" not in view["error"]
    assert f"posting:{post_id}:instagram:1" in dms()


@pytest.mark.asyncio
async def test_run_posts_both_and_one_failing_does_not_touch_the_other():
    ready()

    async def step(platform, job, ask):
        assert job["file"].read_bytes() == VIDEO and job["cover"].is_file()
        return Step("failed", error="Refused") if platform == "youtube" else Step("done", remote_id="i1")
    posting.set_step(step)
    now = at("10:00")
    await posting.run(now)
    await asyncio.gather(*posting._tasks.values())
    view = posting.posts()[0]["platforms"]
    assert (view["youtube"]["state"], view["youtube"]["error"], view["instagram"]["state"]) == ("failed", "Refused", "done")
    await posting.run(now + 60)
    assert len(posting._tasks) == 2 and all(t.done() for t in posting._tasks.values())  # nothing started again


@pytest.mark.asyncio
async def test_the_file_goes_seven_days_after_both_are_done():
    post_id = begin()
    path, now = posting.file_path(KEY, 1, SHA), at("10:00")
    posting._c().execute("UPDATE reel_post_platforms SET state='done', posted_at=? WHERE platform='youtube'", (now,))
    posting.set_step(None)
    await posting.run(now + 8 * 86400)
    assert path.exists()
    posting._c().execute("UPDATE reel_post_platforms SET state='done', posted_at=?", (now,))
    await posting.run(now + 6 * 86400)
    assert path.exists()
    await posting.run(now + 7 * 86400)
    assert not path.exists() and posting.post(post_id)


@pytest.mark.asyncio
async def test_while_live_everything_sent_shares_the_speed(monkeypatch):
    slept = []

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr(posting.asyncio, "sleep", sleep)
    monkeypatch.setattr(posting, "_free_at", 0.0)
    await posting.pace(1_000_000)
    assert slept == []
    monkeypatch.setattr(posting, "_live", (float("inf"), True))
    await posting.pace(1_000_000)
    await posting.pace(1_000_000)
    assert slept == [pytest.approx(1, abs=.1), pytest.approx(2, abs=.1)]  # 1 MB is one second at 8 Mbps


# --- routes ------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_friends_the_editor_and_strangers_get_nothing(client):
    post_id = begin()
    paths = [("GET", "posting"), ("PUT", "posting/enabled"), ("PUT", "posting/texts"), ("GET", "posting/statistics"),
             ("GET", f"{KEY}/posting"), ("PATCH", f"{KEY}/posting"), ("PUT", f"{KEY}/versions/1/cover?s=1&x=0"),
             ("GET", f"{KEY}/covers/{'ab' * 8}.jpg"), ("POST", f"posts/{post_id}/youtube/posted"),
             ("POST", f"posts/{post_id}/youtube/retry")]
    for method, path in paths:
        for headers, status in ((H("asha", "reviewer"), 403), (H("cutguy", "editor"), 403), ({}, 401)):
            assert (await client.request(method, f"/api/reels/{path}", json={}, headers=headers)).status == status, path
    seen = await (await client.get(f"/api/reels/{KEY}", headers=H("asha", "reviewer"))).text()
    assert "A title" not in seen


@pytest.mark.asyncio
async def test_the_pipeline_needs_its_secret(client):
    ready()
    file = f"/api/reels-agent/reels/{KEY}/versions/1"
    for method, path in (("GET", "/api/reels-agent/posting"), ("GET", "/api/reels-agent/statistics"),
                         ("PUT", f"{file}/cover"), ("POST", f"{file}/file"), ("PUT", f"{file}/file"),
                         ("PUT", f"/api/reels-agent/reels/{KEY}/title")):
        for headers in ({}, {"X-Reels-Secret": "wrong"}):
            assert (await client.request(method, path, headers=headers)).status == 401
    assert (await (await client.get("/api/reels-agent/posting", headers=AGENT)).json())["reels"][0]["ready"]


async def patch(client, **body):
    return await client.patch(f"/api/reels/{KEY}/posting", json=body, headers=H())


@pytest.mark.asyncio
async def test_title_and_switches(client):
    add_version()
    r = await patch(client, title="  He never saw it  ", ai_made=True, held=True)
    got = await r.json()
    assert (got["title"], got["ai_made"], got["held"]) == ("He never saw it", True, True)
    assert (await patch(client, title="é" * 100)).status == 200
    for bad in ({"title": "x" * 101}, {"title": "a < b"}, {"title": "two\nlines"}, {"title": 5}, {"held": 1}, {}):
        assert (await patch(client, **bad)).status == 400, bad
    assert (await (await patch(client, title="")).json())["title"] == ""


async def suggest(client, title, key=KEY, headers=AGENT):
    return await client.put(f"/api/reels-agent/reels/{key}/title", json={"title": title}, headers=headers)


def titles_of(view):
    return view["title"], view["own_title"], view["suggested_title"]


def test_an_older_table_gets_the_suggestion_column_once():
    db.get().executescript("""CREATE TABLE reel_posting (
        reel_key TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', ai_made INTEGER NOT NULL DEFAULT 0,
        held INTEGER NOT NULL DEFAULT 0, cover_version INTEGER, cover_s REAL, cover_x REAL, cover_by TEXT, cover_id TEXT);
        INSERT INTO reel_posting (reel_key, title, held) VALUES ('2026-12-20-vod_3', 'Mine', 1), ('vod_2', '', 0);""")
    for _ in range(2):  # the second time as after a restart
        db._ensured.clear()
        rows = [tuple(r) for r in posting._c().execute("SELECT reel_key, title, held, suggested_title FROM reel_posting")]
        assert rows == [(KEY, "Mine", 1, ""), ("vod_2", "", 0, "")]
    add_version()
    posting.set_fields(KEY, {"suggested_title": "Idea"})
    assert titles_of(posting.waiting()[0]) == ("Mine", "Mine", "Idea")


@pytest.mark.asyncio
async def test_the_owners_title_wins_over_the_suggestion(client):
    add_version()
    r = await suggest(client, "  Idea  ")
    assert r.status == 200 and titles_of(await r.json()) == ("Idea", "", "Idea")
    assert titles_of(await (await patch(client, title="Mine")).json()) == ("Mine", "Mine", "Idea")
    assert titles_of(await (await suggest(client, "Idea 2")).json()) == ("Mine", "Mine", "Idea 2")
    assert titles_of(await (await patch(client, title="")).json()) == ("Idea 2", "", "Idea 2")
    assert titles_of(await (await patch(client, title="Idea 2")).json()) == ("Idea 2", "Idea 2", "Idea 2")


@pytest.mark.asyncio
async def test_a_bad_suggestion_is_refused(client):
    add_version()
    for bad in ("x" * 101, "a < b", "two\nlines", 5, None):
        assert (await suggest(client, bad)).status == 400, bad
    assert (await suggest(client, "Idea", headers={"X-Reels-Secret": "wrong"})).status == 401
    assert (await suggest(client, "Idea", key="2026-12-20-none_1")).status == 404
    assert titles_of(posting.waiting()[0]) == ("", "", "")


@pytest.mark.asyncio
async def test_a_reel_with_only_a_suggestion_is_posted_with_it(client):
    posting.set_step(nothing)
    ready(title="")
    assert posting.waiting()[0]["missing"] == ["title"]
    assert (await (await suggest(client, "Idea")).json())["ready"]
    seen = posting.overview(at("09:00"))
    assert (seen["titled"], seen["schedule"][0]["title"]) == (1, "Idea")
    posting.decide(at("10:00"))
    assert {p["title"] for p in posting.posts()[0]["platforms"].values()} == {"Idea"}


@pytest.mark.asyncio
async def test_the_texts_check_reads_suggestions_too(client):
    add_version()
    await patch(client, title="Mine")
    await suggest(client, "#a " * 20)
    r = await client.put("/api/reels/posting/texts", json={"default_hashtags": [f"t{i}" for i in range(11)]}, headers=H())
    assert r.status == 400  # 31 hashtags, if the owner's title is removed


@pytest.mark.asyncio
async def test_the_pipeline_learns_from_the_owners_titles(client):
    posting.set_step(nothing)
    ready("vod_1", title="Own 1", created=1.0)
    ready("vod_2", title="", created=2.0)
    ready("vod_3", title="Own 3", created=3.0)
    add_version("vod_3", 2, game="GTA")  # no file yet, so vod_1 is the one posted
    await suggest(client, "Idea", key="vod_1")
    posting.decide(at("10:00"))
    assert [p["key"] for p in posting.posts()] == ["vod_1"]
    got = await (await client.get("/api/reels-agent/posting", headers=AGENT)).json()
    assert got["owner_titles"] == [
        {"key": "vod_3", "name": "Pipeline vod_3", "game": "GTA", "suggested": "", "own": "Own 3"},
        {"key": "vod_1", "name": "Pipeline vod_1", "game": "Valorant", "suggested": "Idea", "own": "Own 1"}]


OWNERS_DESCRIPTION = """If you enjoyed the video remember to subscribe and 🤍

🔴Hang out with me live : https://www.twitch.tv/dualbladex OR https://www.youtube.com/@DualBladeX\x20
📷Follow me on Instagram : https://www.instagram.com/dualbladex7/
💬 Join my Discord Server : https://discord.gg/5cGjrAbcaC
""" + "\n" * 16 + """(ignore tags)
#deadlock #deadlockclips #gta6 #gta5 #gta #valorant #indianstreamer #indiangamer #potato #gaming #study #interview #leetcode #dsa"""


@pytest.mark.asyncio
async def test_a_post_carries_the_owners_texts_exactly(client):
    lists = {"Deadlock": ["#deadlock", "#potato", "#funny", "#trending", "#gaming"],
             "REPO": ["#REPO", "#potato", "#funny", "#trending", "#gaming"]}
    r = await client.put("/api/reels/posting/texts", json={"description": OWNERS_DESCRIPTION, "hashtags": lists}, headers=H())
    assert r.status == 200
    reel = {"version": 1, "title": "Runaway 🥀", "ai_made": False, "cover": {"s": 0, "x": 0, "by": "owner", "url": "/a.jpg"}}
    for game, tags in (("Deadlock", "#deadlock #potato #funny #trending #gaming"), ("REPO", "#REPO #potato #funny #trending #gaming")):
        youtube, instagram = (posting._content(p, {**reel, "game": game}) for p in ("youtube", "instagram"))
        assert (youtube["title"], youtube["text"]) == (f"Runaway 🥀 {tags}", OWNERS_DESCRIPTION)
        assert (instagram["title"], instagram["text"]) == ("Runaway 🥀", f"Runaway 🥀\n•\n•\n•\n•\n{tags}")
    assert posting.text_for("instagram", "Runaway 🥀", OWNERS_DESCRIPTION, []) == "Runaway 🥀"


@pytest.mark.asyncio
async def test_texts_are_refused_when_a_platform_would_refuse_them(client):
    async def put(**body):
        return await client.put("/api/reels/posting/texts", json=body, headers=H())
    r = await put(description="Live on Twitch", hashtags={"Valorant": ["#Clips", "clips", "हिंदी"]}, default_hashtags=["gaming"])
    assert await r.json() == {"description": "Live on Twitch", "hashtags": {"Valorant": ["Clips", "हिंदी"]},
                              "default_hashtags": ["gaming"]}
    t = posting.texts()
    assert posting.tags_for("VALORANT", t) == ["Clips", "हिंदी"] and posting.tags_for("GTA", t) == ["gaming"]
    posting.check_texts(["T"], "x" * 5000, [["a"]])  # Instagram's limits are not the description's: it is not in the caption
    posting.check_texts(["T"], "#a @a " * 40, [["a"]])
    for bad in ({"description": "x" * 5001}, {"description": "<b>"},
                {"default_hashtags": ["two words"]}, {"default_hashtags": [f"t{i}" for i in range(16)]},
                {"hashtags": ["a"]}, {"hashtags": {"GTA": ["a"], "gta": ["b"]}}, {}):
        assert (await put(**bad)).status == 400, bad
    assert posting.texts() == t


@pytest.mark.asyncio
async def test_pause_and_the_schedule(client, monkeypatch):
    async def enable(on):
        return await client.put("/api/reels/posting/enabled", json={"enabled": on}, headers=H())
    assert (await enable(True)).status == 409  # nothing is connected yet
    assert (await enable(False)).status == 200 and config.get("posting_enabled") is False
    many(3)
    got = await (await client.get("/api/reels/posting", headers=H())).json()
    assert (got["enabled"], got["connected"], got["left"], got["titled"]) == (False, False, 3, 3)
    assert [s["key"] for s in got["schedule"]] == ["vod_02", "vod_01", "vod_00", None]  # shown while paused too
    posting.set_step(nothing)
    monkeypatch.setitem(config._data, "youtube_refresh_token", "")
    assert (await enable(True)).status == 409  # one login is missing
    monkeypatch.setitem(config._data, "youtube_refresh_token", "r")
    assert (await enable(True)).status == 200 and config.get("posting_enabled") is True


@pytest.mark.asyncio
async def test_covers(client):
    add_version()

    async def put(raw, who, n=1, query="s=12.4&x=0.25"):
        base, headers = ("/api/reels", H()) if who == "owner" else ("/api/reels-agent/reels", AGENT)
        r = await client.put(f"{base}/{KEY}/versions/{n}/cover?{query}", data=raw, headers={**headers, "Content-Type": "image/jpeg"})
        return r.status, await r.json()
    status, got = await put(jpeg(), "agent")
    assert status == 200 and got["changed"] and got["cover"]["by"] == "antigravity"
    first = got["cover"]["url"]
    status, got = await put(jpeg(colour="blue"), "owner")
    assert (got["cover"]["s"], got["cover"]["x"], got["cover"]["by"]) == (12.4, 0.25, "owner")
    assert (await client.get(got["cover"]["url"], headers=H())).content_type == "image/jpeg"
    assert (await client.get(first, headers=H())).status == 404  # the replaced picture is gone
    status, kept = await put(jpeg(colour="green"), "agent")
    assert status == 200 and kept == {"changed": False, "cover": got["cover"]}
    bomb = bytearray(jpeg())
    size_at = bomb.index(b"\xff\xc0") + 5
    bomb[size_at:size_at + 4] = b"\xff\xdc" * 2  # a small file that says it is 65500x65500
    for raw, query in ((bytes(bomb), "s=1&x=0"), (jpeg((720, 1280)), "s=1&x=0"), (jpeg()[:-3000], "s=1&x=0"), (b"no", "s=1&x=0"), (jpeg(), "s=1&x=1.1"),
                       (jpeg(), "s=nan&x=0"), (jpeg(), "s=40&x=0"), (jpeg(), "x=0")):
        assert (await put(raw, "owner", query=query))[0] == 400
    add_version(n=2)
    status, got = await put(jpeg(), "owner")
    assert (status, got["kind"], got["version"]) == (409, "new_version", 2)
    assert (await put(jpeg(), "agent", n=2))[1]["changed"]  # the owner's was for version 1


@pytest.mark.asyncio
async def test_a_file_in_parts_a_wrong_sha_and_going_on_after_a_lost_answer(client):
    add_version()
    url = f"/api/reels-agent/reels/{KEY}/versions/1/file"

    async def start(sha=SHA, size=len(VIDEO)):
        r = await client.post(url, json={"sha256": sha, "size": size}, headers=AGENT)
        return r.status, await r.json()

    async def part(raw, offset, sha=SHA):
        r = await client.put(f"{url}?sha256={sha}&offset={offset}", data=raw, headers=AGENT)
        return r.status, await r.json()
    assert (await part(VIDEO, 0))[1]["kind"] == "start"
    assert await start() == (200, {"received": 0, "done": False})
    assert await part(VIDEO[:3000], 0) == (200, {"received": 3000, "done": False})
    assert (await part(VIDEO[:3000], 0))[1] == {"error": "The file goes on at another place", "kind": "offset", "received": 3000}
    assert await start() == (200, {"received": 3000, "done": False})
    assert (await part(VIDEO, 3000))[0] == 400  # past the end
    status, got = await part(b"x" * (len(VIDEO) - 3000), 3000)
    assert (status, got["kind"]) == (400, "sha256") and not posting.waiting()[0]["file"]["done"]
    # A part that broke off half way left bytes behind: they do not count.
    with open(posting.file_path(KEY, 1, SHA), "ab") as f:
        f.write(b"junk")
    assert (await start())[1]["received"] == 0
    assert (await part(VIDEO[:3000], 0))[0] == 200
    assert await part(VIDEO[3000:], 3000) == (200, {"received": len(VIDEO), "done": True})
    assert posting.file_path(KEY, 1, SHA).read_bytes() == VIDEO and "file" not in posting.waiting()[0]["missing"]
    assert await start() == (200, {"received": len(VIDEO), "done": True})
    other = hashlib.sha256(b"not a video").hexdigest()
    assert await start(other, 11) == (200, {"received": 0, "done": False})
    assert not posting.file_path(KEY, 1, SHA).exists()
    assert (await part(b"not a video", 0, other))[0] == 400
    for sha, size in (("x", 5), (SHA, 0), (SHA, 300_000_001), (SHA, True)):
        assert (await start(sha, size))[0] == 400


@pytest.mark.asyncio
async def test_instagrams_link(client):
    post_id = begin()
    url = posting.media_url(post_id, "instagram")
    assert url.startswith("https://hub.example/api/reels-media/")
    path = url.removeprefix("https://hub.example")
    assert url.rsplit("/", 1)[1] not in str([tuple(r) for r in db.get().execute("SELECT * FROM reel_media_tokens")])
    db.get().execute("UPDATE reel_media_tokens SET expires_at=9e12")
    posting.cover_path(KEY, "ab" * 8).write_bytes(VIDEO)  # long enough for ranges
    r = await client.get(path)
    assert (r.status, r.content_type, await r.read()) == (200, "image/jpeg", VIDEO)
    r = await client.get(path, headers={"Range": "bytes=10-19"})
    assert (r.status, r.headers["Content-Range"], await r.read()) == (206, f"bytes 10-19/{len(VIDEO)}", VIDEO[10:20])
    assert await (await client.get(path, headers={"Range": "bytes=-5"})).read() == VIDEO[-5:]
    assert (await client.get(path, headers={"Range": f"bytes={len(VIDEO)}-"})).status == 416
    r = await client.head(path)
    assert (r.status, r.headers["Content-Length"], await r.read()) == (200, str(len(VIDEO)), b"")
    assert (await client.get("/api/reels-media/" + "x" * 43)).status == 404
    db.get().execute("UPDATE reel_media_tokens SET kind='video'")  # a link from before the hub sent the video itself
    assert (await client.get(path)).status == 404
    db.get().execute("UPDATE reel_media_tokens SET kind='cover', expires_at=1")
    assert (await client.get(path)).status == 404
    db.get().execute("UPDATE reel_media_tokens SET expires_at=9e12")
    posting.set_step(Platform(crash=None))
    while await posting.advance(post_id, "instagram", lambda: at("10:00")):
        pass
    assert (await client.get(path)).status == 404  # the post is over


@pytest.mark.asyncio
async def test_posted_and_try_again(client):
    post_id = begin()

    async def press(what, platform="youtube", **body):
        r = await client.post(f"/api/reels/posts/{post_id}/{platform}/{what}", json=body, headers=H())
        return r.status, await r.json()
    assert (await press("retry"))[1]["kind"] == "state"  # still running
    posting._c().execute("UPDATE reel_post_platforms SET state='unsure', updated_at=77")
    assert (await press("posted", url="javascript:alert(1)"))[0] == 400
    status, got = await press("posted", url="https://www.youtube.com/shorts/abc")
    yt = got["platforms"]["youtube"]
    assert (status, yt["state"], yt["url"], yt["posted_at"]) == (200, "done", "https://www.youtube.com/shorts/abc", 77)
    posting.set_fields(KEY, {"title": "", "held": 1})
    status, got = await press("retry", "instagram")
    assert (status, got["missing"]) == (409, ["title"])
    posting.set_fields(KEY, {"title": "Better"})
    status, got = await press("retry", "instagram")
    assert status == 200 and got["platforms"]["instagram"]["state"] == "running"
    assert got["platforms"]["instagram"]["title"] == "Better" and got["platforms"]["youtube"]["title"] == "A title"
    assert (await client.post("/api/reels/posts/99/youtube/retry", headers=H())).status == 404


@pytest.mark.asyncio
async def test_deleting_a_reel_keeps_what_was_posted(client):
    post_id = begin()

    async def delete():
        return await client.delete(f"/api/reels-agent/reels/{KEY}", headers=AGENT)
    assert (await (await delete()).json())["kind"] == "posting"
    posting._c().execute("UPDATE reel_post_platforms SET state='done', posted_at=5")
    posting._c().execute("INSERT INTO reel_stats VALUES (?,'youtube',48,9,'{\"views\": 3, \"likes\": null}','{}')", (post_id,))
    for day, t in (("2026-12-31", 8), ("2026-12-30", 7)):
        posting._c().execute("INSERT INTO reel_nightly VALUES (?,?,'youtube',?,'{\"views\": 2}')", (day, post_id, t))
    assert (await delete()).status == 200
    assert not posting.file_path(KEY, 1, SHA).exists() and posting.cover_path(KEY, "ab" * 8).exists()
    ready()  # the same key again
    assert posting.waiting() == []
    got = await (await client.get("/api/reels-agent/statistics", headers=AGENT)).json()
    assert got["posts"][0]["platforms"]["youtube"]["snapshots"] == [
        {"age_h": 48, "taken_at": 9, "values": {"views": 3, "likes": None}}]
    assert got["posts"][0]["platforms"]["youtube"]["nightly"] == [
        {"day": "2026-12-30", "taken_at": 7, "values": {"views": 2}}, {"day": "2026-12-31", "taken_at": 8, "values": {"views": 2}}]
    assert got["posts"][0]["platforms"]["instagram"]["nightly"] == []
    assert got == await (await client.get("/api/reels/posting/statistics", headers=H())).json()
