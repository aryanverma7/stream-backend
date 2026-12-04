"""
Widget hub - the local WebSocket server that "smart" widgets (Roulette, the
Forced Buy badge, Spotify now-playing) connect to as clients, per Task #3's
design (Section 3 / 18: distinguishing self-contained widgets like the
Rank/RR tracker from backend-fed ones).

This is SKELETON ONLY, per Task #3's explicit scope boundary: it can accept
connections, tag them, and broadcast/send arbitrary JSON messages. The actual
FEATURE messages (RouletteAPI.trigger(), badgeShow(), Spotify now-playing
updates, etc.) get built in their own later tasks and just call into
broadcast()/send_to() - nothing about those payloads is decided here.
"""
import asyncio
from collections import Counter

from aiohttp import web, WSMsgType
from core.logger import get_logger

SEND_TIMEOUT_SECONDS = 5

# /ws/widgets is open to the internet and every socket costs a file descriptor, so both are capped.
MAX_WIDGET_SOCKETS = 128
# One OBS holds ~15 overlays (two themes), all from the home IP, plus the desk panel and reconnect overlap.
MAX_SOCKETS_PER_CLIENT = 48
# Every tag something broadcasts to or counts. A new widget's tag must be added here or it gets a 503.
KNOWN_TAGS = frozenset({"roulette", "badge", "spotify", "chat", "break", "title", "stats", "pcstats", "bets", "dares",
                        "claude"})

# Close tasks in flight: the loop holds only a weak reference, so an unreferenced task can vanish mid-close.
_closing: set = set()

log = get_logger("WidgetHub")

_LOOPBACK = frozenset({"127.0.0.1", "::1"})


def client_address(request: web.Request) -> str:
    """The caller's address. CF-Connecting-IP is believed only from loopback (cloudflared on this
    machine); a direct LAN connection could put anything in it."""
    remote = request.remote or ""
    if remote in _LOOPBACK:
        return request.headers.get("CF-Connecting-IP") or remote
    return remote


class WidgetHub:
    def __init__(self):
        # client_id -> (WebSocketResponse, tag)
        # "tag" lets later tasks target a broadcast at e.g. only "roulette"
        # clients without needing to know individual connection IDs.
        self._clients: dict[str, tuple[web.WebSocketResponse, str]] = {}
        self._next_id = 0
        # Open sockets per address. Counted apart from _clients, which drops a stalled client before it closes.
        self._sockets: Counter = Counter()

    async def handle_connection(self, request: web.Request) -> web.StreamResponse:
        # Widgets identify themselves via a query param, e.g. ?widget=roulette
        tag = request.query.get("widget", "unknown")
        address = client_address(request)
        if (tag not in KNOWN_TAGS or sum(self._sockets.values()) >= MAX_WIDGET_SOCKETS
                or self._sockets[address] >= MAX_SOCKETS_PER_CLIENT):
            return web.Response(status=503, text="No widget connection available")
        self._sockets[address] += 1  # before the first await, so a burst cannot slip past the caps
        try:
            return await self._serve(request, tag)
        finally:
            self._sockets[address] -= 1
            if self._sockets[address] <= 0:
                del self._sockets[address]

    async def _serve(self, request: web.Request, tag: str) -> web.WebSocketResponse:
        # Widgets send nothing meaningful, so a small message limit.
        ws = web.WebSocketResponse(max_msg_size=4096, heartbeat=30)
        await ws.prepare(request)

        self._next_id += 1
        client_id = f"widget-{self._next_id}"
        self._clients[client_id] = (ws, tag)
        log.info(f"Widget connected: {client_id} (tag={tag}). Total: {len(self._clients)}")

        try:
            async for msg in ws:
                if msg.type == WSMsgType.TEXT:
                    # Widgets can report results back (e.g. Roulette reporting
                    # its winning gun once a spin lands, per Section 6e) -
                    # actual parsing/handling of these is a later task's job.
                    log.debug(f"Message from {client_id} ({tag}): {msg.data}")
                elif msg.type == WSMsgType.ERROR:
                    log.warning(f"WS connection error for {client_id}: {ws.exception()}")
        finally:
            self._clients.pop(client_id, None)
            log.info(f"Widget disconnected: {client_id} (tag={tag}). Total: {len(self._clients)}")

        return ws

    async def broadcast(self, message: dict, tag: str | None = None):
        """
        Send a JSON message to all connected widgets, or only those matching
        `tag` (e.g. tag="roulette" to only reach the Roulette widget, leaving
        the badge/Spotify widgets untouched).
        """
        # A copy: a client connecting or leaving mid-broadcast must not break the loop. Sent concurrently with
        # a timeout, so one stalled Browser Source cannot hold up the others (or the roulette that broadcast).
        targets = [(cid, ws) for cid, (ws, t) in list(self._clients.items()) if tag is None or t == tag]

        async def send(ws):
            await asyncio.wait_for(ws.send_json(message), SEND_TIMEOUT_SECONDS)

        results = await asyncio.gather(*(send(ws) for _, ws in targets), return_exceptions=True)
        for (client_id, ws), result in zip(targets, results):
            if isinstance(result, Exception):
                log.warning(f"Dropping widget {client_id}: send failed ({type(result).__name__})")
                self._clients.pop(client_id, None)
                if not ws.closed:
                    task = asyncio.ensure_future(ws.close())
                    _closing.add(task)
                    task.add_done_callback(_closing.discard)

    def connected_count(self, tag: str | None = None) -> int:
        if tag is None:
            return len(self._clients)
        return sum(1 for _, t in self._clients.values() if t == tag)


# Single shared instance - other modules import this to broadcast to widgets.
widget_hub = WidgetHub()
