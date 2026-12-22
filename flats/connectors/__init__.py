"""Site connectors: the hub signs in to a property site with each person's own account and reveals owner contacts.

A connector is a module with `NAME` and async `start_login(phone)` and `continue_login(state, answer)` (each a `step`),
`check(jar)` ({"signed_in", "plan"}) and `reveal(jar, listing)` (a `contact`, or raises `RevealError`); a new site is
a new module added to CONNECTORS. Hard rules every connector follows:
- never solve, bypass or fake a captcha, an OTP, a browser fingerprint or any bot check: a captcha is fetched and shown
  to the person, an OTP comes from the person, a fingerprint field is sent empty;
- a refusal (403/406/429, a challenge page, a reply it does not understand) raises `Refused`; the caller marks the
  connection blocked and nothing retries in a loop;
- plain aiohttp, at least GAP seconds between two calls to one site;
- the cookie jar never leaves the backend: errors carry a status and a path, never a cookie, header or body.

A jar is `{"cookies": [[name, value, domain, path], ...], "phone": "<10 digits>"}`, stored as JSON in app.db."""
from __future__ import annotations

import asyncio
import json
import time
from http.cookies import CookieError, SimpleCookie
from urllib.parse import urlsplit

import aiohttp
from yarl import URL

from flats.sources import UA

GAP = 3.0
sleep = asyncio.sleep
clock = time.monotonic
_last: dict[str, float] = {}
_locks: dict[str, asyncio.Lock] = {}
_CHALLENGE = ("cf-chl", "challenge-platform", "just a moment...", "we'll be back soon", "access denied",
              "captcha-delivery", "px-captcha")


class Refused(Exception):
    """The site refused the hub. The message is a plain reason, safe to show and store."""


class SignedOut(Refused):
    """A 401: the saved session has ended (during a sign-in it is a refusal like any other)."""


class LoginError(Exception):
    """Signing in cannot go on (wrong number, too many wrong codes). Plain message for the person."""


class RevealError(Exception):
    """kind: paywall | limit | needs_otp | pending | signed_out | blocked."""

    def __init__(self, kind: str, message: str):
        super().__init__(message)
        self.kind = kind


def step(ask: str | None, message: str, state: dict, captcha_image: str | None = None) -> dict:
    """ask None = signed in (state["jar"] is the session); "otp" / "captcha" = the person must answer."""
    return {"ask": ask, "captcha_image": captcha_image, "message": message, "state": state}


def contact(name, phone, said_role, virtual=False) -> dict:
    return {"name": name if isinstance(name, str) else None, "phone": str(phone),
            "said_role": said_role if said_role in ("owner", "agent", "builder") else None, "virtual": bool(virtual)}


def ten_digits(phone) -> str | None:
    """An Indian mobile number as 10 digits, or None."""
    d = "".join(ch for ch in str(phone or "") if ch.isdigit())
    if len(d) == 12 and d.startswith("91"):
        d = d[2:]
    elif len(d) == 11 and d.startswith("0"):
        d = d[1:]
    return d if len(d) == 10 else None


class Site:
    """One site's aiohttp session over a saved cookie jar, paced, refusals raised as `Refused`."""

    def __init__(self, name: str, jar: dict | None = None):
        self.name = name
        self.phone = (jar or {}).get("phone", "")
        self.jar = aiohttp.CookieJar()
        for row in (jar or {}).get("cookies", []):
            try:
                n, v, domain, path = row
                sc = SimpleCookie()
                sc[n] = v
                sc[n]["domain"], sc[n]["path"] = domain or "", path or "/"
                self.jar.update_cookies(sc, URL(f"https://{(domain or '').lstrip('.')}/"))
            except (TypeError, ValueError, KeyError, CookieError):
                continue  # a bad stored row only loses that cookie
        self.session: aiohttp.ClientSession | None = None

    async def __aenter__(self):
        self.session = aiohttp.ClientSession(
            cookie_jar=self.jar, timeout=aiohttp.ClientTimeout(total=30),
            headers={"User-Agent": UA, "Accept-Language": "en-IN,en;q=0.9"})
        return self

    async def __aexit__(self, *exc):
        await self.session.close()

    def cookie(self, name: str) -> str | None:
        return next((c.value for c in self.jar if c.key == name and c.value), None)

    def saved(self) -> dict:
        return {"cookies": [[c.key, c.value, c["domain"], c["path"] or "/"] for c in self.jar], "phone": self.phone}

    async def call(self, method: str, url: str, kind: str = "json", **kw):
        """kind json -> parsed JSON (anything else is Refused "unknown reply"), text -> str, bytes -> (type, bytes)."""
        lock = _locks.setdefault(self.name, asyncio.Lock())
        async with lock:
            wait = GAP - (clock() - _last.get(self.name, float("-inf")))
            if wait > 0:
                await sleep(wait)
            _last[self.name] = clock()
        path = urlsplit(url).path
        async with self.session.request(method, url, **kw) as r:
            raw = await r.read()
            ctype = r.headers.get("Content-Type", "")
            status = r.status
        if status == 401:
            raise SignedOut(f"401 from {path}")
        if status in (403, 406, 429):
            raise Refused(f"{status} from {path}")
        if kind == "bytes":
            if status != 200:
                raise Refused(f"{status} from {path}")
            return ctype.split(";")[0] or "image/png", raw
        text = raw.decode("utf-8", errors="replace")
        if any(m in text[:5000].lower() for m in _CHALLENGE):
            raise Refused(f"challenge page from {path}")
        if status >= 400:
            raise Refused(f"{status} from {path}")
        if kind == "text":
            return text
        try:
            return json.loads(text)
        except ValueError:
            raise Refused(f"unknown reply from {path}") from None


def refusing_site(name: str, login_url: str, label: str):
    """The four functions of a site that refuses the hub outright (99acres, Housing.com)."""
    async def start_login(phone: str) -> dict:
        async with Site(name) as s:
            try:
                await s.call("GET", login_url, "text")
            except Refused:
                raise Refused("This site refuses the hub") from None
        raise LoginError(f"Signing in to {label} from the hub is not supported; it stays import-only.")

    async def continue_login(state: dict, answer: str) -> dict:
        raise LoginError(f"Signing in to {label} from the hub is not supported.")

    async def check(jar: dict) -> dict:
        return {"signed_in": False, "plan": None}

    async def reveal(jar: dict, listing) -> dict:
        raise RevealError("blocked", "This site refuses the hub")

    return start_login, continue_login, check, reveal


def get(site: str):
    from flats.connectors import acres99, housing, magicbricks, nobroker
    return {m.NAME: m for m in (nobroker, magicbricks, acres99, housing)}.get(site)


SITES = ("nobroker", "magicbricks", "acres99", "housing")
REVEALS = ("nobroker", "magicbricks")  # the hub can fetch a contact here; elsewhere the person types it in
