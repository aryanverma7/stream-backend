"""Reel ratings: who gets in, blind ratings, the video route and the pipeline's side."""
import asyncio
import json
from pathlib import Path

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


async def upload(client, data=None, headers=AGENT, key=KEY, show=True, **fields):
    """Uploads a version and shows it to the friends, unless show=False leaves it in testing."""
    form = FormData()
    for k, v in {"title": "Clutch", "type": "valorant", "duration_s": "30.5", **fields}.items():
        if v is not None:
            form.add_field(k, v)
    if data is not False:
        form.add_field("file", data or mp4(), filename="a.mp4", content_type="video/mp4")
    r = await client.post(f"/api/reels-agent/reels/{key}/versions", data=form, headers=headers)
    if show and r.status == 201:
        assert (await release(client, (await r.json())["version"], key=key)).status == 200
    return r


async def own(client, method, path, body=None, user="aryan", role="admin"):
    return await client.request(method, f"/api/reels/{path}", json=body, headers=H(user, role))


async def release(client, n, on=True, key=KEY):
    return await own(client, "POST", f"{key}/versions/{n}/release", {"released": on})


async def comment(client, n=1, client_id="c1", text="Cut this", start_s=2, **kw):
    return await own(client, "POST", f"{KEY}/versions/{n}/comments",
                     {"client_id": client_id, "text": text, "start_s": start_s}, **kw)


async def answer(client, id_, headers=AGENT, **body):
    return await client.post(f"/api/reels-agent/comments/{id_}", json=body, headers=headers)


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
    assert await (await client.post(state, json={"open": False}, headers=AGENT)).json() == {
        "key": KEY, "open": False, "game": ""}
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
                (await client.delete(f"/api/reels-agent/reels/{KEY}", headers=headers)).status,
                (await answer(client, 1, headers, reply="x")).status,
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


async def delete(client, key=KEY):
    return await client.delete(f"/api/reels-agent/reels/{key}", headers=AGENT)


@pytest.mark.asyncio
async def test_delete_takes_everything_of_one_reel_and_the_key_starts_again(client, tmp_path):
    assert (await delete(client)).status == 404
    other = KEY + "_v1"  # its file name starts like the deleted reel's
    for key in (KEY, other):
        await upload(client, key=key)
        await rate(client, "asha", f"/api/reels/{key}/versions/1/rating", notes=[{"start_s": 1, "text": "n"}])
        await own(client, "POST", f"{key}/versions/1/comments", {"client_id": key, "text": "x"})
    await upload(client, mp4(b"two"), what_changed="x")
    old_url = (await (await client.get(f"/api/reels/{KEY}", headers=H("asha"))).json())["versions"][1]["video_url"]
    next((tmp_path / "reels").glob(f"{KEY}_v2_*")).unlink()  # a lost file is no error

    r = await delete(client)
    assert r.status == 200 and await r.json() == {"key": KEY, "deleted": True}
    assert (await delete(client)).status == 404
    for table in ("reels", "reel_versions", "reel_ratings", "reel_notes", "reel_comments"):
        assert db.get().execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] == 1, table
    assert [p.name.startswith(other) for p in (tmp_path / "reels").iterdir()] == [True]
    data = await (await own(client, "GET", "home")).json()
    assert [r["key"] for r in data["reels"]] == [r["key"] for r in data["new_ratings"]] == [other]
    assert (await client.get(old_url, headers=H("asha"))).status == 404 and (await rate(client, "asha")).status == 404

    assert (await (await upload(client, mp4(b"new"))).json())["version"] == 1
    v = (await (await own(client, "GET", KEY)).json())["versions"][0]
    assert (v["rated"], v["ratings"], v["owner_comments"]) == (0, [], []) and v["video_url"] != old_url
    assert await (await client.get(v["video_url"], headers=H("asha"))).read() == mp4(b"new")

    await delete(client)
    await delete(client, other)
    data = await (await own(client, "GET", "home")).json()
    assert data["reels"] == data["new_ratings"] == data["waiting_review"] == []


@pytest.mark.asyncio
async def test_a_file_that_cannot_be_removed_does_not_fail_the_delete(client, tmp_path, monkeypatch):
    await upload(client)
    real = Path.unlink

    def locked(self, *a, **kw):
        if self.suffix == ".mp4":
            raise PermissionError("locked")
        return real(self, *a, **kw)
    with monkeypatch.context() as m:
        m.setattr(Path, "unlink", locked)
        assert (await delete(client)).status == 200
    assert (await client.get(f"/api/reels/{KEY}", headers=H("asha"))).status == 404
    assert (await upload(client)).status == 201  # over the file left behind
    assert len(list((tmp_path / "reels").iterdir())) == 1


@pytest.mark.asyncio
async def test_delete_while_a_new_version_is_uploading(client, tmp_path, monkeypatch):
    await upload(client)
    read, waiting, go = reels_api._read_form, asyncio.Event(), asyncio.Event()

    async def slow(*args):
        out = await read(*args)
        waiting.set()
        await go.wait()
        return out
    monkeypatch.setattr(reels_api, "_read_form", slow)
    sending = asyncio.create_task(upload(client, mp4(b"two"), show=False, what_changed="x"))
    await waiting.wait()
    assert (await delete(client)).status == 200
    go.set()
    r = await sending
    assert r.status == 201 and (await r.json())["version"] == 1
    assert [p.name for p in (tmp_path / "reels").iterdir()] == [
        r["file"] for r in db.get().execute("SELECT file FROM reel_versions")]


@pytest.mark.asyncio
async def test_delete_while_the_video_is_playing(client, monkeypatch):
    big = mp4(b"x" * 80_000)  # 8 MB: more than the socket buffers hold
    await upload(client, big)
    url = f"/api/reels/{KEY}/versions/1/video"
    playing = await client.get(url, headers=H("asha"))
    start = await playing.content.readexactly(1000)
    assert (await delete(client)).status == 200
    assert start + await playing.read() == big

    await upload(client)
    real = web.FileResponse.prepare

    async def deleted_first(self, request):  # between the handler's check and the file being opened
        assert (await delete(client)).status == 200
        return await real(self, request)
    monkeypatch.setattr(web.FileResponse, "prepare", deleted_first)
    assert (await client.get(url, headers=H("asha"))).status == 404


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


# --- the testing stage -------------------------------------------------------------------------

OLD_DDL = """
CREATE TABLE reels (
    key TEXT PRIMARY KEY, title TEXT NOT NULL, type TEXT NOT NULL,
    open INTEGER NOT NULL DEFAULT 1, created_at REAL NOT NULL
);
CREATE TABLE reel_versions (
    id INTEGER PRIMARY KEY, reel_key TEXT NOT NULL REFERENCES reels(key), version INTEGER NOT NULL,
    sha256 TEXT NOT NULL, file TEXT NOT NULL, duration_s REAL NOT NULL, size INTEGER NOT NULL,
    what_changed TEXT NOT NULL, uploaded_at REAL NOT NULL,
    UNIQUE (reel_key, version), UNIQUE (reel_key, sha256)
);
CREATE TABLE reel_ratings (
    version_id INTEGER NOT NULL REFERENCES reel_versions(id), username TEXT NOT NULL, name TEXT NOT NULL,
    score INTEGER NOT NULL, reason TEXT NOT NULL, would_share INTEGER NOT NULL,
    created_at REAL NOT NULL, updated_at REAL NOT NULL, PRIMARY KEY (version_id, username)
);
CREATE TABLE reel_notes (
    id INTEGER PRIMARY KEY, version_id INTEGER NOT NULL, username TEXT NOT NULL, start_s REAL NOT NULL, text TEXT NOT NULL,
    FOREIGN KEY (version_id, username) REFERENCES reel_ratings(version_id, username)
);
INSERT INTO reels VALUES ('2026-12-20-vod_3', 'Clutch', 'valorant', 1, 100);
INSERT INTO reel_versions VALUES (1, '2026-12-20-vod_3', 1, 'aa', 'a.mp4', 30, 9, '', 100),
                                 (2, '2026-12-20-vod_3', 2, 'bb', 'b.mp4', 30, 9, 'Shorter', 200);
INSERT INTO reel_ratings VALUES (2, 'asha', 'Asha', 7, 'good', 1, 210, 220), (2, 'aryan', 'aryan', 4, 'meh', 0, 211, 221);
INSERT INTO reel_notes VALUES (1, 2, 'asha', 3.5, 'here');
"""


def _old_rows():
    return [[tuple(r) for r in db.get().execute(f"SELECT * FROM {t}")] for t in ("reels", "reel_ratings", "reel_notes")]


@pytest.mark.asyncio
async def test_migration_releases_what_friends_already_had_once(client, tmp_path):
    db.get().executescript(OLD_DDL)
    before = _old_rows()
    row = await status_of(client, "asha")
    assert (row["version"], row["status"], row["title"], row["created_at"], row["rated"]) == (2, "done", "Clutch", 100, 1)
    assert _old_rows() == before
    assert [tuple(r) for r in db.get().execute("SELECT version, released_at, verdict, title, type FROM reel_versions")] == [
        (1, 100, "none", "Clutch", "valorant"), (2, 200, "none", "Clutch", "valorant")]
    await upload(client, mp4(b"three"), show=False, what_changed="More")
    db.use_path_for_tests(tmp_path / "reels.db")  # a restart must not release what is in testing
    assert (await status_of(client, "asha"))["version"] == 2
    assert (await release(client, 1, on=False)).status == 200  # nobody rated v1


def test_a_migration_cut_short_leaves_the_old_database_and_runs_again(monkeypatch):
    db.get().executescript(OLD_DDL.replace("INSERT INTO reel_ratings", "ALTER TABLE reel_versions ADD COLUMN type TEXT;"
                                           "INSERT INTO reel_ratings"))  # makes the last ALTER fail
    with pytest.raises(Exception, match="duplicate column"):
        reels_api._c()
    assert "released_at" not in {r["name"] for r in db.get().execute("PRAGMA table_info(reel_versions)")}
    db.get().execute("ALTER TABLE reel_versions DROP COLUMN type")
    assert reels_api._c().execute("SELECT COUNT(*) FROM reel_versions WHERE released_at=uploaded_at").fetchone()[0] == 2


async def _all_replies(client, key, n):
    """Everything a reviewer can ask about one version: (status, body) with the key and number blanked."""
    asks = [("GET", key, None), ("GET", f"{key}/versions/{n}/video", None),
            ("PUT", f"{key}/versions/{n}/rating", rating()), ("PUT", f"{key}/versions/{n}/rating", {"score": 99}),
            ("POST", f"{key}/versions/{n}/release", {"released": True}),
            ("PUT", f"{key}/versions/{n}/verdict", {"verdict": "approved"}),
            ("POST", f"{key}/versions/{n}/comments", {"client_id": "x", "text": "x"})]
    out = []
    for method, path, body in asks:
        r = await own(client, method, path, body, "bela", "reviewer")
        out.append((r.status, await r.text()))
    return out


@pytest.mark.asyncio
async def test_a_reel_in_testing_does_not_exist_for_a_reviewer(client):
    await upload(client, show=False, title="SENTINEL-TITLE")
    await own(client, "PUT", f"{KEY}/versions/1/rating", {"score": 9})
    assert await (await client.get("/api/reels", headers=H("bela"))).json() == {"reels": []}
    for state in (True, False):  # closing it changes nothing either
        await client.post(f"/api/reels-agent/reels/{KEY}/state", json={"open": state}, headers=AGENT)
        assert await _all_replies(client, KEY, 1) == await _all_replies(client, "no_1", 1)
    assert [s for s, _ in await _all_replies(client, KEY, 1)] == [404, 404, 404, 404, 403, 403, 403]


@pytest.mark.asyncio
async def test_a_newer_version_in_testing_changes_nothing_a_reviewer_sees(client):
    await upload(client)
    await rate(client, "asha", score=9)
    await rate(client, "bela", score=6)

    async def seen():
        replies = [await client.get(p, headers=H(u)) for u in ("bela", "chen") for p in ("/api/reels", f"/api/reels/{KEY}")]
        return [(r.status, await r.text()) for r in replies]
    before = await seen()
    assert (await upload(client, mp4(b"two"), show=False, title="SENTINEL", type="SENTINEL",
                         what_changed="SENTINEL")).status == 201
    id_ = (await (await comment(client, text="SENTINEL")).json())["id"]
    await comment(client, 2, "c2", text="SENTINEL")
    await answer(client, id_, reply="SENTINEL", done_in=2)
    for n in (1, 2):
        await own(client, "PUT", f"{KEY}/versions/{n}/verdict", {"verdict": "changes"})
    await own(client, "PUT", f"{KEY}/versions/2/rating", {"score": 3})
    assert await seen() == before

    missing = [(s, t) for s, t in (await _all_replies(client, KEY, 9))[1:]]
    assert (await _all_replies(client, KEY, 2))[1:] == missing and missing[0][0] == missing[1][0] == 404
    for method, path in (("PATCH", ""), ("DELETE", ""), ("POST", "/reopen")):
        replies = [await own(client, method, f"comments/{i}{path}", {"text": "x"}, "bela", "reviewer") for i in (id_, 999)]
        assert [r.status for r in replies] == [403, 403] and await replies[0].text() == await replies[1].text()
    for method, path in (("GET", "home"), ("POST", "home/seen"), ("GET", "overview")):
        assert (await own(client, method, path, None, "bela", "reviewer")).status == 403

    r = await rate(client, "bela", score=5)  # v1 is still the one to rate
    assert r.status == 200 and "SENTINEL" not in await r.text()
    assert not {"released_at", "verdict", "owner_comments", "owner_score"} & (await r.json()).keys()
    await release(client, 2)
    assert (await status_of(client, "bela"))["title"] == "SENTINEL"
    r = await rate(client, "bela", score=4)
    assert r.status == 409 and (await r.json())["version"] == 2


@pytest.mark.asyncio
async def test_a_reviewers_row_says_when_its_version_was_released_and_nothing_else_new(client):
    def released(version, at):
        reels_api._c().execute("UPDATE reel_versions SET released_at=? WHERE version=?", (at, version))

    await upload(client)
    released(1, 1000.5)
    assert (await upload(client, mp4(b"two"), show=False, what_changed="Shorter")).status == 201
    row = await status_of(client, "bela")
    assert (row["version"], row["released_at"]) == (1, 1000.5)  # v2 in testing leaves no trace
    assert set(row) == {"key", "title", "type", "game", "open", "created_at", "version", "duration_s", "what_changed",
                        "uploaded_at", "rated", "total", "average", "my_score", "status", "released_at"}
    released(2, 2000.5)
    row = await status_of(client, "bela")
    assert (row["version"], row["released_at"]) == (2, 2000.5)
    reel = await (await client.get(f"/api/reels/{KEY}", headers=H("bela"))).json()
    assert all("released_at" not in v for v in reel["versions"]) and "released_at" not in reel


@pytest.mark.asyncio
async def test_show_and_hide(client):
    await upload(client, show=False)
    first = await (await release(client, 1)).json()
    assert first["released_at"] and (await (await release(client, 1)).json())["released_at"] == first["released_at"]
    assert first["total"] == 3
    await own(client, "PUT", f"{KEY}/versions/1/rating", {"score": 9})  # the owner's own does not count
    for _ in range(2):
        hidden = await (await release(client, 1, on=False)).json()
        assert hidden["released_at"] is None and hidden["total"] == 0
    assert (await rate(client, "asha")).status == 404
    await release(client, 1)
    await rate(client, "asha")
    r = await release(client, 1, on=False)
    assert r.status == 409 and (await r.json())["kind"] == "rated"
    await upload(client, mp4(b"two"), show=False, what_changed="a")
    await upload(client, mp4(b"three"), show=False, what_changed="b")
    r = await release(client, 2)
    assert r.status == 409 and ((await r.json())["kind"], (await r.json())["version"]) == ("new_version", 3)
    assert (await release(client, 9)).status == 404
    assert (await own(client, "POST", f"{KEY}/versions/3/release", {})).status == 400


@pytest.mark.asyncio
async def test_game_is_kept_per_version_and_state_sets_it_on_all(client):
    async def games():
        """A reviewer's list and reel, then the admin's list, reel and home, then the pipeline's feedback."""
        paths = [("", H("bela")), (f"/{KEY}", H("bela")), ("", H("aryan", "admin")), (f"/{KEY}", H("aryan", "admin")),
                 ("/home", H("aryan", "admin")), ("-agent/feedback", AGENT)]
        got = [await (await client.get(f"/api/reels{p}", headers=h)).json() for p, h in paths]
        return [(d["reels"][0] if "reels" in d else d)["game"] for d in got]

    async def state(**body):
        r = await client.post(f"/api/reels-agent/reels/{KEY}/state", json=body, headers=AGENT)
        return r.status, await r.json()
    await upload(client)
    assert await games() == [""] * 6
    await upload(client, mp4(b"two"), show=False, what_changed="x", game=" GTA V ")
    assert await games() == ["", "", *["GTA V"] * 4]
    await upload(client, mp4(b"three"), show=False, what_changed="x")  # left out: the reel keeps its game
    assert await games() == ["", "", *["GTA V"] * 4]
    assert (await upload(client, mp4(b"four"), what_changed="x", game="x" * 41)).status == 400

    await upload(client, key="b_1", game="Other")
    assert await state(game="Valorant") == (200, {"key": KEY, "open": True, "game": "Valorant"})
    assert await games() == ["Valorant"] * 6
    home = await (await own(client, "GET", "home")).json()
    assert home["waiting_review"][0]["game"] == "Valorant" and home["reels"][1]["game"] == "Other"
    await own(client, "PUT", f"{KEY}/versions/3/verdict", {"verdict": "approved"})
    assert (await (await own(client, "GET", "home")).json())["approved_not_shown"][0]["game"] == "Valorant"

    for bad in ({}, {"game": None}, {"game": 5}, {"open": False, "game": "x" * 41}, {"open": None, "game": "x"}):
        assert (await state(**bad))[0] == 400, bad
    assert await state(open=False) == (200, {"key": KEY, "open": False, "game": "Valorant"})
    assert await state(open=True, game="") == (200, {"key": KEY, "open": True, "game": ""})


def test_a_database_from_just_before_games_only_gets_the_column():
    db.get().executescript(OLD_DDL)
    reels_api._c().execute("UPDATE reel_versions SET released_at=NULL WHERE version=2")
    db.get().execute("ALTER TABLE reel_versions DROP COLUMN game")
    db._ensured.clear()
    assert [tuple(r) for r in reels_api._c().execute("SELECT version, released_at, title, game FROM reel_versions")] == [
        (1, 100, "Clutch", ""), (2, None, "Clutch", "")]


# --- the owner's review ------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_the_owner_can_save_a_score_alone_anywhere_any_time(client, monkeypatch):
    monkeypatch.setattr(reels_api, "WRITES_PER_HOUR", 0)  # not for the owner
    await upload(client)
    await upload(client, mp4(b"two"), show=False, what_changed="a")
    await client.post(f"/api/reels-agent/reels/{KEY}/state", json={"open": False}, headers=AGENT)
    for n in (1, 2):
        mine = (await (await own(client, "PUT", f"{KEY}/versions/{n}/rating", {"score": 4})).json())["mine"]
        assert (mine["score"], mine["reason"], mine["would_share"], mine["notes"]) == (4, "", None, [])
    full = rating(score=5, notes=[{"start_s": 1, "text": "n"}])
    await own(client, "PUT", f"{KEY}/versions/1/rating", full)
    v = await (await own(client, "PUT", f"{KEY}/versions/1/rating", {"score": 8})).json()
    assert (v["owner_score"], v["mine"]["reason"], v["mine"]["would_share"]) == (8, "good hook", True)
    assert v["mine"]["notes"] == full["notes"]
    v = await (await own(client, "PUT", f"{KEY}/versions/1/rating", rating(score=8))).json()
    assert v["mine"]["notes"] == []  # a whole rating still replaces everything, as an older page expects
    assert (await own(client, "PUT", f"{KEY}/versions/1/rating", {"reason": "x"})).status == 400


@pytest.mark.asyncio
async def test_comments_are_saved_once_and_can_be_changed(client):
    await upload(client, show=False)
    first, again = await comment(client, start_s=30.9), await comment(client, start_s=30.9)
    assert (first.status, again.status) == (201, 200) and await first.json() == await again.json()
    c = await first.json()
    assert (c["version"], c["start_s"], c["text"], c["reply"], c["done_in"]) == (1, 30.5, "Cut this", None, None)
    assert (await (await comment(client, client_id="c2", start_s=None)).json())["start_s"] is None
    c = await (await own(client, "PATCH", f"comments/{c['id']}", {"text": "Cut that", "start_s": None})).json()
    assert (c["text"], c["start_s"]) == ("Cut that", None)
    for bad in ({}, {"text": " "}, {"text": "x" * 2001}, {"start_s": 40}, {"start_s": True}):
        assert (await own(client, "PATCH", f"comments/{c['id']}", bad)).status == 400, bad
    for bad in (dict(client_id=""), dict(client_id=None), dict(client_id="x" * 65), dict(text=None), dict(start_s=-1)):
        assert (await comment(client, **{"client_id": "c3", **bad})).status == 400, bad
    assert (await own(client, "DELETE", f"comments/{c['id']}")).status == 200
    assert (await own(client, "DELETE", f"comments/{c['id']}")).status == 404
    assert (await (await comment(client, client_id="c4")).json())["id"] > c["id"]
    await upload(client, mp4(b"two"), show=False, what_changed="a")
    assert (await comment(client, 2, "c4")).status == 400


@pytest.mark.asyncio
async def test_open_comments_carry_over_and_the_pipeline_answers(client):
    await upload(client)
    a, b = [(await (await comment(client, client_id=i)).json())["id"] for i in ("a", "b")]
    for bad in ({}, {"done_in": 1}, {"done_in": 2}, {"done_in": True}, {"reply": ""}, {"reply": "x" * 2001}):
        assert (await answer(client, a, **bad)).status == 400, bad
    assert (await answer(client, 999, reply="x")).status == 404
    for n in (2, 3):
        await upload(client, mp4(b"%d" % n), show=False, what_changed="x")
    c = await (await answer(client, a, reply="Cut 2 s", done_in=2)).json()
    assert (c["reply"], c["done_in"], c["text"]) == ("Cut 2 s", 2, "Cut this")

    async def carried():
        d = await (await own(client, "GET", KEY)).json()
        assert d["reviewers"] == ["Asha", "bela", "chen"] and [len(v["owner_comments"]) for v in d["versions"]] == [0, 0, 2]
        return [(c["id"], c["version"]) for c in d["carried_comments"]]
    assert await carried() == [(b, 1)]
    await answer(client, b, done_in=3)
    assert await carried() == [(b, 1)]  # done in the newest one: still shown, to check it
    c = await (await own(client, "POST", f"comments/{a}/reopen")).json()
    assert c["done_in"] is None and c["reply"] == "Cut 2 s" and await carried() == [(a, 1), (b, 1)]

    await own(client, "PUT", f"{KEY}/versions/3/verdict", {"verdict": "approved"})
    assert (await own(client, "PUT", f"{KEY}/versions/3/verdict", {"verdict": "great"})).status == 400
    await own(client, "PUT", f"{KEY}/versions/3/rating", {"score": 9})
    reel = (await (await client.get("/api/reels-agent/feedback", headers=AGENT)).json())["reels"][0]
    v3, _, v1 = reel["versions"]
    assert (v3["verdict"], v3["owner_score"], v3["released_at"], v3["total"]) == ("approved", 9, None, 0)
    assert reel["not_rated"] == ["Asha", "bela", "chen"] and v1["released_at"] and v1["owner_score"] is None
    assert [c["id"] for c in v1["owner_comments"]] == [a, b]


@pytest.mark.asyncio
async def test_home(client, monkeypatch):
    async def get():
        return await (await own(client, "GET", "home")).json()
    assert (await get())["reels"] == [] and (await get())["seen_up_to"] == 0
    await upload(client)
    await rate(client, "asha", score=9)
    await rate(client, "bela", score=6)
    await upload(client, mp4(b"two"), show=False, what_changed="x")
    await comment(client, 2)
    await upload(client, key="b_1")
    data = await get()
    row, other = data["reels"]
    assert (row["stage"], row["version"], row["my_score"], row["open_comments"]) == ("testing", 2, None, 1)
    assert row["friends"] == {"version": 1, "average": 7.5, "rated": 2, "total": 3, "not_rated": ["chen"],
                              "votes": [{"name": "asha", "score": 9}, {"name": "bela", "score": 6}]}
    assert other["stage"] == "with_friends" and [w["key"] for w in data["waiting_review"]] == [KEY]
    assert data["people"] == [{"name": "Asha", "listed": True, "given": 1, "average": 9, "to_rate": 1},
                              {"name": "bela", "listed": True, "given": 1, "average": 6, "to_rate": 1},
                              {"name": "chen", "listed": True, "given": 0, "average": None, "to_rate": 2}]
    assert [(r["name"], r["score"]) for r in data["new_ratings"]] == [("bela", 6), ("asha", 9)]

    # Seen: only what was on the page, and never further than the newest rating.
    await rate(client, "chen", score=2)
    await own(client, "POST", "home/seen", {"up_to": data["seen_up_to"]})
    assert [r["name"] for r in (await get())["new_ratings"]] == ["chen"]
    await own(client, "POST", "home/seen", {"up_to": 9e12})
    assert (await get())["new_ratings"] == []
    await rate(client, "chen", score=3)
    assert [r["score"] for r in (await get())["new_ratings"]] == [3]
    await own(client, "POST", "home/seen", {"up_to": 0})  # never backwards
    assert len((await get())["new_ratings"]) == 1
    for bad in (None, True, "1", -1):
        assert (await own(client, "POST", "home/seen", {"up_to": bad})).status == 400

    for verdict in ("changes", "approved"):
        await own(client, "PUT", f"{KEY}/versions/2/verdict", {"verdict": verdict})
        data = await get()
        assert data["reels"][0]["stage"] == verdict and data["waiting_review"] == []
    assert [w["version"] for w in data["approved_not_shown"]] == [2]
    await client.post(f"/api/reels-agent/reels/{KEY}/state", json={"open": False}, headers=AGENT)
    monkeypatch.setitem(config._data, "reel_reviewer_usernames", ["chen"])
    data = await get()
    assert data["reels"][0]["stage"] == "closed" and data["approved_not_shown"] == []
    assert {p["name"]: (p["listed"], p["to_rate"]) for p in data["people"]} == {
        "chen": (True, 1), "asha": (False, 0), "bela": (False, 0)}
