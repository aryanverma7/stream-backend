import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from core import db
from editor import editor_store as es
from editor import notifier
from core.config import config

T = 1000.0


@pytest.fixture(autouse=True)
def setup(monkeypatch, tmp_path):
    db.use_path_for_tests(tmp_path / "t.db")
    monkeypatch.setattr(config, "_data", {"discord_notifications_enabled": True,
                                          "authorized_github_usernames": ["Aryan"],
                                          "editor_github_username": "ed"})
    db.ensure(db._META_DDL)
    db.meta_set("notify_cursor", "0")  # an existing install: the first-run baseline is tested separately


def outbox():
    return [dict(r) for r in db.get().execute(
        "SELECT recipient_role, content, dedupe_key FROM dm_outbox ORDER BY id")]


def edit_with_version(name="Jett dash", versions=1):
    p = es.create_project("Ace", "2026-10-20", "", "v.mp4", 5, now=1.0)
    t = es.create_edit(p["id"], name, now=1.0)
    its = [es.create_iteration(t["id"], "a.mp4", 1, "u", now=1.0) for _ in range(versions)]
    return p, t, its[-1]


def ev(actor, kind, it, at, edit=None):
    edit = edit or es.get_edit(it["edit_id"])
    return es.record_event(actor, kind, "s", project_id=edit["project_id"], edit_id=edit["id"],
                           iteration_id=it["id"], now=at)


def ready(name, tape=False, at=T):
    p = es.create_project(name, "2026-10-20", "", "v.mp4", 5, now=1.0, duration_s=30 if tape else None)
    es.record_event("agent", "vod_ready", "s", project_id=p["id"], now=at)
    return p


@pytest.mark.asyncio
async def test_single_vod_ready_dms_editor_after_quiet():
    p = ready("Stream 0412")
    await notifier.run(T)
    await notifier.run(T + notifier.DIGEST_QUIET_SECONDS - 1)
    assert outbox() == []
    await notifier.run(T + notifier.DIGEST_QUIET_SECONDS)
    await notifier.run(T + 5000)
    assert outbox() == [{"recipient_role": "editor",
                         "content": "New VOD ready: Stream 0412. Open the editor page to download it.",
                         "dedupe_key": "ready:" + str(db.get().execute("SELECT MAX(id) FROM events").fetchone()[0])}]


@pytest.mark.asyncio
async def test_tapes_sent_together_are_one_grouped_dm():
    for i in range(8):
        ready(f"Tape {i}", tape=True, at=T + i * 120)  # finishing one after another
    await notifier.run(T + 7 * 120 + 599)
    assert outbox() == []
    await notifier.run(T + 7 * 120 + 600)
    assert [r["content"] for r in outbox()] == [
        "8 new tapes are ready: Tape 0, Tape 1, Tape 2, Tape 3, Tape 4 and 3 more."
        " Open the editor page to download them."]


@pytest.mark.asyncio
async def test_mixed_batch_counts_vods_and_tapes_once_each():
    v1, v2 = ready("Stream A"), ready("Stream B")
    c = ready("Tape X", tape=True)
    es.record_event("system", "vod_ready", "s", project_id=c["id"], now=T)  # a repeat is not a second tape
    await notifier.run(T + 600)
    assert [r["content"] for r in outbox()] == [
        "2 new VODs and 1 new tape are ready: Stream A, Stream B, Tape X. Open the editor page to download them."]


@pytest.mark.asyncio
async def test_ready_dm_skips_deleted_projects_and_never_mixes_with_comment_digest():
    ready("Stream A")
    es.record_event("agent", "vod_ready", "s", project_id=999, now=T)
    _, _, it = edit_with_version()
    ev("Aryan", "comment_added", it, T)
    await notifier.run(T + 600)
    assert sorted(r["content"] for r in outbox()) == [
        "Aryan: 1 comment on Jett dash v1.",
        "New VOD ready: Stream A. Open the editor page to download it."]


@pytest.mark.asyncio
async def test_ready_dm_skips_soft_deleted_and_deleting_projects():
    from editor import deletions
    ready("Kept")
    soft = ready("Soft")
    es._set("projects", soft["id"], None, deleted_at=5.0)
    vod = ready("Vod going")
    es._set("projects", vod["id"], None, vod_status="deleting")
    proj = ready("Project going")
    es.mark_vod_ready(proj["id"], "V")
    deletions.request_delete("project", proj["id"], proj["name"], username="Aryan", role="admin", now=T)
    await notifier.run(T + 600)
    assert [r["content"] for r in outbox() if r["recipient_role"] == "editor"] == [
        "New VOD ready: Kept. Open the editor page to download it."]


@pytest.mark.asyncio
async def test_ready_batch_of_only_deleted_projects_sends_nothing():
    es.record_event("agent", "vod_ready", "s", project_id=999, now=T)
    await notifier.run(T + 600)
    assert outbox() == [] and db.get().execute("SELECT COUNT(*) FROM digest_pending").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_iteration_ready_dms_streamer():
    _, t, it = edit_with_version(versions=2)
    ev("ed", "iteration_ready", it, T)
    ev("Aryan", "iteration_ready", es.create_iteration(t["id"], "b.mp4", 1, "u", now=1.0), T)  # never to yourself
    await notifier.run(T)
    assert outbox() == [{"recipient_role": "streamer", "content": "Jett dash v2 is ready to review.",
                         "dedupe_key": f"iteration_ready:{it['id']}"}]


@pytest.mark.asyncio
async def test_own_events_never_notify_yourself():
    _, _, it = edit_with_version()
    ev("aryan", "comment_added", it, T)
    await notifier.run(T + 700)
    assert [r["recipient_role"] for r in outbox()] == ["editor"]
    assert outbox()[0]["content"] == "aryan: 1 comment on Jett dash v1."


@pytest.mark.asyncio
async def test_burst_of_comments_gives_one_digest_after_quiet():
    _, _, it = edit_with_version()
    for i in range(20):
        ev("ed", "comment_added", it, T + i * 10)
    await notifier.run(T + 700)
    assert outbox() == []
    await notifier.run(T + 791)
    assert len(outbox()) == 1
    assert outbox()[0]["content"] == "ed: 20 comments on Jett dash v1."
    assert outbox()[0]["dedupe_key"].startswith("digest:streamer:")
    await notifier.run(T + 2000)
    assert len(outbox()) == 1


@pytest.mark.asyncio
async def test_cursor_survives_restart_no_double_processing(tmp_path):
    p = es.create_project("Ace", "2026-10-20", "", "v.mp4", 5, now=1.0)
    _, _, it = edit_with_version()
    es.record_event("system", "vod_ready", "s", project_id=p["id"], now=T)
    ev("ed", "comment_added", it, T)
    await notifier.run(T + 10)
    db.use_path_for_tests(tmp_path / "t.db")  # restart
    await notifier.run(T + 20)
    assert db.get().execute("SELECT COUNT(*) FROM digest_pending").fetchone()[0] == 2
    await notifier.run(T + 700)
    assert sorted(r["recipient_role"] for r in outbox()) == ["editor", "streamer"]


@pytest.mark.asyncio
async def test_digest_groups_by_edit_and_version():
    _, t, it1 = edit_with_version()
    it2 = es.create_iteration(t["id"], "b.mp4", 1, "u", now=1.0)
    tape = es.create_project("Tape 0412", "2026-10-20", "", "c.mp4", 5, now=1.0, duration_s=30)
    reel = es.reel_for_tape(tape["id"])
    rit = es.create_iteration(reel["id"], "r.mp4", 1, "u", now=1.0)
    for k in ["comment_added"] * 6 + ["reply_added"] * 2 + ["comment_resolved", "start_over"]:
        ev("Aryan", k, it2, T)
    ev("Aryan", "reply_added", it1, T)
    ev("Aryan", "comment_added", rit, T)
    ev("ed", "comment_added", it2, T)  # goes to the streamer, not in the editor's digest
    await notifier.run(T + 600)
    assert outbox()[0] == {
        "recipient_role": "editor",
        "content": "Aryan: 6 comments, 2 replies, 1 resolved, started over on Jett dash v2;"
                   " 1 reply on Jett dash v1; 1 comment on Tape 0412 v1.",
        "dedupe_key": "digest:editor:" + str(db.get().execute(
            "SELECT MAX(id) FROM events WHERE actor='Aryan'").fetchone()[0])}
    assert outbox()[1]["content"] == "ed: 1 comment on Jett dash v2."


@pytest.mark.asyncio
async def test_fixed_marks_digest_to_the_streamer_only():
    _, _, it = edit_with_version()
    ev("ed", "comment_fixed", it, T)
    ev("ed", "comment_fixed", it, T)
    ev("Aryan", "comment_fixed", it, T)  # the streamer's own mark tells nobody
    await notifier.run(T + 600)
    assert [(r["recipient_role"], r["content"]) for r in outbox()] == [
        ("streamer", "ed: 2 marked fixed on Jett dash v1.")]


@pytest.mark.asyncio
async def test_system_actor_digests_nothing():
    _, _, it = edit_with_version()
    for actor in ("system", "agent", "stranger"):
        ev(actor, "comment_added", it, T)
    ev("ed", "edit_created", it, T)
    await notifier.run(T + 10_000)
    assert outbox() == []
    assert db.meta_get("notify_cursor") == str(db.get().execute("SELECT MAX(id) FROM events").fetchone()[0])


@pytest.mark.asyncio
async def test_failure_stops_at_event_and_never_raises(monkeypatch):
    p = es.create_project("Ace", "2026-10-20", "", "v.mp4", 5, now=1.0)
    e1 = es.record_event("system", "vod_ready", "s", project_id=p["id"], now=T)
    es.record_event("system", "vod_ready", "s", project_id=p["id"], now=T)
    real = es.get_project
    monkeypatch.setattr(es, "get_project", lambda i: (_ for _ in ()).throw(RuntimeError("boom")))
    await notifier.run(T)
    assert db.meta_get("notify_cursor") == "0"
    monkeypatch.setattr(es, "get_project", real)
    await notifier.run(T + 600)
    assert len(outbox()) == 1 and db.meta_get("notify_cursor") == str(e1 + 1)


@pytest.mark.asyncio
async def test_event_for_a_missing_row_is_skipped_not_wedged():
    es.record_event("system", "vod_ready", "s", project_id=999, now=T)
    es.record_event("ed", "iteration_ready", "s", iteration_id=999, now=T)
    await notifier.run(T)
    assert outbox() == [] and db.meta_get("notify_cursor") == "2"


@pytest.mark.asyncio
async def test_back_online_dm_after_long_gap_only_once():
    notifier._reset_for_tests()
    notifier.set_boot_last_seen(T)
    now = T + notifier.OUTAGE_SECONDS + 1500
    await notifier.back_online_once(now)
    await notifier.back_online_once(now + 30)
    assert outbox() == [{"recipient_role": "editor",
                         "content": "The editor site is back online (it was down for about 35 min).",
                         "dedupe_key": f"back_online:{int(T)}"}]
    notifier._reset_for_tests()  # a second process with the same prev: deduped by key
    notifier.set_boot_last_seen(T)
    await notifier.back_online_once(now + 60)
    assert len(outbox()) == 1


@pytest.mark.asyncio
async def test_no_back_online_for_short_restart():
    notifier._reset_for_tests()
    notifier.set_boot_last_seen(T)
    await notifier.back_online_once(T + notifier.OUTAGE_SECONDS)
    notifier._reset_for_tests()
    notifier.set_boot_last_seen(None)
    await notifier.back_online_once(T + 99999)
    notifier.notify_outbox.ensure_schema()
    assert outbox() == []


@pytest.mark.asyncio
async def test_first_run_baselines_cursor_and_skips_history():
    db.get().execute("DELETE FROM meta WHERE key='notify_cursor'")
    p = es.create_project("Ace", "2026-10-20", "", "v.mp4", 5, now=1.0)
    old = es.record_event("system", "vod_ready", "s", project_id=p["id"], now=T)
    await notifier.run(T)
    assert outbox() == [] and db.meta_get("notify_cursor") == str(old)
    es.record_event("system", "vod_ready", "s", project_id=p["id"], now=T)
    await notifier.run(T + 600)
    assert len(outbox()) == 1


def test_display_name_escapes_discord_markdown():
    """Audit run-2: second guard behind share_links' guest-name check."""
    assert notifier.display_name("guest:[x](https://e.example)\n**y**") == \
        r"\[x\]\(https\:\/\/e\.example\) \*\*y\*\*"
    assert notifier.display_name("Aryan") == "Aryan"
