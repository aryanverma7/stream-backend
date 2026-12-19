"""Recommended reels (editor/references.py): links, uploads, watch tracking, archive/delete rules, search, DMs."""
import pytest

from core import db
from editor import editor_bell
from editor import gdrive
from editor import notifier
from editor import references as refs
from core.config import config
from tests.test_editor_api import api, drive  # noqa: F401  (drive: the fake Drive + config fixture)

YT = "https://www.youtube.com/shorts/dQw4w9WgXcQ"


def test_link_validation_normalises_and_refuses_the_rest():
    canon = ("youtube", "https://www.youtube.com/watch?v=dQw4w9WgXcQ")
    for url in (YT, "https://youtu.be/dQw4w9WgXcQ", "https://m.youtube.com/watch?v=dQw4w9WgXcQ&t=3",
                "https://youtube.com/shorts/dQw4w9WgXcQ?feature=share"):
        assert refs.normalise_link(url) == canon, url
    assert refs.normalise_link("https://www.instagram.com/reel/C1a2B3c4D5e/?igsh=x") == \
        ("instagram", "https://www.instagram.com/reel/C1a2B3c4D5e/")
    for url in ("http://youtu.be/dQw4w9WgXcQ", "https://evil.com/shorts/dQw4w9WgXcQ", "https://youtu.be/short",
                "https://www.youtube.com/channel/x", "https://user@youtu.be/dQw4w9WgXcQ",
                "https://youtu.be:444/dQw4w9WgXcQ", "https://www.instagram.com/p/C1a2B3c4D5e/",
                "https://www.youtube.com.evil.com/watch?v=dQw4w9WgXcQ", "javascript:alert(1)", None, 5):
        with pytest.raises(ValueError):
            refs.normalise_link(url)


@pytest.mark.asyncio
async def test_only_the_streamer_adds_and_a_bad_link_is_400(drive):
    async with api() as a:
        assert (await a.editor("POST", "/api/editor/refs", {"url": YT, "title": "x"}))[0] == 403
        assert (await a.admin("POST", "/api/editor/refs", {"url": "https://vimeo.com/1", "title": "x"}))[0] == 400
        status, got = await a.admin("POST", "/api/editor/refs",
                                    {"url": "https://www.instagram.com/reel/C1a2B3c4D5e/", "title": "x"})
        assert status == 400 and "upload" in got["error"]
        status, r = await a.admin("POST", "/api/editor/refs",
                                  {"url": YT, "title": "Ace clutch", "game": "Valorant", "tags": ["Pacing", "pacing"]})
        assert status == 201 and r["kind"] == "youtube" and r["tags"] == ["pacing"] and r["status"] == "live"
        assert (await a.admin("PATCH", f"/api/editor/refs/{r['id']}", {"title": "New"}))[1]["title"] == "New"
        assert (await a.editor("PATCH", f"/api/editor/refs/{r['id']}", {"title": "No"}))[0] == 403
        assert (await a.admin("POST", "/api/editor/refs", {"url": YT, "title": "t", "tags": list("abcdefghijk")}))[0] == 400


@pytest.mark.asyncio
async def test_file_upload_checks_drive_and_shares_with_the_editor(drive, monkeypatch):
    shared = []

    async def share(fid, email, role="reader"):
        shared.append((fid, email, role))
    monkeypatch.setattr(gdrive, "share_with", share)
    config._data["editor_google_email"] = "ed@x.com"
    db.meta_set("gdrive_root", "ROOT")
    body = {"title": "IG reel", "size": 100, "mime": "video/mp4",
            "source_url": "https://www.instagram.com/reel/C1a2B3c4D5e/"}
    async with api() as a:
        assert (await a.admin("POST", "/api/editor/refs/uploads", {**body, "mime": "image/png"}))[0] == 400
        assert (await a.admin("POST", "/api/editor/refs/uploads", {**body, "size": refs.MAX_BYTES + 1}))[0] == 400
        assert (await a.admin("POST", "/api/editor/refs/uploads", {**body, "source_url": YT}))[0] == 400
        assert (await a.editor("POST", "/api/editor/refs/uploads", body))[0] == 403
        status, up = await a.admin("POST", "/api/editor/refs/uploads", body)
        assert status == 201 and up["upload_url"]
        pending = drive["files"]["pending"]
        assert pending["appProperties"] == {"ref_id": str(up["id"])}
        assert pending["parents"] == [db.meta_get(refs.FOLDER_KEY)]
        assert (await a.admin("GET", "/api/editor/refs"))[1]["refs"] == []  # invisible until complete
        drive["files"]["GOOD"] = {"parents": pending["parents"], "appProperties": pending["appProperties"],
                                  "size": 100, "mimeType": "video/mp4"}
        status, r = await a.admin("POST", f"/api/editor/refs/{up['id']}/complete", {"file_id": "GOOD"})
        assert status == 200 and r["kind"] == "instagram" and r["drive_file_id"] == "GOOD"
        assert r["source_url"] == "https://www.instagram.com/reel/C1a2B3c4D5e/"
        assert shared == [("GOOD", "ed@x.com", "reader")]
        # a second upload whose Drive file has the wrong type is refused and its own file deleted
        status, up2 = await a.admin("POST", "/api/editor/refs/uploads", {**body, "source_url": None})
        drive["files"]["BAD"] = {**drive["files"]["pending"], "size": 100, "mimeType": "video/webm"}
        assert (await a.admin("POST", f"/api/editor/refs/{up2['id']}/complete", {"file_id": "BAD"}))[0] == 400
        assert drive["deleted"] == ["BAD"]


def _yt(duration=100.0):
    return refs.create_link("aryan", YT, "Ace", "Valorant", ["pacing"], duration, now=1.0)


@pytest.mark.asyncio
async def test_watched_needs_ninety_percent_of_the_editors_own_plays(drive):
    r = _yt()
    async with api() as a:
        url = f"/api/editor/refs/{r['id']}/progress"
        # the streamer's plays never count
        assert (await a.admin("POST", url, {"played": [[0, 100]]}))[1]["watched_pct"] == 0
        # seeking to the end adds only what was played
        got = (await a.editor("POST", url, {"played": [[0, 10], [95, 100]]}))[1]
        assert got["watched_pct"] == pytest.approx(0.15) and got["watched_at"] is None and got["watched_s"] == 100
        got = (await a.editor("POST", url, {"played": [[5, 60], [60, 80]]}))[1]  # overlaps counted once
        assert got["watched_pct"] == pytest.approx(0.85) and got["watched_at"] is None
        # a smaller reported duration cannot shrink the bar
        assert (await a.editor("POST", url, {"played": [], "duration_s": 50}))[1]["watched_at"] is None
        got = (await a.editor("POST", url, {"played": [[80, 85]]}))[1]
        assert got["watched_pct"] == pytest.approx(0.9) and got["watched_at"] is not None
        assert got["first_seen_at"] == got["watched_at"] and got["last_played_at"] is not None
        for bad in ({"played": [[5, 1]]}, {"played": [["a", 2]]}, {"played": "x"}, {"played": [[-1, 2]]}):
            assert (await a.editor("POST", url, bad))[0] == 400
        assert (await a.editor("POST", "/api/editor/refs/999/progress", {"played": []}))[0] == 404


@pytest.mark.asyncio
async def test_youtube_duration_comes_from_the_player(drive):
    r = _yt(duration=None)
    refs.record_progress(r["id"], "editor", [[0, 30]], 40)
    assert refs.get(r["id"])["watched_at"] is None and refs.get(r["id"])["duration_s"] == 40
    refs.record_progress(r["id"], "editor", [[30, 36]], 40)
    assert refs.get(r["id"])["watched_at"] is not None


@pytest.mark.asyncio
async def test_editor_archives_or_deletes_only_after_watching(drive):
    r = _yt()
    async with api() as a:
        base = f"/api/editor/refs/{r['id']}"
        assert await a.editor("POST", f"{base}/archive") == (403, {"error": refs.WATCH_FIRST})
        assert await a.editor("DELETE", base) == (403, {"error": refs.WATCH_FIRST})
        refs.record_progress(r["id"], "editor", [[0, 100]])
        assert (await a.editor("POST", f"{base}/archive"))[1]["status"] == "archived"
        assert [x["id"] for x in (await a.editor("GET", "/api/editor/refs?status=archived"))[1]["refs"]] == [r["id"]]
        assert (await a.editor("POST", f"{base}/unarchive"))[1]["status"] == "live"
        assert (await a.editor("DELETE", base))[0] == 200
        assert (await a.editor("GET", base + "/media-link"))[0] == 404
        assert (await a.admin("GET", "/api/editor/refs"))[1]["refs"] == []
    # the streamer may archive and delete an unwatched one
    r2 = _yt()
    async with api() as a:
        assert (await a.admin("POST", f"/api/editor/refs/{r2['id']}/archive"))[0] == 200


@pytest.mark.asyncio
async def test_file_delete_retries_until_drive_agrees(drive, monkeypatch):
    r = refs.create_upload("aryan", "F", 10, "video/mp4", now=1.0)
    refs.mark_uploaded(r["id"], "FILE", "aryan", now=1.0)
    calls = []

    async def fail(fid):
        calls.append(fid)
        raise gdrive.DriveError("boom", 500)
    monkeypatch.setattr(gdrive, "delete_file", fail)
    await refs.delete(r["id"], "admin", now=100.0)
    assert refs.get_row(r["id"])["status"] == "deleting" and calls == ["FILE"]
    await refs.run_due(101.0)  # backoff not over
    assert calls == ["FILE"]

    async def ok(fid):
        calls.append(fid)
    monkeypatch.setattr(gdrive, "delete_file", ok)
    await refs.run_due(100.0 + 30)
    assert refs.get_row(r["id"])["status"] == "deleted" and calls == ["FILE", "FILE"]


@pytest.mark.asyncio
async def test_list_filters_and_site_search(drive):
    a1 = refs.create_link("aryan", YT, "Ace clutch", "Valorant", ["pacing"], 10, now=1.0)
    a2 = refs.create_link("aryan", "https://youtu.be/aaaaaaaaaaa", "Heist", "GTA", ["Cuts", "music"], 10, now=2.0)
    assert [r["id"] for r in refs.list_refs(q="CLUTCH")] == [a1["id"]]
    assert [r["id"] for r in refs.list_refs(q="gta")] == [a2["id"]]
    assert [r["id"] for r in refs.list_refs(q="cut")] == [a2["id"]]  # a tag
    assert [r["id"] for r in refs.list_refs(game="valorant")] == [a1["id"]]
    assert [r["id"] for r in refs.list_refs(tag="MUSIC")] == [a2["id"]]
    assert [r["id"] for r in refs.list_refs()] == [a2["id"], a1["id"]]
    with pytest.raises(ValueError):
        refs.list_refs(status="deleted")
    async with api() as a:
        hits = (await a.editor("GET", "/api/editor/search?q=heist"))[1]["hits"]
        assert hits == [{"kind": "reference", "ref_id": a2["id"], "comment_id": None, "snippet": "Heist",
                         "status": "live"}]


@pytest.mark.asyncio
async def test_new_refs_reach_the_editors_bell_and_one_grouped_dm(drive):
    config._data["discord_notifications_enabled"] = True
    db.meta_set("notify_cursor", "0")
    refs.create_link("aryan", YT, "Ace clutch", None, None, 10, now=1000.0)
    refs.create_link("aryan", "https://youtu.be/aaaaaaaaaaa", "Heist: part 2", None, None, 10, now=1100.0)
    assert [i["kind"] for i in editor_bell.feed("cutguy")["items"]] == ["ref_added", "ref_added"]
    assert editor_bell.feed("aryan")["items"] == []
    await notifier.run(1100.0)
    await notifier.run(1100.0 + notifier.DIGEST_QUIET_SECONDS)
    rows = [dict(r) for r in db.get().execute("SELECT recipient_role, content FROM dm_outbox")]
    assert rows == [{"recipient_role": "editor",
                     "content": "2 new reference reels: Ace clutch, Heist: part 2. Open the editor page to watch them."}]
