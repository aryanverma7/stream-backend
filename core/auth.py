"""
GitHub OAuth for the admin dashboard, per Task #4's design (Section 14):
gated to ONE specific authorized GitHub account, chosen so we build/store
zero custom password logic ourselves - GitHub handles the credential
entirely, matching the reference repo's own pattern.

Flow:
  GET /auth/login    -> redirect to GitHub's OAuth consent screen
  GET /auth/callback -> exchange the returned code for a token, fetch the
                         GitHub username, check it against the one
                         authorized account, issue a session cookie if it
                         matches, and send the browser back to whatever
                         path started the login

The `state` parameter carries that path across the round trip and doubles
as the OAuth CSRF check. Before it existed the callback always redirected
to "/", which meant the hidden dragon gesture opened the login flow and
then dropped the person back on the homepage with a valid session but no
dashboard - so the gesture had to be repeated to get anywhere.

Sessions live in the `sessions` table of the app database (db.py), so a
power cut on the Mac Mini does not log anyone out. Each row expires
SESSION_MAX_AGE_SECONDS after login and is deleted when found expired or on
POST /auth/logout. Only sha256(cookie) is stored, so a copy of app.db (a
backup, a stray file) holds no usable login. A login in flight lives in a signed
cookie in the browser that started it (oauth_state.py); nothing is kept here.
"""
import hashlib
import re
import secrets
import time
from urllib.parse import urlencode

import aiohttp
from aiohttp import web

from core import db, oauth_state
from core.config import config
from core.logger import get_logger

log = get_logger("Auth")

GITHUB_AUTHORIZE_URL = "https://github.com/login/oauth/authorize"
GITHUB_TOKEN_URL = "https://github.com/login/oauth/access_token"
GITHUB_USER_URL = "https://api.github.com/user"

SESSION_COOKIE_NAME = "dashboard_session"

SESSION_MAX_AGE_SECONDS = 2592000  # 30 days

# The GitHub name of someone who signed in on /reels but has no access: not a session, only a name for the page to show.
REELS_GUEST_COOKIE = "reels_guest"

_SESSIONS_DDL = """
CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    username TEXT NOT NULL,
    role TEXT NOT NULL CHECK (role IN ('admin','editor','reviewer','flats')),
    created_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
"""


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _sessions() -> None:
    """Create the table and, once, hash rows written before tokens were hashed (nobody is logged out)."""
    db.ensure(_SESSIONS_DDL)
    if db.meta_get("sessions_reviewer_role") != "1":
        # A table made before the newest role has the old CHECK; SQLite cannot alter one, so copy the rows over.
        sql = db.get().execute("SELECT sql FROM sqlite_master WHERE name='sessions'").fetchone()[0]
        with db.transaction() as conn:
            if "'reviewer'" not in sql:
                conn.execute("ALTER TABLE sessions RENAME TO sessions_old")
                conn.execute(_SESSIONS_DDL.replace("IF NOT EXISTS ", ""))
                conn.execute("INSERT INTO sessions SELECT token, username, role, created_at, expires_at FROM sessions_old")
                conn.execute("DROP TABLE sessions_old")
            db.meta_set("sessions_reviewer_role", "1")
    if db.meta_get("sessions_hashed") == "1":
        return
    with db.transaction() as conn:
        for (tok,) in conn.execute("SELECT token FROM sessions").fetchall():
            if not re.fullmatch(r"[0-9a-f]{64}", tok):
                conn.execute("UPDATE sessions SET token=? WHERE token=?", (_hash(tok), tok))
        db.meta_set("sessions_hashed", "1")


def create_session(username: str, role: str, now: float | None = None) -> str:
    now = time.time() if now is None else now
    _sessions()
    token = secrets.token_urlsafe(32)
    db.get().execute(
        "INSERT INTO sessions (token, username, role, created_at, expires_at) VALUES (?,?,?,?,?)",
        (_hash(token), username, role, now, now + SESSION_MAX_AGE_SECONDS),
    )
    return token


def session_for(request: web.Request, now: float | None = None) -> dict | None:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if not token:
        return None
    now = time.time() if now is None else now
    _sessions()
    token = _hash(token)
    row = db.get().execute(
        "SELECT username, role, expires_at FROM sessions WHERE token = ?", (token,)
    ).fetchone()
    if row is None:
        return None
    if row["expires_at"] <= now:
        db.get().execute("DELETE FROM sessions WHERE token = ?", (token,))
        return None
    # Roles are re-derived from config on every request, so removing an
    # account revokes its live sessions and a demotion/promotion applies at once.
    role = role_for_username(row["username"])
    if role is None:
        db.get().execute("DELETE FROM sessions WHERE token = ?", (token,))
        return None
    return {"username": row["username"], "role": role}


DEFAULT_POST_LOGIN_PATH = "/admin"
_MAX_NEXT_CHARS = 2000  # browsers drop a cookie over about 4 KB, and the path travels in one


def _safe_next_path(candidate: str) -> str:
    """
    Only ever returns a path on this site. GitHub sends the browser wherever
    the callback says, so an attacker-supplied ?next= would otherwise be an
    open redirect: "//evil.example" and "https://evil.example" are both
    valid targets for a Location header, and the second slash in "//" is
    what makes the first one protocol-relative rather than local. Browsers
    read a backslash there as a slash too, so "/\\evil.example" is refused.
    """
    if not candidate.startswith("/") or "\\" in candidate[:2] or candidate.startswith("//"):
        return DEFAULT_POST_LOGIN_PATH
    # Printable ASCII only: browsers drop tab/newline, so "/\t/evil.example" would become "//evil.example".
    if not re.fullmatch(r"/(?![/\\])[\x21-\x7e]*", candidate):
        return DEFAULT_POST_LOGIN_PATH
    return candidate


def _redirect_uri() -> str:
    """
    Must match EXACTLY what's registered in the GitHub OAuth App settings,
    including the scheme (https) - this needs the Cloudflare Tunnel domain
    from Task #3 to be set up first, since GitHub OAuth requires a real
    reachable HTTPS URL, not localhost.
    """
    base = config.get("public_base_url", "")
    if not base:
        log.warning("public_base_url is empty in config.json - GitHub OAuth callback will not work yet")
    return f"{base}/auth/callback"


async def handle_login(request: web.Request) -> web.Response:
    client_id = config.get("github_client_id", "")

    next_path = _safe_next_path(request.query.get("next", DEFAULT_POST_LOGIN_PATH))
    if len(next_path) > _MAX_NEXT_CHARS:
        next_path = DEFAULT_POST_LOGIN_PATH
    state = secrets.token_urlsafe(24)

    params = {
        "client_id": client_id,
        "redirect_uri": _redirect_uri(),
        "scope": "read:user",
        "state": state,
    }
    if request.query.get("switch") == "1":
        params["prompt"] = "select_account"  # GitHub's account picker, not a silent reuse of the signed-in account
    # urlencode, not manual joining: redirect_uri and next_path both contain
    # characters ("/", ":") that have to be escaped to survive the round trip.
    raise oauth_state.attach(web.HTTPFound(f"{GITHUB_AUTHORIZE_URL}?{urlencode(params)}"),
                             "login", state, next_path)


async def handle_callback(request: web.Request) -> web.Response:
    code = request.query.get("code")
    if not code:
        # Someone who pressed Cancel at GitHub goes back to the ratings page, not to a dead end.
        if _on_reels(oauth_state.check(request, "login") or ""):
            raise web.HTTPFound("/reels")
        return web.Response(status=400, text="Missing code parameter")

    next_path = oauth_state.check(request, "login")
    if next_path is None:
        # Another browser's state (someone trying to log this browser into their account), or a stale
        # callback. Both cases want the same answer - start over.
        log.warning("Rejected an OAuth callback whose state this browser did not start")
        return web.Response(status=400, text="Login session expired - visit /auth/login again")

    response = await _finish_login(code, _safe_next_path(next_path))
    oauth_state.clear(response, "login")  # whatever the outcome, this state is spent
    if isinstance(response, web.HTTPException):
        raise response
    return response


async def _finish_login(code: str, next_path: str) -> web.Response:
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        # Exchange the code for an access token
        async with session.post(
            GITHUB_TOKEN_URL,
            data={
                "client_id": config.get("github_client_id", ""),
                "client_secret": config.get("github_client_secret", ""),
                "code": code,
                "redirect_uri": _redirect_uri(),
            },
            headers={"Accept": "application/json"},
        ) as resp:
            token_data = await resp.json()
            access_token = token_data.get("access_token")
            if not access_token:
                log.warning(f"GitHub token exchange failed: {token_data}")
                return web.Response(status=401, text="GitHub authentication failed")

        # Fetch the authenticated user's GitHub username
        async with session.get(
            GITHUB_USER_URL,
            headers={"Authorization": f"Bearer {access_token}"},
        ) as resp:
            user_data = await resp.json()
            github_username = user_data.get("login", "")

    role = role_for_username(github_username)
    if role is None and github_username and _on_reels(next_path):
        response = web.HTTPFound(next_path)
        response.set_cookie(REELS_GUEST_COOKIE, github_username, httponly=True, samesite="Lax", secure=True, max_age=86400)
        return response
    if role is None:
        if not config.get("authorized_github_usernames", []) and not config.get("editor_github_username", "") \
                and not flats_open():
            log.warning("No authorized accounts in config.json - rejecting all logins")
            return web.Response(status=403, text="Dashboard not yet configured with any authorized accounts")
        log.warning(f"Rejected login attempt from unauthorized GitHub account: {github_username}")
        return web.Response(status=403, text="This GitHub account is not authorized for this dashboard")
    # Query and fragment both go: the editor app keeps its place in the hash
    # ("/editor#/p/12/t/5"), and that deep link has to survive the login.
    allowed = allowed_paths(role)
    # /reels opens for anyone and itself tells an account that is not listed so.
    if allowed is not None and not _on_reels(next_path) \
            and not any(path_matches(re.split(r"[?#]", next_path)[0], p) for p in allowed):
        next_path = home_path(role)

    session_token = create_session(github_username, role)
    log.info(f"Dashboard login successful: {github_username}")

    # Back to whatever they were trying to open, not the homepage. Sending
    # them to "/" meant the hidden gesture had to be performed a second
    # time before /admin would actually open.
    response = web.HTTPFound(next_path)
    response.set_cookie(
        SESSION_COOKIE_NAME, session_token, httponly=True, samesite="Lax",
        secure=True, max_age=SESSION_MAX_AGE_SECONDS,
    )
    response.del_cookie(REELS_GUEST_COOKIE)
    return response


def is_authenticated(request: web.Request) -> bool:
    return session_for(request) is not None


async def handle_logout(request: web.Request) -> web.Response:
    token = request.cookies.get(SESSION_COOKIE_NAME)
    if token:
        _sessions()
        db.get().execute("DELETE FROM sessions WHERE token = ?", (_hash(token),))
    response = web.HTTPFound("/")
    response.del_cookie(SESSION_COOKIE_NAME)
    return response


def role_for_username(username: str) -> str | None:
    name = username.lower()
    if name in [u.lower() for u in config.get("authorized_github_usernames", [])]:
        return "admin"
    editor = config.get("editor_github_username", "")
    if editor and name == editor.lower():
        return "editor"
    if name and name in [u.lower() for u in config.get("reel_reviewer_usernames", [])]:
        return "reviewer"
    if name and flats_open():
        return "flats"  # any other GitHub account, only while the flat finder is opened up
    return None


def flats_open() -> bool:
    return config.get("flats_open_login", False) is True


def allowed_paths(role: str) -> tuple | None:
    """Path prefixes a role may reach; None = everything (admin)."""
    if role == "admin":
        return None
    own = {"editor": EDITOR_PATHS, "reviewer": REELS_PATHS}.get(role, ())
    return own + FLATS_PATHS if flats_open() else own


def home_path(role: str) -> str:
    return {"editor": "/editor", "reviewer": "/reels"}.get(role, "/flats")


def _on_reels(next_path: str) -> bool:
    return path_matches(re.split(r"[?#]", next_path)[0], "/reels")


def path_matches(path: str, prefix: str) -> bool:
    """Whole-segment prefix: /clips matches /clips/a.mp4 but not /clipsadmin."""
    return path == prefix or path.startswith(prefix + "/")


OPEN_PATHS = (
    "/health", "/ws/widgets",
    "/auth/login", "/auth/callback",
    "/api/public", "/clips",
    "/_next",       # the site's own JS/CSS bundles
    "/favicon.ico", # sits at the out/ root, not under /_next
    "/dragon-original.js",  # same reason - a root-level public/ asset,
                             # not caught by the /_next prefix match
    "/stickers",  # the homepage's sticker images (public/stickers/); without this a
                  # visitor who is not logged in got 401s and broken images
    "/api/ocr/credit-report",  # gated by its OWN shared-secret check
                                # (X-Agent-Secret) instead - the
                                # gaming-PC agent that calls this has
                                # no GitHub session to provide, so
                                # this must be exempt from THIS
                                # middleware for its own auth to ever
                                # be reached at all.
    "/api/ocr/reset",  # same reasoning as above - also called by the agent, no GitHub session
    "/api/ocr/game-frame",  # GTA screen frames from the same agent, same X-Agent-Secret check
    "/api/ocr/heartbeat",  # and again - the agent's liveness ping, same X-Agent-Secret check
    "/api/uploader",  # the gaming-PC VOD uploader, same X-Agent-Secret check, same reason
    "/api/transcriber",  # the gaming-PC transcriber, same X-Agent-Secret check, same reason
    "/privacy", "/terms",  # Google's OAuth consent screen links these; they must open logged out
    "/prep", "/api/prep",  # the prep page is public and read-only for visitors; prep_api.put_state is admin only
    "/reels", "/api/reels/me",  # the reel ratings page explains itself and offers the sign-in; its data needs a session
    "/api/reels-agent",  # clip-pipeline: X-Reels-Secret checked in the handlers
    "/api/reels-media",  # Instagram fetches the cover of a reel being posted: the random token in the path is checked in the handler
    "/s",          # a share link's guest page; its token is in the URL fragment, never sent here
    "/api/commands",  # the chat command list for the OBS screens: names and descriptions only
    "/api/rank",   # the rank overlay (OBS has no session): rank and match results, never the key or the Riot ID
    "/api/desk",   # the desk panel's bet/dare buttons: X-Desk-Key checked in minigames_api, same reason as /desk
    "/desk",       # the iPad desk panel: Safari 10 cannot do the GitHub login; it shows public chat and PC temperatures
    "/api/share",  # the guest API: the token in the JSON body is checked in the handlers
    "/",
)

EDITOR_PATHS = ("/editor", "/api/editor", "/auth/logout")
REELS_PATHS = ("/reels", "/api/reels", "/auth/logout")
FLATS_PATHS = ("/flats", "/api/flats", "/auth/logout")
# While flats_open_login is on, the page shell and its option lists open without a session (the page
# then offers "Sign in with GitHub"); every other /api/flats route still needs one.
FLATS_OPEN_PATHS = ("/flats", "/api/flats/options")


@web.middleware
async def auth_middleware(request: web.Request, handler):
    """
    Protects the admin dashboard's own routes (/api/config, /api/points/*,
    /api/logs, /api/status, and eventually the /admin frontend page) while
    leaving everything meant for public visitors open: the homepage itself,
    the public clips API, the actual clip video files, the widget websocket,
    the health check, and the login flow itself.

    Note: "/" is listed here for the future homepage/frontend (not yet
    built) - a public visitor should never need to log in just to see the
    landing page. /admin is deliberately NOT listed here, since that's
    where the actual protected dashboard UI will live once the frontend
    exists - anything not explicitly open defaults to requiring auth.
    """
    # aiohttp does not collapse dot segments, so "/_next/../admin" would match
    # an open prefix while a proxy or the static handler resolves it elsewhere.
    if any(seg in (".", "..") for seg in request.path.split("/")):
        return web.Response(status=400, text="Bad path")

    if request.path == "/" or any(path_matches(request.path, p) for p in OPEN_PATHS if p != "/"):
        return await handler(request)
    if flats_open() and any(path_matches(request.path, p) for p in FLATS_OPEN_PATHS):
        return await handler(request)

    session = session_for(request)
    if session is None:
        # Visiting /admin or /editor itself (not an API call) without a
        # session should smoothly redirect into the login flow rather than
        # show a bare 401 - someone who just did the hidden gesture is
        # expecting to land somewhere, not read an error.
        if any(path_matches(request.path, p) for p in ("/admin", "/editor", "/flats")):
            raise web.HTTPFound(f"/auth/login?{urlencode({'next': request.path_qs})}")

        # An /api/ caller gets JSON, because it is code that will call
        # .json() on whatever comes back. This used to answer text/plain,
        # and every dashboard panel then reported the same useless
        # "JSON.parse: unexpected character at line 1 column 1" - which
        # says only "the body was not JSON" and is produced identically by
        # an expired session, a route this backend does not have, and a
        # Cloudflare error page while the backend is restarting. Three
        # completely different fixes behind one indistinguishable message.
        # Saying it in JSON costs nothing and puts the real reason on
        # screen.
        if path_matches(request.path, "/api/reels"):  # read by friends, not by the streamer
            return web.json_response({"error": "Please sign in again"}, status=401)
        if request.path.startswith("/api/"):
            return web.json_response(
                {"error": "Not authenticated - open /auth/login in a browser tab, then retry."},
                status=401,
            )
        return web.Response(status=401, text="Not authenticated - visit /auth/login first")

    allowed = allowed_paths(session["role"])
    if allowed is None or any(path_matches(request.path, p) for p in allowed):
        return await handler(request)

    # An editor, reviewer or flats user anywhere else: JSON for code, a bounce to their own pages
    # for a browser.
    if request.path.startswith("/api/"):
        what = {"editor": "the editor pages", "reviewer": "the reel ratings page"}.get(session["role"], "the flat finder")
        return web.json_response({"error": f"This account can only use {what}."}, status=403)
    raise web.HTTPFound(home_path(session["role"]))
