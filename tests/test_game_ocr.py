import asyncio
import io
import random
import shutil
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from PIL import Image, ImageDraw, ImageFont

from core import db
from core.config import config
from stream import bets, game_ocr, minigames_common

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
needs_tesseract = pytest.mark.skipif(not shutil.which("tesseract") or not shutil.os.path.exists(FONT),
                                     reason="needs tesseract and a TTF font")


def frame(text: str, banner=None, size=(1152, 380), color=(200, 30, 30), sub="") -> bytes:
    """A GTA-ish centre band: dark noisy scene, big banner text, optional coloured strip and a reason line."""
    rnd = random.Random(7)
    img = Image.new("RGB", size, (40, 40, 44))
    d = ImageDraw.Draw(img)
    for _ in range(400):
        x, y = rnd.randrange(size[0]), rnd.randrange(size[1])
        g = rnd.randrange(20, 90)
        d.rectangle([x, y, x + rnd.randrange(4, 40), y + rnd.randrange(4, 40)], fill=(g, g, g))
    if banner:
        d.rectangle([0, 120, size[0], 260], fill=banner)
    font = ImageFont.truetype(FONT, 96)
    w = d.textlength(text, font=font)
    d.text(((size[0] - w) / 2, 135), text, font=font, fill=color)
    if sub:
        small = ImageFont.truetype(FONT, 30)
        d.text(((size[0] - d.textlength(sub, font=small)) / 2, 280), sub, font=small, fill=(230, 230, 230))
    out = io.BytesIO()
    img.save(out, "PNG")
    return out.getvalue()


@pytest_asyncio.fixture(autouse=True)
async def fresh(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "t.db")
    bets._state = bets.BetState()
    game_ocr._state = game_ocr.GameOcrState()
    monkeypatch.setattr(game_ocr, "FRAMES_DIR", tmp_path / "frames")
    monkeypatch.setattr(config, "_data", {})
    monkeypatch.setattr(bets.widget_hub, "broadcast", AsyncMock())
    monkeypatch.setattr(minigames_common, "announce", AsyncMock())
    monkeypatch.setattr(minigames_common, "reply_in_chat", AsyncMock())
    monkeypatch.setattr(minigames_common, "grant_points", AsyncMock())
    monkeypatch.setattr(minigames_common, "_owed_lock", asyncio.Lock())
    yield
    bets._clear()


class TestDetect:
    @pytest.mark.parametrize("text,event", [
        ("WASTED", "wasted"), ("  wasted\n", "wasted"), ("BUSTED!", "busted"),
        ("Failed\nThe target escaped.", "failed"), ("MISSION PASSED", None), ("mission complete", None),
        ("", None), ("BYPASSED THE GATE", None), ("Waste disposal", None),
    ])
    def test_words(self, text, event):
        assert game_ocr.detect(text) == event

    def test_defaults_act_on_both_games_and_passed_is_off(self):
        assert game_ocr.mode() == "act" and game_ocr.mode("victory") == "act"
        assert game_ocr.detect("MISSION PASSED") is None and game_ocr.detect("PASSED") is None

    def test_explicit_passed_keywords_turn_it_on(self):
        config._data["gta_ocr_keywords"] = {"passed": ["MISSION PASSED", "PASSED"]}
        assert game_ocr.detect("MISSION PASSED") == "passed" and game_ocr.detect("passed") == "passed"

    def test_wasted_wins_over_failed_on_one_screen(self):
        assert game_ocr.detect("WASTED\nMISSION FAILED") == "wasted"

    def test_keywords_are_configurable(self):
        config._data["gta_ocr_keywords"] = {"passed": ["SCORE"], "wasted": []}
        assert game_ocr.detect("SCORE") == "passed"
        assert game_ocr.detect("MISSION PASSED") is None
        assert game_ocr.detect("WASTED") is None  # an empty list turns an event off


@needs_tesseract
class TestRealOcr:
    @pytest.mark.parametrize("text,banner,color,sub,event", [
        ("WASTED", None, (200, 30, 30), "", "wasted"),
        ("BUSTED", None, (90, 140, 230), "", "busted"),
        ("FAILED", (230, 90, 170), (255, 255, 255), "Lucia was killed.", "failed"),
        ("MISSION PASSED", None, (240, 200, 60), "", "passed"),
    ])
    def test_reads_banners_off_a_busy_scene(self, text, banner, color, sub, event):
        config._data["gta_ocr_keywords"] = {"passed": ["MISSION PASSED"]}
        assert game_ocr.detect(game_ocr.read_text(frame(text, banner, color=color, sub=sub))) == event

    def test_plain_gameplay_is_nothing(self):
        assert game_ocr.detect(game_ocr.read_text(frame(""))) is None


def shape_frame(event: str, text=(255, 255, 255), back=(130, 0, 30), size=(1280, 411)) -> bytes:
    """The stored banner shape painted where the game puts it. Needs no tesseract."""
    box, mask = game_ocr._SHAPES[event]
    word = Image.new("L", (box[2] - box[0], box[3] - box[1]))
    word.putdata([255 * v for v in mask])
    img = Image.new("RGB", game_ocr.SHAPE_FRAME, back)
    img.paste(Image.new("RGB", word.size, text), box[:2], word)
    out = io.BytesIO()
    img.resize(size).save(out, "JPEG", quality=85)
    return out.getvalue()


class TestShapes:
    @pytest.mark.parametrize("event", ["wasted", "busted", "failed", "victory", "defeat"])
    @pytest.mark.parametrize("colors", [((255, 255, 255), (130, 0, 30)), ((200, 30, 50), (0, 0, 0)), ((30, 140, 200), (0, 0, 0))])
    def test_each_banner_is_itself_without_tesseract(self, event, colors, monkeypatch):
        monkeypatch.setattr(game_ocr.pytesseract, "image_to_string", lambda *a, **k: pytest.fail("OCR ran"))
        assert game_ocr.detect(game_ocr.read_text(shape_frame(event, *colors))) == event

    def test_flat_screens_and_other_crops_are_nothing(self):
        assert game_ocr.banner_event(Image.new("RGB", (1280, 411))) is None
        assert game_ocr.shape_scores(Image.new("RGB", (800, 600))) == {}

    def test_an_event_with_its_keywords_emptied_stays_off(self, monkeypatch):
        config._data["gta_ocr_keywords"] = {"wasted": []}
        monkeypatch.setattr(game_ocr.pytesseract, "image_to_string", lambda *a, **k: "")
        assert game_ocr.detect(game_ocr.read_text(shape_frame("wasted"))) is None


class TestActing:
    @pytest.mark.asyncio
    async def test_log_mode_spots_but_never_touches_the_bet(self, monkeypatch):
        config._data["gta_ocr_mode"] = "log"
        monkeypatch.setattr(game_ocr, "read_text", lambda b: "WASTED")
        await bets.open_bet("Deaths?", ["over", "under"], counter=bets.preset_counter("deaths"),
                            auto=bets.preset_auto("deaths"))
        result = await game_ocr.process_frame(b"png")
        assert result == {"event": "wasted", "acted": None}
        assert bets._state.counter["value"] == 0
        assert game_ocr.status()["recent"][0]["event"] == "wasted"
        assert list(game_ocr.FRAMES_DIR.glob("*-wasted.png"))

    @pytest.mark.asyncio
    async def test_act_mode_counts_deaths_with_a_gap_between_them(self, monkeypatch):
        config._data["gta_ocr_mode"] = "act"
        clock = [1000.0]
        monkeypatch.setattr(game_ocr, "_now", lambda: clock[0])
        monkeypatch.setattr(game_ocr, "read_text", lambda b: "WASTED")
        await bets.open_bet("Deaths?", ["over", "under"], counter=bets.preset_counter("deaths"),
                            auto=bets.preset_auto("deaths"))
        await game_ocr.process_frame(b"png")
        await game_ocr.process_frame(b"png")  # same banner, next frame
        assert bets._state.counter["value"] == 1
        clock[0] += 30
        await game_ocr.process_frame(b"png")
        assert bets._state.counter["value"] == 2

    @pytest.mark.asyncio
    async def test_a_failed_screen_after_a_death_keeps_the_deaths_bet_running(self, monkeypatch):
        config._data["gta_ocr_mode"] = "act"
        text = ["WASTED"]
        monkeypatch.setattr(game_ocr, "read_text", lambda b: text[0])
        await bets.open_bet("Deaths?", ["over", "under"], counter=bets.preset_counter("deaths"),
                            auto=bets.preset_auto("deaths"))
        await game_ocr.process_frame(b"png")
        text[0] = "Failed\nLucia was killed."
        await game_ocr.process_frame(b"png")
        assert bets._state.phase is not None and bets._state.counter["value"] == 1

    @pytest.mark.asyncio
    async def test_act_mode_settles_first_try(self, monkeypatch):
        config._data["gta_ocr_mode"] = "act"
        monkeypatch.setattr(game_ocr, "read_text", lambda b: "Failed  The target escaped")
        await bets.open_bet("First try?", ["yes", "no"], auto=bets.preset_auto("firsttry"))
        assert game_ocr.should_watch()
        await game_ocr.process_frame(b"png")
        assert bets._state.phase is None and bets._state.last_result["winner"] == "no"
        assert not game_ocr.should_watch()

    @pytest.mark.asyncio
    async def test_only_watches_for_bets_that_use_it(self):
        assert not game_ocr.should_watch()
        await bets.open_bet("Lane?", ["yes", "no"], auto=bets.preset_auto("lane"))
        assert not game_ocr.should_watch()
        bets._clear()
        await bets.open_bet("First?", ["yes", "no"], auto=bets.preset_auto("firsttry"))
        assert game_ocr.should_watch()
        config._data["gta_ocr_mode"] = "off"
        assert not game_ocr.should_watch()


class TestAutoMapping:
    def test_broken_actions_are_dropped(self):
        assert bets.clean_auto({"wasted": "+1", "passed": "maybe", "boom": "yes"}, ["yes", "no"], False) is None
        assert bets.clean_auto({"wasted": "+1", "passed": "yes"}, ["yes", "no"], True) == {"wasted": "+1", "passed": "yes"}


class TestDeadlock:
    def test_victory_and_defeat_are_whole_words(self):
        assert game_ocr.detect("VICTORY\n32:14") == "victory"
        assert game_ocr.detect("defeat") == "defeat"
        assert game_ocr.detect("Guardian DEFEATED") is None

    def test_custom_keywords_change_one_event_and_keep_the_rest(self):
        config._data["gta_ocr_keywords"] = {"passed": ["MISSION ACCOMPLISHED"]}
        assert game_ocr.detect("MISSION ACCOMPLISHED") == "passed"
        assert game_ocr.detect("VICTORY") == "victory" and game_ocr.detect("WASTED") == "wasted"

    @pytest.mark.asyncio
    async def test_act_mode_settles_the_win_bet(self, monkeypatch):
        config._data["deadlock_ocr_mode"] = "act"
        monkeypatch.setattr(game_ocr, "read_text", lambda b: "VICTORY")
        await bets.open_bet("Win?", ["yes", "no"], auto=bets.preset_auto("win"))
        assert game_ocr.should_watch()
        result = await game_ocr.process_frame(b"png")
        assert result["acted"] is True
        assert bets._state.phase is None and bets._state.last_result["winner"] == "yes"

    @pytest.mark.asyncio
    async def test_the_two_games_have_their_own_modes(self, monkeypatch):
        config._data["deadlock_ocr_mode"] = "log"  # GTA on the default act, Deadlock still being checked
        monkeypatch.setattr(game_ocr, "read_text", lambda b: "DEFEAT")
        await bets.open_bet("Win?", ["yes", "no"], auto=bets.preset_auto("win"))
        result = await game_ocr.process_frame(b"png")
        assert result == {"event": "defeat", "acted": None}
        assert bets._state.phase is not None
        assert game_ocr.status()["recent"][0]["mode"] == "log"

    @pytest.mark.asyncio
    async def test_deadlock_off_stops_watching_for_the_win_bet_only(self):
        config._data["deadlock_ocr_mode"] = "off"
        await bets.open_bet("Win?", ["yes", "no"], auto=bets.preset_auto("win"))
        assert not game_ocr.should_watch()
        bets._clear()
        await bets.open_bet("First?", ["yes", "no"], auto=bets.preset_auto("firsttry"))
        assert game_ocr.should_watch()

    @needs_tesseract
    @pytest.mark.parametrize("text,color,expected", [
        ("VICTORY", (235, 190, 80), "victory"),
        ("DEFEAT", (200, 40, 40), "defeat"),
    ])
    def test_reads_end_screens(self, text, color, expected):
        assert game_ocr.detect(game_ocr.read_text(frame(text, color=color))) == expected


@pytest.mark.asyncio
async def test_log_mode_keeps_a_sample_frame_every_30s_so_misses_can_be_tuned(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(game_ocr, "_now", lambda: clock[0])
    monkeypatch.setattr(game_ocr, "read_text", lambda b: "just driving")
    config._data["deadlock_ocr_mode"] = "log"
    monkeypatch.setattr(game_ocr.time, "strftime", lambda f: str(int(clock[0])))
    await bets.open_bet("Win?", ["yes", "no"], auto=bets.preset_auto("win"))
    await game_ocr.process_frame(b"png")
    clock[0] += 10
    await game_ocr.process_frame(b"png")
    assert len(list(game_ocr.FRAMES_DIR.glob("samples/*-sample.png"))) == 1
    clock[0] += 25
    await game_ocr.process_frame(b"png")
    assert len(list(game_ocr.FRAMES_DIR.glob("samples/*-sample.png"))) == 2
    config._data["deadlock_ocr_mode"] = "act"  # act mode keeps no samples
    clock[0] += 60
    await game_ocr.process_frame(b"png")
    assert len(list(game_ocr.FRAMES_DIR.glob("samples/*-sample.png"))) == 2


@pytest.mark.asyncio
async def test_samples_never_push_out_event_frames(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(game_ocr, "_now", lambda: clock[0])
    monkeypatch.setattr(game_ocr.time, "strftime", lambda f: str(int(clock[0])))
    text = ["WASTED"]
    config._data["gta_ocr_mode"] = "log"
    monkeypatch.setattr(game_ocr, "read_text", lambda b: text[0])
    await bets.open_bet("Deaths?", ["over", "under"], counter=bets.preset_counter("deaths"),
                        auto=bets.preset_auto("deaths"))
    await game_ocr.process_frame(b"png")
    text[0] = "just driving"
    for _ in range(game_ocr.MAX_SAVED_FRAMES + 1):
        clock[0] += 31
        await game_ocr.process_frame(b"png")
    assert len(list(game_ocr.FRAMES_DIR.glob("*-wasted.png"))) == 1
    assert len(list(game_ocr.FRAMES_DIR.glob("samples/*.png"))) == game_ocr.MAX_SAVED_FRAMES
