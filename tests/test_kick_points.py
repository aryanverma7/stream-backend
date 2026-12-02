"""Kick points run through Cloudbot only once a kick:<name> Cloudbot account is listed."""
from core.config import config
from stream import points, points_cloudbot


def _accounts(monkeypatch, entries):
    monkeypatch.setitem(config._data, "cloudbot_reply_usernames", entries)


def test_kick_has_no_wallet_until_a_kick_account_is_listed(monkeypatch):
    _accounts(monkeypatch, ["streamlabs", "id:UCabc"])
    assert points.no_wallet_reply("kick", "points") == "Points live on Twitch & YouTube - use !points there"
    _accounts(monkeypatch, ["streamlabs", "id:UCabc", "kick:Streamlabs"])
    assert points.no_wallet_reply("kick", "points") is None
    assert points.no_wallet_reply("twitch", "points") is None


def test_a_kick_entry_is_believed_on_kick_only(monkeypatch):
    _accounts(monkeypatch, ["kick:Streamlabs"])
    assert points_cloudbot.accounts_configured("kick")
    assert not points_cloudbot.accounts_configured("twitch")
    assert points_cloudbot._is_cloudbot({"platform": "kick", "username": "streamlabs"})
    assert not points_cloudbot._is_cloudbot({"platform": "twitch", "username": "streamlabs"})
    assert not points_cloudbot._is_cloudbot({"platform": "kick", "username": "someone"})


def test_a_twitch_name_is_not_believed_on_kick(monkeypatch):
    _accounts(monkeypatch, ["streamlabs"])
    assert not points_cloudbot._is_cloudbot({"platform": "kick", "username": "streamlabs"})
    assert not points_cloudbot.accounts_configured("kick")
