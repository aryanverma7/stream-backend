import asyncio
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio

from core import db
from core.config import config
from stream import bets, minigames_common


def chat(text, user="viewer", platform="twitch"):
    return {"event": {"source": platform, "type": "ChatMessage"},
            "data": {"user": {"login": user, "name": user}, "text": text}}


@pytest_asyncio.fixture(autouse=True)
async def fresh(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "t.db")
    bets._state = bets.BetState()
    monkeypatch.setattr(config, "_data", {"streamlabs_channel": "dualbladex"})
    monkeypatch.setattr(bets.widget_hub, "broadcast", AsyncMock())
    monkeypatch.setattr(minigames_common, "announce", AsyncMock())
    monkeypatch.setattr(minigames_common, "reply_in_chat", AsyncMock())
    monkeypatch.setattr(minigames_common, "_owed_lock", asyncio.Lock())
    yield
    bets._clear()


@pytest.fixture
def ledger(monkeypatch):
    """A fake wallet: spends always succeed and every payment is recorded."""
    spent, paid = [], []

    async def spend(user, amount, platform="", refundable=False):
        spent.append((user, amount))
        return True, None

    async def grant(user, amount, platform=""):
        paid.append((user, amount))

    monkeypatch.setattr(bets, "try_spend", spend)
    monkeypatch.setattr(minigames_common, "grant_points", grant)
    return spent, paid


async def drain():
    while minigames_common._tasks:
        await asyncio.gather(*list(minigames_common._tasks))


class TestPayouts:
    def test_winners_split_the_pot_in_proportion_to_their_stake(self):
        stakes = [{"username": "a", "option": "yes", "amount": 100},
                  {"username": "b", "option": "yes", "amount": 300},
                  {"username": "c", "option": "no", "amount": 400}]
        out = {p["username"]: p["payout"] for p in bets.compute_payouts(stakes, "yes")}
        assert out == {"a": 200, "b": 600}

    def test_no_winners_refunds_everyone(self):
        stakes = [{"username": "a", "option": "no", "amount": 100}]
        out = bets.compute_payouts(stakes, "yes")
        assert out[0]["payout"] == 100 and out[0]["refund"] is True

    def test_payouts_never_exceed_the_pot(self):
        stakes = [{"username": str(i), "option": "yes", "amount": 7} for i in range(3)] + \
                 [{"username": "x", "option": "no", "amount": 10}]
        assert sum(p["payout"] for p in bets.compute_payouts(stakes, "yes")) <= 31


class TestParseOpen:
    def test_preset(self):
        assert bets.parse_open_args("win") == ("Do we win this match?", ["yes", "no"])

    def test_custom(self):
        assert bets.parse_open_args("Top 3? | Yes | No | dnf") == ("Top 3?", ["yes", "no", "dnf"])

    @pytest.mark.parametrize("args", ["", "nope", "Q? | yes", "Q? | yes | yes", "Q? | two words | no"])
    def test_refusals_are_messages(self, args):
        assert isinstance(bets.parse_open_args(args), str)


class TestFlow:
    @pytest.mark.asyncio
    async def test_full_bet_pays_the_winners(self, ledger):
        spent, paid = ledger
        await bets.open_bet("Win?", ["yes", "no"])
        assert (await bets.place_bet("a", "yes", 100))["ok"]
        assert (await bets.place_bet("b", "no", 300))["ok"]
        await bets.lock_bet()
        assert not (await bets.place_bet("c", "yes", 50))["ok"]
        result = await bets.resolve_bet("yes")
        await drain()
        assert result["ok"] and paid == [("a", 400)]
        assert bets._state.phase is None

    @pytest.mark.asyncio
    async def test_one_side_per_viewer_and_limits(self, ledger):
        await bets.open_bet("Win?", ["yes", "no"])
        assert (await bets.place_bet("a", "yes", 100))["ok"]
        assert (await bets.place_bet("a", "yes", 50))["ok"]
        assert bets._state.stakes["twitch:a"]["amount"] == 150
        assert not (await bets.place_bet("a", "no", 100))["ok"]
        assert not (await bets.place_bet("b", "yes", 1))["ok"]  # under the minimum
        assert not (await bets.place_bet("b", "yes", 999999))["ok"]
        assert not (await bets.place_bet("b", "maybe", 100))["ok"]

    @pytest.mark.asyncio
    async def test_option_by_number(self, ledger):
        await bets.open_bet("Win?", ["yes", "no"])
        assert (await bets.place_bet("a", "2", 100))["option"] == "no"

    @pytest.mark.asyncio
    async def test_cancel_refunds_everyone(self, ledger):
        _, paid = ledger
        await bets.open_bet("Win?", ["yes", "no"])
        await bets.place_bet("a", "yes", 100)
        await bets.place_bet("b", "no", 200)
        await bets.cancel_bet()
        await drain()
        assert sorted(paid) == [("a", 100), ("b", 200)]

    @pytest.mark.asyncio
    async def test_short_viewer_is_refused(self, monkeypatch):
        monkeypatch.setattr(bets, "try_spend", AsyncMock(return_value=(False, 40)))
        await bets.open_bet("Win?", ["yes", "no"])
        result = await bets.place_bet("a", "yes", 100)
        assert not result["ok"] and "40" in result["reason"]
        assert bets._state.stakes == {}

    @pytest.mark.asyncio
    async def test_youtube_bet_needs_a_known_balance(self, monkeypatch):
        """Audit run-2: an unconfirmed YouTube stake paid out at full value minted points."""
        from stream import points_cloudbot
        points_cloudbot.reset()
        send = AsyncMock(return_value=True)
        monkeypatch.setattr(points_cloudbot.streamerbot, "send_chat_message", send)
        await bets.open_bet("Win?", ["yes", "no"])
        result = await bets.place_bet("a", "yes", 100, platform="youtube")
        assert not result["ok"] and "!points" in result["reason"]
        assert bets._state.stakes == {}
        send.assert_not_called()

    @pytest.mark.asyncio
    async def test_kick_has_no_wallet(self, ledger):
        await bets.open_bet("Win?", ["yes", "no"])
        assert not (await bets.place_bet("a", "yes", 100, platform="kick"))["ok"]

    @pytest.mark.asyncio
    async def test_window_locks_itself(self, ledger):
        await bets.open_bet("Win?", ["yes", "no"], window=0)
        await asyncio.sleep(0.01)
        assert bets._state.phase == "locked"

    @pytest.mark.asyncio
    async def test_uncalled_bet_is_refunded_automatically(self, ledger, monkeypatch):
        _, paid = ledger
        config._data["bet_auto_cancel_minutes"] = 0.0001
        await bets.open_bet("Win?", ["yes", "no"])
        await bets.place_bet("a", "yes", 100)
        await asyncio.sleep(0.05)
        await drain()
        assert bets._state.phase is None and paid == [("a", 100)]


class TestRecovery:
    @pytest.mark.asyncio
    async def test_restart_refunds_saved_stakes(self, ledger, monkeypatch):
        _, paid = ledger
        await bets.open_bet("Win?", ["yes", "no"])
        await bets.place_bet("a", "yes", 100)
        bets._state.close_task.cancel()
        bets._state.expire_task.cancel()
        bets._state = bets.BetState()  # the process died
        monkeypatch.setattr(minigames_common, "wait_for_chat", AsyncMock(return_value=True))
        bets.recover_on_startup()
        await minigames_common.recover_owed()
        assert paid == [("a", 100)]
        assert minigames_common.load_state(bets.STATE_KEY) is None
        assert minigames_common.owed() == []

    @pytest.mark.asyncio
    async def test_no_chat_keeps_what_is_owed_for_next_start(self, ledger, monkeypatch):
        _, paid = ledger
        await bets.open_bet("Win?", ["yes", "no"])
        await bets.place_bet("a", "yes", 100)
        bets._state.close_task.cancel()
        bets._state.expire_task.cancel()
        bets._state = bets.BetState()
        monkeypatch.setattr(minigames_common, "wait_for_chat", AsyncMock(return_value=False))
        bets.recover_on_startup()
        await minigames_common.recover_owed()
        assert paid == [] and len(minigames_common.owed()) == 1

    @pytest.mark.asyncio
    async def test_payout_cut_short_by_a_restart_is_finished(self, ledger, monkeypatch):
        _, paid = ledger
        minigames_common.owe([{"username": "a", "platform": "twitch", "amount": 50, "why": "x"},
                              {"username": "b", "platform": "twitch", "amount": 70, "why": "x"}])
        monkeypatch.setattr(minigames_common, "wait_for_chat", AsyncMock(return_value=True))
        await minigames_common.recover_owed()
        assert paid == [("a", 50), ("b", 70)] and minigames_common.owed() == []


class TestRaces:
    @pytest.mark.asyncio
    async def test_two_results_at_once_pay_once(self, ledger, monkeypatch):
        _, paid = ledger
        await bets.open_bet("Win?", ["yes", "no"])
        await bets.place_bet("a", "yes", 100)
        await bets.place_bet("b", "no", 100)

        async def slow_broadcast(*a, **k):
            await asyncio.sleep(0.01)
        monkeypatch.setattr(bets.widget_hub, "broadcast", slow_broadcast)
        results = await asyncio.gather(bets.resolve_bet("yes"), bets.resolve_bet("yes"), bets.cancel_bet())
        await drain()
        assert [r["ok"] for r in results] == [True, False, False]
        assert paid == [("a", 200)]

    @pytest.mark.asyncio
    async def test_concurrent_stakes_respect_the_max_and_one_side(self, ledger, monkeypatch):
        spent, paid = ledger

        async def slow_spend(user, amount, platform="", refundable=False):
            await asyncio.sleep(0.01)
            spent.append((user, amount))
            return True, None
        monkeypatch.setattr(bets, "try_spend", slow_spend)
        config._data["bet_max_stake"] = 5000
        await bets.open_bet("Win?", ["yes", "no"])
        r = await asyncio.gather(bets.place_bet("a", "yes", 4000), bets.place_bet("a", "yes", 4000),
                                 bets.place_bet("b", "yes", 100), bets.place_bet("b", "no", 100))
        await drain()
        assert bets._state.stakes["twitch:a"]["amount"] == 4000
        assert bets._state.stakes["twitch:b"] == {"username": "b", "platform": "twitch", "option": "yes", "amount": 100}
        assert sorted(paid) == [("a", 4000), ("b", 100)]  # the rejected ones were refunded
        assert [x["ok"] for x in r] == [True, False, True, False]


class TestOptions:
    @pytest.mark.parametrize("args", ["Q? | finish | quit", "Q? | 3 | 1", "Q? | open | no"])
    def test_command_words_and_numbers_are_not_options(self, args):
        assert isinstance(bets.parse_open_args(args), str)

    def test_broken_presets_are_skipped(self, monkeypatch):
        config._data["bet_presets"] = {
            "Good": {"question": "Q?", "options": ["Yes", "no"]},
            "empty": {"question": "Q?", "options": []},
            "noq": {"options": ["yes", "no"]},
            "notadict": 5,
        }
        assert list(bets.presets()) == ["good"]
        assert bets.parse_open_args("GOOD") == ("Q?", ["yes", "no"])

    def test_all_broken_falls_back_to_built_in(self):
        config._data["bet_presets"] = {"x": {"options": []}}
        assert "win" in bets.presets()


class TestChat:
    @pytest.mark.asyncio
    async def test_viewer_cannot_open_when_switched_off(self, ledger):
        config._data["bet_viewer_open"] = False
        await bets.handle_chat_command(chat("!bet open win yes 500", user="rando"))
        assert bets._state.phase is None
        assert "streamer or a mod" in minigames_common.reply_in_chat.await_args.args[1]

    @pytest.mark.asyncio
    async def test_viewer_cannot_lock_or_call_it(self, ledger):
        await bets.handle_chat_command(chat("!bet result yes", user="rando"))
        assert "streamer or a mod" in minigames_common.reply_in_chat.await_args.args[1]

    @pytest.mark.asyncio
    async def test_streamer_and_listed_mod_can_run_it(self, ledger):
        _, paid = ledger
        config._data["minigame_controller_users"] = ["somemod"]
        await bets.handle_chat_command(chat("!bet open win", user="dualbladex"))
        assert bets._state.phase == "open"
        await bets.handle_chat_command(chat("!bet yes 200", user="a"))
        await bets.handle_chat_command(chat("!bet no 100", user="b"))
        await bets.handle_chat_command(chat("!bet result no", user="somemod"))
        await drain()
        assert paid == [("b", 300)]

    @pytest.mark.asyncio
    async def test_youtube_name_matching_the_streamer_is_not_the_streamer(self, ledger):
        await bets.handle_chat_command(chat("!bet open win", user="dualbladex", platform="youtube"))
        assert bets._state.phase is None

    @pytest.mark.asyncio
    async def test_unrelated_commands_are_ignored(self, ledger):
        await bets.handle_chat_command(chat("!betting is fun"))
        await bets.handle_chat_command(chat("hello"))
        minigames_common.reply_in_chat.assert_not_awaited()


class TestCounter:
    @pytest.mark.asyncio
    async def test_passing_the_line_settles_over_on_the_spot(self, ledger):
        _, paid = ledger
        await bets.open_bet("Deaths?", ["over", "under"], counter=bets.preset_counter("deaths"))
        await bets.place_bet("a", "over", 100)
        await bets.place_bet("b", "under", 100)
        await bets.bump_counter(1)
        await bets.bump_counter(1)
        assert bets._state.phase == "open" and bets._state.counter["value"] == 2
        await bets.bump_counter(1)
        await drain()
        assert bets._state.phase is None and paid == [("a", 200)]
        assert bets._state.last_result["winner"] == "over"

    @pytest.mark.asyncio
    async def test_finish_under_the_line_pays_under(self, ledger):
        _, paid = ledger
        await bets.open_bet("Deaths?", ["over", "under"], counter=bets.preset_counter("deaths"))
        await bets.place_bet("a", "over", 100)
        await bets.place_bet("b", "under", 100)
        await bets.bump_counter(1)
        await bets.bump_counter(-1)
        await bets.bump_counter(-1)
        assert bets._state.counter["value"] == 0
        await bets.finish_counter()
        await drain()
        assert paid == [("b", 200)]

    @pytest.mark.asyncio
    async def test_die_before_ten_settles_yes_on_first_death(self, ledger):
        _, paid = ledger
        config._data["streamlabs_channel"] = "dualbladex"
        await bets.handle_chat_command(chat("!bet open die10", user="dualbladex"))
        await bets.place_bet("a", "yes", 100)
        await bets.handle_chat_command(chat("!bet +1", user="dualbladex"))
        await drain()
        assert paid == [("a", 100)] and bets._state.last_result["winner"] == "yes"

    def test_broken_counter_is_ignored(self):
        assert bets.clean_counter({"line": "x", "over": "yes", "under": "no"}, ["yes", "no"]) is None
        assert bets.clean_counter({"line": 1, "over": "up", "under": "no"}, ["yes", "no"]) is None
        assert bets.clean_counter(None, ["yes", "no"]) is None

    @pytest.mark.asyncio
    async def test_plain_bet_has_no_counter(self, ledger):
        await bets.open_bet("Win?", ["yes", "no"])
        assert not (await bets.bump_counter(1))["ok"]


class TestViewerOpen:
    @pytest.mark.asyncio
    async def test_a_viewer_opens_a_preset_with_their_own_stake_and_others_join(self, ledger):
        spent, _ = ledger
        await bets.handle_chat_command(chat("!bet open win yes 500", user="rando"))
        assert bets._state.phase == "open" and bets._state.auto == {"victory": "yes", "defeat": "no"}
        assert spent == [("rando", 500)]
        await bets.handle_chat_command(chat("!bet no 300", user="other"))
        assert bets.pools()["no"]["total"] == 300 and bets.pools()["yes"]["total"] == 500

    @pytest.mark.asyncio
    async def test_needs_a_side_and_a_big_enough_stake(self, ledger):
        await bets.handle_chat_command(chat("!bet open win", user="rando"))
        assert "!bet open win <yes/no>" in minigames_common.reply_in_chat.await_args.args[1]
        await bets.handle_chat_command(chat("!bet open win yes 50", user="rando"))
        assert "at least 100" in minigames_common.reply_in_chat.await_args.args[1]
        assert bets._state.phase is None

    @pytest.mark.asyncio
    async def test_only_presets_no_custom_questions(self, ledger):
        await bets.handle_chat_command(chat("!bet open Am I bad? | yes | no", user="rando"))
        assert bets._state.phase is None
        assert "Open one of these" in minigames_common.reply_in_chat.await_args.args[1]

    @pytest.mark.asyncio
    async def test_viewer_presets_limits_which_ones(self, ledger):
        config._data["bet_viewer_presets"] = ["win"]
        await bets.handle_chat_command(chat("!bet open lane yes 500", user="rando"))
        assert bets._state.phase is None
        assert "Open one of these: win" in minigames_common.reply_in_chat.await_args.args[1]

    @pytest.mark.asyncio
    async def test_wrong_game_is_refused_when_the_category_is_known(self, ledger, monkeypatch):
        monkeypatch.setattr(bets, "_current_game", lambda: "deadlock")
        await bets.handle_chat_command(chat("!bet open deaths over 500", user="rando"))
        assert bets._state.phase is None
        assert "Grand Theft Auto" in minigames_common.reply_in_chat.await_args.args[1]
        await bets.handle_chat_command(chat("!bet open win yes 500", user="rando"))
        assert bets._state.phase == "open"

    @pytest.mark.asyncio
    async def test_cooldown_between_viewer_bets(self, ledger, monkeypatch):
        clock = [1000.0]
        monkeypatch.setattr(bets, "_now", lambda: clock[0])
        await bets.handle_chat_command(chat("!bet open win yes 500", user="rando"))
        await bets.cancel_bet("test")
        clock[0] += 60
        await bets.handle_chat_command(chat("!bet open win yes 500", user="other"))
        assert bets._state.phase is None
        assert "Next viewer bet in" in minigames_common.reply_in_chat.await_args.args[1]
        clock[0] += 300
        await bets.handle_chat_command(chat("!bet open win yes 500", user="other"))
        assert bets._state.phase == "open"

    @pytest.mark.asyncio
    async def test_mods_skip_the_cooldown(self, ledger, monkeypatch):
        await bets.handle_chat_command(chat("!bet open win yes 500", user="rando"))
        await bets.cancel_bet("test")
        await bets.handle_chat_command(chat("!bet open win", user="dualbladex"))
        assert bets._state.phase == "open"

    @pytest.mark.asyncio
    async def test_a_failed_opening_stake_closes_the_empty_bet(self, ledger, monkeypatch):
        async def broke(user, amount, platform="", refundable=False):
            return False, 20
        monkeypatch.setattr(bets, "try_spend", broke)
        await bets.handle_chat_command(chat("!bet open win yes 500", user="rando"))
        assert bets._state.phase is None
        assert bets.viewer_open_problem("win") is None  # no cooldown from a failed opening
        assert bets.viewer_open_problem("win") is None  # no cooldown from a failed opening
