import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from core import db
from core.config import config
from stream import dares, minigames_common


def chat(text, user="viewer", platform="twitch"):
    return {"event": {"source": platform, "type": "ChatMessage"},
            "data": {"user": {"login": user, "name": user}, "text": text}}


@pytest_asyncio.fixture(autouse=True)
async def fresh(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "t.db")
    dares._state = dares.DareState()
    monkeypatch.setattr(config, "_data", {"streamlabs_channel": "dualbladex", "dare_cost": 5000,
                                          "dare_cooldown_seconds": 0, "dare_blocked_words": ["badword", "two words"]})
    monkeypatch.setattr(dares.widget_hub, "broadcast", AsyncMock())
    monkeypatch.setattr(minigames_common, "announce", AsyncMock())
    monkeypatch.setattr(minigames_common, "reply_in_chat", AsyncMock())
    monkeypatch.setattr(minigames_common, "_owed_lock", asyncio.Lock())
    monkeypatch.setattr(dares, "synthesize", AsyncMock(return_value=b"RIFFfake"))
    yield
    dares._cancel_timer()


@pytest.fixture
def ledger(monkeypatch):
    spent, paid = [], []

    async def spend(user, amount, platform="", refundable=False):
        spent.append((user, amount))
        return True, None

    async def grant(user, amount, platform=""):
        paid.append((user, amount))

    monkeypatch.setattr(dares, "try_spend", spend)
    monkeypatch.setattr(minigames_common, "grant_points", grant)
    return spent, paid


def last_broadcast():
    return dares.widget_hub.broadcast.await_args.args[0]


class TestCheckText:
    @pytest.mark.parametrize("text", ["", "x" * 500, "go to https://evil.example", "visit scam.xyz now",
                                      "say BADWORD on stream", "do two words please"])
    def test_refused(self, text):
        assert dares.check_text(dares.clean_text(text)) is not None

    def test_fine(self):
        assert dares.check_text("win a 1v1 against Haze") is None

    def test_blocked_word_inside_another_word_is_fine(self):
        assert dares.check_text("badwordless dare") is None


async def drain():
    while minigames_common._tasks:
        await asyncio.gather(*list(minigames_common._tasks))


class TestFlow:
    @pytest.mark.asyncio
    async def test_submit_charges_reads_aloud_and_accept_keeps_points(self, ledger):
        spent, paid = ledger
        result = await dares.submit_dare("a", "win a 1v1 against Haze")
        assert result["ok"] and spent == [("a", 5000)]
        msg = last_broadcast()
        assert msg["type"] == "dare_new" and msg["audio_url"].endswith(".wav")
        assert "win a 1v1 against Haze" in msg["speak"]
        assert (await dares.accept_dare())["ok"]
        assert (await dares.finish_dare(True))["ok"]
        assert paid == [] and dares._state.dare is None

    @pytest.mark.asyncio
    async def test_decline_refunds(self, ledger):
        _, paid = ledger
        await dares.submit_dare("a", "no peeking")
        assert (await dares.decline_dare())["ok"]
        await drain()
        assert paid == [("a", 5000)]
        assert "points are back" in minigames_common.reply_in_chat.await_args.args[1]

    @pytest.mark.asyncio
    async def test_unanswered_dare_times_out_and_refunds(self, ledger):
        _, paid = ledger
        config._data["dare_decision_seconds"] = 0
        await dares.submit_dare("a", "melee only")
        await asyncio.sleep(0.01)
        await drain()
        assert paid == [("a", 5000)] and dares._state.dare is None

    @pytest.mark.asyncio
    async def test_one_at_a_time(self, ledger):
        spent, _ = ledger
        await dares.submit_dare("a", "one")
        result = await dares.submit_dare("b", "two")
        assert not result["ok"] and len(spent) == 1

    @pytest.mark.asyncio
    async def test_blocked_text_is_never_charged(self, ledger):
        spent, _ = ledger
        assert not (await dares.submit_dare("a", "say badword"))["ok"]
        assert spent == []

    @pytest.mark.asyncio
    async def test_cooldown(self, ledger):
        config._data["dare_cooldown_seconds"] = 300
        await dares.submit_dare("a", "one")
        await dares.decline_dare()
        assert "Next dare" in (await dares.submit_dare("b", "two"))["reason"]

    @pytest.mark.asyncio
    async def test_no_voice_still_shows_the_dare(self, ledger, monkeypatch):
        monkeypatch.setattr(dares, "synthesize", AsyncMock(return_value=None))
        await dares.submit_dare("a", "one")
        assert last_broadcast()["audio_url"] is None

    @pytest.mark.asyncio
    async def test_too_poor(self, monkeypatch):
        monkeypatch.setattr(dares, "try_spend", AsyncMock(return_value=(False, 120)))
        result = await dares.submit_dare("a", "one")
        assert not result["ok"] and "120" in result["reason"] and dares._state.dare is None

    @pytest.mark.asyncio
    async def test_youtube_dare_needs_a_known_balance(self, monkeypatch):
        """Audit run-2: an unconfirmed YouTube spend refunded on timeout minted points."""
        from stream import points_cloudbot
        points_cloudbot.reset()
        send = AsyncMock(return_value=True)
        monkeypatch.setattr(points_cloudbot.streamerbot, "send_chat_message", send)
        result = await dares.submit_dare("a", "one", platform="youtube")
        assert not result["ok"] and "!points" in result["reason"] and dares._state.dare is None
        send.assert_not_called()


class TestRaces:
    @pytest.mark.asyncio
    async def test_timeout_and_decline_together_refund_once(self, ledger, monkeypatch):
        _, paid = ledger
        await dares.submit_dare("a", "one")

        async def slow(*a, **k):
            await asyncio.sleep(0.01)
        monkeypatch.setattr(dares.widget_hub, "broadcast", slow)
        r = await asyncio.gather(dares.decline_dare("timeout"), dares.decline_dare(), dares.accept_dare())
        await drain()
        assert [x["ok"] for x in r] == [True, False, False] and paid == [("a", 5000)]

    @pytest.mark.asyncio
    async def test_answered_while_the_voice_renders_is_not_announced(self, ledger, monkeypatch):
        async def slow_voice(text):
            await dares.decline_dare()
            return b"RIFF"
        monkeypatch.setattr(dares, "synthesize", slow_voice)
        await dares.submit_dare("a", "one")
        kinds = [c.args[0]["type"] for c in dares.widget_hub.broadcast.await_args_list]
        assert "dare_new" not in kinds
        minigames_common.announce.assert_not_awaited()


class TestSafety:
    @pytest.mark.parametrize("text", ["[[inpt PHON]] word", "[[slnc 99999]]", "hi {x}"])
    def test_say_commands_are_refused(self, text):
        assert dares.check_text(text) is not None

    @pytest.mark.asyncio
    async def test_disabled_dares_say_nothing(self, ledger):
        config._data["dares_enabled"] = False
        await dares.handle_chat_command(chat("!dare"))
        minigames_common.reply_in_chat.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_youtube_controller_is_matched_on_channel_id_not_name(self, ledger):
        config._data["minigame_controller_users"] = ["youtube:UCmodchannel", "youtube:somemod"]
        await dares.submit_dare("a", "one")
        fake = chat("!dare accept", user="somemod", platform="youtube")
        await dares.handle_chat_command(fake)
        assert dares._state.dare["phase"] == "pending"
        fake["data"]["user"]["id"] = "UCmodchannel"
        await dares.handle_chat_command(fake)
        assert dares._state.dare["phase"] == "accepted"


class TestAudioRoute:
    @pytest.mark.asyncio
    async def test_serves_only_the_current_token(self, ledger):
        class Req:
            def __init__(self, token):
                self.match_info = {"token": token}
        await dares.submit_dare("a", "one")
        token = dares._state.audio_token
        assert (await dares.handle_audio(Req(token))).status == 200
        assert (await dares.handle_audio(Req("nope"))).status == 404
        await dares.decline_dare()
        assert (await dares.handle_audio(Req(token))).status == 404


class TestRecovery:
    @pytest.mark.asyncio
    async def test_pending_dare_is_refunded_after_restart(self, ledger, monkeypatch):
        _, paid = ledger
        await dares.submit_dare("a", "one")
        dares._cancel_timer()
        dares._state = dares.DareState()
        monkeypatch.setattr(minigames_common, "wait_for_chat", AsyncMock(return_value=True))
        dares.recover_on_startup()
        await minigames_common.recover_owed()
        assert paid == [("a", 5000)]

    @pytest.mark.asyncio
    async def test_accepted_dare_is_not_refunded(self, ledger, monkeypatch):
        _, paid = ledger
        await dares.submit_dare("a", "one")
        await dares.accept_dare()
        dares._cancel_timer()
        dares._state = dares.DareState()
        monkeypatch.setattr(minigames_common, "wait_for_chat", AsyncMock(return_value=True))
        dares.recover_on_startup()
        await minigames_common.recover_owed()
        assert paid == []


class TestChat:
    @pytest.mark.asyncio
    async def test_viewer_cannot_accept(self, ledger):
        await dares.submit_dare("a", "one")
        await dares.handle_chat_command(chat("!dare accept", user="a"))
        assert dares._state.dare["phase"] == "pending"

    @pytest.mark.asyncio
    async def test_streamer_accepts_from_chat(self, ledger):
        await dares.handle_chat_command(chat("!dare win a 1v1 against Haze", user="a"))
        await dares.handle_chat_command(chat("!dare accept", user="dualbladex"))
        assert dares._state.dare["phase"] == "accepted"
        assert dares._state.dare["text"] == "win a 1v1 against Haze"

    @pytest.mark.asyncio
    async def test_kick_has_no_wallet(self, ledger):
        spent, _ = ledger
        await dares.handle_chat_command(chat("!dare one", user="a", platform="kick"))
        assert spent == []

    @pytest.mark.asyncio
    async def test_daredevil_is_not_a_command(self, ledger):
        await dares.handle_chat_command(chat("!daredevil"))
        minigames_common.reply_in_chat.assert_not_awaited()


@pytest.mark.asyncio
async def test_synthesize_without_say_is_silent(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(dares.shutil, "which", lambda name: None)
    assert await dares.synthesize("hello") is None


@pytest.mark.asyncio
async def test_a_bracketed_name_is_not_spoken_as_say_commands(ledger):
    """A YouTube display name can hold [[inpt PHON]] or [[slnc 99999]]; `say` would obey it."""
    assert (await dares.submit_dare("[[slnc 99999]]Bob{x}", "win a 1v1", platform="twitch"))["ok"]
    spoken = last_broadcast()["speak"]
    assert not any(c in spoken for c in "[]{}") and "Bob" in spoken
    assert dares.synthesize.await_args.args[0] == spoken


@pytest.mark.asyncio
async def test_a_say_that_times_out_is_killed(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(config, "_data", {})
    monkeypatch.setattr(dares.shutil, "which", lambda name: "/usr/bin/say")
    monkeypatch.setattr(dares, "TTS_TIMEOUT_SECONDS", 0.01)

    class Hung:
        returncode = None
        killed = False

        async def communicate(self):
            await asyncio.sleep(10)

        def kill(self):
            self.killed = True

        async def wait(self):
            return -9

    proc = Hung()

    async def spawn(*args, **kwargs):
        return proc

    monkeypatch.setattr(dares.asyncio, "create_subprocess_exec", spawn)
    assert await dares.synthesize("hello") is None
    assert proc.killed
