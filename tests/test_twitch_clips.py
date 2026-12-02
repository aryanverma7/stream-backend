import sqlite3
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest
from aioresponses import aioresponses

from core import db
from core.config import config
from editor import deletions, editor_bell, editor_quota as eq, editor_service as svc, editor_store as es
from editor import gdrive, notify_outbox, reminders, twitch_clips as tc, uploader_api
from stream import twitch_client, youtube_client
from tests.test_editor_api import api, drive  # noqa: F401
from tests.test_editor_store import _OLD_SCHEMA

VOD = "https://www.twitch.tv/videos/123456"
YT = "https://www.youtube.com/watch?v=abcDEF_-123"
URL = "/api/editor/twitch-clips"
_real_video = twitch_client.video


@pytest.fixture(autouse=True)
def utc(monkeypatch, drive):  # noqa: F811
    monkeypatch.setenv("TZ", "UTC")
    time.tzset()

    async def video(vid):
        return {"title": "Ranked grind", "created_at": "2026-11-30T20:00:00Z"}
    monkeypatch.setattr(twitch_client, "video", video)
    yield
    monkeypatch.undo()
    time.tzset()


def _fail(monkeypatch):
    async def video(vid):
        raise twitch_client.TwitchError("no", 500)
    monkeypatch.setattr(twitch_client, "video", video)


@pytest.mark.parametrize("url,want", [
    (VOD, VOD), ("http://twitch.tv/videos/123456", VOD), ("twitch.tv/videos/123456/", VOD),
    (" https://m.twitch.tv/videos/123456?t=1h2m ", VOD), ("https://WWW.Twitch.tv/videos/123456#x", VOD),
    (YT, YT), ("youtube.com/watch?t=5&v=abcDEF_-123", YT), ("https://youtu.be/abcDEF_-123?si=x", YT),
    ("https://www.youtube.com/live/abcDEF_-123?feature=share", YT), ("https://m.youtube.com/watch?v=abcDEF_-123", YT),
])
def test_good_links_are_normalised(url, want):
    assert tc.parse_source(url)[2] == want


@pytest.mark.parametrize("url", [
    None, 5, [], "", "hello", "https://twitch.tv/dualbladex", "https://www.twitch.tv/videos/abc",
    "https://www.twitch.tv/videos/١٢", "https://clips.twitch.tv/Foo", "https://www.twitch.tv/videos/1/x",
    "https://evil.example/videos/123456", "https://twitch.tv.evil.example/videos/1",
    "https://twitch.tv@evil.example/videos/1", "javascript://twitch.tv/videos/1", "ftp://twitch.tv/videos/1",
    "https://youtube.com/watch?v=short", "https://youtube.com/watch", "https://youtu.be/abcDEF_-1234",
    "https://youtube.com/shorts/abcDEF_-123", "https://[x/videos/1",
])
def test_bad_links_are_refused(url):
    with pytest.raises(ValueError, match="Paste the Twitch or YouTube VOD link"):
        tc.parse_source(url)


@pytest.mark.asyncio
async def test_the_editor_creates_one_with_date_and_title_looked_up():
    async with api() as a:
        status, got = await a.editor("POST", URL, {"name": " Ace ", "source_url": "twitch.tv/videos/123456",
                                                   "game": "Valorant"})
        assert status == 201, got
        p, e = got["project"], got["edit"]
        assert (p["name"], p["kind"], p["vod_status"], p["vod_filename"], p["vod_file_id"]) == (
            "Ace", "twitch", "ready", "", None)
        assert (p["source_url"], p["source_title"], p["stream_date"]) == (VOD, "Ranked grind", "2026-11-30")
        assert p["drive_folder_id"] and "vod_upload_url" not in p
        assert (e["project_id"], e["name"], e["kind"], e["game"]) == (p["id"], "Ace", None, "Valorant")
        assert len(es.list_edits(p["id"])) == 1
        status, got = await a.admin("POST", URL, {"name": "B", "source_url": VOD, "stream_date": "2026-11-01"})
        assert status == 201 and got["project"]["stream_date"] == "2026-11-01"
        assert got["project"]["source_title"] == "Ranked grind"
    [item] = editor_bell.feed("aryan")["items"]
    assert (item["kind"], item["summary"]) == ("project_created", "New clip from Twitch: Ace")
    assert [i["summary"] for i in editor_bell.feed("cutguy")["items"]] == ["New clip from Twitch: B"]


@pytest.mark.asyncio
async def test_bad_bodies_and_a_failed_lookup_create_nothing(monkeypatch):
    _fail(monkeypatch)
    async with api() as a:
        ok = {"name": "x", "source_url": VOD, "stream_date": "2026-11-01"}
        for bad in ({"name": ""}, {"name": "n" * 121}, {"source_url": "https://x.example"}, {"game": "g" * 41},
                    {"game": 5}, {"stream_date": "2026-13-01"}, {"stream_date": None}):
            status, got = await a.editor("POST", URL, {**ok, **bad})
            assert status == 400, bad
        assert "stream_date" in got["error"] and es.list_projects() == []
        status, got = await a.editor("POST", URL, ok)
        assert status == 201 and got["project"]["source_title"] is None


@pytest.mark.asyncio
async def test_drive_trouble_does_not_fail_the_create(monkeypatch):
    async def broken(*a):
        raise gdrive.DriveNotConnected("no")
    monkeypatch.setattr(gdrive, "create_folder", broken)
    got = await tc.create("x", VOD, None, None, "cutguy")
    assert got["project"]["drive_folder_id"] is None


@pytest.mark.asyncio
async def test_youtube_lookup_prefers_the_stream_start_over_publishing():
    config._data["youtube_api_key"] = "k"
    item = {"snippet": {"title": "T", "publishedAt": "2026-11-29T01:00:00Z"},
            "liveStreamingDetails": {"actualStartTime": "2026-11-28T20:00:00Z"}}
    url = f"{youtube_client.API}/videos?id=abcDEF_-123&part=snippet,liveStreamingDetails"
    with aioresponses() as m:
        m.get(url, payload={"items": [item]})
        assert await tc.lookup("youtube", "abcDEF_-123") == ("T", "2026-11-28")
        m.get(url, payload={"items": [{"snippet": item["snippet"]}]})
        assert await tc.lookup("youtube", "abcDEF_-123") == ("T", "2026-11-29")
        m.get(url, payload={"items": []})
        assert await tc.lookup("youtube", "abcDEF_-123") == (None, None)
        m.get(url, status=403)
        assert await tc.lookup("youtube", "abcDEF_-123") == (None, None)


@pytest.mark.asyncio
async def test_twitch_video_request(monkeypatch):
    monkeypatch.setattr(twitch_client, "_cached_token", "t")
    monkeypatch.setattr(twitch_client, "_cached_token_expiry", 9999999999)
    with aioresponses() as m:
        m.get("https://api.twitch.tv/helix/videos?id=9", payload={"data": [{"title": "T", "created_at": "x"}]})
        assert (await _real_video("9"))["title"] == "T"


@pytest.mark.asyncio
async def test_patch_source(monkeypatch):
    p = (await tc.create("x", YT, "2026-11-01", None, "cutguy"))["project"]
    vod = es.create_project("V", "2026-11-01", "", "v.mp4", 5)
    async with api() as a:
        path = f"/api/editor/projects/{p['id']}"
        status, got = await a.admin("PATCH", path, {"source_url": VOD + "?t=1s"})
        assert status == 200
        assert (got["source_url"], got["source_title"], got["name"]) == (VOD, "Ranked grind", "x")
        _fail(monkeypatch)
        assert (await a.admin("PATCH", path, {"source_url": VOD, "name": "y"}))[1]["source_title"] == "Ranked grind"
        assert (await a.admin("PATCH", path, {"source_url": VOD[:-1]}))[1]["source_title"] is None
        assert (await a.admin("PATCH", path, {"source_url": "nope", "name": "z"}))[0] == 400
        assert es.get_project(p["id"])["name"] == "y"
        assert (await a.admin("PATCH", path, {}))[0] == 400
        assert (await a.admin("PATCH", f"/api/editor/projects/{vod['id']}", {"source_url": VOD}))[0] == 400
        # the editor makes these clips, so he may fix the link, but never rename, nor touch a VOD project
        assert (await a.editor("PATCH", path, {"source_url": VOD}))[0] == 200
        assert (await a.editor("PATCH", path, {"source_url": VOD, "name": "q"}))[0] == 403
        assert (await a.editor("PATCH", path, {"name": "q"}))[0] == 403
        assert (await a.editor("PATCH", f"/api/editor/projects/{vod['id']}", {"source_url": VOD}))[0] == 403


@pytest.mark.asyncio
async def test_nothing_treats_it_as_a_vod():
    p = (await tc.create("x", VOD, None, None, "cutguy"))["project"]
    es.record_download_click(p["id"], now=1.0)  # cannot happen over the API; guarded all the same
    none = {"error": "This project has no VOD"}
    async with api() as a:
        home = (await a.editor("GET", "/api/editor/home"))[1]
        assert home["vods_ready"] == home["deletes_to_confirm"] == []
        for method, what in (("POST", "download"), ("GET", "media-link")):
            assert await a.editor(method, f"/api/editor/projects/{p['id']}/{what}") == (404, none)
        body = {"kind": "vod", "target_id": p["id"], "confirm": "x"}
        assert await a.admin("POST", "/api/editor/deletions", body) == (400, none)
    assert (await svc.storage_view())["files"] == []
    notify_outbox.ensure_schema()
    assert reminders._active(1e9) == []
    with pytest.raises(uploader_api._Fail) as e:
        uploader_api._live_project(p["id"])
    assert e.value.status == 404
    assert deletions.request_delete("project", p["id"], "x", username="aryan", role="admin")


@pytest.mark.asyncio
async def test_a_final_clip_counts_in_the_quota():
    e = (await tc.create("x", VOD, None, "Valorant", "cutguy"))["edit"]
    assert es.detect_kind(e, 1080, 1920, 30) == "clip"
    it = es.create_iteration(e["id"], "a.mp4", 1, "")
    es.complete_iteration(it["id"], "F")
    es.update_edit(e["id"], status="final")
    [row] = eq._credited(0)
    assert (row["id"], row["kind"], row["game"]) == (e["id"], "clip", "Valorant")


@pytest.mark.parametrize("words", ["old", "2026-11-25"])
def test_migration_lets_in_twitch_and_keeps_rows_and_indexes(tmp_path, words):
    path = tmp_path / "old.db"
    old = sqlite3.connect(path)
    rows = None
    if words == "old":
        old.executescript(_OLD_SCHEMA)
    else:  # the DDL as it was before 'twitch'
        old.executescript(es._DDL.replace(",'twitch'", "").replace(", source_url TEXT, source_title TEXT", ""))
        assert "twitch" not in old.execute("SELECT sql FROM sqlite_master WHERE name='projects'").fetchone()[0]
        old.executescript(
            "CREATE INDEX px ON projects(stream_date);"
            "INSERT INTO projects VALUES(1,'R','2026-10-20','t','v.mp4',5,'F','ready','u','D',3,NULL,'vod',NULL,1,2);"
            "INSERT INTO projects VALUES(2,'A','2026-10-21','','a.mp4',5,NULL,'uploading',NULL,NULL,NULL,NULL,'tape',42,1,1);"
            "INSERT INTO edits(id,project_id,name,created_at,updated_at) VALUES(10,2,'A',1,1);"
            "INSERT INTO reel_sources VALUES(10,2);")
        rows = old.execute("SELECT * FROM projects").fetchall()
    old.close()
    db.use_path_for_tests(path)
    conn = es._c()
    es._migrate_twitch()  # a second run is a no-op
    if rows:
        got = [tuple(r) for r in conn.execute("SELECT * FROM projects ORDER BY id")]
        assert got == [(*r, None, None) for r in rows]
        assert conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='px'").fetchone()
    assert [es.get_project(i)["kind"] for i in (1, 2)] == ["vod", "tape"]
    assert es.get_project(2)["reel_edit_id"]
    pid = es.create_twitch_project("x", "2026-11-01", VOD, None, 1)
    assert pid == 3 and es.create_edit(pid, "x")["project_id"] == 3
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    with pytest.raises(sqlite3.IntegrityError):
        es.create_edit(999, "x")
