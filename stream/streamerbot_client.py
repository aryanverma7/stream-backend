"""
Outbound WebSocket connection to Streamer.bot (running on the gaming PC),
per Section 18's final hybrid architecture: Streamer.bot handles multi-platform
chat connections, this backend owns all the bespoke game-specific logic and
just listens for relayed chat events over this connection.

Started life as a connect/reconnect skeleton; the pieces that make it
actually carry traffic are now here too:

  * A Subscribe request is sent as soon as the socket opens. This is not
    optional and it is the whole reason nothing worked before it existed -
    Streamer.bot's own documentation is explicit that "Events are not sent
    unless a subscription is requested." The socket connects, the admin
    dashboard reports Streamer.bot as Connected, and not one chat message
    ever arrives. `is_subscribed` is tracked separately from
    `is_connected` for exactly that reason, so the dashboard can tell the
    two apart instead of showing a reassuring green light over a silent
    connection.

  * Request RESPONSES are separated from EVENTS before the listener
    fan-out. A response carries `status` and the `id` we sent; an event
    carries an `event` object. Handing a response to listeners written to
    expect events is harmless but useless, and it would hide a failed
    subscription instead of logging it.

  * `send_chat_message()` gives feature modules a way to answer a viewer
    in chat, via the SendMessage request.

  * Streamer.bot's own challenge-response authentication is implemented,
    and is the expected way to run this. SendMessage is the one request
    Streamer.bot marks "Authentication Required", so chat replies need it;
    turning the server's Enforce option on additionally requires it before
    Subscribe, which is what keeps anything else on the network from
    reading chat through this port. The handshake is the same shape
    obs-websocket uses: the server's Hello carries a `salt` and a
    `challenge`, and the answer is
    base64(sha256(base64(sha256(password + salt)) + challenge)).

    Because of Enforce, the ordering here is load-bearing: Hello, then
    Authenticate, then Subscribe. Subscribing straight after connect - what
    this did before - is rejected outright on an enforcing server.
"""
import asyncio
import base64
import hashlib
import itertools
import json
import re
import time
from collections import deque

import aiohttp

from core.config import config
from core.logger import get_logger
from stream.widget_hub import widget_hub

log = get_logger("StreamerBot")

# Backoff pattern, same shape as the one already proven out in the Rank/RR
# tracker widget's own OBS WebSocket reconnect logic - consistent handling
# of "primary connection that should self-heal" across this whole project.
RETRY_DELAYS = [1, 5, 10, 20, 30]  # seconds
# aiohttp pings this often and drops the socket when no pong comes back. The gaming PC being switched
# off or sleeping never closes the connection cleanly, so without it the backend held a dead socket
# forever and chat stayed blank until something was restarted.
HEARTBEAT_SECONDS = 20

# What to ask Streamer.bot to send us. Overridable via config.json's
# "streamerbot_subscribe_events" using Streamer.bot's own category/name
# spelling, so a new feature that needs Cheer or Follow events is a config
# edit rather than a code change. The two defaults here are the chat
# events the roulette runs on: Twitch spells its chat event "ChatMessage",
# YouTube spells its own "Message".
DEFAULT_SUBSCRIPTIONS = {
    "Twitch": ["ChatMessage"],
    "YouTube": ["Message"],
    "Kick": ["ChatMessage"],
}

def subscriptions(configured) -> dict:
    """
    The chat events plus whatever Settings adds. Never replaces them: a value saved before
    Kick was added listed only Twitch and YouTube, and Kick chat then never arrived.
    """
    out = {k: list(v) for k, v in DEFAULT_SUBSCRIPTIONS.items()}
    if isinstance(configured, dict):
        for source, names in configured.items():
            if isinstance(names, str):
                names = [names]
            elif not isinstance(names, list):
                log.warning(f"streamerbot_subscribe_events: {source!r} needs a list of event names; ignored")
                continue
            out[str(source)] = list(dict.fromkeys(out.get(str(source), []) + [str(n) for n in names]))
    return out


# Event type names that mean "somebody said something in chat", across the
# platforms above.
CHAT_EVENT_TYPES = {"ChatMessage", "Message"}

_request_ids = itertools.count(1)

# How long a message this backend sent stays recognizable when it comes
# back as a chat event. Only needs to outlast the round trip out to
# Streamer.bot, into Twitch, and back down the subscription.
BADGE_ECHO_SECONDS = 10  # a bot reply's echo comes back within a few seconds
SENT_MESSAGE_TTL_SECONDS = 30

# How long one chat message may be, per platform. YouTube's 200 is the
# one that bites: it is less than half Twitch's, and a message over it is
# dropped silently - no error, no reply, nothing in any log here. The
# !help text is 269 characters, which is why it worked on Twitch and
# vanished on YouTube while shorter replies from the same code path
# arrived fine.
PLATFORM_MESSAGE_LIMITS = {"twitch": 500, "youtube": 200, "kick": 500}
# Used for a platform not listed above. The lower number, deliberately -
# a reply split into two is a cosmetic problem, a reply silently dropped
# is the bug this exists to stop.
DEFAULT_MESSAGE_LIMIT = 200
# A reply longer than this many parts is truncated rather than sent. Chat
# is not a document, and a bug that generates a long string should not
# turn into the bot flooding the channel.
MAX_MESSAGE_PARTS = 3


def _authentication_hash(password: str, salt: str, challenge: str) -> str:
    """
    Streamer.bot's challenge-response answer, computed exactly as its
    documentation specifies: the password is salted and hashed first, and
    that intermediate result - as its base64 text, not as raw bytes - is
    then hashed again against the per-connection challenge.

    The two-step shape is the point: the salted half is stable per password
    and could in principle be stored, while the challenge changes every
    connection, so a captured answer cannot be replayed onto a later one.
    """
    salted = base64.b64encode(
        hashlib.sha256((password + salt).encode("utf-8")).digest()
    ).decode("utf-8")
    return base64.b64encode(
        hashlib.sha256((salted + challenge).encode("utf-8")).digest()
    ).decode("utf-8")


def _next_request_id(prefix: str) -> str:
    return f"{prefix}-{next(_request_ids)}"


def _first_string(source: dict, *keys: str) -> str:
    """First non-empty string among `keys`, or "" - used to read the same
    logical field out of payload shapes that spell it differently."""
    for key in keys:
        value = source.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


def message_limit(platform: str) -> int:
    return PLATFORM_MESSAGE_LIMITS.get((platform or "").lower(), DEFAULT_MESSAGE_LIMIT)


def split_message(text: str, limit: int) -> "list[str]":
    """
    Splits a reply into messages the platform will actually accept.

    Breaks on spaces so words stay whole, and hard-splits a single word
    longer than the limit rather than dropping it - a URL, or a weapon
    list with no spaces in it, still has to go somewhere.

    Truncated past MAX_MESSAGE_PARTS with an ellipsis: chat is not a
    document, and a bug that produces a very long string should not
    become the bot flooding the channel.
    """
    if limit <= 0 or len(text) <= limit:
        return [text]

    parts: list[str] = []
    remaining = text.strip()
    while remaining and len(parts) < MAX_MESSAGE_PARTS:
        if parts and remaining.startswith("!"):
            # A continuation is posted by the moderator bot as its own message, and chat text
            # (a dare, a name) can put "!addpoints ..." right there; Cloudbot would run it.
            remaining = "… " + remaining
        if len(remaining) <= limit:
            parts.append(remaining)
            remaining = ""
            break
        cut = remaining.rfind(" ", 2, limit + 1)  # from 2: never cut right after the "… " marker
        if cut <= 0:
            cut = limit  # one word longer than a whole message
        parts.append(remaining[:cut].rstrip())
        remaining = remaining[cut:].lstrip()

    if remaining:
        # Room for the marker has to come out of the last part, or the
        # part that carries it is itself over the limit.
        last = parts[-1]
        if len(last) + 1 > limit:
            last = last[: limit - 1].rstrip()
        parts[-1] = last + "\u2026"
    return parts


def parse_chat_message(event: dict) -> "dict | None":
    """
    Normalizes a Streamer.bot chat event into
    {"platform", "username", "display_name", "text", "emotes", "user_id"},
    or None if this isn't a chat event at all. `user_id` (the platform's
    stable id, e.g. a YouTube channel id) is None when the payload has none.

    Deliberately accepts more than one payload shape. Current Streamer.bot
    builds put the chatter in `data.user` (`login`/`name`) and the text in
    `data.text`; this backend was originally written against an older
    shape with `data.message.username` and `data.message.message`, and
    YouTube's Message event has no published schema at all. Rather than
    bet the whole roulette on which build is installed on the gaming PC,
    read whichever of them is actually present. A wrong guess here does
    not fail loudly - it just means no command ever fires, which is
    indistinguishable from "nobody used the command."
    """
    envelope = event.get("event")
    if not isinstance(envelope, dict) or envelope.get("type") not in CHAT_EVENT_TYPES:
        return None

    data = event.get("data", {})
    if not isinstance(data, dict):
        return None

    user = data.get("user") if isinstance(data.get("user"), dict) else {}
    legacy = data.get("message") if isinstance(data.get("message"), dict) else {}
    sender = data.get("sender") if isinstance(data.get("sender"), dict) else {}  # Kick's own webhook shape

    username = _first_string(user, "login", "name", "displayName") or _first_string(
        legacy, "username", "displayName"
    ) or _first_string(sender, "username")
    display_name = (
        _first_string(user, "name", "displayName")
        or _first_string(legacy, "displayName", "username")
        or username
    )

    text = _first_string(data, "text")
    if not text and isinstance(data.get("message"), str):
        text = data["message"]
    if not text:
        text = _first_string(legacy, "message", "text") or _first_string(data, "content")

    # The platform lives on the envelope (`event.source`) in every current
    # build. The nested lookup is the older shape this module first read.
    platform = envelope.get("source") or (
        data.get("source", {}).get("platform") if isinstance(data.get("source"), dict) else None
    )

    user_id = next((v for v in (user.get("id"), legacy.get("userId"), legacy.get("userID"), data.get("userId"),
                                sender.get("id"), sender.get("user_id"))
                    if isinstance(v, (str, int)) and not isinstance(v, bool) and str(v)), None)

    platform = str(platform).lower() if platform else "unknown"
    emotes = _parse_emotes(data, platform)
    if platform == "kick":
        if not username or not text:
            return None  # a shape we do not know
        text, tagged = _kick_emote_tags(text)
        emotes = tagged or emotes

    return {
        "platform": platform,
        "username": username,
        "display_name": display_name,
        "text": text,
        "emotes": emotes,
        "user_id": str(user_id) if user_id is not None else None,
    }


_KICK_EMOTE_RE = re.compile(r"\[emote:(\d+):([^\]\s]+)\]")


def _kick_emote_tags(text: str) -> "tuple[str, list]":
    """
    Kick writes emotes into the text as [emote:<id>:<name>]. Returns the text
    with each tag replaced by its name, and the emotes. Offsets count UTF-16
    units with an inclusive end, because the overlays slice JavaScript strings.
    """
    out, length, pos, emotes = [], 0, 0, []

    def add(piece: str) -> None:
        nonlocal length
        out.append(piece)
        length += len(piece.encode("utf-16-le", "surrogatepass")) // 2

    for m in _KICK_EMOTE_RE.finditer(text):
        add(text[pos:m.start()])
        start = length
        add(m[2])
        emotes.append({"name": m[2], "url": f"https://files.kick.com/emotes/{m[1]}/fullsize",
                       "start": start, "end": length - 1})
        pos = m.end()
    add(text[pos:])
    return "".join(out), emotes


def _parse_emotes(data: dict, platform: str = "") -> list:
    """
    Whatever emote data the payload happens to carry, as a list of
    {name, url, start, end}.

    Deliberately shape-tolerant, for exactly the reason parse_chat_message
    above is: the emote array is one of the least stable parts of the
    payload across Streamer.bot builds and across the two platforms, and
    reading it wrongly must degrade to "no emotes" rather than to an
    exception on every chat message.

    An entry with no usable image URL is dropped rather than guessed at.
    Twitch emote ids can be turned into a CDN URL by formula and YouTube's
    cannot, so inventing one would work on half the audience and produce
    broken images on the other half - and a broken image in an overlay is
    worse than a word.
    """
    raw = data.get("emotes")
    if platform == "kick" and not raw:
        raw = data.get("parts")  # Streamer.bot's Kick event: emote parts carry text + imageUrl
    if not isinstance(raw, list):
        return []

    emotes = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        url = _first_string(item, "imageUrl", "url", "image")
        name = _first_string(item, "name", "text", "code")
        if not url and platform != "kick":
            # Twitch ships an id and no URL on some builds; the CDN path
            # is documented and stable, so this one is a formula rather
            # than a guess.
            emote_id = _first_string(item, "id", "emoteId")
            if emote_id and str(item.get("type", "")).lower() in ("twitch", ""):
                url = f"https://static-cdn.jtvnw.net/emoticons/v2/{emote_id}/default/dark/1.0"
        if not url or not name:
            continue
        emotes.append({
            "name": name,
            "url": url,
            "start": item.get("startIndex"),
            "end": item.get("endIndex"),
        })
    return emotes


class StreamerBotClient:
    def __init__(self):
        self._session: aiohttp.ClientSession | None = None
        self._ws: aiohttp.ClientWebSocketResponse | None = None
        self._attempt = 0
        self._listeners: list = []  # callables invoked with each parsed event dict
        self._running = False
        self._subscribed = False
        # Text of every message this backend has sent recently, so its own
        # replies can be recognized when Streamer.bot relays them straight
        # back as chat events. See _is_our_own_message().
        self._recently_sent: deque = deque()
        self._unbadged: deque = deque(maxlen=50)  # sent messages whose echo has not been badged yet
        # Strong references to in-flight listener tasks. asyncio only keeps
        # a weak one, so a task nobody holds can be collected mid-await.
        self._listener_tasks: set = set()
        # Tri-state on purpose. None means the server never asked us to
        # authenticate (its Authentication toggle is off), which is a
        # different situation from an attempt that failed - and only the
        # failure is worth warning about.
        self._authenticated: "bool | None" = None

    def _dispatch(self, payload: dict) -> None:
        """
        Hands an event to every listener WITHOUT waiting for them.

        This used to await each listener in turn, right here in the socket
        read loop, and that deadlocked the moment a listener needed to
        read the socket to finish. The cloudbot points backend does
        exactly that: charging a viewer posts `!removepoints` in chat and
        waits for Cloudbot to answer, and Cloudbot's answer arrives as the
        next chat event - on this loop, which was blocked awaiting the
        handler that was waiting for it. Every spend failed after burning
        the full reply timeout, while chat plainly showed Cloudbot had
        confirmed it on time.

        One task per listener, not one per event: a listener that blocks
        for seconds must not delay the widget relay's view of the same
        message, and each listener still sees events in arrival order
        because their tasks are created in that order.
        """
        for callback in self._listeners:
            task = asyncio.create_task(self._run_listener(callback, payload))
            self._listener_tasks.add(task)
            task.add_done_callback(self._listener_tasks.discard)

    async def _run_listener(self, callback, payload: dict) -> None:
        """
        Runs one listener, swallowing whatever it raises.

        Previously an exception here escaped into the read loop and tore
        down the connection - so one bad chat payload took chat, the
        roulette and the widget relay down together, and the reconnect
        that followed looked like a network problem.
        """
        try:
            await callback(payload)
        except Exception:
            name = getattr(callback, "__name__", repr(callback))
            log.exception(f"Chat listener {name} failed on an event")

    def on_event(self, callback):
        """
        Register a callback for incoming Streamer.bot events. Later tasks
        (Roulette, Spotify, YouTube !clip relay) call this to subscribe
        without needing to touch this module's connection logic at all.
        """
        self._listeners.append(callback)

    @property
    def is_connected(self) -> bool:
        """Used by the admin dashboard's status panel (Task #4)."""
        return self._ws is not None

    @property
    def is_subscribed(self) -> bool:
        """
        Whether Streamer.bot has acknowledged our Subscribe request. Kept
        separate from `is_connected` on purpose: an open socket with no
        accepted subscription delivers nothing at all, which looks exactly
        like a quiet chat. The dashboard shows both so that state is
        visible rather than guessed at.
        """
        return self._subscribed

    @property
    def is_authenticated(self) -> "bool | None":
        """
        None when the server's Authentication toggle is off and it never
        issued a challenge; True/False once one was answered. False is the
        interesting case: chat replies will be rejected, because
        SendMessage is the request Streamer.bot marks as requiring
        authentication.
        """
        return self._authenticated

    async def start(self):
        self._running = True
        self._session = aiohttp.ClientSession()
        asyncio.create_task(self._connection_loop())

    async def stop(self):
        self._running = False
        if self._ws is not None:
            await self._ws.close()
        if self._session is not None:
            await self._session.close()

    async def _connection_loop(self):
        while self._running:
            try:
                await self._connect_and_listen()
                self._attempt = 0  # clean disconnect, reset backoff
            except Exception as e:
                log.warning(f"Connection lost/failed: {e}")

            if not self._running:
                break

            delay = RETRY_DELAYS[min(self._attempt, len(RETRY_DELAYS) - 1)]
            self._attempt += 1
            log.info(f"Reconnecting to Streamer.bot in {delay}s (attempt {self._attempt})")
            await asyncio.sleep(delay)

    async def do_action(self, name: str, args: dict) -> bool:
        """Runs a Streamer.bot action by name; `args` become its %variables%. False when not connected."""
        ws = self._ws
        if ws is None:
            return False
        await ws.send_json({"request": "DoAction", "id": _next_request_id("action"),
                            "action": {"name": name}, "args": args})
        return True

    async def send_chat_message(self, message: str, platform: str = "twitch") -> bool:
        """
        Sends a chat message back out through Streamer.bot. Returns whether
        the request was handed to the socket at all - not whether chat
        actually accepted it, which only arrives later as a response and is
        logged by _handle_response().

        Returns False rather than raising when there's no connection: a
        viewer not getting an answer in chat is a worse outcome than a
        crash only in the sense that it's quieter, and every caller here is
        a chat-command handler that has already done the real work.
        """
        ws = self._ws
        if ws is None:
            log.warning(f"Not connected to Streamer.bot - dropping chat message: {message!r}")
            return False

        # Whether to speak as Streamer.bot's configured BOT account or as
        # the broadcaster's own. This is a per-setup fact, not a constant:
        # `bot: true` requires a second account to be connected in
        # Streamer.bot, and if none is, the request is accepted and
        # nothing is ever posted - which from here is indistinguishable
        # from a working reply nobody happened to read. Overridable so
        # that is a config edit rather than a deploy.
        as_bot = config.get("streamerbot_send_as_bot", True)

        parts = split_message(message, message_limit(platform))
        if len(parts) > 1:
            log.info(
                f"Reply is {len(message)} characters and {platform} allows "
                f"{message_limit(platform)} - sending it as {len(parts)} messages"
            )

        for part in parts:
            await ws.send_json({
                "request": "SendMessage",
                "id": _next_request_id("send"),
                "platform": platform,
                "bot": as_bot,
                "internal": False,
                "message": part,
            })
            # Logged on the way out, not just on failure. Before this, a
            # successful send produced no log line anywhere, so "the bot
            # replied and chat didn't show it" and "the bot never tried"
            # looked identical in the log - which is exactly the question
            # being asked whenever a chat reply goes missing.
            log.info(f"Sent chat message to {platform} (bot={as_bot}): {part!r}")
            # Each part separately, since the echo guard matches whole
            # messages and each part comes back as its own chat event.
            self._recently_sent.append((time.monotonic(), part))
            self._unbadged.append((time.monotonic(), part))
        return True

    def _is_our_own_message(self, text: str) -> bool:
        """
        Whether this exact text is something this backend just said.

        Chat replies come straight back down the subscription as ordinary
        chat events, and a reply that happens to be command-shaped is then
        obeyed. The !help reply opens with "!roulette", so answering !help
        parsed as a !roulette trigger and charged the asker for a session
        they never asked for - a feedback loop that only stayed harmless
        because the account it fired on was too poor to afford it.

        Matched on the exact text rather than on the sender, because with
        streamerbot_send_as_bot off the sender IS the broadcaster, and the
        streamer typing a real command in their own chat has to keep
        working. No reply this backend sends is a plausible thing for a
        viewer to type verbatim inside the TTL.
        """
        now = time.monotonic()
        while self._recently_sent and now - self._recently_sent[0][0] > SENT_MESSAGE_TTL_SECONDS:
            self._recently_sent.popleft()
        return any(sent == text for _, sent in self._recently_sent)

    def _take_own_message(self, text: str) -> bool:
        """Whether this is the first echo of a message we sent; that send is then used up for the
        badge (the echo guard keeps its own list, so a second echo is still dropped)."""
        now = time.monotonic()
        while self._unbadged and now - self._unbadged[0][0] > BADGE_ECHO_SECONDS:
            self._unbadged.popleft()  # its echo never came; a later copy is a viewer's
        for i, (_, sent) in enumerate(self._unbadged):
            if sent == text:
                del self._unbadged[i]
                return True
        return False

    async def _handle_hello(self, ws, payload: dict) -> None:
        """
        Streamer.bot opens every connection with a Hello. When its
        Authentication toggle is on, that Hello carries the salt and
        challenge for this connection, and Subscribe must wait until the
        Authenticate request has been answered - with the Enforce option
        on, an unauthenticated Subscribe is rejected outright.
        """
        auth = payload.get("authentication")
        if not isinstance(auth, dict):
            self._authenticated = None
            await self._subscribe(ws)
            return

        password = config.get("streamerbot_ws_password", "")
        if not password:
            self._authenticated = False
            log.error(
                "Streamer.bot asked us to authenticate but streamerbot_ws_password is empty in "
                "config.json. Chat replies will be rejected, and if the server's Enforce option "
                "is on, no events will arrive either."
            )
            # Subscribing anyway: with Enforce off this still gets us chat,
            # which is most of the value. If it's on, the rejection is
            # logged by _handle_response and both problems are visible.
            await self._subscribe(ws)
            return

        answer = _authentication_hash(password, auth.get("salt", ""), auth.get("challenge", ""))
        log.info("Answering Streamer.bot's authentication challenge")
        await ws.send_json({
            "request": "Authenticate",
            "id": _next_request_id("authenticate"),
            "authentication": answer,
        })

    async def _subscribe(self, ws) -> None:
        events = subscriptions(config.get("streamerbot_subscribe_events"))
        request_id = _next_request_id("subscribe")
        log.info(f"Subscribing to Streamer.bot events: {events}")
        await ws.send_json({"request": "Subscribe", "id": request_id, "events": events})

    async def _handle_response(self, ws, payload: dict) -> None:
        """
        Handles a request response (as opposed to an event). Two of them
        change behaviour - Authenticate gates Subscribe, and Subscribe
        gates every event - and everything else is logged so a rejected
        SendMessage is visible instead of silent.
        """
        status = payload.get("status")
        request_id = str(payload.get("id", ""))

        if request_id.startswith("authenticate"):
            if status == "ok":
                self._authenticated = True
                log.info("Authenticated with Streamer.bot")
            else:
                self._authenticated = False
                log.error(
                    f"Streamer.bot REJECTED authentication ({payload}). Check that "
                    f"streamerbot_ws_password matches the WebSocket server's password."
                )
            # Subscribe either way: a wrong password with the server's
            # Enforce option off still leaves chat readable, and the
            # subscription's own response says whether that held.
            await self._subscribe(ws)
            return

        if request_id.startswith("subscribe"):
            if status == "ok":
                self._subscribed = True
                log.info(f"Streamer.bot accepted the event subscription: {payload.get('events', {})}")
            else:
                self._subscribed = False
                log.error(
                    f"Streamer.bot REJECTED the event subscription ({payload}). No chat events will "
                    f"arrive, so no chat command can fire - check the WebSocket server's settings."
                )
            return

        if status != "ok":
            log.warning(f"Streamer.bot rejected request {request_id or '<no id>'}: {payload}")
        else:
            # Accepted responses are logged too, which for SendMessage is
            # the difference between three outcomes that were previously
            # one: Streamer.bot took the message and something downstream
            # dropped it; Streamer.bot refused it; or Streamer.bot never
            # answered at all, which is what an unrecognized request shape
            # looks like. Without this line all three read as silence.
            log.info(f"Streamer.bot accepted request {request_id or '<no id>'}: {payload}")

    async def _connect_and_listen(self):
        url = config.get("streamerbot_ws_url", "ws://localhost:8080/")
        log.info(f"Connecting to Streamer.bot at {url}")
        async with self._session.ws_connect(url, heartbeat=HEARTBEAT_SECONDS) as ws:
            self._ws = ws
            log.info("Connected to Streamer.bot")

            # No Subscribe here. Streamer.bot sends nothing until asked, but
            # the asking has to wait for its Hello: an enforcing server
            # rejects a Subscribe that arrives before Authenticate. The
            # whole handshake runs per connection rather than once at
            # startup, because both the session and the subscription belong
            # to the socket - a reconnect after the gaming PC sleeps has to
            # do it all again.

            async for msg in ws:
                if msg.type == aiohttp.WSMsgType.TEXT:
                    try:
                        payload = json.loads(msg.data)
                    except json.JSONDecodeError:
                        log.warning(f"Non-JSON message from Streamer.bot: {msg.data}")
                        continue

                    if payload.get("request") == "Hello":
                        await self._handle_hello(ws, payload)
                        continue

                    if "event" not in payload and "status" in payload:
                        await self._handle_response(ws, payload)
                        continue

                    # Dropped here rather than in each listener, so the
                    # guard cannot be present in one consumer and missing
                    # from the next one somebody adds.
                    chat = parse_chat_message(payload)
                    if chat is not None and self._is_our_own_message(chat["text"]):
                        # Kept away from the command listeners, but still shown on the chat
                        # overlay, marked as the bot's, so viewers can see who answered them.
                        log.info(f"Ignoring our own chat message echoed back: {chat['text']!r}")
                        # Only the first echo of each sent message counts as the bot's (it arrives
                        # within a second or two, before anyone could copy it), and never the
                        # !addpoints/!removepoints it sends Cloudbot. Run like a listener, so a
                        # stalled widget never holds up this read loop.
                        if self._take_own_message(chat["text"]) and not chat["text"].startswith("!"):
                            task = asyncio.create_task(self._run_listener(
                                lambda p: forward_chat_to_widgets(p, bot=True), payload))
                            self._listener_tasks.add(task)
                            task.add_done_callback(self._listener_tasks.discard)
                        continue

                    self._dispatch(payload)
                elif msg.type == aiohttp.WSMsgType.ERROR:
                    log.warning(f"Streamer.bot WS error: {ws.exception()}")
                    break

        self._ws = None
        self._subscribed = False
        self._authenticated = None


# Single shared instance - feature tasks import this and call .on_event(...)
streamerbot = StreamerBotClient()


async def forward_chat_to_widgets(event: dict, bot: bool = False):
    """
    Real chat relay for the public site's merged chat display (spec
    Section 7). Filters to chat events only, forwards a clean
    platform-tagged shape to any widget connected with tag="chat" -
    which is exactly what the site's chat component will use.

    Reads the event through parse_chat_message() rather than picking
    fields out itself, so this and the roulette's command handler can
    never end up disagreeing about where the username lives.
    """
    chat = parse_chat_message(event)
    if chat is None:
        return

    # Off by default. Turned on for one message, this is the only way to
    # learn what a given Streamer.bot build actually sends - which is how
    # the three accepted payload shapes above were each discovered, one
    # production surprise at a time.
    if config.get("streamerbot_log_raw_chat", False):
        log.info(f"RAW CHAT EVENT: {json.dumps(event)[:2000]}")

    await widget_hub.broadcast(
        {
            "type": "chat_message",
            "platform": chat["platform"],
            "username": chat["username"],
            # The cased name, which is the one worth putting on screen -
            # "DualBladeX" rather than the "dualbladex" login that
            # everything else here keys on. parse_chat_message already
            # falls back to the login when a platform sends no display
            # name, so this is never empty when username isn't.
            "display_name": chat["display_name"],
            "message": chat["text"],
            # Empty on any build that does not send them, which the
            # overlay renders as plain text - the same message, minus the
            # pictures.
            "emotes": chat["emotes"],
            # The platform's stable id (a YouTube channel id): the overlay matches bots by it on
            # YouTube, where anyone can call their channel "Streamlabs".
            "user_id": chat["user_id"],
            # True for a reply this backend sent (the echo guard above): the overlay badges it.
            "bot": bot,
        },
        tag="chat",
    )
