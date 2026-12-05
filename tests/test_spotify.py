import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).parent.parent))

import pytest

from stream import spotify
from core.config import config

CONNECTED = {
    "spotify_refresh_token": "refresh-abc",
    "spotify_client_id": "id",
    "spotify_client_secret": "secret",
    "spotify_request_cost": 100,
}

TRACK = {
    "uri": "spotify:track:4cOdK2wGLETKBW3PvgPWqT",
    "name": "Never Gonna Give You Up",
    "artists": [{"name": "Rick Astley"}],
    "duration_ms": 213_000,
}


@pytest.fixture(autouse=True)
def clean_module_state():
    """
    Both of these are module-level by design - one access token and one
    requester memory per process, the way the real thing runs - so they
    have to be cleared between tests or one test's queued track is still
    credited in the next.
    """
    spotify.forget_token()
    spotify.forget_requesters()
    spotify.forget_account()
    yield
    spotify.forget_token()
    spotify.forget_requesters()
    spotify.forget_account()


class TestTrackReferences:
    """
    People paste links. Running a URL through the search endpoint finds
    nothing, so a pasted reference has to be recognised as one.
    """

    def test_reads_an_open_spotify_url(self):
        assert (
            spotify.track_id_from("https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT?si=abc")
            == "4cOdK2wGLETKBW3PvgPWqT"
        )

    def test_reads_a_localised_url(self):
        """Spotify's share links carry a locale segment for most of the world."""
        assert (
            spotify.track_id_from("https://open.spotify.com/intl-de/track/4cOdK2wGLETKBW3PvgPWqT")
            == "4cOdK2wGLETKBW3PvgPWqT"
        )

    def test_reads_a_uri(self):
        assert spotify.track_id_from("spotify:track:4cOdK2wGLETKBW3PvgPWqT") == "4cOdK2wGLETKBW3PvgPWqT"

    def test_plain_text_is_not_a_reference(self):
        assert spotify.track_id_from("never gonna give you up") is None

    def test_an_album_link_is_not_a_track(self):
        assert spotify.track_id_from("https://open.spotify.com/album/4cOdK2wGLETKBW3PvgPWqT") is None


class TestDescribe:
    def test_artist_and_title(self):
        assert spotify.describe(TRACK) == "Rick Astley - Never Gonna Give You Up"

    def test_multiple_artists(self):
        track = {"name": "Song", "artists": [{"name": "A"}, {"name": "B"}]}
        assert spotify.describe(track) == "A, B - Song"

    def test_a_track_with_no_artist_still_renders(self):
        assert spotify.describe({"name": "Untitled"}) == "Untitled"


_REAL_NOW_PLAYING = spotify.now_playing


@pytest.fixture(autouse=True)
def _spotify_is_playing(monkeypatch):
    """request_song checks Spotify is playing before charging; every test here starts with it playing."""
    monkeypatch.setattr(spotify, "now_playing", AsyncMock(return_value={"item": TRACK, "progress_ms": 0, "is_playing": True}))


class TestRequestSong:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("state", [None, {"item": TRACK, "progress_ms": 0, "is_playing": False}])
    async def test_refuses_without_charging_while_spotify_is_not_playing(self, monkeypatch, state):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        spend, queue = AsyncMock(return_value=(True, None)), AsyncMock()
        monkeypatch.setattr(spotify, "try_spend", spend)
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "add_to_queue", queue)
        monkeypatch.setattr(spotify, "now_playing", AsyncMock(return_value=state))

        result = await spotify.request_song("someviewer", "a song")

        assert result == {"ok": False, "reason": "Spotify isn't playing right now - nothing was charged"}
        spend.assert_not_awaited()
        queue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_failed_playing_check_charges_nothing(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        spend = AsyncMock(return_value=(True, None))
        monkeypatch.setattr(spotify, "try_spend", spend)
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "now_playing", AsyncMock(side_effect=spotify.SpotifyUnavailable("Spotify didn't answer in time.")))

        result = await spotify.request_song("someviewer", "a song")

        assert result == {"ok": False, "reason": "Spotify didn't answer in time. - nothing was charged"}
        spend.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_queues_and_charges(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        spend = AsyncMock(return_value=(True, None))
        queue = AsyncMock()
        monkeypatch.setattr(spotify, "try_spend", spend)
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "add_to_queue", queue)

        result = await spotify.request_song("someviewer", "never gonna give you up")

        assert result["ok"] is True
        assert result["description"] == "Rick Astley - Never Gonna Give You Up"
        spend.assert_awaited_once()
        queue.assert_awaited_once_with(TRACK["uri"])

    @pytest.mark.asyncio
    async def test_a_pasted_link_skips_the_search(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        search = AsyncMock()
        monkeypatch.setattr(spotify, "try_spend", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(spotify, "search_track", search)
        monkeypatch.setattr(spotify, "get_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "add_to_queue", AsyncMock())

        result = await spotify.request_song("someviewer", "https://open.spotify.com/track/4cOdK2wGLETKBW3PvgPWqT")

        assert result["ok"] is True
        search.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_song_that_does_not_exist_costs_nothing(self, monkeypatch):
        """
        Resolved before charging on purpose. Charging and refunding for a
        typo leaves two entries in the viewer's history for nothing, and
        makes their mistake look like a fault in the system.
        """
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        spend = AsyncMock(return_value=(True, None))
        monkeypatch.setattr(spotify, "try_spend", spend)
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=None))

        result = await spotify.request_song("someviewer", "asdkjhaskdjh")

        assert result["ok"] is False
        assert "Couldn't find" in result["reason"]
        spend.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_viewer_who_cannot_afford_it_is_told_what_it_costs(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "try_spend", AsyncMock(return_value=(False, 40)))
        queue = AsyncMock()
        monkeypatch.setattr(spotify, "add_to_queue", queue)

        result = await spotify.request_song("someviewer", "a song")

        assert result["ok"] is False
        assert "100 points" in result["reason"]
        assert "you have 40" in result["reason"]
        queue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_track_longer_than_the_limit_is_refused_before_charging(self, monkeypatch):
        monkeypatch.setattr(config, "_data", {**CONNECTED, "spotify_max_track_seconds": 300})
        spend = AsyncMock(return_value=(True, None))
        monkeypatch.setattr(spotify, "try_spend", spend)
        monkeypatch.setattr(
            spotify, "search_track", AsyncMock(return_value={**TRACK, "duration_ms": 1_140_000})
        )

        result = await spotify.request_song("someviewer", "a very long song")

        assert result["ok"] is False
        assert "19 minutes" in result["reason"]
        spend.assert_not_awaited()


class TestTheRefundPath:
    """
    Charged, then the queue call fails. The one outcome worth writing
    extra code to avoid is a viewer paying for a song that never plays.
    """

    @pytest.mark.asyncio
    async def test_a_failed_queue_refunds(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        grant = AsyncMock(return_value=None)
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "try_spend", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(spotify, "grant_points", grant)
        monkeypatch.setattr(
            spotify,
            "add_to_queue",
            AsyncMock(side_effect=spotify.SpotifyUnavailable("Spotify isn't playing anything right now")),
        )

        result = await spotify.request_song("someviewer", "a song", platform="youtube")

        assert result["ok"] is False
        assert "your points are back" in result["reason"]
        assert "isn't playing anything" in result["reason"]
        grant.assert_awaited_once_with("someviewer", 100, platform="youtube")

    @pytest.mark.asyncio
    async def test_a_youtube_request_without_a_balance_is_refused_unsent(self, monkeypatch):
        """Audit run-2: YouTube confirms no spend, so a refund after an unconfirmed one mints points."""
        from stream import points_cloudbot
        points_cloudbot.reset()
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        queue = AsyncMock()
        monkeypatch.setattr(spotify, "add_to_queue", queue)
        send = AsyncMock(return_value=True)
        monkeypatch.setattr(points_cloudbot.streamerbot, "send_chat_message", send)

        result = await spotify.request_song("someviewer", "a song", platform="youtube")

        assert result["ok"] is False and "!points" in result["reason"]
        send.assert_not_called()
        queue.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_a_youtube_request_with_a_balance_spends_and_still_refunds(self, monkeypatch):
        from stream import points_cloudbot
        points_cloudbot.reset()
        monkeypatch.setattr(config, "_data", {**CONNECTED, "cloudbot_silent_write_grace_seconds": 0.05,
                                             "cloudbot_reply_usernames": ["id:UCbot123"]})
        points_cloudbot._cache[points_cloudbot._key("youtube", "someviewer")] = (
            points_cloudbot.time.monotonic(), 1000)
        send = AsyncMock(return_value=True)
        monkeypatch.setattr(points_cloudbot.streamerbot, "send_chat_message", send)
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "add_to_queue", AsyncMock(side_effect=RuntimeError("boom")))
        grant = AsyncMock(return_value=None)
        monkeypatch.setattr(spotify, "grant_points", grant)

        result = await spotify.request_song("someviewer", "a song", platform="youtube")

        assert any(c.args[0].startswith("!removepoints") for c in send.call_args_list)
        assert result["ok"] is False and "points are back" in result["reason"]
        grant.assert_awaited_once_with("someviewer", 100, platform="youtube")

    @pytest.mark.asyncio
    async def test_a_failed_refund_is_reported_not_swallowed(self, monkeypatch):
        """
        Nothing here can fix it, so the only useful behaviour is to say so
        in the log loudly enough that a human gives the points back.
        """
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "try_spend", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(spotify, "add_to_queue", AsyncMock(side_effect=RuntimeError("boom")))
        monkeypatch.setattr(spotify, "grant_points", AsyncMock(side_effect=RuntimeError("cloudbot down")))

        result = await spotify.request_song("someviewer", "a song")

        # The viewer still gets an answer rather than an exception.
        assert result["ok"] is False

    @pytest.mark.asyncio
    async def test_a_free_request_has_nothing_to_refund(self, monkeypatch):
        monkeypatch.setattr(config, "_data", {**CONNECTED, "spotify_request_cost": 0})
        grant = AsyncMock()
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "grant_points", grant)
        monkeypatch.setattr(spotify, "add_to_queue", AsyncMock(side_effect=RuntimeError("boom")))

        result = await spotify.request_song("someviewer", "a song")

        assert result["ok"] is False
        grant.assert_not_awaited()


class TestSwitchedOffOrNotSetUp:
    @pytest.mark.asyncio
    async def test_says_so_when_not_connected(self, monkeypatch):
        monkeypatch.setattr(config, "_data", {})
        result = await spotify.request_song("someviewer", "a song")
        assert result["ok"] is False
        assert "aren't set up" in result["reason"]

    @pytest.mark.asyncio
    async def test_can_be_switched_off_without_disconnecting(self, monkeypatch):
        monkeypatch.setattr(config, "_data", {**CONNECTED, "spotify_song_requests_enabled": False})
        result = await spotify.request_song("someviewer", "a song")
        assert result["ok"] is False
        assert "switched off" in result["reason"]

    @pytest.mark.asyncio
    async def test_an_empty_request_explains_the_command(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        result = await spotify.request_song("someviewer", "   ")
        assert result["ok"] is False
        assert "!song" in result["reason"]
        assert "100 points" in result["reason"]


class TestTokenCaching:
    @pytest.mark.asyncio
    async def test_a_cached_token_is_reused(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "_access_token", "cached-token")
        monkeypatch.setattr(spotify, "_access_token_expires_at", time.time() + 600)

        # No session factory is patched, so reaching the network would
        # fail the test rather than quietly succeed.
        assert await spotify.access_token() == "cached-token"

    @pytest.mark.asyncio
    async def test_no_refresh_token_is_its_own_error(self, monkeypatch):
        """
        Distinct from Spotify being down: nobody has ever connected, and
        the fix is a visit to /auth/spotify/login rather than a retry.
        """
        monkeypatch.setattr(config, "_data", {})
        with pytest.raises(spotify.SpotifyNotConfigured):
            await spotify.access_token()

    @pytest.mark.asyncio
    async def test_an_expired_token_is_not_reused(self, monkeypatch):
        monkeypatch.setattr(config, "_data", {})
        monkeypatch.setattr(spotify, "_access_token", "stale")
        monkeypatch.setattr(spotify, "_access_token_expires_at", time.time() - 1)

        # Falls through to the refresh, which has no credentials here.
        with pytest.raises(spotify.SpotifyNotConfigured):
            await spotify.access_token()


class TestStatus:
    def test_reports_not_configured_before_the_oauth_flow(self, monkeypatch):
        monkeypatch.setattr(config, "_data", {})
        assert spotify.status()["configured"] is False

    def test_reports_configured_once_a_refresh_token_exists(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        status = spotify.status()
        assert status["configured"] is True
        assert status["request_cost"] == 100


class TestTheNowPlayingPayload:
    """
    What the overlay renders. Sent in full every tick rather than only on
    change, because a Browser Source can be reloaded at any moment and the
    hub has no "send me the current state" call - a change-only stream
    leaves a reloaded widget blank until the next song.
    """

    def test_nothing_playing(self):
        payload = spotify.now_playing_payload(None)
        assert payload["playing"] is False
        assert payload["track"] is None

    def test_a_paused_track_is_still_a_track(self):
        """Paused is not the same as nothing - the overlay shows what is loaded, dimmed."""
        payload = spotify.now_playing_payload({"item": TRACK, "progress_ms": 1000, "is_playing": False})
        assert payload["playing"] is False
        assert payload["track"]["title"] == "Never Gonna Give You Up"

    def test_carries_what_the_overlay_draws(self):
        state = {
            "item": {
                **TRACK,
                "album": {"images": [{"url": "big.jpg"}, {"url": "small.jpg"}]},
                "external_urls": {"spotify": "https://open.spotify.com/track/x"},
            },
            "progress_ms": 42_000,
            "is_playing": True,
        }
        payload = spotify.now_playing_payload(state)

        assert payload["track"]["artists"] == "Rick Astley"
        assert payload["track"]["duration_ms"] == 213_000
        assert payload["progress_ms"] == 42_000
        # Spotify returns images largest-first and the smallest is still
        # 64px - plenty at overlay size, and the one worth fetching.
        assert payload["track"]["album_art"] == "small.jpg"

    def test_a_track_with_no_album_art_still_renders(self):
        payload = spotify.now_playing_payload({"item": TRACK, "progress_ms": 0, "is_playing": True})
        assert payload["track"]["album_art"] is None


class TestTheRequesterCredit:
    """
    The thing an off-the-shelf Spotify widget cannot do, because it has no
    idea a request system exists.
    """

    @pytest.mark.asyncio
    async def test_a_queued_track_remembers_who_asked(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "try_spend", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(spotify, "add_to_queue", AsyncMock())

        await spotify.request_song("someviewer", "a song")

        payload = spotify.now_playing_payload({"item": TRACK, "progress_ms": 0, "is_playing": True})
        assert payload["requested_by"] == "someviewer"

    @pytest.mark.asyncio
    async def test_a_track_nobody_requested_credits_nobody(self, monkeypatch):
        """Most of a stream is the streamer's own playlist - the overlay omits the line rather than inventing one."""
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        payload = spotify.now_playing_payload({"item": TRACK, "progress_ms": 0, "is_playing": True})
        assert payload["requested_by"] is None

    @pytest.mark.asyncio
    async def test_a_failed_queue_credits_nobody(self, monkeypatch):
        """They were refunded, so they did not request it - crediting them would be a lie on stream."""
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "try_spend", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(spotify, "grant_points", AsyncMock())
        monkeypatch.setattr(spotify, "add_to_queue", AsyncMock(side_effect=RuntimeError("boom")))

        await spotify.request_song("someviewer", "a song")

        assert spotify.requester_of(TRACK["uri"]) is None

    def test_the_memory_is_bounded(self):
        for i in range(spotify._REQUESTER_MEMORY + 20):
            spotify.remember_requester(f"spotify:track:{i}", f"viewer{i}")

        assert len(spotify._recent_requests) == spotify._REQUESTER_MEMORY
        assert spotify.requester_of("spotify:track:0") is None
        assert spotify.requester_of(f"spotify:track:{spotify._REQUESTER_MEMORY + 19}") is not None

    def test_the_same_track_twice_credits_the_latest_asker(self):
        spotify.remember_requester("spotify:track:x", "first")
        spotify.remember_requester("spotify:track:x", "second")
        assert spotify.requester_of("spotify:track:x") == "second"


class TestTheQueuePreview:
    """
    !songqueue answers "is mine soon", not "show me everything" - so it is
    short on purpose. YouTube drops a message over 200 characters
    silently, and a split queue listing is three messages of noise.
    """

    def test_an_empty_queue_says_so(self):
        assert spotify.queue_preview([], 3) == "nothing queued"

    def test_numbers_the_next_few(self):
        line = spotify.queue_preview([TRACK, {**TRACK, "name": "Together Forever"}], 3)
        assert line.startswith("1. Rick Astley - Never Gonna Give You Up")
        assert "2. Rick Astley - Together Forever" in line

    def test_credits_the_requester_where_there_is_one(self):
        spotify.remember_requester(TRACK["uri"], "someviewer")
        assert "(someviewer)" in spotify.queue_preview([TRACK], 3)

    def test_a_track_the_streamer_queued_credits_nobody(self):
        assert "(" not in spotify.queue_preview([TRACK], 3)

    def test_says_how_many_more_there_are(self):
        line = spotify.queue_preview([TRACK] * 10, 3)
        assert "(+7 more)" in line

    def test_stays_short_enough_for_youtube(self):
        """
        The platform floor is 200 characters. Three entries of realistic
        length have to fit under it, or the answer arrives split or not
        at all.
        """
        realistic = {
            "uri": "spotify:track:x",
            "name": "Some Reasonably Long Song Title (Remastered)",
            "artists": [{"name": "An Artist With A Long Name"}],
        }
        line = spotify.queue_preview([realistic] * 8, spotify.DEFAULT_QUEUE_PREVIEW)
        assert len(f"@someviewer up next: {line}") <= 200

    @pytest.mark.asyncio
    async def test_the_currently_playing_track_is_not_listed_as_next(self, monkeypatch):
        """
        Spotify returns it alongside the queue. Repeating it as entry 1
        makes the whole answer look off by one - and what is playing is
        the overlay's job anyway.
        """
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(
            spotify,
            "_api",
            AsyncMock(return_value={"currently_playing": TRACK, "queue": [{**TRACK, "name": "Next One"}]}),
        )

        upcoming = await spotify.queue()

        assert [item["name"] for item in upcoming] == ["Next One"]

    @pytest.mark.asyncio
    async def test_an_empty_player_response_is_not_a_crash(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "_api", AsyncMock(return_value=None))
        assert await spotify.queue() == []


class TestTheConnectedAccount:
    """
    "I have Premium" and "the account this token belongs to has Premium"
    are different statements, and the 403 from the queue endpoint looks
    identical either way. This is what tells them apart.
    """

    def setup_method(self):
        spotify.forget_account()

    @pytest.mark.asyncio
    async def test_reports_the_account_and_its_product(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(
            spotify,
            "_api",
            AsyncMock(return_value={"display_name": "DualBladeX", "product": "premium", "country": "IN"}),
        )

        await spotify.ensure_account()
        status = spotify.status()

        assert status["account_name"] == "DualBladeX"
        assert status["account_product"] == "premium"

    @pytest.mark.asyncio
    async def test_a_free_account_is_visible_rather_than_a_mystery_403(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(
            spotify, "_api", AsyncMock(return_value={"display_name": "SomeoneElse", "product": "free"})
        )

        await spotify.ensure_account()
        assert spotify.status()["account_product"] == "free"

    @pytest.mark.asyncio
    async def test_it_is_read_once(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        api = AsyncMock(return_value={"display_name": "X", "product": "premium"})
        monkeypatch.setattr(spotify, "_api", api)

        await spotify.ensure_account()
        await spotify.ensure_account()
        await spotify.ensure_account()

        assert api.await_count == 1

    @pytest.mark.asyncio
    async def test_an_unreachable_spotify_does_not_break_the_status_panel(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "_api", AsyncMock(side_effect=spotify.SpotifyUnavailable("down")))

        await spotify.ensure_account()  # must not raise
        assert spotify.status()["account_name"] is None

    @pytest.mark.asyncio
    async def test_nothing_is_read_before_the_oauth_flow(self, monkeypatch):
        monkeypatch.setattr(config, "_data", {})
        api = AsyncMock()
        monkeypatch.setattr(spotify, "_api", api)

        await spotify.ensure_account()
        api.assert_not_awaited()


class TestScopesAreVisible:
    """
    "Insufficient client scope" is the one Spotify refusal that names a
    problem and not which one - and the token's granted scopes are the
    only authoritative answer. What the consent screen showed and what the
    app requested are both guesses about it.
    """

    def test_nothing_is_claimed_before_a_token_has_been_read(self, monkeypatch):
        """
        Absence of evidence, not evidence of absence - reporting every
        scope as missing on every restart would be a false alarm.
        """
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        assert spotify.missing_scopes() == []
        assert spotify.status()["granted_scopes"] == []

    def test_a_complete_token_reports_nothing_missing(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "_granted_scopes", set(spotify.SCOPES.split()))
        assert spotify.missing_scopes() == []

    def test_a_partial_token_names_exactly_what_is_absent(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(
            spotify, "_granted_scopes", {"user-read-playback-state", "user-read-currently-playing"}
        )
        assert spotify.missing_scopes() == ["user-modify-playback-state"]

    def test_the_scope_that_matters_is_the_one_queueing_needs(self):
        """Pinned: dropping it from SCOPES would break !song and nothing else would notice."""
        assert "user-modify-playback-state" in spotify.SCOPES.split()

    @pytest.mark.asyncio
    async def test_a_scope_refusal_is_translated_for_the_viewer(self, monkeypatch):
        """
        A viewer cannot fix a scope, but they can tell the streamer -
        and "Insufficient client scope" tells them neither.
        """
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "search_track", AsyncMock(return_value=TRACK))
        monkeypatch.setattr(spotify, "try_spend", AsyncMock(return_value=(True, None)))
        monkeypatch.setattr(spotify, "grant_points", AsyncMock())
        monkeypatch.setattr(
            spotify,
            "add_to_queue",
            AsyncMock(
                side_effect=spotify.SpotifyUnavailable(
                    "song requests need reconnecting on the streamer's side - the Spotify login is "
                    "missing a permission"
                )
            ),
        )

        result = await spotify.request_song("someviewer", "a song")

        assert "reconnecting" in result["reason"]
        assert "your points are back" in result["reason"]


class TestNoMarketParameter:
    """
    `market=from_token` is the legacy spelling and requires
    `user-read-private`. With that scope absent it made /search - an
    endpoint needing no scopes at all - answer 403 "Insufficient client
    scope", which reads exactly like the queue endpoint refusing for want
    of Premium. That one parameter cost two wrong diagnoses.

    Omitting it is not a compromise: a user access token already resolves
    the market from the account.
    """

    @pytest.mark.asyncio
    async def test_search_sends_no_market(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        api = AsyncMock(return_value={"tracks": {"items": [TRACK]}})
        monkeypatch.setattr(spotify, "_api", api)

        await spotify.search_track("a song")

        assert "market" not in api.await_args.kwargs["params"]

    @pytest.mark.asyncio
    async def test_a_track_lookup_sends_no_market(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        api = AsyncMock(return_value=TRACK)
        monkeypatch.setattr(spotify, "_api", api)

        await spotify.get_track("4cOdK2wGLETKBW3PvgPWqT")

        assert "params" not in api.await_args.kwargs

    @pytest.mark.asyncio
    async def test_now_playing_sends_no_market(self, monkeypatch):
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        api = AsyncMock(return_value={"item": TRACK, "progress_ms": 0, "is_playing": True})
        monkeypatch.setattr(spotify, "_api", api)

        await _REAL_NOW_PLAYING()

        assert "params" not in api.await_args.kwargs


class TestOptionalScopes:
    def test_the_consent_screen_asks_for_more_than_is_required(self):
        """
        user-read-private is what makes GET /me report `product`, which is
        how the dashboard says whether the account has Premium.
        """
        assert "user-read-private" in spotify.requested_scopes()
        assert "user-read-private" not in spotify.SCOPES

    def test_an_optional_scope_is_never_reported_missing(self, monkeypatch):
        """
        Otherwise a token that predates the optional scope is shown as
        broken on the one panel that exists to be trusted.
        """
        monkeypatch.setattr(config, "_data", dict(CONNECTED))
        monkeypatch.setattr(spotify, "_granted_scopes", set(spotify.SCOPES.split()))
        assert spotify.missing_scopes() == []


class TestPickTrack:
    """Spotify's limit=1 answer to "blinding lights" was Starboy (2026-11-27)."""

    def t(self, name):
        return {"name": name, "uri": f"spotify:track:{name}"}

    def test_prefers_the_title_the_request_names(self):
        items = [self.t("Starboy"), self.t("Blinding Lights"), self.t("Save Your Tears")]
        assert spotify.pick_track("blinding lights", items)["name"] == "Blinding Lights"

    def test_ignores_remaster_and_feat_suffixes(self):
        items = [self.t("Other"), self.t("Starboy (feat. Daft Punk)")]
        assert spotify.pick_track("Starboy  daft punk", items)["name"].startswith("Starboy")

    def test_whole_words_only_and_longest_title_wins(self):
        items = [self.t("Hell"), self.t("Star"), self.t("Starboy")]
        assert spotify.pick_track("hello", items)["name"] == "Hell"  # first item, not a title match
        assert spotify.pick_track("starboy weeknd", [self.t("Star"), self.t("Starboy")])["name"] == "Starboy"
        assert spotify.pick_track("star", [self.t("Starboy"), self.t("Star")])["name"] == "Star"

    def test_falls_back_to_first_and_none(self):
        assert spotify.pick_track("xyz", [self.t("A"), self.t("B")])["name"] == "A"
        assert spotify.pick_track("xyz", []) is None

    def test_punctuation_and_short_titles(self):
        items = [self.t("Levitating"), self.t("Now"), self.t("Don't Start Now")]
        assert spotify.pick_track("dont start now dua lipa", items)["name"] == "Don't Start Now"
        # a short title that is a small part of the request never beats Spotify's first pick
        assert spotify.pick_track("dont start now dua lipa", [self.t("Levitating"), self.t("Now")])["name"] == "Levitating"

    def test_null_and_odd_entries(self):
        assert spotify.pick_track("x", [None, {"name": None}, self.t("x")])["name"] == "x"
        assert spotify.pick_track("x", [None]) is None
