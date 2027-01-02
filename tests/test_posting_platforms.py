"""Posting to YouTube and Instagram, their logins, statistics and screenshots, against a pretend YouTube and Instagram on
localhost: real HTTP, so the upload's headers, its 308 and a reply that is cut off are the real thing."""
import asyncio
import io
import json
import logging
import re
import time

import aiohttp
import pytest
import pytest_asyncio
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from core import auth, db, oauth_state, scheduler, server
from core.config import config
from editor import notify_outbox
from reel_review import post_common, post_instagram, post_stats, post_youtube, posting
from tests.test_posting import AGENT, KEY, SECRET, SHA, VIDEO, H, at, jpeg, ready

SECRETS = ("yt-refresh", "yt-access", "ig-token", "app-secret", "google-secret", "upload-session")


class Net:
    """Both platforms. `lose` holds the numbers of the calls whose answer is cut off after they took effect; `say` maps a
    path's end to answers given instead of the usual one, in order, a last None meaning "from now on as usual"."""

    def __init__(self):
        self.calls, self.lose, self.say = [], set(), {}
        self.addresses, self.bodies = [], {}
        self.video, self.got, self.processing, self.thumbs = None, b"", 0, 0
        self.uploads, self.status = [], {"uploadStatus": "processed", "privacyStatus": "public"}
        self.processed = "succeeded"
        self.containers, self.published, self.reports, self.bad_cover = {}, [], [], False
        # videos.list's statistics (None: no such video), the channel's newest day in Analytics, the questions for that day,
        # and whether Analytics has no numbers of the video yet
        self.stats, self.newest, self.days, self.zero = None, "2027-12-31", [], False
        self.asked, self.gone = [], set()  # the ids of each videos.list question, and those it does not know

    async def __call__(self, request):
        body, path = await request.read(), request.path
        self.calls.append((request.method, path))
        self.addresses.append(request.path_qs)
        self.bodies[path] = body
        n = len(self.calls) - 1
        for end, answers in self.say.items():
            if path.endswith(end) and answers and (answers[0] is not None):
                status, data = answers.pop(0)
                break
            if path.endswith(end) and answers:
                answers.pop(0)
        else:
            status, data = self.answer(request, body)
        if n in self.lose:
            request.transport.close()
            return web.Response()
        headers = data.pop("_headers", {}) if isinstance(data, dict) else {}
        return web.json_response(data, status=status, headers=headers)

    def answer(self, request, body):
        path, query = request.path, request.query
        if path == "/token":
            return 200, {"access_token": "yt-access", "expires_in": 3600}
        if path.startswith("/rupload/"):
            got = self.containers[path.removeprefix("/rupload/")]["got"]
            assert request.headers["Authorization"] == "OAuth ig-token"
            assert (request.headers["file_size"], request.headers["offset"]) == (str(len(VIDEO)), str(len(got)))
            got += body
            assert got == VIDEO
            return 200, {"success": True, "message": "Upload successful."}
        assert request.headers["Authorization"] in ("Bearer yt-access", "Bearer ig-token"), path
        if path == "/upload/videos":
            self.uploads.append(json.loads(body))
            self.got = b""
            return 200, {"_headers": {"Location": f"{self.base}/session?upload_id=upload-session"}}
        if path == "/session":
            return self.session(request, body)
        if path == "/yt/videos" and query["part"] == "statistics":
            self.asked.append(ids := query["id"].split(","))
            return 200, {"items": [{"id": i, "statistics": self.stats} for i in ids if self.stats and i not in self.gone]}
        if path == "/yt/videos":
            self.processing -= 1
            state = "processing" if self.processing >= 0 else self.processed
            return 200, {"items": [{"status": self.status, "processingDetails": {"processingStatus": state}}]}
        if path == "/upload/thumbnails/set":
            assert (query["videoId"], body) == ("vid12345678", b"jpeg")
            self.thumbs += 1
            return 200, {}
        if path == "/reports":
            return self.report(query)
        return self.instagram(request, path.removeprefix("/ig/v27.0/"), body)

    def session(self, request, body):
        if self.video:
            return 200, {"id": self.video}
        span = request.headers["Content-Range"]
        assert request.headers["Content-Length"] == str(len(body))
        if span != f"bytes */{len(VIDEO)}":
            start = int(re.match(r"bytes (\d+)-", span)[1])
            assert start == len(self.got)
            self.got += body
        if len(self.got) == len(VIDEO):
            self.video = "vid12345678"
            return 201, {"id": self.video}
        return 308, {"_headers": {"Range": f"bytes=0-{len(self.got) - 1}"} if self.got else {}}

    def report(self, query):
        if query.get("dimensions") == "day":
            self.days.append(dict(query))
            return 200, {"columnHeaders": [{"name": "day"}, {"name": "views"}],
                         "rows": [["2026-12-01", 5], [self.newest, 3], ["2028-01-01", 0]]}
        self.reports.append(dict(query))
        names = [*filter(None, query.get("dimensions", "").split(",")), *query["metrics"].split(",")]
        if self.zero:
            return 200, {"columnHeaders": [{"name": n} for n in names], "rows": [] if "dimensions" in query else [[0] * len(names)]}
        return 200, {"columnHeaders": [{"name": n} for n in names], "rows": [[7] * len(names)]}

    def instagram(self, request, path, body):
        if path == "17/media" and request.method == "POST":
            sent = json.loads(body)
            cid = f"c{len(self.containers)}"
            self.containers[cid] = sent | {"polls": self.processing, "got": bytearray()}
            return 200, {"id": cid, "uri": f"{self.base}/rupload/{cid}"}
        if path == "17/media":
            return 200, {"data": self.published}
        if path == "17/media_publish":
            cid = json.loads(body)["creation_id"]
            assert not self.containers[cid].get("done"), "published twice"
            assert self.containers[cid]["got"] == VIDEO
            self.containers[cid]["done"] = True
            self.published.append({"id": "m1", "permalink": "https://www.instagram.com/reel/AbC/", "media_type": "VIDEO",
                                   "timestamp": time.strftime("%Y-%m-%dT%H:%M:%S+0000", time.gmtime())})
            return 200, {"id": "m1"}
        if path == "m1":
            return 200, {"permalink": "https://www.instagram.com/reel/AbC/"}
        if path == "m1/insights":
            names = request.query["metric"].split(",")
            if set(names) & {"reposts", "follows"}:
                return 400, {"error": {"code": 100, "message": "not supported"}}
            return 200, {"data": [{"name": n, "values": [{"value": 0}]} for n in names]}
        c = self.containers[path]
        if "video_status" in request.query["fields"]:
            there = len(c["got"])
            return 200, {"status_code": "IN_PROGRESS", "video_status": {"uploading_phase": {
                "status": "complete" if there == len(VIDEO) else "in_progress", "bytes_transferred": there}}}
        c["polls"] -= 1
        if self.bad_cover and "cover_url" in c:
            return 200, {"status_code": "ERROR", "status": "Error: Media upload has failed with error code 2207004"}
        return 200, {"status_code": "PUBLISHED" if c.get("done") else "IN_PROGRESS" if c["polls"] >= 0 else "FINISHED"}


@pytest_asyncio.fixture
async def net(tmp_path, monkeypatch, caplog):
    db.use_path_for_tests(tmp_path / "app.db")
    scheduler._reset_for_tests()
    monkeypatch.setattr(config, "_data", {
        "authorized_github_usernames": ["aryan"], "reels_secret": SECRET, "posting_enabled": True,
        "public_base_url": "https://hub.example", "discord_notifications_enabled": True, "gdrive_client_id": "cid",
        "gdrive_client_secret": "google-secret", "youtube_refresh_token": "yt-refresh", "instagram_app_id": "5", "instagram_config_id": "77",
        "instagram_app_secret": "app-secret", "instagram_access_token": "ig-token"})
    monkeypatch.setattr(config, "save", lambda: None)
    monkeypatch.setattr(posting, "_live", (float("inf"), False))
    monkeypatch.setattr(post_youtube, "_token_lock", asyncio.Lock())
    monkeypatch.setattr(post_common, "_checking", {"youtube": asyncio.Lock(), "instagram": asyncio.Lock()})
    post_youtube.forget_token()
    post_stats._failed.clear()
    post_stats._nightly_asked.clear()
    n = Net()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", n)
    s = TestServer(app)
    await s.start_server()
    n.base = str(s.make_url("")).rstrip("/")
    for module, name, path in ((post_youtube, "TOKEN_URL", "/token"), (post_youtube, "API", "/yt"),
                               (post_youtube, "UPLOAD_API", "/upload"), (post_stats, "ANALYTICS", "/reports"),
                               (post_instagram, "GRAPH", "/ig"), (post_instagram, "UPLOAD", "/rupload/")):
        monkeypatch.setattr(module, name, n.base + path)
    db.meta_set("instagram_user_id", "17")
    steps = {"youtube": post_youtube.step, "instagram": post_instagram.step}
    posting.set_step(lambda platform, job, ask: steps[platform](job, ask))
    logs = [logging.getLogger(x) for x in ("ReelPosting", "ReelStats", "Reels", "Scheduler")]
    for x in logs:
        x.addHandler(caplog.handler)
    yield n
    for x in logs:
        x.removeHandler(caplog.handler)
    posting.set_step(None)
    await s.close()
    # In every test: nothing secret in a log, an error, a warning, a DM or a snapshot.
    notify_outbox.ensure_schema()
    seen = caplog.text + str([tuple(r) for sql in (
        "SELECT error, warning, url FROM reel_post_platforms", "SELECT content FROM dm_outbox", "SELECT raw FROM reel_stats",
        ) for r in posting._c().execute(sql)])
    assert not [x for x in (*SECRETS, "reels-media/") if x in seen]
    # And in no address, except YouTube's upload session, which is one.
    assert not [a for a in n.addresses for x in SECRETS if x in a and not a.startswith("/session?")]


def start():
    ready()
    posting.decide(at("10:00"))
    return posting.posts()[0]["id"]


async def finish(platform, post_id=None, most=60):
    """Runs the post with the waits skipped, and says how it ended."""
    post_id, now = post_id or start(), [at("10:00")]
    for _ in range(most):
        await posting.advance(post_id, platform, lambda: now[0])
        row = posting._platform(post_id, platform)
        if row["state"] != "running":
            return posting.post(post_id)["platforms"][platform]
        now[0] = max(now[0], row["next_at"])
    raise AssertionError("still running")


def dms():
    notify_outbox.ensure_schema()
    return [r["dedupe_key"] for r in db.get().execute("SELECT dedupe_key FROM dm_outbox")]


# --- YouTube -----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_youtube_start_to_end(net):
    net.processing = 3
    ready()
    posting.set_fields(KEY, {"ai_made": 1})
    db.meta_set("reel_posting_texts", '{"description": "Live", "default_hashtags": ["ace"]}')
    posting.decide(at("10:00"))
    got = await finish("youtube", posting.posts()[0]["id"])
    assert (got["state"], got["remote_id"], got["warning"]) == ("done", "vid12345678", None)
    assert got["url"] == "https://www.youtube.com/shorts/vid12345678"
    assert net.got == VIDEO and net.thumbs == 1 and net.uploads == [{
        "snippet": {"title": "A title #ace", "description": "Live","categoryId": "20"},
        "status": {"privacyStatus": "public", "selfDeclaredMadeForKids": False, "containsSyntheticMedia": True}}]
    assert posting._platform(1, "youtube")["data"] == "{}"  # the session's address is not kept


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", range(6))
async def test_youtube_a_lost_reply_never_posts_twice(net, lost):
    """Calls: token, session, file, (asking,) state, cover."""
    net.lose = {lost}
    got = await finish("youtube")
    assert (got["state"], got["remote_id"], got["warning"], net.got) == ("done", "vid12345678", None, VIDEO)
    assert net.thumbs >= 1 and len(net.uploads) == (2 if lost == 1 else 1)


@pytest.mark.asyncio
async def test_youtube_goes_on_where_the_upload_broke_off(net):
    net.say = {"/session": [(503, {}), None]}
    post_id = start()
    await posting.advance(post_id, "youtube", lambda: at("10:00"))
    await posting.advance(post_id, "youtube", lambda: at("10:00"))
    net.got = VIDEO[:1000]  # what had arrived; the fake refuses a part that begins anywhere else
    assert (await finish("youtube", post_id))["state"] == "done" and net.got == VIDEO


@pytest.mark.asyncio
async def test_youtube_a_session_that_is_gone_when_asked_is_unsure(net):
    net.say = {"/session": [(500, {}), (404, {})]}
    got = await finish("youtube")
    assert got["state"] == "unsure" and "posting:1:youtube:1" in dms()


@pytest.mark.asyncio
@pytest.mark.parametrize("then", [[(404, {})], [(401, {})] * 2, [(429, {})] * 99, [(403, {})]],
                         ids=["gone", "login lost", "limited", "refused"])
async def test_youtube_every_byte_there_but_no_video_named_is_unsure(net, then):
    """The upload's answer is lost, YouTube says 308 with every byte there, and the next question goes wrong."""
    whole = (308, {"_headers": {"Range": f"bytes=0-{len(VIDEO) - 1}"}})
    net.say = {"/session": [(500, {}), whole, *then]}
    got = await finish("youtube")
    assert got["state"] == "unsure" and "posting:1:youtube:1" in dms() and len(net.uploads) == 1


@pytest.mark.asyncio
async def test_youtube_401(net):
    net.say = {"/upload/videos": [(401, {})], "/session": [(401, {})]}
    assert (await finish("youtube"))["state"] == "done"  # once: a fresh token


@pytest.mark.asyncio
async def test_youtube_login_lost_before_and_after_the_upload(net):
    net.say = {"/token": [(400, {"error": "invalid_grant"})]}
    got = await finish("youtube")
    assert got["state"] == "failed" and "Connect YouTube" in got["error"] and "posting_login:youtube:2" in str(dms())
    net.say = {"/yt/videos": [(401, {}), (401, {})]}
    posting.retry(1, "youtube", at("10:00"))
    got = await finish("youtube", 1)
    assert got["state"] == "done" and "without its cover" in got["warning"]  # it is public: never "failed"


@pytest.mark.asyncio
async def test_youtube_429_waits_then_gives_up(net):
    net.say = {"/upload/videos": [(429, {})] * 3}
    assert (await finish("youtube"))["state"] == "done"
    net.video = None
    net.say = {"/upload/videos": [(403, {"error": {"errors": [{"reason": "rateLimitExceeded"}]}})] * 99}
    posting._c().execute("UPDATE reel_post_platforms SET state='failed'")
    posting.retry(1, "youtube", at("10:00"))
    assert (await finish("youtube", 1))["state"] == "failed"
    assert len(net.say["/upload/videos"]) == 99 - post_common.LIMITED_MOST - 1


@pytest.mark.asyncio
@pytest.mark.parametrize("status, reason", [(403, "forbidden"), (429, "uploadRateLimitExceeded")])
async def test_youtube_a_refused_cover_is_only_a_warning(net, status, reason):
    net.say = {"/thumbnails/set": [(status, {"error": {"message": "Not allowed", "errors": [{"reason": reason}]}})]}
    got = await finish("youtube")
    assert got["state"] == "done" and "cover" in got["warning"] and got["error"] is None


@pytest.mark.asyncio
async def test_youtube_terminated_processing_is_posted_and_never_offered_again(net):
    net.processed = "terminated"
    got = await finish("youtube")
    assert (got["state"], got["warning"], net.thumbs) == ("done", None, 1)


@pytest.mark.asyncio
async def test_youtube_refusals(net, monkeypatch):
    net.say = {"/upload/videos": [(400, {"error": {"message": "Bad title at https://x/yt-access", "errors": [{"reason": "invalidTitle"}]}})]}
    got = await finish("youtube")
    assert (got["state"], got["error"]) == ("failed", "YouTube refused it: Bad title at [link] (invalidTitle)")
    net.status = {"uploadStatus": "rejected", "rejectionReason": "duplicate"}
    posting.retry(1, "youtube", at("10:00"))
    got = await finish("youtube", 1)
    assert got["state"] == "failed" and "duplicate" in got["error"]
    net.status, net.processing = {"uploadStatus": "uploaded", "privacyStatus": "private"}, 10**6
    monkeypatch.setattr(post_youtube, "PROCESSING_S", -1)
    posting.retry(1, "youtube", at("10:00"))
    got = await finish("youtube", 1)
    assert got["state"] == "done" and "not ready" in got["warning"]


# --- Instagram ---------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_instagram_start_to_end(net):
    net.processing = 3
    got = await finish("instagram")
    assert (got["state"], got["remote_id"], got["url"], got["warning"]) == (
        "done", "m1", "https://www.instagram.com/reel/AbC/", None)
    sent = net.containers["c0"]
    assert (sent["media_type"], sent["caption"], "is_ai_generated" in sent) == ("REELS", "A title", False)
    assert sent["cover_url"].startswith("https://hub.example/api/reels-media/") and sent["upload_type"] == "resumable"
    assert not {"video_url", "share_to_feed", "thumb_offset"} & set(sent) and sent["got"] == VIDEO


@pytest.mark.asyncio
@pytest.mark.parametrize("lost", range(6))
async def test_instagram_a_lost_reply_never_posts_twice(net, lost):
    """Calls: container, video, (how far,) state, publish, (asking, the newest media,) address. The fake refuses a second publish."""
    net.lose = {lost}
    got = await finish("instagram")
    assert (got["state"], len(net.published), len(net.containers)) == ("done", 1, 2 if lost == 0 else 1)
    assert got["remote_id"] == "m1" and (got["url"] or lost == 4)


@pytest.mark.asyncio
async def test_instagram_a_publish_call_that_never_arrived_is_done_after_two_looks(net):
    net.say = {"/media_publish": [(500, {})]}
    got = await finish("instagram")
    looks = [p for m, p in net.calls if m == "GET" and p.endswith("/c0")]
    assert (got["state"], len(net.published), len(looks)) == ("done", 1, 3)


@pytest.mark.asyncio
async def test_instagram_two_new_videos_leave_the_id_open(net):
    net.lose = {3}
    net.published = [{"id": "other", "media_type": "VIDEO", "timestamp": "2099-01-01T00:00:00+0000"}]
    got = await finish("instagram")
    assert (got["state"], got["remote_id"]) == ("done", None) and "no statistics" in got["warning"]


@pytest.mark.asyncio
@pytest.mark.parametrize("where", ["/17/media", "/media_publish", "v27.0/c0"])
async def test_instagram_401_429_and_refusals(net, where):
    limit = (400, {"error": {"code": 4, "message": "limit"}})
    net.say = {where: [limit, (429, {}), None]}
    assert (await finish("instagram"))["state"] == "done"
    for answer, words in (((400, {"error": {"code": 190}}), "Connect Instagram"),
                          ((400, {"error": {"code": 4, "error_subcode": 2207051, "message": "spam"}}), "2207051")):
        posting._c().execute("UPDATE reel_post_platforms SET state='failed'")
        net.containers.clear()
        net.say = {where: [answer] * 3}
        posting.retry(1, "instagram", at("10:00"))
        got = await finish("instagram", 1)
        assert got["state"] == "failed" and words in got["error"]
    assert len(net.published) == 1 and "posting_login:instagram:" in str(dms())


@pytest.mark.asyncio
async def test_instagram_a_login_lost_after_a_lost_publish_is_unsure(net):
    net.lose, net.say = {3}, {"v27.0/c0": [None, (401, {})]}
    assert (await finish("instagram"))["state"] == "unsure"


@pytest.mark.asyncio
async def test_instagram_a_refused_cover_is_only_a_warning(net):
    net.bad_cover = True
    got = await finish("instagram")
    assert got["state"] == "done" and "that moment of the video" in got["warning"]
    assert [("cover_url" in c, c.get("thumb_offset")) for c in net.containers.values()] == [
        (True, None), (True, None), (False, 1000)]
    posting._c().execute("UPDATE reel_post_platforms SET state='failed'")
    net.containers.clear()
    link = "Could not fetch https://hub.example/api/reels-media/" + "k" * 43
    net.say = {"/17/media": [(400, {"error": {"code": 9004, "error_subcode": 2207052, "message": link}})] * 3}
    posting.retry(1, "instagram", at("10:00"))
    got = await finish("instagram", 1)
    assert (got["state"], got["error"]) == ("failed", "Instagram refused it: Could not fetch [link] (2207052)")


@pytest.mark.asyncio
async def test_instagram_not_ready_and_never_ready(net, monkeypatch):
    net.say = {"/media_publish": [(400, {"error": {"code": 9007, "error_subcode": 2207027}})]}
    assert (await finish("instagram"))["state"] == "done"
    posting._c().execute("UPDATE reel_post_platforms SET state='failed'")
    monkeypatch.setattr(post_instagram, "PROCESSING_S", -1)
    net.containers.clear()
    posting.retry(1, "instagram", at("10:00"))
    got = await finish("instagram", 1)
    assert got["state"] == "failed" and "2 hours" in got["error"]


@pytest.mark.asyncio
async def test_instagram_a_video_that_fails_once_keeps_its_cover(net):
    """31 December 2026: error 2207077 while live."""
    net.say = {"v27.0/c0": [(200, {"status_code": "ERROR", "status": "Error: failed with error code 2207077"})]}
    got = await finish("instagram")
    assert (got["state"], got["warning"], len(net.published)) == ("done", None, 1)
    assert "cover_url" in net.containers["c1"] and len(net.containers) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("crash", [False, True])
async def test_instagram_goes_on_where_the_upload_broke_off(net, monkeypatch, crash):
    post_id, paced = start(), []
    await posting.advance(post_id, "instagram", lambda: at("10:00"))
    if crash:  # the backend stopped during the upload
        posting._c().execute("UPDATE reel_post_platforms SET asking=1 WHERE platform='instagram'")
    else:
        net.say = {"/rupload/c0": [(503, {})]}
        await posting.advance(post_id, "instagram", lambda: at("10:00"))
    net.containers["c0"]["got"] += VIDEO[:1000]  # the fake refuses a part that begins anywhere else

    async def pace(size):
        paced.append(size)
    monkeypatch.setattr(posting, "pace", pace)
    got = await finish("instagram", post_id)
    assert (got["state"], got["warning"], len(net.containers)) == ("done", None, 1)
    assert sum(paced) == len(VIDEO) - 1000


@pytest.mark.asyncio
async def test_instagram_an_upload_that_never_gets_through_has_failed_for_certain(net):
    net.say = {"/rupload/c0": [(503, {})] * 99}
    got = await finish("instagram")
    assert got["state"] == "failed" and "breaking off" in got["error"]
    assert len(net.say["/rupload/c0"]) == 99 - posting.MAX_TRIES and not net.published


@pytest.mark.asyncio
async def test_instagram_an_upload_that_is_always_limited_has_failed_for_certain(net):
    net.say = {"/rupload/c0": [(429, {})] * 99}
    got = await finish("instagram")
    assert got["state"] == "failed" and "too many calls" in got["error"]
    assert len(net.say["/rupload/c0"]) == 99 - post_common.LIMITED_MOST - 1 and not net.published


@pytest.mark.asyncio
@pytest.mark.parametrize("status, most", [(503, posting.MAX_TRIES - 1), (429, post_common.LIMITED_MOST)])
async def test_instagram_getting_further_starts_the_counts_again(net, monkeypatch, status, most):
    """As often as allowed, then a part arrives, then as often again."""
    net.say, real, asked = {"/rupload/c0": [(status, {})] * (2 * most)}, net.answer, []

    def answer(request, body):
        if "video_status" in request.query.get("fields", ""):
            asked.append(1)
            if len(asked) == most:
                net.containers["c0"]["got"] += VIDEO[:1000]
        return real(request, body)
    monkeypatch.setattr(net, "answer", answer)
    got = await finish("instagram")
    assert (got["state"], len(asked), len(net.containers)) == ("done", 2 * most, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["ERROR", "EXPIRED"])
async def test_instagram_a_container_found_dead_after_a_break_is_made_again(net, status):
    net.say = {"/rupload/c0": [(503, {})], "v27.0/c0": [(200, {"status_code": status})]}
    got = await finish("instagram")
    assert (got["state"], got["warning"], len(net.published), len(net.containers)) == ("done", None, 1, 2)
    assert "cover_url" in net.containers["c1"]


@pytest.mark.asyncio
async def test_instagram_refused_and_limited_uploads(net):
    no = (400, {"debug_info": {"retriable": False, "type": "ProcessingFailedError", "message": "bad video"}})
    net.say = {f"/rupload/c{n}": [no] for n in range(3)}
    got = await finish("instagram")
    assert (got["state"], got["error"], len(net.containers)) == ("failed", "Instagram refused it: bad video (400)", 3)
    net.containers.clear()
    net.say = {"/rupload/c0": [(429, {}), (401, {})]}
    posting.retry(1, "instagram", at("10:00"))
    got = await finish("instagram", 1)
    assert got["state"] == "failed" and "Connect Instagram" in got["error"] and len(net.containers) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("uri", ["https://rupload.facebook.com.evil.example/x", "https://rupload.facebook.com@evil.example/x",
                                 "http://rupload.facebook.com/x"])
async def test_instagram_the_token_goes_to_no_other_address(net, monkeypatch, uri):
    monkeypatch.setattr(post_instagram, "UPLOAD", "https://rupload.facebook.com/")
    real, sent = post_common.send, []

    async def send(method, url, **kw):
        sent.append(url)
        return await real(method, url, **kw)
    monkeypatch.setattr(post_common, "send", send)
    net.say = {"/17/media": [(200, {"id": "c0", "uri": uri})] * 3}
    got = await finish("instagram")
    assert got["state"] == "failed" and "not Meta's" in got["error"]
    assert sent == [f"{net.base}/ig/v27.0/17/media"] * 3


@pytest.mark.asyncio
async def test_instagram_a_redirect_of_the_upload_is_not_followed(net):
    net.say = {f"/rupload/c{n}": [(302, {"_headers": {"Location": f"{net.base}/elsewhere"}})] for n in range(3)}
    assert (await finish("instagram"))["state"] == "failed"
    assert not [p for _, p in net.calls if "elsewhere" in p]


# --- logins ------------------------------------------------------------------------------------

async def connect(client, platform):
    r = await client.get(f"/auth/{platform}/login", headers=H(), allow_redirects=False)
    state = re.search(r"state=([^&]+)", r.headers["Location"])[1]
    cookie = f"{H()['Cookie']}; {oauth_state.cookie_name(platform)}={oauth_state.seal(platform, state)}"
    return r.headers["Location"], lambda s=state: client.get(
        f"/auth/{platform}/callback?code=c0de&state={s}", headers={"Cookie": cookie}, allow_redirects=False)


@pytest_asyncio.fixture
async def client(net):
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


@pytest.mark.asyncio
async def test_logins_are_the_owners_only(client):
    for path in ("youtube/login", "youtube/callback", "instagram/login", "instagram/callback"):
        r = await client.get(f"/auth/{path}?code=x&state=y", allow_redirects=False)
        assert r.status in (302, 401) and "google" not in r.headers.get("Location", "") and "facebook" not in r.headers.get(
            "Location", "")


@pytest.mark.asyncio
async def test_connect_youtube(net, client):
    where, back = await connect(client, "youtube")
    assert "access_type=offline" in where and "yt-analytics.readonly" in where and "redirect_uri=https://hub.example/auth/youtube/callback&" in where
    tokens = {"access_token": "yt-access", "refresh_token": "yt-refresh-new"}
    assert (await back("wrong")).status == 400
    net.say = {"/token": [(200, tokens | {"scope": post_youtube.SCOPES[0]})]}
    assert "tick every box" in (await (await back()).json())["error"]
    net.say = {"/token": [(200, tokens | {"scope": " ".join(post_youtube.SCOPES)})],
               "/yt/channels": [(200, {"items": [{"snippet": {"title": "DualBladeX"}}]})]}
    assert (await back()).status == 400  # a state counts once
    assert config.get("youtube_refresh_token") == "yt-refresh"
    r = await (await connect(client, "youtube"))[1]()
    assert (r.status, r.headers["Location"], config.get("youtube_refresh_token")) == (302, "/reels", "yt-refresh-new")
    got = await (await client.get("/api/reels/posting", headers=H())).json()
    assert got["connected"] and got["accounts"]["youtube"] == {
        "connected": True, "name": "DualBladeX", "ok": None, "checked_at": None}


ONE = {"data": [{"id": "99", "username": "dualbladex"}], "paging": {}}
GRANTED = {"data": [{"permission": p, "status": "granted"} for p in post_instagram.PERMISSIONS]}


def meta_says(code=None, accounts=ONE, permissions=GRANTED):
    return {"/oauth/access_token": [(200, code or {"access_token": "ig-token-new", "token_type": "bearer"})],
            "/me/assigned_instagram_accounts": [accounts if isinstance(accounts, tuple) else (200, accounts)],
            "/me/permissions": [permissions if isinstance(permissions, tuple) else (200, permissions)]}


@pytest.mark.asyncio
async def test_connect_instagram(net, client):
    config._data["instagram_config_id"] = ""
    r = await client.get("/auth/instagram/login", headers=H(), allow_redirects=False)
    assert r.status == 400 and "instagram_config_id" in (await r.json())["error"]
    config._data["instagram_config_id"] = "77"
    net.say = meta_says()
    where, back = await connect(client, "instagram")
    assert where.startswith("https://www.facebook.com/dialog/oauth?client_id=5&") and "config_id=77" in where and "scope" not in where
    r = await back()
    assert (r.status, r.headers["Location"], db.meta_get("instagram_user_id")) == (302, "/reels", "99")
    assert config.get("instagram_access_token") == "ig-token-new"
    assert posting.accounts()["instagram"] == {
        "connected": True, "name": "dualbladex", "ok": None, "checked_at": None}
    # Meta's app, by POST: the secret and the code are in the body only.
    assert net.calls[0] == ("POST", "/ig/v27.0/oauth/access_token") and net.addresses[0] == net.calls[0][1]
    assert net.bodies[net.calls[0][1]] == (b"client_id=5&client_secret=app-secret&redirect_uri=https%3A%2F%2Fhub.example%2Fauth%2F"
                                          b"instagram%2Fcallback&code=c0de")
    post_instagram.warn_of_the_end(time.time() + 9999 * 86400)
    assert "posting_login" not in str(dms())  # no expires_in: it never ends


@pytest.mark.asyncio
@pytest.mark.parametrize("answers, words", [
    ({"code": {"error": {"code": 1}}}, "Meta app ID and secret"),
    ({"accounts": {"data": []}}, "No Instagram account"),
    ({"accounts": {"data": [{"id": "1"}, {"id": "2"}]}}, "only the one"),
    ({"accounts": (400, {"error": {"code": 10, "message": "App is missing it"}})}, "App is missing it"),
    ({"accounts": (400, {"error": {"code": 190}})}, "instagram_basic"),
    ({"permissions": {"data": GRANTED["data"][:2] + [{"permission": "instagram_manage_insights", "status": "declined"}]}},
     "missing: instagram_manage_insights."),
], ids=["refused", "none", "two", "not allowed", "bad token", "permission"])
async def test_connect_instagram_says_what_is_wrong_and_keeps_the_old_login(net, client, answers, words):
    net.say = meta_says(**answers)
    r = await (await connect(client, "instagram"))[1]()
    assert r.status == 400 and words in (await r.json())["error"]
    assert (config.get("instagram_access_token"), db.meta_get("instagram_user_id")) == ("ig-token", "17")


@pytest.mark.asyncio
@pytest.mark.parametrize("unknown", [(400, {"error": {"code": 100}}), (500, {}), {"data": []},
                                     {"data": [{"permission": "public_profile", "status": "granted"}]}])
async def test_connect_instagram_when_the_permissions_cannot_be_known(net, client, unknown):
    net.say = meta_says(permissions=unknown)
    assert (await (await connect(client, "instagram"))[1]()).status == 302


@pytest.mark.asyncio
async def test_an_instagram_login_that_ends_is_told_a_week_ahead_once_a_day(net, client):
    net.say = meta_says(code={"access_token": "ig-token", "expires_in": 60 * 86400})
    await (await connect(client, "instagram"))[1]()
    ends = float(db.meta_get("instagram_token_ends"))
    assert abs(ends - time.time() - 60 * 86400) < 60
    await post_stats.work(ends - 7 * 86400 - 60)
    assert dms() == []
    for now in (ends - 6 * 86400, ends - 6 * 86400 + 1, ends + 86400):
        await post_stats.work(now)
    told = [r["content"] for r in db.get().execute("SELECT content FROM dm_outbox ORDER BY id")]
    assert len(told) == 2 and " ends on " in told[0] and "stopped working" in told[1] and "/auth/instagram/login" in told[0]


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["timeout", "refused", "400", "bad json", "redirect"])
@pytest.mark.parametrize("which", ["oauth/access_token", "me/assigned_instagram_accounts", "me/permissions"])
async def test_a_connect_that_goes_wrong_never_shows_a_secret(net, client, monkeypatch, caplog, which, fault):
    asked, raised, real = [], [], post_common.send
    fine = {end: answers[0][1] for end, answers in meta_says().items()}

    async def answer(request):
        asked.append(request.path_qs)
        told = f"{request.url} {(await request.read()).decode()} {request.headers.get('Authorization')}"
        if not request.path.endswith(which):
            return web.json_response(next(d for end, d in fine.items() if request.path.endswith(end)))
        if fault == "timeout":
            await asyncio.sleep(1)
        if fault == "redirect":
            return web.Response(status=302, headers={"Location": "/elsewhere"})
        if fault == "bad json":
            return web.Response(text=f"<html>{told}")
        return web.json_response({"error": {"code": 100, "message": "Bad call", "type": told}}, status=400)

    async def send(method, url, **kw):
        if url.endswith(which) and fault == "timeout":
            kw["timeout"] = aiohttp.ClientTimeout(total=0.1)
        if url.endswith(which) and fault == "refused":
            url = f"http://127.0.0.1:1/{which}"
        try:
            return await real(method, url, **kw)
        except Exception as e:
            raised.append(e)
            raise

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", answer)
    graph = TestServer(app)
    await graph.start_server()
    base = str(graph.make_url("")).rstrip("/")
    monkeypatch.setattr(post_instagram, "GRAPH", base)
    monkeypatch.setattr(post_common, "send", send)
    caplog.set_level(logging.CRITICAL, "aiohttp.access")  # the pretend Instagram's own log
    caplog.set_level(logging.DEBUG)  # last: it sets the level of what is captured too
    r = await (await connect(client, "instagram"))[1]()
    shown = await r.text() + str(r.headers)
    await graph.close()
    # Permissions that cannot be read do not stop the connect.
    assert r.status == (302 if which == "me/permissions" else 502 if raised else 400)
    assert config.get("instagram_access_token") == ("ig-token-new" if which == "me/permissions" else "ig-token")
    # Asked once, no secret in an address, and a redirect is not followed.
    assert len([a for a in asked if which in a]) == (fault != "refused") and "elsewhere" not in str(asked)
    assert not [x for x in (*SECRETS, "c0de") if x in str(asked)]
    assert len(raised) == (fault in ("timeout", "refused")) and not [e for e in raised if e.__context__ or e.__cause__]
    shown += caplog.text + repr(raised) + str([(r.msg, r.args) for r in caplog.records])
    assert not [x for x in (*SECRETS, "client_secret", base) if x in shown]


# --- is the login working? ---------------------------------------------------------------------

CHANNEL = (200, {"items": [{"snippet": {"title": "DualBladeX"}}]})
USER = (200, {"id": "17", "username": "dualbladex"})


async def check(client, platform, headers=None):
    r = await client.post(f"/api/reels/posting/accounts/{platform}/check", headers=headers or H())
    return r.status, await r.json()


async def shown(client, platform):
    a = (await (await client.get("/api/reels/posting", headers=H())).json())["accounts"][platform]
    return a["ok"], a["checked_at"], a["name"]


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, say, name, calls", [
    ("youtube", {"/yt/channels": [CHANNEL]}, "DualBladeX", [("POST", "/token"), ("GET", "/yt/channels")]),
    ("instagram", {"/v27.0/17": [USER], "/me/permissions": [(200, GRANTED)]}, "dualbladex",
     [("GET", "/ig/v27.0/17"), ("GET", "/ig/v27.0/me/permissions")])])
async def test_a_check_asks_once_reads_only_and_is_kept(net, client, monkeypatch, platform, say, name, calls):
    if platform == "youtube":
        await post_youtube.access_token()  # one in memory proves nothing: the check gets a fresh one
        net.calls.clear()
    assert await shown(client, platform) == (None, None, None)
    net.say = dict(say)
    (status, got), again = await asyncio.gather(check(client, platform), check(client, platform))
    assert status == 200 and again == (200, got) and net.calls == calls
    assert got == {"ok": True, "name": name, "checked_at": pytest.approx(time.time(), abs=5), "error": None}
    assert await shown(client, platform) == (True, got["checked_at"], name)
    monkeypatch.setattr(post_common, "CHECK_EVERY_S", 0)
    net.say = {"/token": [(503, {})], "/v27.0/17": [(503, {})]}
    _, got = await check(client, platform)
    assert (got["ok"], got["name"]) == (None, name) and "no usable answer" in got["error"] and len(net.calls) == len(calls) + 1
    assert await shown(client, platform) == (None, got["checked_at"], name)


@pytest.mark.asyncio
@pytest.mark.parametrize("platform, say, ok, words", [
    ("youtube", {"/token": [(400, {"error": "invalid_grant"})]}, False, "Connect it again"),
    ("youtube", {"/yt/channels": [(401, {}), (401, {})]}, False, "Connect it again"),
    ("youtube", {"/yt/channels": [(200, {"kind": "list"})]}, False, "no YouTube channel"),
    ("youtube", {"/yt/channels": [(403, {"error": {"message": "Off", "errors": [{"reason": "accessNotConfigured"}]}})]}, False, "Off"),
    ("youtube", {"/yt/channels": [(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}})]}, None, "no usable answer"),
    ("youtube", {"/yt/channels": [(429, {})]}, None, "too many calls"),
    ("youtube", {"/yt/channels": [(302, {})]}, None, "no usable answer"),
    ("youtube", {"/yt/channels": [(200, {})]}, None, "no usable answer"),
    ("instagram", {"/v27.0/17": [(400, {"error": {"code": 190}})]}, False, "Connect it again"),
    ("instagram", {"/v27.0/17": [(400, {"error": {"code": 10, "message": "Not allowed"}})]}, False, "Not allowed"),
    ("instagram", {"/v27.0/17": [(302, {})]}, None, "no usable answer"),
    ("instagram", {"/v27.0/17": [USER], "/me/permissions": [(200, {"data": GRANTED["data"][:2]})]}, False,
     "missing: instagram_manage_insights"),
    ("instagram", {"/v27.0/17": [USER], "/me/permissions": [(200, {"data": []})]}, None, "no usable answer"),
    ("instagram", {"/v27.0/17": [USER], "/me/permissions": [(400, {"error": {"code": 100}})]}, None, "no usable answer"),
    ("instagram", {"/v27.0/17": [USER], "/me/permissions": [(400, {"error": {"code": 4}})]}, None, "too many calls"),
])
async def test_a_check_tells_a_lost_login_from_no_answer(net, client, platform, say, ok, words):
    net.say = {end: list(answers) for end, answers in say.items()}
    _, got = await check(client, platform)
    assert got["ok"] is ok and words in got["error"] and not [x for x in SECRETS if x in str(got)]
    assert (await shown(client, platform))[:2] == (ok, got["checked_at"])


@pytest.mark.asyncio
async def test_a_new_login_clears_the_check_even_one_still_running(net, client):
    net.say = {"/token": [(400, {"error": "invalid_grant"})]}
    assert (await check(client, "youtube"))[1]["ok"] is False
    post_common.save_login("youtube", "youtube_refresh_token", "yt-refresh", "New")
    assert await shown(client, "youtube") == (None, None, "New")

    async def ask():
        post_common.save_login("youtube", "youtube_refresh_token", "yt-refresh", "Newer")
        raise post_common.LoginLost
    got = await post_common.check("youtube", ask)
    assert (got["ok"], got["name"]) == (None, "Newer") and await shown(client, "youtube") == (None, None, "Newer")
    net.say = {"/yt/channels": [CHANNEL]}
    assert (await check(client, "youtube"))[1]["ok"] is True  # at once, though less than 10 s passed


@pytest.mark.asyncio
async def test_a_check_is_the_owners_and_needs_a_login(net, client):
    assert (await check(client, "youtube", {"X-Reels-Secret": SECRET}))[0] == 401
    config._data["reel_reviewer_usernames"] = ["friend"]
    assert (await check(client, "youtube", H("friend", "reviewer")))[0] == 403
    config._data["youtube_refresh_token"] = ""
    _, got = await check(client, "youtube")
    assert (got["ok"], got["checked_at"]) == (False, None) and "not connected" in got["error"] and net.calls == []


# --- statistics --------------------------------------------------------------------------------

HOUR = 3600


def posted(**ids):
    post_id = start()
    posting._c().execute("UPDATE reel_post_platforms SET state='done', posted_at=?", (at("10:00"),))
    for platform, remote in ids.items():
        posting._c().execute("UPDATE reel_post_platforms SET remote_id=? WHERE platform=?", (remote, platform))
    return post_id


def shots(platform):
    return posting.posts(snapshots=True)[0]["platforms"][platform]["snapshots"]


@pytest.fixture
def only_48(monkeypatch):
    monkeypatch.setattr(post_stats, "AGES", (48,))
    monkeypatch.setattr(post_stats, "_NIGHT", {})  # these tests count the questions of the snapshots


@pytest.mark.asyncio
async def test_snapshots_at_five_ages(net):
    posted(youtube="vid12345678", instagram="m1")
    await post_stats.work(at("10:00") + 23 * HOUR)
    assert shots("youtube") == shots("instagram") == []
    for h in (24, 48, 96, 168, 672, 900):
        await post_stats.work(at("10:00") + h * HOUR)
    assert [s["age_h"] for s in shots("youtube")] == [s["age_h"] for s in shots("instagram")] == [24, 48, 96, 168, 672]
    yt, ig = shots("youtube")[0]["values"], shots("instagram")[0]["values"]
    assert yt["engagedViews"] == 7 and yt["countries"] == [{"country": 7, "views": 7, "engagedViews": 7, "estimatedMinutesWatched": 7}]
    assert len(yt["retention"][0]) == 6 and yt["age_gender"] == [{"ageGroup": 7, "gender": 7, "viewerPercentage": 7}]
    assert ig["views"] == 0 and ig["reposts"] is None and ig["follows"] is None  # a real 0 stays 0, a refusal is null
    assert net.reports[0]["filters"] == "video==vid12345678" and len(net.reports) == 5 * 7
    assert (net.reports[0]["startDate"], net.reports[0]["endDate"]) == ("2026-12-28", "2026-12-30")


@pytest.mark.asyncio
async def test_a_post_older_than_an_age_gets_it_from_youtube_only(net):
    posted(youtube="vid12345678", instagram="m1")
    net.stats = {"viewCount": "9999"}  # the number of now is not that age's
    await post_stats.work(at("10:00") + 240 * HOUR)
    yt, ig = shots("youtube"), shots("instagram")
    assert [s["age_h"] for s in yt] == [s["age_h"] for s in ig] == [24, 48, 96, 168]
    assert {s["values"]["views"] for s in yt} == {7} and net.reports[0]["endDate"] == "2026-12-30"
    assert {v for s in ig for v in s["values"].values()} == {None}
    assert not [c for c in net.calls if c[1] == "/yt/videos" or c[1].endswith("/insights")]


@pytest.mark.asyncio
@pytest.mark.parametrize("false_zero", (False, True))
@pytest.mark.parametrize("hours", (6 * 24 - 0.5, 240))  # the last hour of the six days, and long after them
@pytest.mark.parametrize("say", ([(503, {})], [None, *[(429, {})] * 7, None], [None, None, (503, {}), None]))
@pytest.mark.usefixtures("only_48")
async def test_a_late_try_without_an_answer_is_made_again(net, say, hours, false_zero):
    post_id, t = posted(youtube="vid12345678"), at("10:00") + (48 + hours) * HOUR
    if false_zero:
        old = dict.fromkeys(post_stats.NAMES["youtube"]) | dict.fromkeys(post_stats.TOTALS, 0)
        raw = {"open": False, "reports": {"totals": {"rows": [[0]]}}}
        posting._c().execute("INSERT INTO reel_stats VALUES (?,'youtube',48,?,?,?)",
                             (post_id, t - 9 * HOUR, json.dumps(old), json.dumps(raw)))
    net.say = {"/reports": list(say)}  # unanswered: the newest day; every report; only the retention
    for later in (0, 60):  # every hour, not every tick
        await post_stats.work(t + later)
        assert None in shots("youtube")[0]["values"].values()
    await post_stats.work(t + HOUR)
    assert set(map(bool, shots("youtube")[0]["values"].values())) == {True}
    calls = len(net.calls)
    await post_stats.work(t + 2 * HOUR)
    assert len(net.calls) == calls  # settled


@pytest.mark.asyncio
@pytest.mark.parametrize("say, views", (([(503, {})] * 9999, None), ([*[(503, {})] * 24, None], 7)))
@pytest.mark.usefixtures("only_48")
async def test_late_tries_end(net, say, views):
    posted(youtube="vid12345678")
    net.say = {"/reports": say}  # nothing ever; only the newest day never, so the last try takes what has views
    for h in range(240, 300):
        await post_stats.work(at("10:00") + h * HOUR)
    assert len([c for c in net.calls if c[1] == "/reports"]) == 24 + 7
    shot = shots("youtube")[0]
    assert (shot["taken_at"], shot["values"]["views"]) == (at("10:00") + 263 * HOUR, views)


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_48")
async def test_a_refused_report_is_skipped_alone_and_a_late_one_asked_again(net):
    posted(youtube="vid12345678")
    refuse = (400, {"error": {"message": "The query is not supported.", "errors": [{"reason": "badRequest"}]}})
    empty = (200, {"columnHeaders": [{"name": "views"}]})
    # The newest day (as usual), totals, retention (twice: with all and with fewer metrics), traffic sources, countries, then
    # as usual.
    net.say = {"/reports": [None, empty, refuse, refuse, (429, {}), refuse, None]}
    t = at("10:00") + 48 * HOUR
    await post_stats.work(t)
    v = shots("youtube")[0]["values"]
    assert [v[k] for k in ("views", "likes", "retention", "traffic_sources", "countries")] == [None] * 5 and v["devices"]
    net.say, net.reports = {}, []
    await post_stats.work(t + 60)
    assert net.reports == []  # every hour, not every tick
    await post_stats.work(t + HOUR)
    v = shots("youtube")[0]["values"]
    assert v["views"] == 7 and v["traffic_sources"] and v["countries"] is None and len(net.reports) == 2
    await post_stats.work(t + 2 * HOUR)
    assert len(net.reports) == 2  # settled


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_48")
async def test_asking_ends(net):
    posted(youtube="vid12345678", instagram="m1")
    net.say = {"/reports": [(200, {})] * 9999, "/insights": [(200, {})] * 9999}
    for h in range(48, 48 + 150):
        await post_stats.work(at("10:00") + h * HOUR)
    assert 9999 - len(net.say["/insights"]) == 24 * 3  # Instagram for a day
    assert 9999 - len(net.say["/reports"]) == 6 * 24 + 7  # YouTube's newest day for six, the reports once at the end
    assert len([c for c in net.calls if c[1] == "/yt/videos"]) == 24
    assert set(shots("youtube")[0]["values"].values()) == set(shots("instagram")[0]["values"].values()) == {None}


LIVE = {"viewCount": "1213", "likeCount": "40", "commentCount": "0"}


@pytest.mark.asyncio
async def test_youtube_is_live_first_and_analytics_once_its_days_are_there(net, monkeypatch):
    monkeypatch.setattr(post_stats, "AGES", (48, 96))
    posted(youtube="vid12345678")
    net.stats, net.newest, net.zero = LIVE, "2026-12-30", True
    t = at("10:00")
    await post_stats.work(t + 48 * HOUR)
    v = shots("youtube")[0]["values"]
    assert (v["views"], v["likes"], v["comments"]) == (1213, 40, 0)
    assert {x for k, x in v.items() if k not in ("views", "likes", "comments")} == {None} and net.reports == []
    net.stats = {"viewCount": "9999"}  # this age has its numbers already
    await post_stats.work(t + 49 * HOUR)
    assert shots("youtube")[0]["values"] == v and len(net.days) == 2
    await post_stats.work(t + 96 * HOUR)  # two ages in one pass: one question for the newest day
    assert [s["values"]["views"] for s in shots("youtube")] == [1213, 9999] and len(net.days) == 3 and net.reports == []
    net.newest, net.zero = "2026-12-31", False  # the last day of the first age, not of the second
    await post_stats.work(t + 97 * HOUR)
    first, second = (s["values"] for s in shots("youtube"))
    assert (first["views"], first["likes"], first["shares"], second["views"], second["shares"]) == (7, 7, 7, 9999, None)
    assert first["countries"] and {q["endDate"] for q in net.reports} == {"2026-12-31"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_48")
async def test_analytics_without_views_never_replaces_a_live_number(net):
    posted(youtube="vid12345678")
    net.stats, net.zero = LIVE, True
    t = at("10:00") + 48 * HOUR
    await post_stats.work(t)
    v = shots("youtube")[0]["values"]
    assert (v["views"], v["likes"], v["shares"]) == (1213, 40, None)
    net.say = {"/reports": [None, (200, {"columnHeaders": [{"name": "views"}, {"name": "likes"}, {"name": "shares"}],
                                         "rows": [[1200, None, 2]]}), None]}
    await post_stats.work(t + HOUR)
    v = shots("youtube")[0]["values"]
    assert (v["views"], v["likes"], v["shares"]) == (1200, 40, 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("zero", (True, False))
@pytest.mark.usefixtures("only_48")
async def test_after_six_days_only_what_has_views_is_taken(net, zero):
    posted(youtube="vid12345678")
    net.newest, net.zero = "2026-12-30", zero
    t = at("10:00") + 48 * HOUR
    await post_stats.work(t + 25 * HOUR)  # too late for the live numbers
    assert not [c for c in net.calls if c[1] == "/yt/videos"] and net.reports == []
    await post_stats.work(t + 6 * 24 * HOUR + 60)  # the hub was off in the last hour
    v = shots("youtube")[0]["values"]
    assert (v["views"], v["shares"], bool(v["countries"])) == ((None, None, False) if zero else (7, 7, True))


@pytest.mark.asyncio
@pytest.mark.parametrize("hours, is_open, views", ((3, True, 1213), (30, False, 7), (900, False, 7)))
async def test_a_false_zero_of_before_heals(net, monkeypatch, hours, is_open, views):
    monkeypatch.setattr(post_stats, "AGES", (48,))
    post_id = posted(youtube="vid12345678")
    t = at("10:00") + 48 * HOUR
    old = dict.fromkeys(post_stats.NAMES["youtube"]) | dict.fromkeys(post_stats.TOTALS, 0)
    raw = {"open": is_open, "reports": {"totals": {"rows": [[0]]}, "countries": {"rows": []}}}
    posting._c().execute("INSERT INTO reel_stats VALUES (?,'youtube',48,?,?,?)", (post_id, t, json.dumps(old), json.dumps(raw)))
    net.stats, net.newest = LIVE, "2026-12-30" if is_open else "2027-01-02"
    await post_stats.work(t + hours * HOUR)
    v = shots("youtube")[0]["values"]
    assert v["views"] == views and v["shares"] == (None if is_open else 7)


@pytest.mark.asyncio
async def test_a_real_zero_is_settled(net, monkeypatch):
    monkeypatch.setattr(post_stats, "AGES", (48,))
    posted(youtube="vid12345678")
    net.zero, t = True, at("10:00") + 48 * HOUR
    for h in (30, 6 * 24 - 0.5, 200, 300):
        await post_stats.work(t + h * HOUR)
    assert shots("youtube")[0]["values"]["views"] == 0 and len(net.days) == 2


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_48")
async def test_one_unknown_metric_does_not_cost_the_others(net):
    posted(instagram="m1")
    net.say = {"/insights": [(400, {"error": {"code": 100, "message": "metric[9] must be"}}), None]}
    await post_stats.work(at("10:00") + 48 * HOUR)
    v = shots("instagram")[0]["values"]
    assert v["views"] == v["reels_skip_rate"] == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_48")
async def test_a_lost_login_writes_nothing_and_tells_the_owner(net):
    posted(youtube="vid12345678", instagram="m1")
    net.say = {"/token": [(400, {})]}
    t = at("10:00") + 48 * HOUR
    await post_stats.work(t)
    assert shots("youtube") == [] and shots("instagram") and "posting_login:youtube:" in str(dms())
    await post_stats.work(t + HOUR)
    assert shots("youtube")[0]["values"]["views"] == 7


@pytest.mark.asyncio
@pytest.mark.usefixtures("only_48")
async def test_a_pasted_link_is_enough_for_statistics(net):
    posted()
    net.published = [{"id": "m1", "permalink": "https://www.instagram.com/reel/AbC/"}]
    c = posting._c()
    c.execute("UPDATE reel_post_platforms SET url='https://youtu.be/vid12345678?si=1' WHERE platform='youtube'")
    c.execute("UPDATE reel_post_platforms SET url='https://www.instagram.com/dualbladex/reel/AbC/?x=1' WHERE platform='instagram'")
    await post_stats.work(at("10:00") + 48 * HOUR)
    assert shots("youtube")[0]["values"]["views"] == 7 and shots("instagram")[0]["values"]["views"] == 0


# --- every night -------------------------------------------------------------------------------

@pytest.fixture
def nights(monkeypatch):
    monkeypatch.setattr(post_stats, "AGES", ())


def nightly(platform):
    return {n["day"]: n for n in posting.posts(snapshots=True)[0]["platforms"][platform]["nightly"]}


def insights(net):
    return len([c for c in net.calls if c[1].endswith("/insights")])


@pytest.mark.asyncio
@pytest.mark.usefixtures("nights")
async def test_every_night_once_for_a_new_and_an_old_post(net):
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
    assert list(nightly("youtube")) == list(nightly("instagram")) == ["2026-12-30", "2026-12-31"]


@pytest.mark.asyncio
@pytest.mark.parametrize("h, days", ((22.99, []), (23, ["2026-12-30"]), (24, ["2026-12-30"]), (28.99, ["2026-12-30"]), (29, [])))
@pytest.mark.usefixtures("nights")
async def test_the_hub_was_off_at_eleven(net, h, days):
    posted(youtube="vid12345678", instagram="m1")
    net.stats = LIVE
    await post_stats.work(at("00:00") + h * HOUR)
    assert list(nightly("youtube")) == list(nightly("instagram")) == days


@pytest.mark.asyncio
@pytest.mark.usefixtures("nights")
async def test_a_post_after_midnight_begins_the_next_evening(net):
    posted(youtube="vid12345678", instagram="m1")
    posting._c().execute("UPDATE reel_post_platforms SET posted_at=?", (at("00:10", 31),))
    await post_stats.work(at("01:00", 31))
    assert net.calls == []


@pytest.mark.asyncio
@pytest.mark.usefixtures("nights")
async def test_no_answer_stays_missing_and_is_asked_every_hour_until_five(net):
    posted(youtube="vid12345678", instagram="m1")
    net.say, t = {"/insights": [(503, {})] * 9999}, at("23:00")  # and YouTube does not know the video
    for m in range(0, 23 * 60, 10):
        await post_stats.work(t + m * 60)
    assert nightly("youtube") == nightly("instagram") == {}
    assert len(net.asked) == 6 and insights(net) == 6 * 3


@pytest.mark.asyncio
@pytest.mark.usefixtures("nights")
async def test_part_of_an_answer_is_kept_and_only_the_rest_asked_again(net):
    posted(youtube="vid12345678", instagram="m1")
    net.stats, net.gone, t = LIVE, {"vid12345678"}, at("23:00")
    net.say = {"/insights": [(200, {"data": [{"name": "views", "values": [{"value": 5}]}]}), (429, {}), None]}
    await post_stats.work(t)
    assert nightly("youtube") == {} and nightly("instagram")["2026-12-30"]["values"] == {"views": 5, "follows": None}
    net.gone = set()
    await post_stats.work(t + HOUR)
    assert nightly("youtube")["2026-12-30"]["taken_at"] == t + HOUR
    v = nightly("instagram")["2026-12-30"]["values"]
    assert len(v) == 12 and v["views"] == 5 and v["reach"] == 0 and v["reposts"] is None
    calls = len(net.calls)
    await post_stats.work(t + 2 * HOUR)
    assert len(net.calls) == calls


@pytest.mark.asyncio
@pytest.mark.usefixtures("nights")
async def test_nightly_refusal_and_lost_login(net):
    posted(youtube="vid12345678", instagram="m1")
    net.stats, t = LIVE, at("23:00")
    net.say = {"/token": [(400, {})], "/insights": [(400, {"error": {"code": 100, "message": "gone"}})] * 9999}
    await post_stats.work(t)
    assert nightly("youtube") == {} and "posting_login:youtube:" in str(dms())
    assert set(nightly("instagram")["2026-12-30"]["values"].values()) == {None}  # settled, as in the snapshots
    calls = insights(net)
    await post_stats.work(t + HOUR)
    assert nightly("youtube")["2026-12-30"]["values"]["views"] == 1213 and insights(net) == calls


@pytest.mark.asyncio
async def test_youtube_is_asked_fifty_at_a_time(net):
    post_id = posted(youtube="vid12345678")
    rows = [{"post_id": post_id, "platform": "youtube", "remote_id": f"v{i}", "url": None, "so_far": None} for i in range(51)]
    await post_stats._youtube_night("2026-12-30", rows, at("23:00"))
    assert [len(ids) for ids in net.asked] == [50, 1]


@pytest.mark.asyncio
async def test_a_silent_instagram_is_left_alone_after_three_posts(net):
    post_id = posted(instagram="m1")
    net.say = {"/insights": [(503, {})] * 9999}
    rows = [{"post_id": post_id, "platform": "instagram", "remote_id": "m1", "url": None, "so_far": None, "posted_at": 1}] * 9
    await post_stats._instagram_night("2026-12-30", rows, at("23:00"))
    assert insights(net) == 3 * 3


# --- screenshots -------------------------------------------------------------------------------

def picture(kind, colour="red"):
    out = io.BytesIO()
    Image.new("RGB", (90, 160), colour).save(out, kind)
    return out.getvalue()


@pytest.mark.asyncio
async def test_screenshots(net, client):
    post_id = start()
    base = f"/api/reels/posts/{post_id}"

    async def add(raw, platform="instagram", headers=None):
        r = await client.post(f"{base}/{platform}/screenshots", data=raw, headers=headers or H())
        return r.status, await r.json()
    assert (await add(picture("PNG")))[1]["kind"] == "state"  # not posted yet
    posting._c().execute("UPDATE reel_post_platforms SET state='done', posted_at=5")
    status, got = await add(picture("PNG"))
    assert status == 200 and (await add(picture("PNG")))[1] == got and len(got["screenshots"]) == 1
    shot = got["screenshots"][0]
    assert (shot["platform"], shot["read_from_screenshot"]) == ("instagram", None)
    for raw, code in ((b"<svg/>", 400), (picture("GIF"), 400), (picture("PNG")[:-40], 400), (b"x" * 10_000_000, 413)):
        assert (await add(raw))[0] == code
    r = await client.get(shot["url"], headers=H())
    assert (r.content_type, await r.read()) == ("image/png", picture("PNG"))
    agent = shot["url"].replace("/api/reels/", "/api/reels-agent/")
    assert (await client.get(agent)).status == 401 and (await client.get(agent, headers=AGENT)).status == 200
    assert (await client.put(f"{agent}/values", json={"values": [1]}, headers=AGENT)).status == 400
    for bad in ("NaN", "Infinity", "-Infinity", "1e999", '[1, {"b": NaN}]'):
        r = await client.put(f"{agent}/values", data='{"values": {"x": %s}}' % bad,
                             headers={**AGENT, "Content-Type": "application/json"})
        assert r.status == 400 and "NaN" in (await r.json())["error"]
    assert posting.screenshots(post_id)[0]["read_from_screenshot"] is None
    assert (await client.put(f"{agent}/values", json={"values": {"skip_rate": 41.5}}, headers=AGENT)).status == 200
    got = (await (await client.get("/api/reels-agent/statistics", headers=AGENT)).json())["posts"][0]
    assert got["screenshots"][0]["read_from_screenshot"] == {"skip_rate": 41.5} and got["platforms"]["instagram"]["snapshots"] == []
    for i in range(7):
        assert (await add(picture("WEBP" if i % 2 else "JPEG", (i * 30, 0, 0)), "youtube"))[0] == 200
    assert (await add(jpeg()))[1]["kind"] == "full"
    r = await client.delete(shot["url"], headers=H())
    assert len((await r.json())["screenshots"]) == 7 and (await client.get(shot["url"], headers=H())).status == 404
    assert not posting.screenshot_path(post_id, shot["id"]).exists()
    monkey = {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session('asha', 'reviewer')}"}
    config._data["reel_reviewer_usernames"] = ["asha"]
    assert (await add(jpeg(), headers=monkey))[0] == 403 and (await client.get(shot["url"], headers=monkey)).status == 403
