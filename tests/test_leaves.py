import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from core import db
from editor import editor_bell
from editor import editor_quota as eq
from editor import leaves
from editor import notifier
from tests.test_editor_api import api, drive  # noqa: F401
from tests.test_editor_quota import D, MON, deliver, project, utc  # noqa: F401  (utc: fresh db, UTC, DMs on)


def _outbox():
    return [dict(r) for r in db.get().execute("SELECT recipient_role, content, dedupe_key FROM dm_outbox")]


def test_allowance_per_month_and_quarter_range_all_or_nothing():
    with pytest.raises(ValueError, match="over the sick leave allowance"):
        leaves.take("sick", "2026-11-17", "2026-11-19", "", "cutguy", MON)  # 3 days, 2 allowed
    assert leaves.view(MON)["leaves"] == []  # nothing of the refused range was kept
    leaves.take("sick", "2026-11-30", "2026-12-01", "", "cutguy", MON)  # one in Nov, one in Dec: fine
    leaves.take("sick", "2026-11-17", None, "flu", "cutguy", MON)
    with pytest.raises(ValueError, match="over"):
        leaves.take("sick", "2026-11-18", None, "", "cutguy", MON)
    with pytest.raises(ValueError, match="already leave on Tue 17 Nov"):
        leaves.take("exam", "2026-11-16", "2026-11-17", "", "cutguy", MON)
    leaves.take("exam", "2026-11-20", "2026-11-23", "", "cutguy", MON)  # 4 exam days in Q4
    with pytest.raises(ValueError, match="exam leave allowance"):
        leaves.take("exam", "2026-12-24", None, "", "cutguy", MON)
    leaves.take("exam", "2027-01-04", None, "", "cutguy", MON)  # a new quarter
    assert leaves.view(MON)["balance"] == {"sick": {"used": 2, "allowed": 2, "month": "2026-11"},
                                           "exam": {"used": 4, "allowed": 4, "quarter": "2026-Q4"}}
    for bad in (("holiday", "2026-11-25", None, ""), ("sick", "2026-11-08", None, ""),
                ("sick", "2027-03-20", None, ""), ("sick", "2026-12-03", "2026-12-02", ""),
                ("sick", "25-11-2026", None, ""), ("sick", "2026-12-03", None, "x" * 201)):
        with pytest.raises(ValueError):
            leaves.take(*bad, "cutguy", MON)


def test_cancel_frees_the_day_editor_only_own_future_days():
    a, = leaves.take("sick", "2026-11-17", None, "", "cutguy", MON)
    past, = leaves.take("exam", "2026-11-12", None, "", "cutguy", MON)
    mine, = leaves.take("exam", "2026-11-13", None, "", "aryan", MON)
    with pytest.raises(PermissionError):
        leaves.cancel(past["id"], "cutguy", MON)
    with pytest.raises(PermissionError):
        leaves.cancel(mine["id"], "cutguy", MON)
    assert leaves.cancel(a["id"], "cutguy", MON)["cancelled_by"] == "cutguy"
    with pytest.raises(ValueError):
        leaves.cancel(a["id"], "aryan", MON)
    assert leaves.cancel(past["id"], "aryan", MON)["cancelled_at"] == MON
    assert leaves.cancel(999, "aryan", MON) is None
    leaves.take("sick", "2026-11-17", "2026-11-18", "", "cutguy", MON)  # the day and the allowance are back


@pytest.mark.asyncio
async def test_editor_leave_dms_the_streamer_once_and_rings_the_bell():
    await notifier.run(MON)  # baseline the cursor
    leaves.take("sick", "2026-11-20", None, "fever", "cutguy", MON)
    leaves.take("exam", "2026-11-23", None, "", "aryan", MON)  # the streamer's own: no DM
    await notifier.run(MON)
    await notifier.run(MON + 60)
    assert _outbox() == [{"recipient_role": "streamer", "dedupe_key": _outbox()[0]["dedupe_key"],
                          "content": "Editor took sick leave: Fri 20 Nov (1 of 2 this month). Note: fever"}]
    assert [i["kind"] for i in editor_bell.feed("aryan")["items"]] == ["leave_taken"]
    assert [i["kind"] for i in editor_bell.feed("cutguy")["items"]] == ["leave_taken"]


def test_a_week_with_leave_is_judged_by_scaled_minutes():
    eq.start_week(MON)
    leaves.take("sick", "2026-11-17", "2026-11-18", "", "cutguy", MON)
    p = project()
    deliver(p, "video", MON, name="v1")
    for i in range(12):
        deliver(p, "reel", MON, name=f"r{i}")
    wk = eq.summary(MON + 7 * D)["weeks"][1]
    # default 2 videos x 10 + 10 reels x 1 = 30 minutes, 5 of 7 days: 21.4; done 10 + 12 = 22
    assert wk["leave_days"] == 2 and wk["target_minutes"] == 21.4 and wk["done_minutes"] == 22
    assert wk["status"] == "met"
    assert eq.monday_text(wk) == ("Last week's quota (16 Nov - 22 Nov): about 22 of 21.4 minutes "
                                  "(2 leave days). Met.")
    assert "about 1.4 minutes to go" in eq.friday_text({**wk, "done_minutes": 20}, 2)


def test_week_lists_its_live_leave_dates():
    eq.start_week(MON)
    leaves.take("sick", "2026-11-19", None, "", "cutguy", MON)
    gone, = leaves.take("exam", "2026-11-20", None, "", "cutguy", MON)
    leaves.cancel(gone["id"], "cutguy", MON)
    wk = eq.summary(MON + 7 * D)["weeks"][1]
    assert wk["leave_dates"] == ["2026-11-19"] and wk["leave_days"] == 1


@pytest.mark.asyncio
async def test_routes(monkeypatch):
    monkeypatch.setattr(leaves.time, "time", lambda: MON)
    async with api() as a:
        status, got = await a.editor("POST", "/api/editor/leaves", {"kind": "sick", "from": "2026-11-17",
                                                                    "to": "2026-11-19"})
        assert status == 400 and "allowance" in got["error"]
        status, got = await a.editor("POST", "/api/editor/leaves", {"kind": "sick", "from": "2026-11-17"})
        assert status == 201 and got["balance"]["sick"]["used"] == 1
        lid = got["leaves"][0]["id"]
        status, got = await a.admin("POST", "/api/editor/leaves", {"kind": "exam", "from": "2026-11-20"})
        assert status == 201
        other = next(x["id"] for x in got["leaves"] if x["kind"] == "exam")
        assert (await a.editor("POST", f"/api/editor/leaves/{other}/cancel"))[0] == 403
        assert (await a.editor("POST", "/api/editor/leaves/999/cancel"))[0] == 404
        status, got = await a.editor("POST", f"/api/editor/leaves/{lid}/cancel")
        assert status == 200 and got["balance"]["sick"]["used"] == 0
        status, got = await a.admin("GET", "/api/editor/leaves")
        assert status == 200 and len(got["leaves"]) == 2
