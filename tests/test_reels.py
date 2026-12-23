"""Reel ratings: who gets in, blind ratings, the video route and the pipeline's side."""
import json

import pytest
import pytest_asyncio
from aiohttp import FormData, web
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request
from aioresponses import aioresponses

from core import auth, db, oauth_state, server
from core.config import config
from reel_review import reels_api

SECRET = "pipeline-secret-1"
AGENT = {"X-Reels-Secret": SECRET}
KEY = "2026-12-20-vod_3"
RATING = f"/api/reels/{KEY}/versions/1/rating"
HIDDEN = "SENTINEL-REASON"
HIDDEN_NOTE = "SENTINEL-NOTE"


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "reels.db")
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    for name in ("index.html", "reels.html", "admin.html", "flats.html"):
        (out / name).write_text("<!doctype html><p>hi</p>")
    monkeypatch.setattr(config, "_data", {
        "authorized_github_usernames": ["aryan"], "editor_github_username": "cutguy", "site_out_dir": str(out),
        "reel_reviewer_usernames": ["Asha", "bela", "chen"], "reels_secret": SECRET})
    reels_api._writes.clear()


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def H(user, role="reviewer"):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, role)}"}


def mp4(tag=b"one"):
    return b"\0\0\0\x18ftypisom" + tag * 100


async def upload(client, data=None, headers=AGENT, key=KEY, **fields):
    form = FormData()
    for k, v in {"title": "Clutch", "type": "valorant", "duration_s": "30.5", **fields}.items():
        if v is not None:
            form.add_field(k, v)
    if data is not False:
        form.add_field("file", data or mp4(), filename="a.mp4", content_type="video/mp4")
    return await client.post(f"/api/reels-agent/reels/{key}/versions", data=form, headers=headers)


def rating(score=7, reason="good hook", share=True, **more):
    return {"score": score, "reason": reason, "would_share": share, **more}


async def rate(client, user, url=RATING, role="reviewer", **kw):
    return await client.put(url, json=rating(**kw), headers=H(user, role))


async def status_of(client, user):
    return (await (await client.get("/api/reels", headers=H(user))).json())["reels"][0]


# --- people ------------------------------------------------------------------------------------

def test_roles(monkeypatch):
    assert auth.role_for_username("ASHA") == "reviewer" and auth.role_for_username("stranger") is None
    monkeypatch.setitem(config._data, "reel_reviewer_usernames", ["aryan", "cutguy", "asha"])
    assert auth.role_for_username("aryan") == "admin" and auth.role_for_username("cutguy") == "editor"
    monkeypatch.setitem(config._data, "flats_open_login", True)
    assert auth.role_for_username("asha") == "reviewer" and auth.role_for_username("stranger") == "flats"
    assert "/api/flats" in auth.allowed_paths("reviewer")


def test_a_sessions_table_from_before_this_role_keeps_everyone_signed_in():
    db.get().execute("""CREATE TABLE sessions (token TEXT PRIMARY KEY, username TEXT NOT NULL,
        role TEXT NOT NULL CHECK (role IN ('admin','editor','flats')), created_at REAL NOT NULL, expires_at REAL NOT NULL)""")
    db.get().execute("INSERT INTO sessions VALUES (?, 'aryan', 'admin', 0, 9e12)", ("a" * 64,))
    db.meta_set("sessions_flats_role", "1")
    auth.create_session("asha", "reviewer")  # would fail the old CHECK
    assert db.get().execute("SELECT count(*) FROM sessions").fetchone()[0] == 2


@pytest.mark.asyncio
async def test_me_tells_every_state_apart(client, monkeypatch):
    async def state(headers=None):
        r = await client.get("/api/reels/me", headers=headers)
        assert r.status == 200 and r.headers["Cache-Control"] == "no-store"
        return await r.json()
    assert await state() == {"state": "signed_out", "username": None}
    assert await state(H("Asha")) == {"state": "reviewer", "username": "Asha"}
    assert await state(H("aryan", "admin")) == {"state": "admin", "username": "aryan"}
    assert await state(H("cutguy", "editor")) == {"state": "not_listed", "username": "cutguy"}
    guest = {"Cookie": f"{auth.REELS_GUEST_COOKIE}=stranger"}
    assert await state(guest) == {"state": "not_listed", "username": "stranger"}
    assert (await state({"Cookie": f"{auth.REELS_GUEST_COOKIE}=<b>x"}))["state"] == "signed_out"
    monkeypatch.setitem(config._data, "reel_reviewer_usernames", ["stranger"])  # added since: signing in now works
    assert (await state(guest))["state"] == "signed_out"
    monkeypatch.setitem(config._data, "flats_open_login", True)
    assert (await state(H("someone", "flats")))["state"] == "not_listed"


async def _login(login, next_path):
    req = make_mocked_request("GET", "/auth/callback?code=c&state=st", headers={
        "Cookie": f"{oauth_state.cookie_name('login')}={oauth_state.seal('login', 'st', next_path)}"})
    with aioresponses() as m:
        m.post(auth.GITHUB_TOKEN_URL, payload={"access_token": "t"})
        m.get(auth.GITHUB_USER_URL, payload={"login": login})
        with pytest.raises(web.HTTPFound) as caught:
            await auth.handle_callback(req)
    return caught.value


@pytest.mark.asyncio
async def test_sign_in_always_returns_to_the_ratings_page(monkeypatch):
    r = await _login("Asha", "/reels#/r/1")
    assert r.location == "/reels#/r/1" and r.cookies[auth.SESSION_COOKIE_NAME].value
    assert (await _login("Asha", "/admin")).location == "/reels"
    assert (await _login("CutGuy", "/reels")).location == "/reels"
    r = await _login("stranger", "/reels")
    assert r.location == "/reels" and r.cookies[auth.REELS_GUEST_COOKIE].value == "stranger"
    assert auth.SESSION_COOKIE_NAME not in r.cookies
    monkeypatch.setitem(config._data, "flats_open_login", True)
    assert (await _login("stranger", "/reels")).location == "/reels"  # not the flat finder


@pytest.mark.asyncio
async def test_cancelling_at_github_returns_to_the_ratings_page():
    req = make_mocked_request("GET", "/auth/callback?error=access_denied&state=st", headers={
        "Cookie": f"{oauth_state.cookie_name('login')}={oauth_state.seal('login', 'st', '/reels')}"})
    with pytest.raises(web.HTTPFound) as caught:
        await auth.handle_callback(req)
    assert caught.value.location == "/reels"


@pytest.mark.asyncio
async def test_a_reviewer_reaches_only_the_ratings(client):
    assert (await client.get("/reels")).status == 200  # opens without a session
    h = H("asha")
    assert (await client.get("/api/reels", headers=h)).status == 200
    for path in ("/api/config", "/api/editor/home", "/api/flats/me", "/api/reels/overview"):
        assert (await client.get(path, headers=h)).status == 403
    r = await client.get("/admin", headers=h, allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "/reels"


@pytest.mark.asyncio
async def test_everyone_else_and_a_removed_name_get_nothing(client, monkeypatch):
    await upload(client)
    h = H("asha")
    paths = ("/api/reels", "/api/reels/overview", f"/api/reels/{KEY}", f"/api/reels/{KEY}/versions/1/video")
    assert (await client.get(paths[3], headers=h)).status == 200
    monkeypatch.setitem(config._data, "reel_reviewer_usernames", ["bela"])
    for path in paths:
        r = await client.get(path, headers=h)
        assert r.status == 401 and await r.json() == {"error": "Please sign in again"}
        assert (await client.get(path, headers=H("cutguy", "editor"))).status == 403
    assert (await client.put(RATING, json=rating(), headers=h)).status == 401
    monkeypatch.setitem(config._data, "flats_open_login", True)
    for path in paths:
        assert (await client.get(path, headers=H("stranger", "flats"))).status == 403


# --- rating ------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nothing_others_wrote_leaks_before_rating(client):
    await upload(client)
    await rate(client, "asha", score=9, reason=HIDDEN, notes=[{"start_s": 2, "text": HIDDEN_NOTE}])
    await rate(client, "aryan", role="admin", score=2, reason=HIDDEN)
    await client.post(f"/api/reels-agent/reels/{KEY}/state", json={"open": False}, headers=AGENT)
    h = H("bela")
    replies = [await client.get(p, headers=h) for p in
               ("/api/reels/me", "/api/reels", "/api/reels/overview", f"/api/reels/{KEY}", "/api/reels-agent/feedback")]
    # Refused writes say nothing either, on a closed reel as on an open one.
    replies.append(await client.put(RATING, json=rating(), headers=h))
    await client.post(f"/api/reels-agent/reels/{KEY}/state", json={"open": True}, headers=AGENT)
    replies.append(await client.put(RATING, json=rating(score=11), headers=h))
    assert [r.status for r in replies] == [200, 200, 403, 200, 401, 409, 400]
    for r in replies:
        assert "SENTINEL" not in await r.text() and "asha" not in (await r.text()).lower()
    listed, detail = (await replies[1].json())["reels"][0], (await replies[3].json())["versions"][0]
    assert (listed["rated"], listed["total"], listed["average"], listed["status"]) == (1, 3, None, "to_do")
    assert (detail["revealed"], detail["ratings"], detail["average"], detail["mine"]) == (False, None, None, None)

    seen = await (await rate(client, "bela", score=6)).json()
    assert seen["revealed"] and seen["average"] == 7.5 and seen["mine"]["score"] == 6  # the owner's 2 is left out
    assert [(r["name"], r["owner"], r["reason"]) for r in seen["ratings"]] == [("asha", False, HIDDEN), ("aryan", True, HIDDEN)]
    assert seen["ratings"][0]["notes"] == [{"start_s": 2, "text": HIDDEN_NOTE}]


@pytest.mark.asyncio
async def test_a_new_version_is_blind_again_and_old_ratings_stay(client):
    await upload(client)
    await rate(client, "asha", reason="v1 asha")
    await rate(client, "bela", reason="v1 bela")
    assert (await upload(client, mp4(b"two"))).status == 400  # must say what changed
    r = await upload(client, mp4(b"two"), what_changed="Shorter intro")
    assert r.status == 201 and (await r.json())["version"] == 2
    await rate(client, "bela", f"/api/reels/{KEY}/versions/2/rating", reason=HIDDEN)

    row = await status_of(client, "asha")
    assert (row["status"], row["what_changed"], row["rated"]) == ("new_version", "Shorter intro", 1)
    assert (await status_of(client, "bela"))["status"] == "done" and (await status_of(client, "chen"))["status"] == "to_do"
    text = await (await client.get(f"/api/reels/{KEY}", headers=H("asha"))).text()
    v2, v1 = json.loads(text)["versions"]
    assert HIDDEN not in text and v2["ratings"] is None and v1["ratings"][0]["reason"] == "v1 bela"
    v2, v1 = (await (await client.get(f"/api/reels/{KEY}", headers=H("chen"))).json())["versions"]
    assert v2["ratings"] is None and v1["ratings"] is None

    r = await rate(client, "asha", reason="changed my mind")  # wrote it while the version was replaced
    assert r.status == 409 and (await r.json())["kind"] == "new_version" and (await r.json())["version"] == 2
    assert (await rate(client, "asha", reason="v1 asha")).status == 200  # a retry of what is saved


@pytest.mark.asyncio
async def test_saving_twice_changes_nothing_and_an_edit_replaces(client):
    await upload(client)
    notes = [{"start_s": 22.5, "text": " late "}, {"start_s": 31, "text": "end"}, {"start_s": 1, "text": "early"}]
    first = await (await rate(client, "asha", notes=notes)).json()
    again = await (await rate(client, "ASHA", notes=notes)).json()
    assert first["mine"] == again["mine"] and first["rated"] == again["rated"] == 1
    assert first["mine"]["notes"] == [{"start_s": 1, "text": "early"}, {"start_s": 22.5, "text": "late"},
                                      {"start_s": 30.5, "text": "end"}]
    edited = await (await rate(client, "asha", score=3)).json()
    assert edited["mine"]["score"] == 3 and edited["mine"]["notes"] == [] and edited["rated"] == 1


@pytest.mark.asyncio
async def test_a_closed_reel_can_be_watched_but_not_rated(client):
    await upload(client)
    await rate(client, "asha")
    state = f"/api/reels-agent/reels/{KEY}/state"
    assert await (await client.post(state, json={"open": False}, headers=AGENT)).json() == {"key": KEY, "open": False}
    r = await rate(client, "bela")
    assert r.status == 409 and (await r.json())["kind"] == "closed"
    assert (await rate(client, "asha")).status == 200  # unchanged
    assert (await status_of(client, "bela"))["open"] is False
    await client.post(state, json={"open": True}, headers=AGENT)
    assert (await rate(client, "bela")).status == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [
    [], "x", {}, rating(score=0), rating(score=11), rating(score=7.0), rating(score=True), rating(score="7"),
    rating(reason="  "), rating(reason=None), rating(reason="x" * 2001), rating(share="yes"), rating(share=None),
    rating(notes={}), rating(notes=["x"]), rating(notes=[{"start_s": 1, "text": ""}]),
    rating(notes=[{"start_s": -1, "text": "a"}]), rating(notes=[{"start_s": 32, "text": "a"}]),
    rating(notes=[{"start_s": float("nan"), "text": "a"}]), rating(notes=[{"start_s": 10 ** 400, "text": "a"}]),
    rating(notes=[{"start_s": 1, "text": "x" * 1001}]), rating(notes=[{"start_s": 1, "text": "a"}] * 51)])
async def test_bad_ratings_are_refused_in_plain_words(client, body):
    await upload(client)
    r = await client.put(RATING, data=json.dumps(body), headers={**H("asha"), "Content-Type": "application/json"})
    assert r.status == 400 and (await r.json())["error"]
    assert (await status_of(client, "asha"))["status"] == "to_do"


@pytest.mark.asyncio
async def test_an_unknown_charset_is_a_json_400(client):
    await upload(client)
    r = await client.put(RATING, data=json.dumps(rating()),
                         headers={**H("asha"), "Content-Type": "application/json; charset=bogus"})
    assert r.status == 400 and (await r.json())["error"]


@pytest.mark.asyncio
async def test_odd_bodies_and_unknown_reels(client):
    await upload(client)
    h = H("asha")
    assert (await client.put(RATING, data="{", headers=h)).status == 400
    assert (await client.put(RATING, data="x" * (reels_api.MAX_BODY_BYTES + 1), headers=h)).status == 413
    r = await client.put(RATING, data='{"score":5,"reason":"half \\ud83d","would_share":true}', headers=h)
    assert r.status == 200  # half an emoji must not be a 500
    for path in ("/api/reels/no_1", "/api/reels/no_1/versions/1/video", f"/api/reels/{KEY}/versions/9/video"):
        assert (await client.get(path, headers=h)).status == 404
    assert (await rate(client, "asha", f"/api/reels/{KEY}/versions/9/rating")).status == 404


@pytest.mark.asyncio
async def test_write_limit_is_per_person(client, monkeypatch):
    monkeypatch.setattr(reels_api, "WRITES_PER_HOUR", 2)
    await upload(client)
    assert [(await rate(client, "asha")).status for _ in range(2)] == [200, 200]
    r = await rate(client, "asha")
    assert r.status == 429 and (await r.json())["retry_after"] > 0
    assert (await rate(client, "bela")).status == 200


# --- video -------------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_video_ranges(client, tmp_path):
    await upload(client)
    url, h, data = f"/api/reels/{KEY}/versions/1/video", H("asha"), mp4()
    assert (await client.get(url)).status == 401
    r = await client.get(url, headers=h)
    assert r.status == 200 and await r.read() == data and r.headers["Accept-Ranges"] == "bytes"
    assert r.content_type == "video/mp4" and r.headers["Cache-Control"].startswith("private")
    r = await client.get(url, headers={**h, "Range": "bytes=0-1"})  # what iOS asks first
    assert r.status == 206 and await r.read() == data[:2] and r.headers["Content-Range"] == f"bytes 0-1/{len(data)}"
    r = await client.get(url, headers={**h, "Range": "bytes=10-"})
    assert r.status == 206 and await r.read() == data[10:]
    r = await client.get(url, headers={**h, "Range": "bytes=-5"})
    assert r.status == 206 and await r.read() == data[-5:]
    r = await client.get(url, headers={**h, "Range": f"bytes={len(data)}-"})
    assert r.status == 416 and r.headers["Content-Range"] == f"bytes */{len(data)}"
    next((tmp_path / "reels").glob("*.mp4")).unlink()
    assert (await client.get(url, headers=h)).status == 404
    assert (await upload(client)).status == 200  # sending the same file again brings it back
    assert (await client.get(url, headers=h)).status == 200


# --- the pipeline ------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_secret_guards_every_pipeline_route(client, monkeypatch):
    async def statuses(headers):
        return {(await upload(client, headers=headers)).status,
                (await client.post(f"/api/reels-agent/reels/{KEY}/state", json={"open": True}, headers=headers)).status,
                (await client.get("/api/reels-agent/feedback", headers=headers)).status}
    assert await statuses({}) == {401} and await statuses({"X-Reels-Secret": "wrong"}) == {401}
    assert await statuses(H("aryan", "admin")) == {401}
    monkeypatch.setitem(config._data, "reels_secret", "")
    assert await statuses({"X-Reels-Secret": ""}) == {401}


@pytest.mark.asyncio
async def test_upload_is_repeatable_and_leaves_no_temp_files(client, tmp_path, monkeypatch):
    first = await upload(client)
    assert first.status == 201
    body = await first.json()
    assert (body["version"], body["created"], body["open"]) == (1, True, True)
    again = await upload(client)
    assert again.status == 200 and await again.json() == {**body, "created": False}
    for bad in (dict(data=b"not a video at all"), dict(data=b"\0\0\0\x14ftypqt  mov"), dict(data=False), dict(title=None),
                dict(type=" "), dict(duration_s="0"), dict(duration_s="nan"), dict(duration_s="x"), dict(title="x" * 201)):
        assert (await upload(client, key="other_1", **bad)).status == 400, bad
    assert (await client.post(f"/api/reels-agent/reels/{KEY}/versions", data=b"x", headers=AGENT)).status == 400
    monkeypatch.setattr(reels_api, "MAX_VIDEO_BYTES", 200)
    assert (await upload(client, key="other_1")).status == 413
    assert len(list((tmp_path / "reels").iterdir())) == 1
    assert (await client.get("/api/reels/other_1", headers=H("asha"))).status == 404


def raw_form(*first):
    """A multipart body as bytes, the file last: each item is (headers after the name, name, value)."""
    parts = [*first, ("", "title", b"Clutch"), ("", "type", b"valorant"), ("", "duration_s", b"30.5"),
             ('; filename="a.mp4"\r\nContent-Type: video/mp4', "file", mp4())]
    return b"".join(b'--XX\r\nContent-Disposition: form-data; name="%s"%s\r\n\r\n%s\r\n' % (n.encode(), h.encode(), v)
                    for h, n, v in parts) + b"--XX--\r\n"


async def send_raw(client, body, **headers):
    return await client.post(f"/api/reels-agent/reels/{KEY}/versions", data=body,
                             headers={**AGENT, "Content-Type": "multipart/form-data; boundary=XX", **headers})


async def assert_refused(r, tmp_path, what):
    assert r.status == 400 and (await r.json())["error"], what
    assert not list((tmp_path / "reels").iterdir()), what
    assert db.get().execute("SELECT COUNT(*) FROM reel_versions").fetchone()[0] == 0, what


@pytest.mark.asyncio
async def test_a_cut_off_upload_is_a_json_400_and_stores_nothing(client, tmp_path):
    body = raw_form()
    assert (await client.get("/api/reels-agent/feedback", headers=AGENT)).status == 200  # makes the tables
    for cut in range(len(body) - len(b"--XX--\r\n") + 1):  # every place before the closing boundary
        await assert_refused(await send_raw(client, body[:cut]), tmp_path, cut)
    assert (await send_raw(client, body)).status == 201


@pytest.mark.asyncio
async def test_other_malformed_uploads_are_a_json_400(client, tmp_path):
    assert (await client.get("/api/reels-agent/feedback", headers=AGENT)).status == 200  # makes the tables
    await assert_refused(await send_raw(client, raw_form(("", "_charset_", b"x" * 40))), tmp_path, "_charset_")
    gzip = {"Content-Encoding": "gzip", "Connection": "close"}  # aiohttp drops the connection after this 400
    await assert_refused(await send_raw(client, b"not gzip", **gzip), tmp_path, "gzip")
    r = await client.post(f"/api/reels-agent/reels/{KEY}/state", data=b"not gzip",
                          headers={**AGENT, "Content-Type": "application/json", **gzip})
    assert r.status == 400 and (await r.json())["error"]


@pytest.mark.asyncio
async def test_feedback_and_overview_show_everything(client):
    await upload(client)
    await rate(client, "asha", score=9, notes=[{"start_s": 2, "text": "n"}])
    await rate(client, "aryan", role="admin", score=1)
    data = await (await client.get("/api/reels-agent/feedback", headers=AGENT)).json()
    reel = data["reels"][0]
    v = reel["versions"][0]
    assert reel["not_rated"] == ["bela", "chen"] and v["average"] == 9 and (v["rated"], v["total"]) == (1, 3)
    assert [(r["name"], r["owner"]) for r in v["ratings"]] == [("asha", False), ("aryan", True)]
    assert await (await client.get("/api/reels/overview", headers=H("aryan", "admin"))).json() == data
    config._data["reel_reviewer_usernames"] = ["bela"]  # a removed friend's rating still counts
    reel = (await (await client.get("/api/reels-agent/feedback", headers=AGENT)).json())["reels"][0]
    assert reel["not_rated"] == ["bela"] and (reel["versions"][0]["rated"], reel["versions"][0]["total"]) == (1, 2)


@pytest.mark.asyncio
async def test_the_owner_sees_ratings_without_rating(client):
    await upload(client)
    await rate(client, "asha", score=9)
    v = (await (await client.get(f"/api/reels/{KEY}", headers=H("aryan", "admin"))).json())["versions"][0]
    assert v["revealed"] and v["mine"] is None and v["ratings"][0]["score"] == 9
