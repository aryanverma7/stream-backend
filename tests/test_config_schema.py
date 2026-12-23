import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pytest

from core.config_schema import (FIELD_TYPES, FIELDS, SECRET_MASK, SECTIONS, config_problems, masked, with_needed,
                           schema_for, validate_update)

EXAMPLE = Path(__file__).resolve().parent.parent / "config.example.json"


def test_needed_is_true_or_names_a_bool_setting():
    needed = {k: f["needed"] for k, f in FIELDS.items() if "needed" in f}
    assert needed["gdrive_refresh_token"] is True
    assert needed["cloudbot_reply_usernames"] is True
    assert needed["discord_bot_token"] == "discord_notifications_enabled"
    for key, cond in needed.items():
        assert cond is True or FIELDS[cond]["type"] == "bool", key


def test_with_needed_adds_missing_needed_keys_empty_and_keeps_real_values():
    out = with_needed({"github_client_id": "abc"})
    assert out["github_client_id"] == "abc"
    assert out["gdrive_refresh_token"] == ""
    assert out["authorized_github_usernames"] == []
    assert out["cloudbot_reply_usernames"] == []
    assert out["roulette_trigger_cost"] == json.loads(EXAMPLE.read_text())["roulette_trigger_cost"]


def test_every_fields_key_reaches_the_settings_page_even_if_config_json_lacks_it():
    out = with_needed({})
    example = json.loads(EXAMPLE.read_text())
    assert set(FIELDS) <= set(out) | (set(FIELDS) - set(example) - {k for k, f in FIELDS.items() if "needed" in f})
    assert "cloudbot_reply_usernames" in out


def test_every_example_key_has_metadata():
    for key in json.loads(EXAMPLE.read_text()):
        if key.startswith("_"):
            continue
        f = FIELDS[key]
        assert f["label"] and f["description"]
        assert f["section"] in SECTIONS and f["section"] != "Other"
        assert f["type"] in FIELD_TYPES


def test_secrets_are_masked_and_unset_secrets_stay_empty():
    out = masked({"github_client_secret": "abc", "spotify_refresh_token": "", "http_port": 8765})
    assert out == {"github_client_secret": SECRET_MASK, "spotify_refresh_token": "", "http_port": 8765}


def test_an_unknown_key_that_looks_secret_is_masked():
    assert masked({"new_service_api_key": "zzz"})["new_service_api_key"] == SECRET_MASK


def test_schema_infers_unknown_keys_into_other():
    f = schema_for({"foo_list": ["a"], "foo_map": {"a": [1]}})["fields"]
    assert (f["foo_list"]["type"], f["foo_list"]["section"]) == ("list", "Other")
    assert (f["foo_map"]["type"], f["foo_map"]["section"]) == ("json", "Other")


def test_validate_number_bounds():
    data = {"_custom_fields": {"k": {"type": "number", "section": "Other"}}, "k": 20}
    assert validate_update({"discord_live_poll_seconds": 5}, data) == (
        "discord_live_poll_seconds", "Must be 15 seconds or more")


def test_validate_rejects_bad_new_key_and_private_keys():
    assert validate_update({"Bad-Key": 1}, {})[0] == "Bad-Key"
    assert validate_update({"_x": 1}, {})[0] == "_x"


def test_secret_looking_name_stays_masked_whatever_its_custom_type():
    data = {"foo_api_key": "raw", "_custom_fields": {"foo_api_key": {"type": "text", "section": "Other"}}}
    assert masked(data)["foo_api_key"] == SECRET_MASK


def test_sections_are_in_reading_order():
    assert schema_for({})["sections"] == [
        "Login & site", "Twitch, YouTube & Kick", "Streamer.bot", "Points (Cloudbot)", "Roulette", "Credit OCR",
        "Rank (!rank)", "Spotify", "Greeter", "Follower goal", "Break screen", "Bets & dares", "Desk panel",
        "Discord go-live", "Discord notifications", "Editor app", "Flat finder", "Reel ratings", "Other"]
    assert FIELDS["break_default_minutes"]["section"] == "Break screen"
    assert FIELDS["desk_control_key"]["section"] == "Desk panel"
    assert [k for k, f in FIELDS.items() if f["section"] == "Discord notifications"] == [
        "discord_notifications_enabled", "discord_bot_token", "streamer_discord_user_id", "editor_discord_user_id",
        "discord_channel_editor", "discord_channel_flats", "discord_channel_google"]


def test_each_sections_fields_come_in_fields_order_whatever_the_saved_order():
    data = {k: "" for k in reversed(FIELDS)}
    sent = schema_for(data)["fields"]
    for section in SECTIONS:
        assert [k for k, f in sent.items() if f["section"] == section] == \
            [k for k, f in FIELDS.items() if f["section"] == section]


def test_nan_and_infinity_are_refused():
    for bad in (float("nan"), float("inf"), float("-inf")):
        assert validate_update({"http_port": bad}, {}) == ("http_port", "Must be a finite number")


def test_http_port_must_be_a_whole_number_in_range():
    for bad in (0, 70000, 8765.5):
        assert validate_update({"http_port": bad}, {"http_port": 8765}) is not None, bad
    assert validate_update({"http_port": 8080}, {"http_port": 8765}) is None


def test_discord_user_ids_must_be_numeric_and_are_stored_cleaned():
    for raw, clean in (("", ""), ("123456789012345678", "123456789012345678"),
                       (" <@!123456789012345678> ", "123456789012345678"),
                       ("<@12345678901234567>", "12345678901234567"),
                       ("1234 5678 9012 3456 78", "123456789012345678")):
        updates = {"editor_discord_user_id": raw}
        assert validate_update(updates, {}) is None, raw
        assert updates == {"editor_discord_user_id": clean}
    for bad in ("someguy", "@someguy", "1234", "<#123456789012345678>", "123456789012345678901",
                "\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18\uff19\uff10\uff11\uff12\uff13\uff14\uff15\uff16\uff17\uff18"):  # full-width digits
        err = validate_update({"streamer_discord_user_id": bad}, {})
        assert err and err[0] == "streamer_discord_user_id" and "Copy User ID" in err[1], bad


# ---------- rules on save ----------

_UC = "UC" + "a" * 22


def _preset(**extra):
    return {"x": {"question": "q", "options": ["a", "b"], **extra}}


@pytest.mark.parametrize("key, bad, good, says", [
    ("desk_control_key", "best", "abcdef123456", "at least 12 characters"),  # min_length
    ("desk_control_key", "abcdef 123456", "", "no spaces"),
    ("desk_control_key", "abcdef#123456", "", "#"),
    ("desk_control_key", "abcdef&123456", "", "&"),
    ("ocr_agent_secret", "short", "abcdef123456", "at least 12"),
    ("gta_ocr_mode", "on", "act", "off, log, act"),  # choices
    ("riot_region", "asia", "ap", "latam"),
    ("pc_stats_url", "192.168.1.20:8085/data.json", "http://192.168.1.20:8085/data.json", "http://"),  # pattern
    ("streamerbot_ws_url", "http://192.168.1.20:8080/", "ws://192.168.1.20:8080/", "ws://"),
    ("streamerbot_ws_url", "ws://localhost:8080/", "wss://pc.lan:8080", "localhost"),
    ("streamerbot_ws_url", "ws://127.0.0.1:8080/", "", "localhost"),
    ("public_base_url", "https://hub.example.com/", "https://hub.example.com", "no / at the end"),
    ("spotify_redirect_uri", "https://x.org/callback", "https://x.org/auth/spotify/callback", "/auth/spotify/callback"),
    ("discord_webhook_url", "https://discord.gg/abc", "https://discord.com/api/webhooks/123/a-B_c", "webhook"),
    ("twitch_channel", "https://twitch.tv/me", "me_1", "not a link"),
    ("youtube_channel_id", "@me", _UC, "UC"),
    ("editor_google_email", "someone", "a@b.co", "email"),
    ("henrik_api_key", "HDEV-1 ", "HDEV-1", "spaces"),
    ("cloudbot_reply_usernames", ["id:abc"], ["cloudbot", "id:" + _UC, "kick:bot-1"], "id:UC"),  # item_pattern
    ("minigame_controller_users", ["youtube:Some Name"], ["mod", "youtube:" + _UC], "channel id"),
    ("dare_blocked_words", ["f**k"], ["bad", "two words"], "plain word"),
    ("ocr_workers", 0, 1, "1"),  # numbers
    ("http_port", 65536, 1, "65535"),
    ("roulette_trigger_cost", 1.5, 500, "whole number"),
    ("youtube_video_ids", ["https://youtube.com/@me"], ["https://youtu.be/abcdefghijk?t=1", "abcdefghijk"], "YouTube"),
    ("roulette_weapon_base_costs", {"vandel": 50}, {"vandal": 50}, "not a weapon"),
    ("roulette_weapon_base_costs", {"vandal": "50"}, {}, "whole number"),
    ("roulette_pistol_weapons", ["glock"], ["Ghost"], "not a weapon"),
    ("roulette_agent_ability_costs", {"jett": "x"}, {"jett": 900}, "number"),
    ("roulette_agent_command_users", "me", ["me", "youtube:My Name"], "list"),
    ("roulette_agent_command_users", ["@me"], None, "without @"),
    ("streamerbot_subscribe_events", {"Twitch": 3}, {"Twitch": ["Follow"], "Kick": "Follow"}, "event names"),
    ("bet_presets", ["x"], None, "presets by name"),
    ("bet_presets", _preset(options=["yes"]), _preset(), "2 to 4"),
    ("bet_presets", _preset(counter={"line": "x"}), _preset(counter={"line": 2.5, "over": "a", "under": "b"}), "counter"),
    ("bet_presets", _preset(auto={"wastd": "a"}), _preset(auto={"wasted": "a"}), "auto"),
    ("bet_viewer_presets", ["nope"], ["win"], "not a preset"),
    ("gta_ocr_keywords", {"wastd": ["WASTED"]}, {"wasted": ["WASTED"], "busted": []}, "not an event"),
    ("gta_ocr_keywords", {"wasted": ["123"]}, {"wasted": "WASTED"}, "letters"),
])
def test_a_value_the_code_would_not_accept_is_refused(key, bad, good, says):
    err = validate_update({key: bad}, {})
    assert err and err[0] == key and says in err[1], err
    assert validate_update({key: good}, {}) is None
    if FIELDS[key]["type"] != "number":
        assert validate_update({key: type(bad)()}, {}) is None  # empty stays "off"


@pytest.mark.parametrize("value", [
    {"jett": {"cloudburst": {"cost": 200}}},
    {"jett": {"updraft": {"cost": 150, "charges": 2}, "cloudburst": 200, "tailwind": {}}, "KAY/O": "700", "sage": 1.0},
    {"jett": {}, "sage": None},
    json.loads(EXAMPLE.read_text())["roulette_agent_ability_costs"],
])
def test_every_agent_cost_shape_the_roulette_reads_is_accepted(value, monkeypatch):
    from core.config import config
    from stream import roulette
    key = "roulette_agent_ability_costs"
    monkeypatch.setattr(config, "_data", {key: value})
    for agent in value:
        assert isinstance(roulette.agent_kit_cost(agent), int)
    assert validate_update({key: value}, {}) is None
    assert config_problems({key: value}) == []


@pytest.mark.parametrize("value", [
    [1], {"jett": [200]}, {"jett": {"a": None}}, {"jett": {"a": {"cost": "x"}}},
    {"jett": {"a": {"cost": 200, "charges": -1}}}, {"jett": {"a": {"cost": {"b": 1}}}},
])
def test_agent_costs_the_roulette_cannot_use_are_refused(value):
    assert validate_update({"roulette_agent_ability_costs": value}, {})[0] == "roulette_agent_ability_costs"


def test_the_built_in_bet_presets_pass_their_own_rule():
    from stream import bets
    assert validate_update({"bet_presets": bets.DEFAULT_PRESETS}, {}) is None


def test_stake_limits_are_checked_against_the_stored_ones():
    data = {"bet_min_stake": 10, "bet_max_stake": 5000}
    assert validate_update({"bet_min_stake": 6000}, data) == (
        "bet_min_stake", 'Must not be more than "Largest bet" (5000)')
    assert validate_update({"bet_max_stake": 5}, data)[0] == "bet_max_stake"
    assert validate_update({"bet_min_stake": 6000, "bet_max_stake": 9000}, data) is None
    assert validate_update({"bet_viewer_open_min_stake": 6000}, data)[0] == "bet_viewer_open_min_stake"


def test_an_old_bad_value_never_blocks_an_unrelated_save_but_is_reported():
    data = {"desk_control_key": "best", "bet_min_stake": 9000, "bet_max_stake": 5000, "public_base_url": None}
    assert validate_update({"greeter_message": "hi"}, data) is None
    problems = {p["key"]: p["message"] for p in config_problems(data)}
    assert set(problems) == {"desk_control_key", "bet_min_stake"}
    assert "12 characters" in problems["desk_control_key"] and "best" not in problems["desk_control_key"]


def test_config_problems_survives_values_of_the_wrong_type():
    for junk in (3, True, "x", ["x"], [3], {"a": [1]}, {"a": {"b": 1}}, {"a": {"options": [1], "question": 2}},
                 float("nan")):
        assert config_problems({k: junk for k in FIELDS})


def test_a_huge_whole_number_is_reported_and_refused():
    huge = 10 ** 400
    data = {"http_port": huge, "roulette_weapon_base_costs": {"vandal": huge},
            "bet_presets": _preset(counter={"line": huge, "over": "a", "under": "b"})}
    assert {p["key"] for p in config_problems(data)} == set(data)
    for key, says in (("http_port", "finite"), ("roulette_weapon_base_costs", "whole number"),
                      ("bet_presets", "counter")):
        err = validate_update({key: data[key]}, {})
        assert err and err[0] == key and says in err[1]


def test_a_check_that_crashes_is_reported_as_that_keys_problem(monkeypatch):
    from core import config_schema

    def boom(value, data):
        raise RuntimeError("secret text")
    monkeypatch.setitem(config_schema._CHECKS, "bet_presets", boom)
    assert config_problems({"bet_presets": _preset()}) == [
        {"key": "bet_presets", "message": "Could not be checked (RuntimeError)"}]


@pytest.mark.parametrize("rule", [
    {"pattern": "("}, {"pattern": "(a+)+$"}, {"item_pattern": "x"}, {"min_length": "a"}, {"choices": 3}, {"min": "1"}])
def test_a_custom_field_with_a_rule_key_is_refused(rule):
    err = validate_update({"my_key": "x", "_custom_fields": {
        "my_key": {"type": "text", "section": "Other", **rule}}}, {})
    assert err and err[0] == "_custom_fields" and next(iter(rule)) in err[1]


def test_a_saved_custom_field_never_runs_a_rule():
    spec = {"section": "Other", "pattern": "(", "item_pattern": "(", "min_length": "a", "choices": 3, "min": "1"}
    stored = {"my_text": {"type": "text", **spec}, "my_list": {"type": "list", **spec},
              "my_number": {"type": "number", **spec}}
    data = {"_custom_fields": stored, "my_text": "", "my_list": [], "my_number": 0}
    new = {"my_text": "x", "my_list": ["x"], "my_number": 5}
    assert validate_update(dict(new), data) is None
    assert validate_update({**new, "_custom_fields": stored}, data) is None  # resent unchanged
    assert validate_update({"my_number": "x"}, data) == ("my_number", "Must be a number")  # the type still counts


def test_the_example_config_follows_its_own_rules():
    assert config_problems(json.loads(EXAMPLE.read_text())) == []


def test_the_schema_carries_the_rules_as_plain_json():
    f = json.loads(json.dumps(schema_for({k: "" for k in FIELDS})))["fields"]
    assert f["desk_control_key"]["min_length"] == 12 and f["gta_ocr_mode"]["choices"] == ["off", "log", "act"]
    assert "item_pattern" in f["cloudbot_reply_usernames"]
