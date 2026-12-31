"""
Entry point for the Mac Mini backend.

Per Task #3's design: a SINGLE asyncio process running everything
concurrently (HTTP server, widget WebSocket server, Streamer.bot client
connection). No microservices, no separate processes to coordinate -
matches the actual scale of this project (one streamer, a modest audience),
and keeps operations simple: one thing to keep alive, one log stream, one
thing to restart if something goes wrong.

This file is deliberately thin - it wires the pieces together and starts
them. The actual logic for each piece lives in its own module.
"""
import asyncio
import signal

from editor import backup
from stream import break_timer
from stream import stream_title
from stream import stream_stats
from stream import pc_stats
from stream import credit_ocr
from editor import deletions
from editor import editor_quota
from stream import discord_live
from core import config_schema
from core import health_checks
from editor import notifier
from editor import references
from editor import notify_outbox
from stream import points_cloudbot
from stream import greeter
from editor import reconcile
from editor import reminders
from editor import share_links
from stream import bets
from stream import dares
from stream import minigames_api
from stream import roulette
from core import scheduler
from reel_review import post_instagram, post_stats, post_youtube, posting
from stream import spotify
from stream import valorant_rank
from core.config import config
from core.logger import get_logger
from stream.roulette import handle_chat_command as handle_roulette_command
from core.server import run_server
from stream.streamerbot_client import forward_chat_to_widgets, parse_chat_message, streamerbot
from stream.streamlabs_socket import start_tips_listener, stop_tips_listener

log = get_logger("Main")


async def _forward_chat_to_cloudbot_points(event: dict):
    """
    Hands parsed chat to the Cloudbot points backend, which is waiting on
    replies to the !points/!addpoints/!removepoints it sends. Reads the
    event through parse_chat_message() for the same reason every other
    listener does - so no two of them can disagree about the payload shape.
    """
    chat = parse_chat_message(event)
    if chat is not None:
        await points_cloudbot.handle_chat_event(chat)


async def shutdown(runner) -> None:
    """Stops everything main() started, in reverse order, then the HTTP server."""
    await discord_live.stop_poller()
    await pc_stats.stop()
    await stream_stats.stop()
    await stream_title.stop()
    await break_timer.stop_broadcaster()
    await spotify.stop_now_playing_poller()
    await stop_tips_listener()
    await scheduler.stop()
    await health_checks.stop()
    await streamerbot.stop()
    await runner.cleanup()


async def main():
    log.info("Mac Mini backend starting up")
    for p in config_schema.config_problems(config.all()):
        log.warning(f"Setting {p['key']} has a value the backend cannot use: {p['message']}")

    # Widget-facing HTTP + WebSocket server
    runner = await run_server(
        host=config.get("http_host", "0.0.0.0"),
        port=config.get("http_port", 8765),
    )

    # Periodic check that the public hostname still reaches this process.
    # Started after the server is listening, since the very first probe
    # goes out to Cloudflare and comes straight back into the route above.
    await health_checks.start()

    # The editor app's timed work: two-step deletes, the nightly DB backup
    # and upload reconciliation. No boot grace here - run_due gives every
    # pending delete a fresh hour on its first run, which only happens once
    # the scheduler trusts the clock (a boot-time grace could be computed
    # from 2001). Reconcile runs on that same first sane tick, then only
    # while an upload is in flight, at most every 10 minutes.
    # The gate resets itself once internet time confirms the local clock;
    # the clamp has to follow it exactly as it follows the reset-clock route.
    scheduler.on_auto_reset(deletions.clamp_after_clock_reset)
    scheduler.register("deletions", deletions.run_due)
    scheduler.register("refs", references.run_due)
    scheduler.register("backup", backup.run_if_due)
    scheduler.register("reconcile", reconcile.run_if_due)
    # Share links expire on the scheduler's clock; while that clock cannot be trusted no expiry can be,
    # so every live link is revoked the moment the gate shuts (early is the safe side).
    scheduler.on_paused(share_links.revoke_all_live)
    scheduler.register("share_links", share_links.run)

    # Discord DMs for the editor app. Events become outbox rows, reminders
    # add theirs, and only then does deliver_due send, so a DM written this
    # tick goes out this tick. A row left 'sending' by a power cut goes
    # back to 'pending' first: one possible duplicate beats a lost DM.
    # The previous process's last tick is read BEFORE start(), because the
    # first tick overwrites it - that gap is what "back online" reports.
    notify_outbox.reset_stuck_sending()
    notifier.set_boot_last_seen(scheduler.last_seen())
    scheduler.register("notifier", notifier.run)
    scheduler.register("reminders", reminders.run)
    scheduler.register("quota", editor_quota.run)
    reel_steps = {"youtube": post_youtube.step, "instagram": post_instagram.step}
    posting.set_step(lambda platform, job, ask: reel_steps[platform](job, ask))
    scheduler.register("reel_stats", post_stats.run)
    scheduler.register("reel_posting", posting.run)  # before dm_outbox, so its DMs go out this tick
    scheduler.register("dm_outbox",notify_outbox.deliver_due)
    scheduler.register("back_online", notifier.back_online_once)
    await scheduler.start()

    # Outbound connection to Streamer.bot (Section 18's hybrid architecture)
    streamerbot.on_event(forward_chat_to_widgets)
    streamerbot.on_event(handle_roulette_command)

    # Cloudbot answers in chat, so the points ledger that talks to it has
    # to read chat too. Without this listener every spend times out
    # waiting for a confirmation nothing is reading.
    streamerbot.on_event(_forward_chat_to_cloudbot_points)

    # Song requests. Its own listener rather than another branch inside
    # the roulette's dispatcher: they are unrelated features that happen
    # to read the same stream, and one of them being switched off in
    # config should not mean walking past the other's code to find out.
    streamerbot.on_event(spotify.handle_chat_command)

    # !rank, reading the same unofficial API the rank overlay does - for
    # anyone watching on a phone, or with the overlay cropped out.
    streamerbot.on_event(valorant_rank.handle_chat_command)

    # Bets and dares - viewer mini games for Deadlock, GTA 6 or anything
    # else, on the same points as the roulette.
    streamerbot.on_event(bets.handle_chat_command)
    streamerbot.on_event(dares.handle_chat_command)

    # Greets a first-time chatter once with the Discord link. Reacts to
    # every message rather than a command, which is why it is last: a
    # listener that runs on all chat should not sit in front of the ones
    # that only run on a few.
    streamerbot.on_event(greeter.handle_chat_command)

    # "We are live" from Streamer.bot, when its build emits such an event.
    # Registered ALONGSIDE the Twitch poll below rather than instead of it,
    # the same way the two buy-phase signals are: this one is instant and is
    # the only route that could ever cover YouTube, the poll needs nothing
    # but the app token and keeps working while Streamer.bot is down. Both
    # firing is the expected case - discord_live's dedupe collapses them.
    #
    # Needs the event in streamerbot_subscribe_events too; subscribing to
    # nothing is how you get a listener that never runs.
    streamerbot.on_event(discord_live.handle_streamerbot_event)

    # The gaming PC's /api/ocr/reset is the only real "a new round has
    # begun" signal here, and the forced-buy badge needs it as much as the
    # OCR reading window does - without it the badge only knows how much
    # time has passed, which is a guess about rounds, not a reading of one.
    credit_ocr.on_new_buy_phase(roulette.on_new_buy_phase)
    await streamerbot.start()

    # Overlay catch-up for bets and dares, and refunds for any a restart
    # interrupted (those wait for the Streamer.bot connection just started).
    await minigames_api.start()

    # Streamlabs tips -> points (Task #6) - genuinely optional at startup:
    # a fresh install has no streamlabs_access_token yet (that only exists
    # once the streamer completes the OAuth flow from the admin dashboard),
    # and the rest of the backend - the site, the admin dashboard, chat -
    # must keep working regardless of whether this specific integration is
    # connected yet.
    # Off by default, full stop. Granting here means posting !addpoints
    # into chat, and Cloudbot already pays out on donations natively - so
    # a donor would be granted twice, and every tip would leave a visible
    # bot line in chat as well.
    #
    # Turn it on with streamlabs_tips_listener_enabled only after turning
    # Cloudbot's own donation payout off. One of the two has to do it, and
    # never both.
    if not config.get("streamlabs_tips_listener_enabled", False):
        log.info("Streamlabs tips listener is disabled - donations are expected to pay out elsewhere")
    elif config.get("streamlabs_access_token", ""):
        try:
            await start_tips_listener()
        except Exception:
            log.exception("Could not connect to Streamlabs Socket API - tips won't grant points until this is fixed")
    else:
        log.info("No streamlabs_access_token configured yet - skipping tips listener (connect via /auth/streamlabs/login)")

    # Feeds the now-playing overlay. Started unconditionally: it does
    # nothing at all while no overlay is connected, and starting it only
    # when Spotify happens to be configured would leave it dead until a
    # restart if the streamer connects Spotify mid-session.
    await spotify.start_now_playing_poller()

    # Keeps a reloaded break overlay in sync - it cannot ask, so it is
    # re-told every few seconds.
    await break_timer.start_broadcaster()

    # The stream title for the starting-soon overlay; idle while none is connected.
    await stream_title.start()

    # Viewer counts and the follower goal; idle while no stats overlay is connected.
    await stream_stats.start()

    # The iPad desk panel's PC stats; idle while no desk panel is connected.
    await pc_stats.start()

    # Announces the stream in Discord, once. Does nothing at all while
    # discord_live_enabled is off or no webhook is set, and logs which.
    await discord_live.start_poller()

    log.info("Backend is up. Waiting for events / connections.")

    # Keep the process alive until interrupted (Ctrl+C locally, or a real
    # stop signal when running under launchd).
    stop_event = asyncio.Event()

    def _handle_stop(*_):
        log.info("Shutdown signal received")
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _handle_stop)

    await stop_event.wait()

    log.info("Shutting down")
    await shutdown(runner)


if __name__ == "__main__":
    asyncio.run(main())
