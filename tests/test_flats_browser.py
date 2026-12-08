"""Flat finder: BrowserFetcher with a fake backend (no real browser is ever started here)."""
import asyncio
import logging
from types import SimpleNamespace

import pytest

from core import db
from core.config import config
from flats import browser, search
from flats.browser import BrowserFetcher, BrowserUnavailable
from flats.models import Listing
from flats.sources import Blocked, cached_page

PAGE = "<html><body>" + "listing " * 50 + "</body></html>"
P1 = "http://alice:hunter2@p1.example:8001"
P2 = "http://bob:swordfish@p2.example:8002"
pytestmark = pytest.mark.asyncio  # the one sync test only warns


@pytest.fixture(autouse=True)
def _db(tmp_path):
    db.use_path_for_tests(tmp_path / "flats.db")


async def _nosleep(_):
    pass


class Fake:
    """Records launches; answers each fetch with the next (status, body) from `answers`, or raises it."""

    def __init__(self, answers=()):
        self.answers, self.launched, self.closed, self.urls = list(answers), [], 0, []

    async def launch(self, proxy):
        self.launched.append(proxy)
        return self

    async def fetch(self, url, headers):
        self.urls.append(url)
        a = self.answers.pop(0) if self.answers else (200, PAGE)
        if isinstance(a, BaseException):
            raise a
        return a

    async def close(self):
        self.closed += 1


def fetcher(fake, **kw):
    kw.setdefault("proxies", [])
    return BrowserFetcher(launch=fake.launch, sleep=_nosleep, **kw)


async def test_a_cache_hit_launches_nothing():
    from flats import store
    url = "https://www.99acres.com/search?x=1"
    store.page_put(url, [Listing(source="acres99", id="1", url="https://x", mode="rent", price=30000, bhk=2).to_dict()])
    fake = Fake()
    async with fetcher(fake) as b:
        got = await cached_page(b, url, lambda html: [], (0, 0))
    assert [l.id for l in got] == ["1"] and fake.launched == [] and fake.closed == 0


async def test_launches_once_lazily_and_closes_on_exit():
    fake = Fake()
    async with fetcher(fake) as b:
        assert fake.launched == []
        assert await b.get("https://a/1", (0, 0)) == PAGE
        await b.get("https://a/2", (0, 0))
    assert len(fake.launched) == 1 and fake.closed == 1


async def test_closes_on_error_and_on_cancel():
    fake = Fake([ValueError("boom")])
    with pytest.raises(RuntimeError, match="boom"):
        async with fetcher(fake) as b:
            await b.get("https://a/1", (0, 0))
    assert fake.closed == 1

    fake = Fake()
    gate = asyncio.Event()

    async def hang(url, headers):
        await gate.wait()
    fake.fetch = hang

    async def go():
        async with fetcher(fake) as b:
            await b.get("https://a/1", (0, 0))
    t = asyncio.ensure_future(go())
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert fake.closed == 1


@pytest.mark.parametrize("answer", [
    (403, PAGE), (406, PAGE), (429, PAGE), (200, ""), (200, "   "),
    (200, "<title>Access Denied</title>"), (None, "<title>Just a moment...</title>"),
    (200, "<div id=px-captcha></div>"), (200, "We'll be back soon!"),
])
async def test_walls_raise_blocked(answer):
    """Challenge pages only (see test_a_normal_page_with_recaptcha_is_not_a_wall)."""
    async with fetcher(Fake([answer])) as b:
        with pytest.raises(Blocked):
            await b.get("https://a/1?secret=q", (0, 0))


async def test_sticky_keeps_one_proxy_and_never_retries():
    fake = Fake([(403, PAGE)])
    async with fetcher(fake, proxies=[P1, P2], proxy_mode="sticky") as b:
        with pytest.raises(Blocked):
            await b.get("https://a/1", (0, 0))
        await b.get("https://a/2", (0, 0))
        await b.get("https://a/3", (0, 0))
    assert len(fake.launched) == 1 and len(fake.urls) == 3


async def test_retry_rotates_once_after_a_block_only():
    fake = Fake([(200, PAGE), (403, PAGE), (200, PAGE)])
    async with fetcher(fake, proxies=[P1, P2], proxy_mode="retry") as b:
        await b.get("https://a/1", (0, 0))
        assert len(fake.launched) == 1  # no block, no rotation
        await b.get("https://a/2", (0, 0))
    assert fake.launched[0] != fake.launched[1] and len(fake.launched) == 2 and fake.closed == 2

    fake = Fake([(403, PAGE), (429, PAGE), (200, PAGE)])
    async with fetcher(fake, proxies=[P1, P2], proxy_mode="retry") as b:
        with pytest.raises(Blocked):  # one rotation, then the block stands
            await b.get("https://a/1", (0, 0))
    assert len(fake.urls) == 2


async def test_one_rotating_endpoint_from_text_config():
    fake = Fake([(403, PAGE)])
    async with fetcher(fake, proxies=P1, proxy_mode="retry") as b:
        await b.get("https://a/1", (0, 0))
    assert fake.launched == [P1, P1]  # relaunched: a rotating gateway hands out a new exit


async def test_no_credentials_in_logs_or_errors(caplog):
    caplog.set_level(logging.DEBUG)
    fake = Fake([(403, PAGE), ConnectionError(f"proxy {P2} refused, password swordfish")])
    async with fetcher(fake, proxies=[P1, P2], proxy_mode="retry") as b:
        with pytest.raises(RuntimeError) as e:
            await b.get("https://a/1", (0, 0))
    text = caplog.text + str(e.value)
    for secret in ("alice", "hunter2", "bob", "swordfish"):
        assert secret not in text
    assert "p1.example:8001" in caplog.text or "p2.example:8002" in caplog.text


async def test_missing_package_is_browser_unavailable(monkeypatch):
    import builtins
    real = builtins.__import__

    def no(name, *a, **k):
        if name.split(".")[0] in ("camoufox", "nodriver"):
            raise ImportError(name)
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", no)
    for backend in ("camoufox", "nodriver"):
        with pytest.raises(BrowserUnavailable, match=backend):
            await browser.BACKENDS[backend](None)
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: None)
    for backend in ("camoufox", "nodriver"):
        with pytest.raises(BrowserUnavailable, match=backend):
            BrowserFetcher(backend=backend, proxies=[])
    with pytest.raises(BrowserUnavailable):
        BrowserFetcher(backend="off", proxies=[])


def test_only_browser_sources_get_the_browser(monkeypatch):
    http, b = object(), object()
    assert search.fetcher_for(SimpleNamespace(BROWSER=True), http, b) is b
    assert search.fetcher_for(SimpleNamespace(), http, b) is http
    assert search.fetcher_for(SimpleNamespace(BROWSER=True), http, None) is http
    monkeypatch.setitem(config._data, "flats_browser", "off")
    assert not browser.enabled() and search.browser_fetcher().__class__.__name__ == "nullcontext"
    monkeypatch.setitem(config._data, "flats_browser", "camoufox")
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: object())
    assert isinstance(search.browser_fetcher(), BrowserFetcher)
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: None)
    assert search.browser_fetcher().__class__.__name__ == "nullcontext"  # not installed: search without it


@pytest.mark.parametrize("body", [
    PAGE.replace("<body>", '<head><title>2 BHK flats</title><script src="https://www.google.com/recaptcha/api.js">'
                 '</script></head><body>' + "x" * browser.SHORT_PAGE),
    "<title>Flats</title>" + "listing " * 500 + "solve the captcha to log in",
])
async def test_a_normal_page_with_recaptcha_is_not_a_wall(body):
    async with fetcher(Fake([(200, body)])) as b:
        assert await b.get("https://a/1", (0, 0)) == body


async def test_concurrent_gets_share_one_launch_one_at_a_time():
    active, peak = 0, 0

    class Slow(Fake):
        async def fetch(self, url, headers):
            nonlocal active, peak
            active += 1
            peak = max(peak, active)
            await asyncio.sleep(0.01)
            active -= 1
            return await super().fetch(url, headers)
    fake = Slow()
    async with fetcher(fake) as b:
        await asyncio.gather(*(b.get(f"https://a/{i}", (0, 0)) for i in range(4)))
    assert peak == 1 and len(fake.launched) == 1 and fake.closed == 1


async def test_percent_encoded_credentials_are_decoded_and_redacted(caplog):
    proxy = "http://us%40er:p%40ss%3Aw0rd@p3.example:8003"
    assert browser._split(proxy) == {"server": "http://p3.example:8003", "username": "us@er", "password": "p@ss:w0rd"}
    caplog.set_level(logging.DEBUG)
    fake = Fake([ConnectionError("auth us@er / p@ss:w0rd (raw us%40er p%40ss%3Aw0rd) failed")])
    async with fetcher(fake, proxies=[proxy]) as b:
        with pytest.raises(RuntimeError) as e:
            await b.get("https://a/1", (0, 0))
    for secret in ("us@er", "p@ss:w0rd", "us%40er", "p%40ss%3Aw0rd"):
        assert secret not in caplog.text + str(e.value)


async def test_cancelled_camoufox_launch_closes_the_context(monkeypatch):
    import sys
    import types
    exits = []

    class Cm:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            await asyncio.sleep(10)

        async def __aexit__(self, *a):
            exits.append(a)
    mod = types.ModuleType("camoufox.async_api")
    mod.AsyncCamoufox = Cm
    monkeypatch.setitem(sys.modules, "camoufox", types.ModuleType("camoufox"))
    monkeypatch.setitem(sys.modules, "camoufox.async_api", mod)
    t = asyncio.ensure_future(browser.BACKENDS["camoufox"](None))
    await asyncio.sleep(0)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert len(exits) == 1


async def test_badly_encoded_proxies_are_dropped_without_echo(caplog):
    caplog.set_level(logging.DEBUG)
    bad = ["http://carol:zq#xk1@p4.example:8004", "http://carol:zq/xk2@p4.example:8004",
           "http://carol:zq?xk3@p4.example:8004", "http://carol:zqxk4@:8004", "http://carol:zqxk5@p4.example:x"]
    assert browser.proxy_list(bad + [P1]) == [P1]
    assert browser.proxy_list(" , ".join(bad)) == []
    assert all(browser.where(p) == "unreadable proxy" for p in bad)
    fake = Fake()
    async with fetcher(fake, proxies=bad) as b:
        await b.get("https://a/1", (0, 0))
    assert fake.launched == [None]
    for secret in ("carol", "zq", "xk1", "xk2", "xk3", "zqxk4", "zqxk5"):
        assert secret not in caplog.text
    assert "#1" in caplog.text and "#5" in caplog.text
