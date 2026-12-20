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
        status, got = await a.admin("POST", "/api/editor/refs",  # no browser in tests: the length must be typed
                                    {"url": "https://www.instagram.com/reel/C1a2B3c4D5e/", "title": "x"})
        assert status == 400 and got["error"] == refs.TYPE_LENGTH
        assert await a.admin("POST", "/api/editor/refs", {"url": YT, "title": "x"}) == (400, {"error": refs.TYPE_LENGTH})
        status, r = await a.admin("POST", "/api/editor/refs", {"url": YT, "title": "Ace clutch", "game": "Valorant",
                                                               "tags": ["Pacing", "pacing"], "duration_s": 60})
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
    body = {"title": "Reel file", "size": 100, "mime": "video/mp4"}
    async with api() as a:
        assert (await a.admin("POST", "/api/editor/refs/uploads", {**body, "mime": "image/png"}))[0] == 400
        assert (await a.admin("POST", "/api/editor/refs/uploads", {**body, "size": refs.MAX_BYTES + 1}))[0] == 400
        assert (await a.admin("POST", "/api/editor/refs/uploads",  # Instagram is link only now
                              {**body, "source_url": "https://www.instagram.com/reel/C1a2B3c4D5e/"}))[0] == 400
        assert (await a.editor("POST", "/api/editor/refs/uploads", body))[0] == 403
        status, up = await a.admin("POST", "/api/editor/refs/uploads", body)
        assert status == 201 and up["upload_url"]
        pending = drive["files"]["pending"]
        assert pending["appProperties"] == {"ref_id": str(up["id"])}
        assert pending["parents"] == [db.meta_get(refs.FOLDER_KEY)]
        assert (await a.admin("GET", "/api/editor/refs"))[1]["refs"] == []  # invisible until complete
        drive["files"]["GOOD"] = {"parents": pending["parents"], "appProperties": pending["appProperties"],
                                  "size": 100, "mimeType": "video/mp4"}
        drive["files"]["GOOD"]["videoMediaMetadata"] = {"durationMillis": "12500"}
        status, r = await a.admin("POST", f"/api/editor/refs/{up['id']}/complete", {"file_id": "GOOD"})
        assert status == 200 and r["kind"] == "file" and r["drive_file_id"] == "GOOD" and r["duration_s"] == 12.5
        assert shared == [("GOOD", "ed@x.com", "reader")]
        # a second upload whose Drive file has the wrong type is refused and its own file deleted
        status, up2 = await a.admin("POST", "/api/editor/refs/uploads", body)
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
async def test_the_editor_never_sets_a_reels_length(drive):
    r = refs.create_upload("aryan", "F", 10, "video/mp4", now=1.0)  # no length typed, none from Drive
    refs.mark_uploaded(r["id"], "FILE", "aryan", now=1.0)
    got = refs.record_progress(r["id"], "editor", [[0, 1]], 1)
    assert got["duration_s"] is None and got["watched_pct"] == 0 and got["watched_at"] is None
    assert refs.record_progress(r["id"], "admin", [], 40)["duration_s"] == 40  # the streamer may
    refs.record_progress(r["id"], "editor", [[0, 36]], 1)
    assert refs.get(r["id"])["duration_s"] == 40 and refs.get(r["id"])["watched_at"] is not None
    with pytest.raises(ValueError):
        refs.create_link("aryan", YT, "No length", None, None, None)


@pytest.mark.asyncio
async def test_huge_numbers_are_400_not_a_crash(drive):
    r, ig = _yt(), refs.create_link("aryan", IG, "Hook", None, [], 40.0, now=1.0)
    with pytest.raises(ValueError):
        refs.create_link("aryan", YT, "x", None, None, 10**400)
    with pytest.raises(ValueError):
        refs.record_progress(r["id"], "editor", [[0, 10**400]])
    with pytest.raises(ValueError):
        refs.record_progress(r["id"], "admin", [], 10**400)
    with pytest.raises(ValueError):
        refs.record_view(ig["id"], "editor", True, 10**400)


@pytest.mark.asyncio
async def test_editor_archives_only_after_watching_and_never_deletes(drive):
    r = _yt()
    async with api() as a:
        base = f"/api/editor/refs/{r['id']}"
        assert await a.editor("POST", f"{base}/archive") == (403, {"error": refs.WATCH_FIRST})
        assert await a.editor("DELETE", base) == (403, {"error": refs.ONLY_STREAMER})
        refs.record_progress(r["id"], "editor", [[0, 100]])
        assert (await a.editor("POST", f"{base}/archive"))[1]["status"] == "archived"
        assert [x["id"] for x in (await a.editor("GET", "/api/editor/refs?status=archived"))[1]["refs"]] == [r["id"]]
        assert (await a.editor("POST", f"{base}/unarchive"))[1]["status"] == "live"
        assert await a.editor("DELETE", base) == (403, {"error": refs.ONLY_STREAMER})
        assert (await a.admin("DELETE", base))[0] == 200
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


IG = "https://www.instagram.com/reel/C1a2B3c4D5e/?igsh=x"


@pytest.mark.asyncio
async def test_instagram_is_a_link_with_its_length_read_or_typed(drive, monkeypatch):
    async def length(url):
        assert url == "https://www.instagram.com/reel/C1a2B3c4D5e/"
        return 42.5
    async with api() as a:
        status, r = await a.admin("POST", "/api/editor/refs", {"url": IG, "title": "Hook", "duration_s": 30})
        assert status == 201 and r["kind"] == "instagram" and r["duration_s"] == 30 and r["play_pressed"] is False
        monkeypatch.setattr(refs, "reel_length", length)
        status, r = await a.admin("POST", "/api/editor/refs", {"url": IG, "title": "Read"})
        assert status == 201 and r["duration_s"] == 42.5


@pytest.mark.asyncio
async def test_instagram_seen_needs_play_pressed_and_ninety_percent_on_screen(drive):
    r = refs.create_link("aryan", IG, "Hook", None, [], 40.0, now=1.0)
    url = f"/api/editor/refs/{r['id']}/view"
    # the streamer's views never count, and played intervals are refused for Instagram
    refs.record_view(r["id"], "admin", True, 30, now=10)
    assert refs.get(r["id"])["visible_s"] == 0
    with pytest.raises(ValueError):
        refs.record_progress(r["id"], "editor", [[0, 40]])
    # time on screen without pressing play is not watching
    got = refs.record_view(r["id"], "editor", False, 20, now=100)
    assert got["visible_s"] == 20 and got["watched_pct"] == 0 and got["watched_at"] is None
    # one call adds at most the time that passed since the last call + 5 s
    got = refs.record_view(r["id"], "editor", True, 30, now=101)
    assert got["visible_s"] == 26 and got["play_pressed"] is True and got["watched_at"] is None
    got = refs.record_view(r["id"], "editor", False, 30, now=120)  # capped at 24 (19 s passed + 5): 50 s >= 90% of 40
    assert got["visible_s"] == 50 and got["watched_at"] == 120 and got["watched_pct"] == 1.0
    async with api() as a:
        assert (await a.editor("POST", url, {"play_pressed": "yes", "visible_s": 1}))[0] == 400
        assert (await a.editor("POST", url, {"play_pressed": True, "visible_s": -1}))[0] == 400
        assert (await a.editor("POST", url, {"play_pressed": True, "visible_s": 3}))[0] == 200
        yt = _yt()
        assert (await a.editor("POST", f"/api/editor/refs/{yt['id']}/view",
                               {"play_pressed": True, "visible_s": 3}))[0] == 400


@pytest.mark.asyncio
async def test_reel_length_is_none_without_a_browser(drive):
    config._data["flats_browser"] = "off"
    assert await refs.reel_length("https://www.instagram.com/reel/C1a2B3c4D5e/") is None


def test_an_instagram_row_with_an_uploaded_file_counts_what_was_played(drive):
    """Rows from before link-only Instagram (kind instagram, file uploaded) keep the played-interval rule."""
    r = refs.create_link("aryan", IG, "Old", None, [], 20.0, now=1.0)
    with db.transaction() as conn:
        conn.execute("UPDATE editor_refs SET drive_file_id='F' WHERE id=?", (r["id"],))
    got = refs.record_progress(r["id"], "editor", [[0, 19]], now=5)
    assert got["watched_pct"] == pytest.approx(0.95) and got["watched_at"] == 5
    with pytest.raises(ValueError):
        refs.record_view(r["id"], "editor", True, 10)


@pytest.mark.asyncio
async def test_folders_sort_watched_reels(drive):
    r1, r2 = _yt(), refs.create_link("aryan", "https://youtu.be/aaaaaaaaaaa", "Heist", "GTA", [], 10, now=2.0)
    async with api() as a:
        f1 = f"/api/editor/refs/{r1['id']}/folder"
        assert await a.editor("POST", f1, {"folder": "Hooks"}) == (403, {"error": refs.WATCH_FIRST})
        refs.record_progress(r1["id"], "editor", [[0, 100]])
        for bad in ({}, {"folder": "  "}, {"folder": "x" * 41}, {"folder": 3}):
            assert (await a.editor("POST", f1, bad))[0] == 400
        assert (await a.editor("POST", f1, {"folder": " Hooks "}))[1]["folder"] == "Hooks"
        # the streamer may file an unwatched one; another spelling joins the first one's folder
        r2f = f"/api/editor/refs/{r2['id']}/folder"
        assert (await a.admin("POST", r2f, {"folder": "HOOKS"}))[1]["folder"] == "Hooks"
        assert (await a.editor("GET", "/api/editor/refs/folders"))[1] == {"folders": [{"name": "Hooks", "count": 2}]}
        got = (await a.editor("GET", "/api/editor/refs?folder=hooks"))[1]["refs"]
        assert sorted(x["id"] for x in got) == sorted([r1["id"], r2["id"]])
        hits = (await a.editor("GET", "/api/editor/search?q=hook"))[1]["hits"]
        assert sorted(h["ref_id"] for h in hits) == sorted([r1["id"], r2["id"]])
        await a.editor("POST", f"{f1[:-7]}/archive")  # archived refs leave the counts
        assert (await a.editor("GET", "/api/editor/refs/folders"))[1] == {"folders": [{"name": "Hooks", "count": 1}]}
        assert (await a.editor("POST", f1, {"folder": None}))[1]["folder"] is None
        assert (await a.editor("POST", "/api/editor/refs/999/folder", {"folder": "x"}))[0] == 404
