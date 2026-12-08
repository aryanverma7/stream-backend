"""BrowserFetcher: the Http interface (`async with`, `get(url, delay, headers) -> str`) over a real browser,
for sites that refuse plain aiohttp. Config `flats_browser`: off | camoufox | nodriver. Both are optional
installs, never in requirements.txt. The browser starts on the first real get(), so a search answered from
cached_page() launches nothing. Blocks raise Blocked exactly like Http; the hub never solves a captcha.

Proxies (`flats_proxies`: a list or comma/space separated text, or one rotating endpoint) are
scheme://user:pass@host:port. `flats_proxy_mode` sticky = one proxy for the whole fetcher (one search),
retry = move to the next one (relaunch) once after a Blocked. Only host:port is ever logged."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import random
import re
from urllib.parse import unquote, urlsplit

from core.config import config
from core.logger import get_logger
from flats.sources import Blocked

log = get_logger("flats")
MODES = ("off", "camoufox", "nodriver")
# Challenge pages only: these phrases count in the <title> or in a short page (a real results page is long
# and may well load a recaptcha script), the markers anywhere.
_WALL = re.compile(r"we'll be back soon|access denied|just a moment|attention required|captcha|are you a robot|"
                   r"verify you are human|security check|request unsuccessful", re.I)
_MARKER = re.compile(r"cf-challenge|cf_chl_opt|id=.?px-captcha|_Incapsula_Resource", re.I)
_TITLE = re.compile(r"<title[^>]*>([^<]*)", re.I)
SHORT_PAGE = 3000
_USERINFO = re.compile(r"(?<=://)[^/@\s]+@")


class BrowserUnavailable(Exception):
    """flats_browser names a backend whose package is not installed (or cannot do what is asked)."""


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


def _wall(body: str) -> bool:
    title = _TITLE.search(body)
    return bool(_MARKER.search(body[:20000]) or (title and _WALL.search(title.group(1)))
                or (len(body) < SHORT_PAGE and _WALL.search(body)))


def check(status: int | None, body: str, url: str) -> str:
    """Http._once's block rules plus the browser walls: raise Blocked, else the body."""
    path = url.split("?")[0]
    if status in (403, 406, 429) or not body.strip() or _wall(body):
        raise Blocked(f"{status or 'page'} from {path}")
    if status and status >= 400:
        raise RuntimeError(f"HTTP {status} from {path}")
    return body


# A backend: async launch(proxy: str | None) -> session with async fetch(url, headers) -> (status, html)
# and async close().
class _Camoufox:
    def __init__(self, cm, browser):
        self.cm, self.browser, self.page = cm, browser, None

    @classmethod
    async def launch(cls, proxy):
        try:
            from camoufox.async_api import AsyncCamoufox
        except ImportError:
            raise BrowserUnavailable("flats_browser is camoufox but it is not installed: pip install 'camoufox[geoip]'") from None
        # geoip=True: locale, timezone and position follow the proxy's exit IP
        cm = AsyncCamoufox(headless=True, proxy=_split(proxy) if proxy else None, geoip=bool(proxy), humanize=True)
        try:
            browser = await cm.__aenter__()
        except BaseException:  # a launch cancelled or failed half way must not leave Firefox running
            with contextlib.suppress(Exception):
                await cm.__aexit__(None, None, None)
            raise
        return cls(cm, browser)

    async def fetch(self, url, headers):
        if self.page is None:
            self.page = await self.browser.new_page()
        await self.page.set_extra_http_headers(headers or {})
        r = await self.page.goto(url, wait_until="domcontentloaded", timeout=60000)
        return (r.status if r else None), await self.page.content()

    async def close(self):
        try:
            if self.page is not None:
                await self.page.close()
        finally:
            await self.cm.__aexit__(None, None, None)


class _Nodriver:
    def __init__(self, browser):
        self.browser = browser

    @classmethod
    async def launch(cls, proxy):
        try:
            import nodriver
        except ImportError:
            raise BrowserUnavailable("flats_browser is nodriver but it is not installed: pip install nodriver") from None
        if proxy and urlsplit(proxy if "://" in proxy else "http://" + proxy).username:
            raise BrowserUnavailable("nodriver cannot use a proxy with a password; use camoufox")
        # ponytail: Chrome takes no proxy geo; en-IN fits Indian exit IPs only. camoufox if that matters.
        args = ["--lang=en-IN"] + ([f"--proxy-server={_split(proxy)['server']}"] if proxy else [])
        return cls(await nodriver.start(headless=True, browser_args=args))

    async def fetch(self, url, headers):  # nodriver exposes no status code: check() reads the page
        tab = await self.browser.get(url)
        return None, await tab.get_content()

    async def close(self):
        self.browser.stop()


BACKENDS = {"camoufox": _Camoufox.launch, "nodriver": _Nodriver.launch}


def enabled() -> bool:
    return config.get("flats_browser", "off") in BACKENDS


class BrowserFetcher:
    def __init__(self, backend: str | None = None, proxies=None, proxy_mode: str | None = None,
                 sleep=asyncio.sleep, launch=None):
        backend = backend or config.get("flats_browser", "off")
        if launch is None and backend not in BACKENDS:
            raise BrowserUnavailable(f"flats_browser {backend!r} is not one of {', '.join(MODES)}")
        if launch is None and importlib.util.find_spec(backend) is None:
            raise BrowserUnavailable(f"flats_browser is {backend} but it is not installed on this machine")
        self.launch = launch or BACKENDS[backend]
        self.proxies = proxy_list(config.get("flats_proxies", []) if proxies is None else proxies)
        self.mode = proxy_mode or config.get("flats_proxy_mode", "sticky")
        self.sleep = sleep
        self.index = random.randrange(len(self.proxies)) if self.proxies else 0
        self.session = None
        # ponytail: one page, one lock: sources share the fetcher one page at a time. A page per fetch if
        # several browser sources ever need to run side by side.
        self.lock = asyncio.Lock()

    def _proxy(self) -> str | None:
        return self.proxies[self.index % len(self.proxies)] if self.proxies else None

    def _clean(self, e: Exception) -> str:
        s = _USERINFO.sub("", f"{type(e).__name__}: {e}")
        for p in self.proxies:
            u = urlsplit(p if "://" in p else "http://" + p)
            for secret in {x for raw in (u.username, u.password) if raw for x in (raw, unquote(raw))}:
                s = s.replace(secret, "***")
        return s

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        async with self.lock:
            await self._close()

    async def _close(self):
        s, self.session = self.session, None
        if s is not None:
            try:
                await s.close()
            except Exception as e:  # a browser that will not close must not hide the search's own error
                log.warning("flats: browser close failed: %s", self._clean(e))

    async def _once(self, url: str, headers: dict | None) -> str:
        try:
            if self.session is None:
                log.info("flats: starting browser via %s", where(self._proxy()))
                self.session = await self.launch(self._proxy())
            status, body = await self.session.fetch(url, headers)
        except (Blocked, BrowserUnavailable, asyncio.CancelledError):
            raise
        except Exception as e:  # backend errors can quote the proxy URL with its password
            raise RuntimeError(self._clean(e)) from None
        return check(status, body or "", url)

    async def get(self, url: str, delay: tuple[float, float] = (2.0, 4.0), headers: dict | None = None) -> str:
        await self.sleep(random.uniform(*delay))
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
