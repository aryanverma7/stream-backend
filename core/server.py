"""
The HTTP server. Hosts:
  - GET /health              - basic liveness check
  - GET /ws/widgets          - WebSocket upgrade route for smart widgets
                                (Roulette, badge, Spotify, and the public
                                site's live chat display)
  - GET /auth/login,
    GET /auth/callback       - GitHub OAuth login flow for the dashboard
  - /api/public/*, /clips/*  - PUBLIC routes (clips listing + video files),
                                open to any visitor, no login needed
  - /api/*                   - admin dashboard API (Task #4), protected by
                                auth_middleware (config, points, logs, status)
  - / and /admin             - the built showcase site (Next.js static
                                export), served directly from wherever the
                                sibling frontend project's out/ folder
                                actually lives (see site_server.py) -
                                registered LAST so it never shadows any of
                                the more specific routes above
"""
from pathlib import Path

from aiohttp import web

from core import auth
from stream import break_timer
from stream import credit_ocr
from core import dashboard_api
from editor import editor_api
from core import health_checks
from core import public_api
from core import site_server
from stream import desk_api
from stream import game_ocr
from stream import minigames_api
from stream import spotify_oauth
from stream import twitch_oauth
from editor import gdrive_oauth
from stream import streamlabs_oauth
from editor import share_api
from editor import transcriber_api
from editor import uploader_api
from flats import flats_api, mem_api
from prep import prep_api
from reel_review import post_instagram, post_youtube, posting_api, reels_api
from core.logger import get_logger
from stream.widget_hub import widget_hub

log = get_logger("HTTP")


async def handle_health(request: web.Request) -> web.Response:
    """
    Liveness check. The instance token is what lets health_checks.py tell
    "the public URL reaches THIS backend" apart from "something answers on
    that hostname" - a stale tunnel or a misdirected DNS record answers
    the first half of this response just as happily as the real thing.
    """
    return web.json_response({"status": "ok", "instance": health_checks.INSTANCE_ID})


async def handle_widget_ws(request: web.Request) -> web.WebSocketResponse:
    return await widget_hub.handle_connection(request)


# 'unsafe-inline' scripts: Next's static export inlines its bootstrap, and a nonce needs a server.
# accounts.google.com/gsi and oauth2.googleapis.com: the editor's own Google sign-in (stream-site lib/googleToken.ts, PR 30: ships together with this).
PAGE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/client; "
            "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
            "img-src 'self' data: blob:; media-src 'self' blob: https://www.googleapis.com https://*.googleusercontent.com; connect-src 'self' https://accounts.google.com/gsi/ https://oauth2.googleapis.com https://www.googleapis.com https://*.googleusercontent.com; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")

# Editor pages also play recommended YouTube reels through the IFrame API (references.py).
EDITOR_CSP = (PAGE_CSP
              .replace("https://accounts.google.com/gsi/client;", "https://accounts.google.com/gsi/client"
                       " https://www.youtube.com/iframe_api https://www.youtube.com/s/player/;", 1)
              .replace("img-src 'self' data: blob:;", "img-src 'self' data: blob: https://i.ytimg.com;", 1)
              .replace("frame-ancestors", "frame-src 'self' https://www.youtube-nocookie.com https://www.instagram.com; frame-ancestors", 1))

# The flat finder shows listing photos straight from the property sites' CDNs.
FLATS_CSP = PAGE_CSP.replace("img-src 'self' data: blob:;", "img-src 'self' data: blob: https:;")


async def _security_headers(request: web.Request, response: web.StreamResponse) -> None:
    """
    A response-prepare hook, not a middleware: a FileResponse only knows its
    content type once it is being sent, and auth's 401/302s and raised
    HTTPNotFounds get headed too. The homepage keeps the frame ban only -
    it loads cdnjs, S3, Twitch and YouTube content a strict policy would block.
    """
    h = response.headers
    path = request.path
    # Every page but the homepage, so /admin.html or any other spelling cannot dodge it.
    if response.content_type == "text/html" and path not in ("/", "/index.html"):
        csp = (FLATS_CSP if auth.path_matches(path, "/flats")
               else EDITOR_CSP if auth.path_matches(path, "/editor") or path == "/editor.html" else PAGE_CSP)
        h.setdefault("Content-Security-Policy", csp)
    h.setdefault("Content-Security-Policy", "frame-ancestors 'none'")
    h.setdefault("X-Content-Type-Options", "nosniff")
    # The browser default, stated: the share page's API key is restricted to this site by its Referer.
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    if path == "/editor/media-sw.js":  # default scope /editor/ would miss the page /editor itself
        h["Service-Worker-Allowed"] = "/editor"


DESK_DIR = Path(__file__).parent.parent / "desk"
# The iPad desk panel: its script and styles are inline, and Safari 10 (CSP2) does not count
# ws:/wss: as 'self', so the widget sockets are named. Emotes come from the platforms' CDNs.
DESK_CSP = ("default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline' https://fonts.googleapis.com; "
            "font-src https://fonts.gstatic.com; img-src 'self' data: https:; connect-src 'self' ws: wss:; "
            "frame-ancestors 'none'; base-uri 'none'; form-action 'none'")


async def handle_desk(request: web.Request) -> web.FileResponse:
    return web.FileResponse(DESK_DIR / "desk.html", headers={"Content-Security-Policy": DESK_CSP,
                                                             "Cache-Control": "no-cache"})


async def handle_desk_icon(request: web.Request) -> web.FileResponse:
    return web.FileResponse(DESK_DIR / "icon.png")


def build_app() -> web.Application:
    app = web.Application(middlewares=[auth.auth_middleware])
    app.on_response_prepare.append(_security_headers)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/ws/widgets", handle_widget_ws)
    # In auth.OPEN_PATHS: the iPad cannot log in (docs/DESK_PANEL.md).
    app.router.add_get("/desk", handle_desk)
    app.router.add_get("/desk/icon.png", handle_desk_icon)
    app.router.add_get("/auth/login", auth.handle_login)
    app.router.add_get("/auth/callback", auth.handle_callback)
    # NOT in open_paths: logging out needs a session to log out of.
    app.router.add_post("/auth/logout", auth.handle_logout)
    # Streamlabs OAuth (Task #5) - deliberately NOT added to auth.py's
    # open_paths. Only an already-authenticated admin (via the GitHub OAuth
    # session above) should ever be able to trigger a Streamlabs connection
    # attempt, not any random visitor to the site.
    app.router.add_get("/auth/streamlabs/login", streamlabs_oauth.streamlabs_login)
    app.router.add_get("/auth/streamlabs/callback", streamlabs_oauth.streamlabs_callback)
    # Spotify song requests (Task #12) - same admin-only gating and the
    # same reason for it.
    app.router.add_get("/auth/spotify/login", spotify_oauth.spotify_login)
    app.router.add_get("/auth/spotify/callback", spotify_oauth.spotify_callback)
    app.router.add_get("/auth/twitch/login", twitch_oauth.twitch_login)
    app.router.add_get("/auth/twitch/callback", twitch_oauth.twitch_callback)
    app.router.add_get("/auth/gdrive/login", gdrive_oauth.gdrive_login)
    app.router.add_get("/auth/gdrive/callback", gdrive_oauth.gdrive_callback)
    # Task #8's credit OCR reporting - IS in auth.py's open_paths (exempt
    # from the GitHub OAuth admin check), gated instead by its own
    # shared-secret check inside the handler - the gaming-PC agent calling
    # this has no GitHub session to provide.
    app.router.add_post("/api/ocr/credit-report", credit_ocr.handle_credit_report)
    app.router.add_post("/api/ocr/reset", credit_ocr.handle_reset)
    app.router.add_post("/api/ocr/heartbeat", credit_ocr.handle_heartbeat)
    # The break screen's countdown. Admin-gated like the rest of /api/ -
    # the overlay is told over the widget socket, never by calling this.
    break_timer.register_routes(app)
    public_api.register_public_routes(app)
    dashboard_api.register_routes(app)
    # Bets and dares: admin controls, plus the dare voice the overlay fetches.
    minigames_api.register_routes(app)
    # The desk panel's music controls and Claude usage (X-Desk-Key).
    desk_api.register_routes(app)
    # GTA screen events from the PC agent (X-Agent-Secret, like the credit OCR).
    game_ocr.register_routes(app)
    # The editor app. Both roles reach /api/editor/* through auth.py's
    # EDITOR_PATHS; streamer-only actions are refused inside the handlers.
    editor_api.register_routes(app)
    # The gaming-PC VOD uploader: no session, X-Agent-Secret checked in the handlers.
    uploader_api.register_routes(app)
    transcriber_api.register_routes(app)
    # Share-link guests: no session, the token in the body is checked in the handlers.
    share_api.register_routes(app)
    # The flat finder: admin only, like the rest of /api/.
    flats_api.register_routes(app)
    mem_api.register_routes(app)
    # The /prep interview roadmap's saved state: admin only (checked in the handlers too).
    prep_api.register_routes(app)
    # Reel ratings by friends, and clip-pipeline's side of it (X-Reels-Secret).
    reels_api.register_routes(app)
    # Posting them to YouTube Shorts and Instagram: admin, pipeline, and the one open file route.
    posting_api.register_routes(app)
    # Their logins: admin only, like the other /auth/<service> routes.
    post_youtube.register_routes(app)
    post_instagram.register_routes(app)

    # Registered LAST, deliberately - confirmed by testing that aiohttp
    # resolves the more specific routes above before falling through to
    # this site-serving catch-all for everything else (_next assets, etc.)
    try:
        site_server.register_site_routes(app)
    except RuntimeError as e:
        log.warning(f"Site serving disabled: {e}")

    return app


async def run_server(host: str, port: int):
    app = build_app()
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, host, port)
    await site.start()
    log.info(f"HTTP/WebSocket server listening on http://{host}:{port}")
    return runner
