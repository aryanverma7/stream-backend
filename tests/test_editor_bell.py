import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from core import db
from editor import editor_bell
from editor import editor_store as es


@pytest.fixture(autouse=True)
def setup(tmp_path):
    db.use_path_for_tests(tmp_path / "b.db")


def _world():
    p = es.create_project("Ace", "2026-10-20", "", "v.mp4", 5, now=1.0)
    t = es.create_edit(p["id"], "Jett dash", now=1.0)
    it = es.create_iteration(t["id"], "a.mp4", 1, "u", now=1.0)
    return p, t, it


def test_bell_lists_only_other_persons_events():
    p, t, it = _world()
    ids = dict(p=p["id"], t=t["id"], i=it["id"])
    mine = es.record_event("Aryan", "edit_created", "Aryan added edit", project_id=ids["p"], now=2.0)
    sys_ev = es.record_event("system", "delete_done", "Deleted x", now=3.0)
    c = es.record_event("ed", "comment_added", "ed commented: secret snippet", project_id=ids["p"],
                        edit_id=ids["t"], iteration_id=ids["i"], now=4.0)
    r = es.record_event("ed", "edit_created", "ed added edit Jett dash", project_id=ids["p"],
                        edit_id=ids["t"], now=5.0)
    feed = editor_bell.feed("aryan")  # case-insensitive self match
    assert [i["id"] for i in feed["items"]] == [r, c]
    assert feed["items"][0] == {"id": r, "at": 5.0, "actor": "ed", "kind": "edit_created",
                                "summary": "ed added edit Jett dash", "project_id": ids["p"],
                                "edit_id": ids["t"], "iteration_id": None, "comment_id": None,
                                "start_s": None, "seen": False}
    assert "secret" not in feed["items"][1]["summary"]
    assert feed["items"][1]["summary"] == "ed commented on Jett dash v1"
    assert [i["id"] for i in editor_bell.feed("ed")["items"]] == [mine]
    assert sys_ev not in [i["id"] for i in editor_bell.feed("ed")["items"]]
    assert [i["id"] for i in editor_bell.feed("aryan", after_id=c)["items"]] == [r]
    assert [i["id"] for i in editor_bell.feed("aryan", limit=1)["items"]] == [r]


def test_bell_unseen_and_mark_seen():
    a = es.record_event("ed", "edit_created", "x", now=1.0)
    b = es.record_event("ed", "edit_created", "y", now=2.0)
    assert editor_bell.feed("Aryan")["unseen"] == 2
    editor_bell.mark_seen("Aryan", a)
    assert editor_bell.feed("aryan")["unseen"] == 1
    editor_bell.mark_seen("aryan", b)
    editor_bell.mark_seen("aryan", a)  # never moves back
    assert editor_bell.feed("aryan")["unseen"] == 0
    assert db.meta_get("bell_seen_aryan") == str(b)
    assert editor_bell.feed("ed")["unseen"] == 0


def test_mark_seen_on_fresh_db_without_meta_table():
    a = es.record_event("ed", "edit_created", "x", now=1.0)
    b = es.record_event("ed", "edit_created", "y", now=2.0)
    assert db.get().execute("SELECT 1 FROM sqlite_master WHERE name='meta'").fetchone() is None
    editor_bell.mark_seen("aryan", ids=[b])
    editor_bell.mark_seen("aryan", a)
    assert editor_bell.feed("aryan")["unseen"] == 0


def test_mark_seen_clamps_to_newest_event():
    a = es.record_event("ed", "edit_created", "x", now=1.0)
    editor_bell.mark_seen("aryan", a + 1000)
    assert db.meta_get("bell_seen_aryan") == str(a)
    b = es.record_event("ed", "edit_created", "y", now=2.0)
    assert editor_bell.feed("aryan")["unseen"] == 1 and b > a


def test_bell_shows_system_iteration_ready_only():
    p, t, it = _world()
    a = es.record_event("system", "iteration_ready", "recovered", project_id=p["id"], edit_id=t["id"],
                        iteration_id=it["id"], now=2.0)
    es.record_event("system", "delete_done", "Deleted x", now=3.0)
    for who in ("aryan", "ed"):
        assert [i["id"] for i in editor_bell.feed(who)["items"]] == [a]
        assert editor_bell.feed(who)["unseen"] == 1


def test_comment_items_carry_comment_id_and_start_s(monkeypatch):
    from core.config import config
    from editor import editor_comments as ec
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "editor_github_username": "ed"})
    p, t, it = _world()
    point = ec.add_comment(it["id"], "aryan", "fix", "at 12s", start_s=12.5, now=2.0)
    general = ec.add_comment(it["id"], "aryan", "fix", "general", now=3.0)
    ec.add_reply(point["id"], "aryan", "re", now=4.0)
    ec.set_fixed(point["id"], True, "ed", now=5.0)
    got = [(i["kind"], i["comment_id"], i["start_s"]) for i in editor_bell.feed("ed")["items"]]
    assert got == [("reply_added", point["id"], 12.5), ("comment_added", general["id"], None),
                   ("comment_added", point["id"], 12.5)]  # comment_fixed is the streamer's alone
    fixed = editor_bell.feed("aryan")["items"]
    assert [(i["kind"], i["comment_id"], i["summary"]) for i in fixed] == [
        ("comment_fixed", point["id"], "ed marked a comment fixed on Jett dash v1")]


def test_mark_single_items_seen():
    a, b, c = (es.record_event("ed", "edit_created", x, now=1.0) for x in "abc")
    editor_bell.mark_seen("Aryan", ids=[b, 10**6])  # an id with no event is ignored
    feed = editor_bell.feed("aryan")
    assert feed["unseen"] == 2
    assert {i["id"]: i["seen"] for i in feed["items"]} == {a: False, b: True, c: False}
    assert editor_bell.feed("ed")["unseen"] == 0
    editor_bell.mark_seen("aryan", up_to_id=a)
    assert editor_bell.feed("aryan")["unseen"] == 1
    editor_bell.mark_seen("aryan", up_to_id=b)  # prunes the single mark it now covers
    assert db.get().execute("SELECT COUNT(*) FROM bell_seen").fetchone()[0] == 0
    editor_bell.mark_seen("aryan", ids=[a])  # at or below the marker: nothing stored
    assert db.get().execute("SELECT COUNT(*) FROM bell_seen").fetchone()[0] == 0
    assert [i["seen"] for i in editor_bell.feed("aryan")["items"]] == [False, True, True]
