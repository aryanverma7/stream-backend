"""BrowserFetcher: the Http interface (`async with`, `get(url, delay, headers) -> str`) over a real browser,
for sites that refuse plain aiohttp. Config `flats_browser`: off | camoufox | nodriver. Both are optional
installs, never in requirements.txt. The browser starts on the first real get(), so a search answered from
cached_page() launches nothing. Blocks raise Blocked exactly like Http; the hub never solves a captcha.

Proxies (`flats_proxies`: a list or comma/space separated text, or one rotating endpoint) are
scheme://user:pass@host:port (no scheme = http://; credentials percent-encoded, decoded once for the backend;
provider user names like user-country-in-session-ab12 pass through as they are). `flats_proxy_mode` sticky = one
proxy for the whole fetcher (one search), retry = move to the next one (relaunch) once after a Blocked. Only
host:port is ever logged; redact() strips URL, userinfo, name and password from every error. The exit country is
chosen in the proxy string (e.g. user-country-in); geoip and the locale cannot move the IP: the browser speaks
en-IN in Asia/Kolkata. One launch is one identity: its user agent (camoufox's fingerprint, nodriver's own Chrome
one) stays the same until the fetcher closes or a retry rotation relaunches it, and a caller's User-Agent header
is never passed on.

JSON answers to the page's own XHR calls whose URL contains an XHR_KEYS entry (Housing's bulkPropertyDetails) are
appended to the returned html as <script type="application/json" id="hub-xhr"> blocks; failed, empty or non-JSON
ones are dropped silently, the DOM stays the fallback."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import logging
import os
import random
import re
import shutil
from urllib.parse import unquote, urlsplit

import time

from core import db
from core.config import config
from core.logger import get_logger
from flats.sources import AREA_URL_HOSTS, Blocked, PageLimit

log = get_logger("flats")
MODES = ("off", "camoufox", "nodriver")
# Challenge pages only: these phrases count in the <title> or in a short page (a real results page is long
# and may well load a recaptcha script), the markers anywhere.
_WALL = re.compile(r"we'll be back soon|access denied|just a moment|attention required|captcha|are you a robot|"
                   r"verify you are human|security check|request unsuccessful|security alert|request blocked", re.I)
# Housing's IP-block page (2026-12-10) answers HTTP 200: title "Security Alert", h1 "Request Blocked"
_MARKER = re.compile(r"cf-challenge|cf_chl_opt|id=.?px-captcha|_Incapsula_Resource|Request Blocked|Block Reference ID",
                     re.I)
_TITLE = re.compile(r"<title[^>]*>([^<]*)", re.I)
SHORT_PAGE = 3000
LOCALE, TIMEZONE = "en-IN", "Asia/Kolkata"
XHR_KEYS = ("bulkPropertyDetails", "apiName=SEARCH_RESULTS")
XHR_MAX = 20  # captured answers per page
_USERINFO = re.compile(r"(?<=://)[^/@\s]+@")


PAGE_TIMEOUT = 90  # seconds, one page through the browser
CLOSE_TIMEOUT = 10  # seconds, closing a browser
RESOLVE_TIMEOUT = 150  # seconds, one area-URL lookup


PAGES_PER_HOUR = 40  # flats_browser_pages_per_hour's default, per source
AREA_GAP = (10.0, 15.0)  # seconds, extra before a source's first real load in each area after the first
SITE_NAMES = {"acres99": "99acres", "housing": "Housing.com"}
_SOURCE_OF_HOST = {h: s for s, h in AREA_URL_HOSTS.items()}
_LOADS_DDL = ("CREATE TABLE IF NOT EXISTS flat_browser_loads (source TEXT NOT NULL, at REAL NOT NULL);"
              "CREATE INDEX IF NOT EXISTS flat_browser_loads_source ON flat_browser_loads (source, at);")


def pages_per_hour() -> int:
    try:
        return max(0, int(config.get("flats_browser_pages_per_hour", PAGES_PER_HOUR)))
    except (TypeError, ValueError):
        return PAGES_PER_HOUR


def take_page(source: str, now: float | None = None) -> None:
    """Count one real browser page load (or area-URL lookup) for `source`, over every user and search, in a table
    so a restart does not reset it; raise PageLimit instead when the last hour's are spent."""
    now = time.time() if now is None else now
    limit = pages_per_hour()
    db.ensure(_LOADS_DDL)
    with db.transaction() as c:
        c.execute("DELETE FROM flat_browser_loads WHERE at <= ?", (now - 3600,))
        n = c.execute("SELECT COUNT(*) FROM flat_browser_loads WHERE source=?", (source,)).fetchone()[0]
        if n < limit:
            c.execute("INSERT INTO flat_browser_loads VALUES (?, ?)", (source, now))
    site = SITE_NAMES.get(source, source)
    if not limit:
        raise PageLimit(f"{site} is off (flats_browser_pages_per_hour is 0)")
    if n >= limit:
        raise PageLimit(f"Hourly page limit for {site} reached; try again later (pages already fetched are still used)")


class BrowserUnavailable(Exception):
    """flats_browser names a backend whose package is not installed (or cannot do what is asked)."""


class ScreenLocked(BrowserUnavailable):
    """Chrome runs but draws nothing. Stops the source for this search: no backoff, no failed-lookup count."""

    def __init__(self, text="The Mac's screen is locked or off, so the browser cannot draw pages"):
        super().__init__(text)


def _parse(proxy: str):
    """urlsplit of a well-formed proxy, else None. An unencoded #, / or ? in the credentials moves part of
    them into host, port, path, query or fragment, where they would be logged."""
    try:
        u = urlsplit(proxy if "://" in proxy else "http://" + proxy)
        u.port  # raises ValueError on a non-numeric port
    except ValueError:
        return None
    return u if u.hostname and u.path in ("", "/") and not u.query and not u.fragment else None


def proxy_list(value) -> list[str]:
    if isinstance(value, str):
        value = re.split(r"[\s,]+", value)
    out = []
    for i, p in enumerate(p for p in (value or []) if isinstance(p, str) and p.strip()):
        if _parse(p) is None:  # only the index: the text may hold a password
            log.warning("flats: proxy #%d in flats_proxies is not scheme://user:pass@host:port "
                        "(percent-encode # / ? @ : in the credentials); skipped", i + 1)
        else:
            out.append(p)
    return out


def where(proxy: str | None) -> str:
    """host:port, the only part of a proxy that may be logged. Never raises, never echoes the text."""
    if not proxy:
        return "direct"
    u = _parse(proxy)
    if u is None:
        return "unreadable proxy"
    return f"{u.hostname}:{u.port}" if u.port else str(u.hostname)


def _split(proxy: str) -> dict:
    u = urlsplit(proxy if "://" in proxy else "http://" + proxy)
    out = {"server": f"{u.scheme}://{u.hostname}" + (f":{u.port}" if u.port else "")}
    if u.username:
        out["username"], out["password"] = unquote(u.username), unquote(u.password or "")
    return out


def redact(text: str, proxies) -> str:
    """text without any proxy URL, userinfo, user name or password (raw and percent-decoded). A name or
    password under 3 characters is removed only in its user:pass@ form, so it cannot mangle unrelated text."""
    s = str(text)
    for p in proxies or []:
        s = s.replace(p, "***")
    s = _USERINFO.sub("", s)
    for p in proxies or []:
        try:
            u = urlsplit(p if "://" in p else "http://" + p)
            user, pw = u.username or "", u.password or ""
        except ValueError:  # malformed (e.g. an unencoded '[' in the password): split the userinfo by hand
            info = p.split("://", 1)[-1].rpartition("@")[0]
            user, _, pw = info.partition(":")
        for a, b in {(user, pw), (unquote(user), unquote(pw))}:
            if a or b:
                s = s.replace(f"{a}:{b}@" if b else f"{a}@", "")
        for secret in {x for raw in (user, pw) if len(raw) >= 3 for x in (raw, unquote(raw)) if len(x) >= 3}:
            s = s.replace(secret, "***")
    return s


def _wall(body: str) -> bool:
    title = _TITLE.search(body)
    return bool(_MARKER.search(body[:20000]) or (title and _WALL.search(title.group(1)))
                or (len(body) < SHORT_PAGE and _WALL.search(body)))


def wanted_xhr(url: str) -> bool:
    return any(k in url for k in XHR_KEYS)


def with_xhr(html: str, bodies) -> str:
    """html plus each usable captured XHR body as a hub-xhr script. Never raises: a bad capture is dropped."""
    out = []
    for b in list(bodies or [])[:XHR_MAX]:
        try:
            text = b.decode("utf-8", "replace") if isinstance(b, bytes) else str(b or "")
            if not text.strip() or "Checksum Missing" in text[:500]:
                continue
            data = json.loads(text)
        except (ValueError, TypeError):
            continue
        if not data:
            continue
        # "</" escaped so the JSON cannot end the script element early
        out.append('<script type="application/json" id="hub-xhr">' + json.dumps(data).replace("</", "<\\/") + "</script>")
    return html + "".join(out)


def check(status: int | None, body: str, url: str) -> str:
    """Http._once's block rules plus the browser walls: raise Blocked, else the body."""
    path = url.split("?")[0]
    if status in (403, 406, 429) or not body.strip() or _wall(body):
        raise Blocked(f"{status or 'page'} from {path}")
    if status and status >= 400:
        raise RuntimeError(f"HTTP {status} from {path}")
    return body


# A backend: async launch(proxy: str | None) -> session with async fetch(url, headers) -> (status, html) or
# (status, html, xhr_bodies), and async close().
class _Camoufox:
    def __init__(self, cm, browser):
        self.cm, self.browser, self.page, self.seen = cm, browser, None, []

    @classmethod
    async def launch(cls, proxy):
        try:
            from camoufox.async_api import AsyncCamoufox
        except ImportError:
            raise BrowserUnavailable("flats_browser is camoufox but it is not installed: pip install 'camoufox[geoip]'") from None
        # geoip=True: locale, timezone and position follow the proxy's exit IP
        cm = AsyncCamoufox(headless=True, proxy=_split(proxy) if proxy else None, geoip=bool(proxy), humanize=True,
                           locale=LOCALE)
        try:
            browser = await cm.__aenter__()
        except BaseException:  # a launch cancelled or failed half way must not leave Firefox running
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)
            raise
        return cls(cm, browser)

    async def fetch(self, url, headers):
        if self.page is None:
            # one page for the launch: the fingerprint's user agent stays put; locale and zone are India's
            self.page = await self.browser.new_page(locale=LOCALE, timezone_id=TIMEZONE)
            self.page.on("response", lambda r: self.seen.append(r) if wanted_xhr(r.url) else None)
        self.seen = []
        await self.page.set_extra_http_headers(headers or {})
        r = await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        with contextlib.suppress(Exception):  # the listing XHRs land after the DOM; a busy page just has fewer
            await self.page.wait_for_load_state("networkidle", timeout=15000)
        bodies = []
        for x in self.seen:
            with contextlib.suppress(Exception):
                if x.ok:
                    bodies.append(await x.text())
        return (r.status if r else None), await self.page.content(), bodies

    async def close(self):
        try:
            if self.page is not None:
                await self.page.close()
        finally:
            await self.cm.__aexit__(None, None, None)


_NOISE = "localNetworkAccessRequestPolicy"


def _not_noise(record: logging.LogRecord) -> bool:
    """nodriver 0.50 cannot parse a Chrome 128 event carrying localNetworkAccessRequestPolicy and logs a
    KeyError traceback per event; it carries on regardless. Only that one is dropped, every other record passes."""
    exc = record.exc_info[1] if record.exc_info else None
    return not (isinstance(exc, KeyError) and _NOISE in exc.args) and _NOISE not in str(record.msg)


def quiet_nodriver() -> None:
    """Called after nodriver is imported, when its module-level loggers exist (a filter on a parent logger
    would never see a child's records)."""
    for name in [n for n in logging.root.manager.loggerDict if n == "nodriver" or n.startswith("nodriver.")]:
        lg = logging.getLogger(name)
        if _not_noise not in lg.filters:
            lg.addFilter(_not_noise)


class _Nodriver:
    def __init__(self, browser):
        self.browser = browser

    @classmethod
    async def launch(cls, proxy, headless: bool | None = None):
        try:
            import nodriver
        except ImportError:
            raise BrowserUnavailable("flats_browser is nodriver but it is not installed: pip install nodriver") from None
        quiet_nodriver()
        if proxy and urlsplit(proxy if "://" in proxy else "http://" + proxy).username:
            raise BrowserUnavailable("nodriver cannot use a proxy with a password; use camoufox")
        # ponytail: Chrome takes no proxy geo; en-IN fits Indian exit IPs only. camoufox if that matters.
        # Chrome keeps its own user agent: a forced one would disagree with its version and platform.
        args = [f"--lang={LOCALE}"] + ([f"--proxy-server={_split(proxy)['server']}"] if proxy else [])
        if headless is None:
            headless = bool(config.get("flats_browser_headless", False))
        return cls(await nodriver.start(headless=headless, browser_args=args))

    async def fetch(self, url, headers):  # nodriver exposes no status code: check() reads the page
        ids, tab = [], None
        try:  # best effort: a blank tab first, so the timezone and the XHR listener are set before the page loads
            from nodriver import cdp
            tab = await self.browser.get("about:blank")
            await tab.send(cdp.emulation.set_timezone_override(TIMEZONE))
            await tab.send(cdp.network.enable())
            tab.add_handler(cdp.network.ResponseReceived,
                            lambda e: ids.append(e.request_id) if wanted_xhr(e.response.url) else None)
            await tab.get(url)
        except Exception:
            tab = await self.browser.get(url)
        await tab.sleep(3)
        bodies = []
        for rid in ids[:XHR_MAX]:
            with contextlib.suppress(Exception):
                bodies.append((await tab.send(cdp.network.get_response_body(rid)))[0])
        return None, await tab.get_content(), bodies

    async def resolve(self, site, area, mode, city="", names=()):
        from flats import resolve
        return await resolve.resolve(self.browser, site, area, mode, city, names)

    async def close(self):
        self.browser.stop()


BACKENDS = {"camoufox": _Camoufox.launch, "nodriver": _Nodriver.launch}


def enabled() -> bool:
    return config.get("flats_browser", "off") in BACKENDS


CHROME_APP = "/Applications/Google Chrome.app"


def chrome_found() -> bool:
    """nodriver drives an installed Chrome; the same places scripts/install_browser.sh checks."""
    return os.path.isdir(CHROME_APP) or any(shutil.which(n) for n in ("google-chrome", "google-chrome-stable"))


def status() -> dict:
    """What Scraper Health shows: the configured backend and whether it can run here (None = off).
    Installed = its package is importable, and for nodriver also Chrome is found."""
    mode = config.get("flats_browser", "off")
    if mode not in BACKENDS:
        return {"mode": mode, "installed": None}
    ok = importlib.util.find_spec(mode) is not None and (mode != "nodriver" or chrome_found())
    return {"mode": mode, "installed": ok}


def usable() -> bool:
    return enabled() and status()["installed"] is True


def _dead_socket(e: BaseException) -> bool:
    """websockets' "timed out during opening handshake": Chrome's DevTools socket is gone, so this browser is
    useless and must be closed like a page timeout (the next page relaunches)."""
    return "handshake" in str(e).lower()


class BrowserFetcher:

    def __init__(self, backend: str | None = None, proxies=None, proxy_mode: str | None = None,
                 sleep=asyncio.sleep, launch=None):
        backend = backend or config.get("flats_browser", "off")
        if launch is None and backend not in BACKENDS:
            raise BrowserUnavailable(f"flats_browser {backend!r} is not one of {', '.join(MODES)}")
        if launch is None and importlib.util.find_spec(backend) is None:
            raise BrowserUnavailable(f"flats_browser is {backend} but it is not installed on this machine")
        self.launch = launch or BACKENDS[backend]
        self.can_resolve = launch is not None or backend == "nodriver"  # only nodriver drives a home page
        self.proxies = proxy_list(config.get("flats_proxies", []) if proxies is None else proxies)
        self.mode = proxy_mode or config.get("flats_proxy_mode", "sticky")
        self.sleep = sleep
        self.index = random.randrange(len(self.proxies)) if self.proxies else 0
        self.session = None
        self.next_area: set[str] = set()  # sources whose next real load starts a new area (AREA_GAP first)
        self.lookup_failures: dict[str, int] = {}  # failed area lookups per source this search (sources.ensure_area_url)
        # ponytail: one page, one lock: sources share the fetcher one page at a time. A page per fetch if
        # several browser sources ever need to run side by side.
        self.lock = asyncio.Lock()

    def _proxy(self) -> str | None:
        return self.proxies[self.index % len(self.proxies)] if self.proxies else None

    def _clean(self, e: Exception) -> str:
        return redact(f"{type(e).__name__}: {e}", self.proxies)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        async with self.lock:
            await self._close()

    async def _shut(self, s):
        try:
            await asyncio.wait_for(s.close(), CLOSE_TIMEOUT)  # a wedged browser must not hold the lock either
        except Exception as e:  # a browser that will not close must not hide the search's own error
            log.warning("flats: browser close failed: %s", self._clean(e) or type(e).__name__)

    async def _close(self):
        s, self.session = self.session, None
        if s is not None:
            await self._shut(s)

    async def _start(self):
        """Launch the browser within PAGE_TIMEOUT. A launch that finishes after the cut-off is closed, not left running."""
        log.info("flats: starting browser via %s", where(self._proxy()))
        task = asyncio.ensure_future(self.launch(self._proxy()))

        def late(t):  # a launch that ends after we stopped waiting (timeout or cancel) is closed
            if not t.cancelled() and t.exception() is None:
                asyncio.ensure_future(self._shut(t.result()))
        waited = False
        try:
            await asyncio.wait({task}, timeout=PAGE_TIMEOUT)
            waited = True
        finally:
            if not task.done():
                task.add_done_callback(late)
            elif not waited:  # cancelled just as the launch finished: nobody will use it
                late(task)
        if not task.done():
            raise RuntimeError(f"browser did not start within {PAGE_TIMEOUT} s")
        self.session = task.result()

    async def _once(self, url: str, headers: dict | None) -> str:
        cm = None
        try:
            if self.session is None:
                await self._start()
            # the launch's own user agent, always: one identity per launch
            headers = {k: v for k, v in (headers or {}).items() if k.lower() != "user-agent"}
            async with asyncio.timeout(PAGE_TIMEOUT) as cm:
                status, body, *xhr = await self.session.fetch(url, headers)
        except asyncio.CancelledError:
            raise
        except TimeoutError as e:
            if (cm is None or not cm.expired()) and not _dead_socket(e):  # the page's own timeout (a missing element)
                raise RuntimeError(self._clean(e)) from None
            await self._close()  # a page that never finishes must not hold the lock for the whole search
            raise RuntimeError(f"page took over {PAGE_TIMEOUT} s" if cm is not None and cm.expired()
                               else self._clean(e)) from None
        except (Blocked, BrowserUnavailable) as e:  # same kind, text cleaned: errors[] and events quote it
            raise type(e)(redact(str(e), self.proxies)) from None
        except Exception as e:  # backend errors can quote the proxy URL with its password
            raise RuntimeError(self._clean(e)) from None
        return with_xhr(check(status, body or "", url), xhr[0] if xhr else [])

    def new_area(self, source: str) -> None:
        """search.run moves this source on to its next area: the next real load waits AREA_GAP more."""
        self.next_area.add(source)

    async def _pace(self, source: str | None, delay: tuple[float, float]) -> None:
        """Before a real load: count it against the hourly budget (first, so a spent one waits for nothing), then
        wait like a person would. Cache hits never get here."""
        if source:
            take_page(source)
        await self.sleep(random.uniform(*delay))
        if source in self.next_area:
            self.next_area.discard(source)
            await self.sleep(random.uniform(*AREA_GAP))

    async def get(self, url: str, delay: tuple[float, float] = (2.0, 4.0), headers: dict | None = None) -> str:
        await self._pace(_SOURCE_OF_HOST.get(urlsplit(url).netloc), delay)
        async with self.lock:
            try:
                return await self._once(url, headers)
            except Blocked:
                if self.mode != "retry" or not self.proxies:
                    raise
                old = where(self._proxy())
                self.index += 1
                log.info("flats: blocked via %s, once more via %s", old, where(self._proxy()))
                await self._close()
                return await self._once(url, headers)

    async def resolve(self, site: str, area: str, mode: str, city: str = "", names=(), delay: tuple[float, float] = (2.0, 4.0)) -> str:
        """The site's own results URL for the area, found through its home-page search box (nodriver only)."""
        if not self.can_resolve:
            raise BrowserUnavailable("finding an area's URL needs flats_browser nodriver")
        await self._pace(site, delay)
        async with self.lock:
            cm = None
            try:
                if self.session is None:
                    await self._start()
                if not hasattr(self.session, "resolve"):
                    raise BrowserUnavailable("finding an area's URL needs flats_browser nodriver")
                async with asyncio.timeout(RESOLVE_TIMEOUT) as cm:
                    return await self.session.resolve(site, area, mode, city, names)
            except asyncio.CancelledError:
                raise
            except TimeoutError as e:
                if (cm is None or not cm.expired()) and not _dead_socket(e):
                    raise RuntimeError(self._clean(e)) from None
                await self._close()
                raise RuntimeError(f"area lookup took over {RESOLVE_TIMEOUT} s" if cm is not None and cm.expired()
                                   else self._clean(e)) from None
            except (Blocked, BrowserUnavailable, LookupError) as e:
                raise type(e)(redact(str(e), self.proxies)) from None
            except Exception as e:
                raise RuntimeError(self._clean(e)) from None
