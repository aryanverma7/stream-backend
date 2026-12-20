"""Flat finder: BrowserFetcher with a fake backend (no real browser is ever started here)."""
import asyncio
import json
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
# Housing's IP-block page (2026-12-10, trimmed): HTTP 200 and long enough to pass the short-page rule
HOUSING_BLOCK = ("<html><head><title>Security Alert</title><style>" + "body{margin:0}" * 300 + "</style></head><body>"
                 "<h1>Request Blocked</h1><p>Use of bots or scrapers is not allowed.</p>"
                 "<p>Block Reference ID: 0a1b2c3d</p></body></html>")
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
    (200, "<div id=px-captcha></div>"), (200, "We'll be back soon!"), (200, HOUSING_BLOCK),
    (200, HOUSING_BLOCK.replace("Security Alert", "Housing")),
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


PROVIDERS = [
    ("http://user-country-in-session-ab12:p%40ss@gate.example:8000", "http://gate.example:8000",
     "user-country-in-session-ab12", "p@ss"),
    ("customer-USER-cc-in-sessid-x_1:pw9.z@pr.example:7777", "http://pr.example:7777",
     "customer-USER-cc-in-sessid-x_1", "pw9.z"),
    ("socks5://u.s_e-r9:Secr3t@s5.example:1080", "socks5://s5.example:1080", "u.s_e-r9", "Secr3t"),
]


@pytest.mark.parametrize("proxy,server,user,pw", PROVIDERS)
async def test_provider_style_proxies_parse_and_pass_through(proxy, server, user, pw):
    assert browser.proxy_list([proxy]) == [proxy]
    assert browser._split(proxy) == {"server": server, "username": user, "password": pw}
    assert browser.where(proxy) == server.split("://")[1]


@pytest.mark.parametrize("proxy,server,user,pw", PROVIDERS)
async def test_provider_credentials_never_reach_logs_or_errors(proxy, server, user, pw, caplog):
    caplog.set_level(logging.DEBUG)
    raw_user, raw_pw = proxy.split("://")[-1].split("@")[0].split(":")
    bare = proxy.split("://")[-1]
    leak = f"via {proxy} / http://{bare} user {user} pass {pw} raw {raw_user}:{raw_pw}"
    for err in (ConnectionError(leak), Blocked(leak), BrowserUnavailable(leak)):
        async with fetcher(Fake([err]), proxies=[proxy]) as b:
            with pytest.raises(Exception) as e:
                await b.get("https://a/1", (0, 0))
        assert type(e.value) is (RuntimeError if isinstance(err, ConnectionError) else type(err))
        text = caplog.text + str(e.value)
        for secret in (proxy, user, pw, raw_user, raw_pw):
            assert secret not in text
    assert server.split("://")[1] in caplog.text


def test_short_credentials_only_lose_their_userinfo():
    p = "http://ab:c@h.example:1"
    out = browser.redact("ab:c@h.example:1 failed; abc table, c drive, http://ab:c@h.example:1", [p])
    assert out == "h.example:1 failed; abc table, c drive, ***"


def _fake_module(monkeypatch, name, **attrs):
    import sys
    import types
    mod = types.ModuleType(name)
    mod.__dict__.update(attrs)
    monkeypatch.setitem(sys.modules, name, mod)


async def test_camoufox_launches_en_in_and_kolkata(monkeypatch):
    seen = {}

    class Page:
        def on(self, *a):
            pass

        async def set_extra_http_headers(self, h):
            pass

        async def goto(self, url, **kw):
            return SimpleNamespace(status=200)

        async def wait_for_load_state(self, *a, **kw):
            pass

        async def content(self):
            return PAGE

    class Browser:
        async def new_page(self, **kw):
            seen["page"] = kw
            return Page()

    class Cm:
        def __init__(self, **kw):
            seen["launch"] = kw

        async def __aenter__(self):
            return Browser()

        async def __aexit__(self, *a):
            pass
    _fake_module(monkeypatch, "camoufox")
    _fake_module(monkeypatch, "camoufox.async_api", AsyncCamoufox=Cm)
    s = await browser.BACKENDS["camoufox"](PROVIDERS[0][0])
    assert await s.fetch("https://a/1", {}) == (200, PAGE, [])
    assert seen["launch"]["locale"] == "en-IN" and seen["launch"]["proxy"] == browser._split(PROVIDERS[0][0])
    assert seen["page"] == {"locale": "en-IN", "timezone_id": "Asia/Kolkata"}


async def test_nodriver_launches_en_in_kolkata_with_chromes_own_user_agent(monkeypatch):
    seen = {"cdp": []}

    class Tab:
        async def send(self, cmd):
            seen["cdp"].append(cmd)

        def add_handler(self, *a):
            pass

        async def get(self, url):
            pass

        async def sleep(self, s):
            pass

        async def get_content(self):
            return PAGE

    class Br:
        async def get(self, url):
            return Tab()

    async def start(**kw):
        seen["start"] = kw
        return Br()
    cdp = SimpleNamespace(emulation=SimpleNamespace(set_timezone_override=lambda tz: ("tz", tz)),
                          network=SimpleNamespace(enable=lambda: ("net",), ResponseReceived=object,
                                                  get_response_body=lambda rid: ("body", rid)))
    _fake_module(monkeypatch, "nodriver", start=start, cdp=cdp)
    s = await browser.BACKENDS["nodriver"]("http://p5.example:8005")
    assert await s.fetch("https://a/1", {}) == (None, PAGE, [])
    args = seen["start"]["browser_args"]
    assert "--lang=en-IN" in args and "--proxy-server=http://p5.example:8005" in args
    assert not any(a.startswith("--user-agent") for a in args)
    assert ("tz", "Asia/Kolkata") in seen["cdp"]
    assert seen["start"]["headless"] is False  # default: a window, the sites refuse headless Chrome
    monkeypatch.setitem(config._data, "flats_browser_headless", True)
    await browser.BACKENDS["nodriver"](None)
    assert seen["start"]["headless"] is True
    await browser._Nodriver.launch(None, headless=False)  # the probe's override wins over config
    assert seen["start"]["headless"] is False


def test_nodriver_noise_filter_drops_only_the_unparsable_event(caplog):
    import logging
    lg = logging.getLogger("nodriver.core.connection")
    browser.quiet_nodriver()
    with caplog.at_level(logging.INFO, logger="nodriver"):
        try:
            raise KeyError("localNetworkAccessRequestPolicy")
        except KeyError:
            lg.info("KeyError during parsing of json from event", exc_info=True)
        try:
            raise KeyError("somethingElse")
        except KeyError:
            lg.info("KeyError during parsing of json from event", exc_info=True)
        lg.warning("websocket closed")
    assert [r.getMessage() for r in caplog.records] == ["KeyError during parsing of json from event", "websocket closed"]
    assert caplog.records[0].exc_info[1].args == ("somethingElse",)


def test_browser_probe_helpers():
    import importlib.util
    spec = importlib.util.spec_from_file_location("browser_probe", Path(__file__).parent.parent / "scripts" / "browser_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert str(probe.default_out("https://www.99acres.com/x?y=1", 0)).startswith("probe-www.99acres.com-")
    t = probe.table([{"mode": "headless", "status": 403, "html": 900, "blocked": True, "xhr": 2, "wanted": 1,
                      "title": "Access Denied"}, {"mode": "window", "error": "boom"}])
    assert "Access Denied" in t and "403" in t and len(t.splitlines()) == 3


def test_browser_probe_saves_wanted_xhr_bodies(tmp_path):
    import base64
    import importlib.util
    spec = importlib.util.spec_from_file_location("browser_probe", Path(__file__).parent.parent / "scripts" / "browser_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    assert probe.save_body(tmp_path, 0, ('{"a": 1}', False)) == "xhr-0.json"
    assert probe.save_body(tmp_path, 1, (base64.b64encode(b'{"b": 2}').decode(), True)) == "xhr-1.json"
    assert (tmp_path / "xhr-0.json").read_text() == '{"a": 1}' and (tmp_path / "xhr-1.json").read_text() == '{"b": 2}'


def test_housing_search_results_xhr_is_captured():
    from flats import browser
    assert browser.wanted_xhr("https://mightyzeus-mum.housing.com/api/gql/stale?apiName=SEARCH_RESULTS&emittedFrom=x")
    assert not browser.wanted_xhr("https://mightyzeus-mum.housing.com/api/gql?apiName=GET_CITY_CLUSTER")


def test_resolve_probe_helpers():
    import importlib.util
    spec = importlib.util.spec_from_file_location("resolve_probe", Path(__file__).parent.parent / "scripts" / "resolve_probe.py")
    probe = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(probe)
    page = ('<input type="hidden" name="city"><input type="text" style="display: none" placeholder="Search">'
            '<input type="email" placeholder="area"><input id="x"><input type="search" aria-label="Enter locality">')
    inputs = probe.inputs_from_html(page)
    assert len(inputs) == 5 and probe.pick_input(inputs) == (4, "aria 'Enter locality'")
    assert probe.pick_input(probe.inputs_from_html('<input type="hidden"><input id="q"/>')) == (1, "first visible text input")
    assert probe.pick_input(probe.inputs_from_html('<input type="checkbox">'))[0] is None
    box = ('<ul role="listbox"><li><b>Horamavu</b> Agara, Bangalore</li><li>Horamavu,<br>Bengaluru</li>'
           '<li>Hormavu <ul><li>inner</li></ul> tail</li><div role="option">KR Puram</div></ul>')
    texts = probe.suggestion_texts(box)
    assert texts == ["Horamavu Agara, Bangalore", "Horamavu, Bengaluru", "Hormavu inner tail", "inner", "KR Puram"]
    # the box itself is never an item, like box.querySelectorAll in MARK_OPTION_JS (descendants only)
    assert probe.suggestion_texts('<div role="option">KR Puram<span role="option">A</span><li>B</li></div>') == ["A", "B"]
    assert probe.suggestion_texts('<li role="option">KR Puram</li>') == []
    assert probe.match_suggestion(texts, "horamavu-agara") == 0
    assert probe.match_suggestion(texts, "kr-puram") == 4
    assert probe.match_suggestion(texts, "Whitefield") is None and probe.match_suggestion(texts, "") is None
    assert probe.starred("https://www.99acres.com/api-aggregator/autocomplete?x") and not probe.starred("https://x/a.js")


async def test_an_empty_page_is_never_cached_from_either_fetcher():
    from flats import store
    url = "https://housing.com/in/buy/pune/baner-gid/"
    async with fetcher(Fake([(200, PAGE)])) as b:
        assert await cached_page(b, url, lambda body: [], (0, 0)) == []
    assert store.page_get(url) is None

    class Plain:
        async def get(self, url, delay):
            return PAGE
    assert await cached_page(Plain(), url, lambda body: [], (0, 0)) == [] and store.page_get(url) is None


import re
from pathlib import Path

_DATA_EXT = {".json", ".html", ".txt", ".snap", ".ambr", ".golden", ".xml", ".csv"}
_USERINFO = re.compile(r"[a-z][a-z0-9+.-]*://[^\s/@:'\"<>]+:[^\s/@'\"<>]+@", re.I)


def _guard_files(root):
    """tests/fixtures/** plus data-type snapshot/golden files; never code, caches or this file."""
    def code(f):
        return f.suffix in (".py", ".pyc") or "__pycache__" in f.parts or f.resolve() == Path(__file__).resolve()
    files = [f for f in (root / "fixtures").rglob("*") if f.is_file()]
    files += [f for f in root.rglob("*") if f.is_file() and f.suffix in _DATA_EXT
              and any("snapshot" in p or "golden" in p for p in f.relative_to(root).parts)]
    return sorted({f for f in files if not code(f)})


def _credential_leaks(files, creds=()):
    leaks = []
    for f in files:
        raw = f.read_bytes()
        text = raw.decode("latin-1")
        if _USERINFO.search(text):
            leaks.append((f, "userinfo"))
        for u, p in creds:
            if f"{u}:{p}@" in text:
                leaks.append((f, f"{u}:{p}@"))
            # bare names only in text files and from 5 characters: "bob" turns up in any PNG's bytes
            if b"\0" not in raw:
                leaks += [(f, s) for s in (u, p) if len(s) >= 5 and s in text]
    return leaks


def test_no_proxy_credentials_in_fixtures_or_outputs():
    from urllib.parse import unquote
    tests = Path(__file__).parent
    creds = set()
    for f in tests.glob("test_flats_browser*.py"):
        for u, p in re.findall(r"""["'](?:[a-z0-9]+://)?([^\s"':/@]+):([^\s"'@]+)@[^\s"']*:\w+["']""", f.read_text()):
            creds |= {(u, p), (unquote(u), unquote(p))}
    assert {("alice", "hunter2"), ("customer-USER-cc-in-sessid-x_1", "pw9.z")} <= creds
    files = _guard_files(tests)
    assert files and not any(f.suffix in (".py", ".pyc") for f in files)
    assert _credential_leaks(files, creds) == []


def test_credential_guard_catches_planted_fixture_and_ignores_test_modules(tmp_path):
    planted = "http://plantuser:plantpass@proxy.example:8080"
    (tmp_path / "fixtures").mkdir()
    (tmp_path / "fixtures" / "page.html").write_text(f"<a href='{planted}'>")
    (tmp_path / "test_snapshot_x.py").write_text(f"URL = '{planted}'\n")
    (tmp_path / "golden").mkdir()
    (tmp_path / "golden" / "test_golden_y.py").write_text(f"URL = '{planted}'\n")
    files = _guard_files(tmp_path)
    assert files == [tmp_path / "fixtures" / "page.html"]
    assert _credential_leaks(files) == [(files[0], "userinfo")]


def test_pick_input_skips_the_property_code_box_and_prefers_the_locality_box():
    from flats.resolve import inputs_from_html, pick_input
    page = ('<input placeholder="City Name" type="text"><input placeholder="Search by Property Code" name="PROP_ID" type="text">'
            '<input placeholder="Enter Locality / Project / Society / Landmark" type="text">')
    assert pick_input(inputs_from_html(page)) == (2, "placeholder 'Enter Locality / Project / Society / Landmark'")
    # no locality box yet: the city box hints, the property-code box is never chosen
    assert pick_input(inputs_from_html(page.split("<input placeholder=\"Enter")[0]))[0] == 0
    assert pick_input(inputs_from_html('<input placeholder="Search by Property Code" type="text">'))[0] is None
    housing = '<input type="text" placeholder="Search for locality, landmark, project, or builder">'
    assert pick_input(inputs_from_html(housing))[0] == 0


class Resolver:
    def __init__(self, answer):
        self.answer, self.calls = answer, []

    async def resolve(self, site, area, mode, city="", names=()):
        self.calls.append((site, area, mode))
        self.names = names
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer


async def test_ensure_area_url_keeps_what_the_site_gave_and_asks_once():
    from flats import sources
    from flats.sources import area_url, ensure_area_url
    sources._resolve_failed.clear()
    good = "https://housing.com/rent/flats-for-rent-in-horamavu-agara-horamavu-bengaluru-P1vspalx3c9cl7b81"
    r = Resolver(good)
    await ensure_area_url(r, "housing", "Bengaluru", "Horamavu Agara", "rent")
    await ensure_area_url(r, "housing", "Bangalore", "horamavu agara", "rent")  # same city, same area: cached
    assert r.calls == [("housing", "Horamavu Agara", "rent")]
    assert area_url("housing", "Bengaluru", "Horamavu Agara", {"page": 2}, "rent") == good + "?page=2"
    assert area_url("housing", "Bengaluru", "Horamavu Agara", {}, "buy") is None  # a rent link never serves a buy search


async def test_ensure_area_url_refuses_a_wrong_host_area_or_mode_and_does_not_retry_for_an_hour():
    from flats import sources
    from flats.sources import area_url, ensure_area_url
    for url in ("https://evil.example/rent/horamavu-agara", "https://housing.com/rent/whitefield-x1",
                "https://housing.com/buy/horamavu-agara-x1", "https://housing.com/p/horamavu-agara-x1"):  # last: names no mode
        sources._resolve_failed.clear()
        r = Resolver(url)
        await ensure_area_url(r, "housing", "Bengaluru", "Horamavu Agara", "rent")
        await ensure_area_url(r, "housing", "Bengaluru", "Horamavu Agara", "rent")
        assert len(r.calls) == 1 and area_url("housing", "Bengaluru", "Horamavu Agara", {}, "rent") is None
    sources._resolve_failed.clear()
    r = Resolver(BrowserUnavailable("camoufox cannot"))  # a lookup that cannot run is logged, never a failed search
    await ensure_area_url(r, "acres99", "Bengaluru", "Horamavu Agara", "rent")
    assert r.calls == [("acres99", "Horamavu Agara", "rent")]
    assert area_url("acres99", "Bengaluru", "Horamavu Agara", {}, "rent") is None


async def test_ensure_area_url_takes_99acres_real_urls_and_logs_the_failed_check(caplog):
    from flats import sources
    from flats.sources import area_url, ensure_area_url
    for url in ("https://www.99acres.com/search/property/rent/horamavu-bangalore?city=22&locality=11328&preference=R&res_com=R",
                "https://www.99acres.com/property-for-rent-in-horamavu-bangalore-ffid"):
        sources._resolve_failed.clear()
        await ensure_area_url(Resolver(url), "acres99", "Bengaluru", "Horamavu", "rent")
        assert area_url("acres99", "Bengaluru", "Horamavu", {}, "rent").startswith(url.split("?")[0])
        db.get().execute("DELETE FROM flat_area_urls")
    sources._resolve_failed.clear()
    caplog.set_level("INFO")
    await ensure_area_url(Resolver("https://www.99acres.com/search/property/rent/whitefield-bangalore?city=22&locality=9"),
                          "acres99", "Bengaluru", "Horamavu", "rent")
    assert "url_names failed on /search/property/rent/whitefield-bangalore)" in caplog.text
    assert "locality=9" not in caplog.text


async def test_a_backend_that_cannot_look_up_launches_nothing(monkeypatch):
    fake = Fake()
    monkeypatch.setattr(browser.importlib.util, "find_spec", lambda name: object())  # pretend camoufox is installed
    async with BrowserFetcher(backend="camoufox", proxies=[], sleep=_nosleep) as b:
        b.launch = fake.launch
        with pytest.raises(BrowserUnavailable):
            await b.resolve("housing", "Horamavu Agara", "rent")
    assert fake.launched == []


async def test_ensure_area_url_lets_a_block_through_and_respects_the_owners_table():
    from flats import sources
    from flats.sources import ensure_area_url
    sources._resolve_failed.clear()
    with pytest.raises(Blocked):
        await ensure_area_url(Resolver(Blocked("403")), "acres99", "Bengaluru", "Horamavu Agara", "rent")
    config._data["flats_area_urls"] = {"bangalore|horamavu-agara": {"acres99": "https://www.99acres.com/x?preference=R"}}
    r = Resolver("https://www.99acres.com/never")
    await ensure_area_url(r, "acres99", "Bengaluru", "Horamavu Agara", "rent")
    assert r.calls == []
    config._data.pop("flats_area_urls")


async def test_browser_fetcher_resolve_needs_a_backend_that_can():
    fake = Fake()
    async with fetcher(fake) as b:
        with pytest.raises(BrowserUnavailable):
            await b.resolve("housing", "Horamavu Agara", "rent")
    fake.resolve = Resolver("https://housing.com/rent/x-horamavu-agara").resolve
    async with fetcher(fake) as b:
        assert await b.resolve("housing", "Horamavu Agara", "rent") == "https://housing.com/rent/x-horamavu-agara"


def test_the_city_and_area_are_whole_words():
    from flats.resolve import has_city, match_suggestion
    texts = ["Model Town, Ludhiana", "Model Town, Delhi"]
    assert match_suggestion(texts, "Model Town", "Delhi") == 1 and match_suggestion(texts, "Model Town") == 0
    assert has_city("flats-in-horamavu-agara-bangalore", "Bengaluru") and not has_city("x-ludhiana", "Delhi")
    assert match_suggestion(["Horamavu Agara, Bengaluru"], "Horamavu Agara", "Bangalore") == 0
    assert not has_city("Sector 1, Greater Noida", "Noida") and has_city("Sector 1, Noida", "Noida")
    assert not has_city("Vashi, Navi Mumbai", "Mumbai") and has_city("Vashi, Navi Mumbai, Mumbai", "Mumbai")
    assert has_city("Model Town, New Delhi", "Delhi") and has_city("Colaba, South Mumbai", "Mumbai")
    assert has_city("noida noida", "Noida") and match_suggestion(["Sector 1, Greater Noida", "Sector 1, Noida"], "Sector 1", "Noida") == 1
    # whole words: Sector 10 is not Sector 1; the plain "Sector 1" beats "Sector 1 Extension"
    assert match_suggestion(["Sector 10, Noida"], "Sector 1", "Noida") is None
    assert match_suggestion(["Sector 1 Extension, Noida", "Sector 1, Noida"], "Sector 1", "Noida") == 1
    # a text starting with the area beats one naming it later, even one with the city as well
    assert match_suggestion(["Dr Ambedkar Nagar, Ramamurthy Nagar, Bengaluru", "Ramamurthy Nagar Main Road"],
                            "Ramamurthy Nagar", "Bengaluru") == 1
    # but not one in another city
    assert match_suggestion(["Ramamurthy Nagar, Chennai", "Dr Ambedkar Nagar, Ramamurthy Nagar, Bengaluru"],
                            "Ramamurthy Nagar", "Bengaluru") == 1


async def test_a_housing_rent_lookup_takes_only_a_flats_for_rent_page():
    from flats import sources, store
    from flats.sources import area_url, ensure_area_url, link_mode, mode_url_ok
    good = "https://housing.com/rent/flats-for-rent-in-ramamurthy-nagar-bengaluru-P1"
    gid = "https://housing.com/in/rent/bengaluru/ramamurthy-nagar-gid/"  # a 404 on Housing (2026-12-19)
    assert link_mode(good) == "rent" and mode_url_ok(good, "housing", "rent")
    assert not mode_url_ok(gid, "housing", "rent") and mode_url_ok(gid, "housing", "buy")
    assert mode_url_ok(gid, "acres99", "rent")
    for i, bad in enumerate(("https://housing.com/in/buy/bengaluru/ramamurthy-nagar-gid/", gid)):
        sources._resolve_failed.clear()
        r = Resolver(bad)
        r.lookup_failures = {}
        await ensure_area_url(r, "housing", "Bengaluru", f"Ramamurthy Nagar {i}", "rent")
        assert r.lookup_failures == {"housing": 1}  # a failed lookup, counted toward LOOKUP_FAILS_MAX
        assert area_url("housing", "Bengaluru", f"Ramamurthy Nagar {i}", {}, "rent") is None
    # an older build's cached /in/rent/...-gid/ find is not used: the area is looked up again
    store.cache_put("flat_area_urls", {"housing|rent|bangalore|ramamurthy-nagar": gid})
    assert area_url("housing", "Bengaluru", "Ramamurthy Nagar", {}, "rent") is None
    sources._resolve_failed.clear()
    r = Resolver(good)
    await ensure_area_url(r, "housing", "Bengaluru", "Ramamurthy Nagar", "rent")
    assert len(r.calls) == 1 and area_url("housing", "Bengaluru", "Ramamurthy Nagar", {}, "rent") == good


async def test_two_failed_lookups_stop_lookups_for_that_source_this_search():
    from flats import sources
    from flats.sources import ensure_area_url
    sources._resolve_failed.clear()
    r = Resolver(LookupError("no suggestion names the area"))
    r.lookup_failures = {}
    for a in ("Aaa Nagar", "Bbb Nagar", "Ccc Nagar", "Ddd Nagar"):
        await ensure_area_url(r, "housing", "Bengaluru", a, "rent")
    assert len(r.calls) == 2 and r.lookup_failures == {"housing": 2}
    r.answer = "https://www.99acres.com/search/property/rent/eee-nagar-bangalore?preference=R"
    await ensure_area_url(r, "acres99", "Bengaluru", "Eee Nagar", "rent")  # another source still looks up
    assert len(r.calls) == 3


async def test_a_housing_guess_with_no_listings_says_so_and_an_owner_link_does_not(monkeypatch):
    from flats.models import Query
    from flats.sources import NoAreaPage, housing

    async def nothing(*a, **k):
        return []
    monkeypatch.setattr(housing, "cached_page", nothing)
    monkeypatch.setattr(housing, "ensure_area_url", nothing)
    q = Query(mode="rent", city="Bengaluru", areas=["Ramamurthy Nagar"], sources=["housing"])
    f = fetcher(Fake())
    buy = Query(mode="buy", city="Bengaluru", areas=["Ramamurthy Nagar"], sources=["housing"])
    with pytest.raises(NoAreaPage, match=r"Housing found nothing for Ramamurthy Nagar \(no page there, or no listings\); "
                       r"if Housing has this area, add its link in Settings > Flat finder area links"):
        await housing.fetch(buy, "Ramamurthy Nagar", None, f)
    # rent has no guess at all (Housing's /in/rent/...-gid/ is a 404): nothing is fetched
    with pytest.raises(NoAreaPage, match=r"^Housing found no rent page for Ramamurthy Nagar; if Housing has this area"):
        await housing.fetch(q, "Ramamurthy Nagar", None, f)
    monkeypatch.setattr(config, "_data", {"flats_area_urls": {"bangalore|ramamurthy-nagar": {
        "housing": "https://housing.com/rent/flats-for-rent-in-ramamurthy-nagar-bengaluru-P1"}}})
    assert await housing.fetch(q, "Ramamurthy Nagar", None, f) == []


async def test_a_housing_page_with_its_listings_xhr_but_no_parser_says_the_format_is_unknown(monkeypatch):
    from flats import browser
    from flats.models import Query
    from flats.sources import housing

    async def nothing(*a, **k):
        return []

    async def page(http, url, parse, delay):  # a page whose only capture is a SEARCH_RESULTS body nobody reads
        return parse(browser.with_xhr("<html></html>", ['{"data": {"searchResults": {"items": [{"x": 1}]}}}']))
    monkeypatch.setattr(housing, "ensure_area_url", nothing)
    monkeypatch.setattr(housing, "cached_page", page)
    q = Query(mode="buy", city="Bengaluru", areas=["Ramamurthy Nagar"], sources=["housing"])
    with pytest.raises(housing.UnreadableListings, match="^Housing listings arrive in a format the hub cannot read yet$"):
        await housing.fetch(q, "Ramamurthy Nagar", None, fetcher(Fake()))


async def test_a_housing_xhr_with_only_empty_lists_is_an_empty_page(monkeypatch):
    from flats import browser
    from flats.models import Query
    from flats.sources import housing

    async def nothing(*a, **k):
        return []

    async def page(http, url, parse, delay):  # a real zero-result answer: every list in it is empty
        return parse(browser.with_xhr("<html></html>", ['{"data": {"searchResults": {"items": [], "n": 0}}}']))
    monkeypatch.setattr(housing, "ensure_area_url", nothing)
    monkeypatch.setattr(housing, "cached_page", page)
    monkeypatch.setattr(housing, "area_url", lambda *a: "https://housing.com/in/rent/bengaluru/x-gid/")  # not a guess
    q = Query(mode="rent", city="Bengaluru", areas=["Ramamurthy Nagar"], sources=["housing"])
    assert await housing.fetch(q, "Ramamurthy Nagar", None, fetcher(Fake())) == []


async def test_an_empty_housing_page_2_with_an_xhr_keeps_page_1(monkeypatch):
    from flats import browser
    from flats.models import Query
    from flats.sources import housing

    async def nothing(*a, **k):
        return []

    urls = []

    async def page(http, url, parse, delay):  # page 1 has a listing, page 2 only an unread XHR
        urls.append(url)
        if len(urls) == 1:
            return ["listing"]
        return parse(browser.with_xhr("<html></html>", ['{"data": {"searchResults": {"unknown": 1}}}']))
    monkeypatch.setattr(housing, "ensure_area_url", nothing)
    monkeypatch.setattr(housing, "cached_page", page)
    q = Query(mode="buy", city="Bengaluru", areas=["Ramamurthy Nagar"], sources=["housing"], max_pages=3)
    assert await housing.fetch(q, "Ramamurthy Nagar", None, fetcher(Fake())) == ["listing"]
    assert len(urls) == 2


async def test_a_dead_devtools_socket_closes_the_browser():
    class Dead(Fake):
        async def fetch(self, url, headers):
            self.urls.append(url)
            if len(self.urls) == 1:
                raise TimeoutError("timed out during opening handshake")
            return 200, PAGE

    fake = Dead()
    f = fetcher(fake)
    with pytest.raises(RuntimeError, match="handshake"):
        await f.get("https://www.99acres.com/search?x=1")
    assert fake.closed == 1
    await f.get("https://www.99acres.com/search?x=2")
    assert len(fake.launched) == 2


async def test_a_url_for_sector_10_is_not_sector_1():
    from flats import sources
    from flats.sources import ensure_area_url
    sources._resolve_failed.clear()
    r = Resolver("https://housing.com/rent/flats-for-rent-in-sector-10-noida-x1")
    await ensure_area_url(r, "housing", "Noida", "Sector 1", "rent")
    assert sources.area_url("housing", "Noida", "Sector 1", {}, "rent") is None


async def test_a_result_opened_in_a_new_tab_is_found_and_old_tabs_are_ignored():
    from types import SimpleNamespace as NS
    from flats import resolve

    closed = []

    class Tab(NS):
        async def close(self):
            closed.append(self.tid)

    old = Tab(tid=1, url="https://www.99acres.com/search/property/rent/other-area?city=1")  # the fetcher's own tab
    home = Tab(tid=2, url="https://www.99acres.com/")
    new = Tab(tid=3, url="https://www.99acres.com/search/property/rent/x-bangalore?city=22")

    class B:
        tabs = [old, home]

        async def update_targets(self):
            pass

    class T:
        async def sleep(self, s):
            pass

        async def evaluate(self, js):
            return "https://www.99acres.com/"

    known = await resolve._tab_ids(B())
    assert known == {1, 2}
    assert await resolve._moved(B(), T(), "https://www.99acres.com/", 2, known) is None  # nothing new
    B.tabs = [old, home, new]
    assert await resolve._moved(B(), T(), "https://www.99acres.com/", 2, known) == new.url
    assert closed == [3]
    B.tabs = [old, home, Tab(tid=4, url="https://ads.example/x")]
    assert await resolve._moved(B(), T(), "https://www.99acres.com/", 2, known) is None
    # no snapshot (it could not be read): no tab is trusted as the result, and none is closed
    B.tabs = [old, home, new]
    closed.clear()
    assert await resolve._moved(B(), T(), "https://www.99acres.com/", 2, None) is None and closed == []

    class Broken(B):
        async def update_targets(self):
            raise RuntimeError("cdp")
    assert await resolve._tab_ids(Broken()) is None


async def test_the_search_box_is_waited_for():
    from flats import resolve
    calls = []

    class T:
        async def sleep(self, s):
            pass

    async def fake(tab):
        calls.append(1)
        if len(calls) < 3:
            raise LookupError("no visible text input")
        return "box"

    orig = resolve._pick_input
    resolve._pick_input = fake
    try:
        assert await resolve._wait_input(T()) == "box" and len(calls) == 3
    finally:
        resolve._pick_input = orig


def test_a_suggestion_or_url_may_spell_the_area_apart():
    from flats.resolve import loose_same, match_suggestion, queries, url_names
    texts = ["Jayanagar, Bengaluru", "Jayanti Nagar, Horamavu, Bengaluru"]
    assert match_suggestion(texts, "jayantinagara", "Bengaluru") == 1
    assert match_suggestion(["Jayanti Nagar, Chennai", "Jayanti Nagar, Horamavu, Bangalore"], "Jayantinagara", "Bengaluru") == 1
    assert match_suggestion(["Indiranagar, Bengaluru"], "Jayantinagara", "Bengaluru") is None
    assert not loose_same("Sector 1", "Sector 10") and not loose_same("Agara", "Agara Lake")  # numbers; under 6
    assert url_names("https://housing.com/rent/flats-for-rent-in-jayanti-nagar-horamavu-bengaluru-P1x", "Jayantinagara")
    assert not url_names("https://housing.com/rent/flats-for-rent-in-sector-10-noida-x1", "Sector 1")
    assert queries("Jayantinagara", ["Horamavu", "jayantinagara", "Kalkere", "Hennur Road"]) == [
        ("Jayantinagara", "Jayantinagara"), ("Jayan", "Jayantinagara"), ("Horamavu", "Horamavu"), ("Kalkere", "Kalkere")]


class Page:
    """A fake nodriver browser + tab for resolve(): `suggest` maps the typed text to the suggestion texts shown,
    clicking one moves the tab to `moves_to`."""

    def __init__(self, suggest, moves_to, tab=True, tab_click_fails=False, js_click=True):
        from flats import resolve
        self.R, self.suggest, self.moves_to = resolve, suggest, moves_to
        self.url, self.typed, self.queries, self.tabs = resolve.HOME["housing"], "", [], [self]
        self.tid = 1
        self.tab, self.js_click, self.tab_clicked = tab, js_click, None
        el = self

        class Opt:
            async def click(self):
                el.url = el.moves_to
        self.opt = Opt()

        class Tab:
            async def click(self):
                if tab_click_fails:
                    raise RuntimeError("Could not find node")
                el.tab_clicked = "nodriver"
        self.tab_el = Tab()

    async def get(self, url, new_tab=False):
        return self

    async def update_targets(self):
        pass

    async def send(self, *_):
        pass

    async def bring_to_front(self):
        pass

    async def sleep(self, _=0):
        pass

    async def close(self):
        pass

    async def get_content(self):
        return "<html><body>home</body></html>"

    async def click(self):
        pass

    async def clear_input(self):
        self.typed = ""

    async def send_keys(self, ch):
        self.typed += ch

    async def select_all(self, _):
        return [self]

    async def select(self, sel):
        return self.tab_el if sel == "[data-hub-probe-tab]" else self.opt

    async def evaluate(self, js):
        if js == "location.href":
            return self.url
        if "querySelector('[data-hub-probe-tab]')" in js:  # CLICK_TAB_JS
            self.tab_clicked = "js" if self.js_click else None
            return self.js_click
        if "data-hub-probe-tab" in js:  # TAB_JS
            return "div tab" if self.tab else ""
        if "querySelectorAll('input')" in js:
            return json.dumps([{"type": "text", "placeholder": "Search locality", "aria": "", "name": "", "id": "",
                                "visible": True}])
        if "data-hub-probe-pick" in js:
            return True
        if "data-hub-probe-box" in js:
            self.queries.append(self.typed)
            items = self.suggest.get(self.typed, [])
            return "<ul>" + "".join(f"<li>{t}</li>" for t in items) + "</ul>" if items else ""
        return ""


@pytest.fixture
def nodriver(monkeypatch):
    import sys
    from types import SimpleNamespace as NS
    monkeypatch.setitem(sys.modules, "nodriver", NS(cdp=NS(emulation=NS(set_timezone_override=lambda tz: None),
                                                           input_=NS(dispatch_key_event=lambda *a, **k: None))))


async def test_resolve_tries_other_names_in_the_same_page(nodriver):
    url = "https://housing.com/rent/flats-for-rent-in-cox-town-bengaluru-P9"
    p = Page({"Cox Town": ["Cox Town, Bengaluru"]}, url)
    assert await p.R.resolve(p, "housing", "MSO Colony", "rent", "Bengaluru", ["Jeevanahalli", "Cox Town"]) == url
    assert p.queries == ["MSO Colony", "MSO C", "Jeevanahalli", "Cox Town"]


async def test_resolve_rent_needs_the_rent_tab_clicked_by_nodriver_or_js(nodriver):
    url = "https://housing.com/rent/flats-for-rent-in-cox-town-bengaluru-P9"
    p = Page({"Cox Town": ["Cox Town, Bengaluru"]}, url)
    assert await p.R.resolve(p, "housing", "Cox Town", "rent", "Bengaluru") == url and p.tab_clicked == "nodriver"
    p = Page({"Cox Town": ["Cox Town, Bengaluru"]}, url, tab_click_fails=True)
    assert await p.R.resolve(p, "housing", "Cox Town", "rent", "Bengaluru") == url and p.tab_clicked == "js"
    for p in (Page({"Cox Town": ["Cox Town, Bengaluru"]}, url, tab=False),
              Page({"Cox Town": ["Cox Town, Bengaluru"]}, url, tab_click_fails=True, js_click=False)):
        with pytest.raises(LookupError, match="Rent tab"):
            await p.R.resolve(p, "housing", "Cox Town", "rent", "Bengaluru")
        assert p.queries == []  # nothing typed
    # only Housing needs it: 99acres goes on without the tab
    url = "https://www.99acres.com/search/property/rent/cox-town-bangalore?city=22&locality=9&preference=R"
    p = Page({"Cox Town": ["Cox Town, Bengaluru"]}, url, tab=False)
    assert await p.R.resolve(p, "acres99", "Cox Town", "rent", "Bengaluru") == url and p.queries
    # buy needs no tab: a site lands on its buy pages anyway
    p = Page({"Cox Town": ["Cox Town, Bengaluru"]}, "https://housing.com/in/buy/bengaluru/cox-town-gid/", tab=False)
    assert await p.R.resolve(p, "housing", "Cox Town", "buy", "Bengaluru") == p.moves_to


async def test_resolve_raises_blocked_on_housing_block_page(nodriver):
    p = Page({}, "https://housing.com/x")

    async def blocked():
        return HOUSING_BLOCK
    p.get_content = blocked
    with pytest.raises(Blocked):
        await p.R.resolve(p, "housing", "Horamavu", "rent", "Bengaluru")
    assert p.queries == []


async def test_resolve_stops_after_four_queries(nodriver):
    p = Page({"Five": ["Five, Bengaluru"]}, "https://housing.com/rent/x-five-bengaluru")
    with pytest.raises(LookupError):
        await p.R.resolve(p, "housing", "MSO Colony", "rent", "Bengaluru", ["One", "Two", "Three", "Five"])
    assert p.queries == ["MSO Colony", "MSO C", "One", "Two"]


async def test_resolve_refuses_another_city_even_on_a_loose_match(nodriver):
    p = Page({"Jayantinagara": ["Jayanti Nagar, Chennai"]}, "https://housing.com/rent/x-jayanti-nagar-P1")
    with pytest.raises(LookupError):
        await p.R.resolve(p, "housing", "Jayantinagara", "rent", "Bengaluru")
    p = Page({"Jayantinagara": ["Jayantinagara, Chennai"]}, "https://housing.com/rent/x-jayantinagara-P1")
    with pytest.raises(LookupError, match="city"):  # a whole-word hit still meets the final city check
        await p.R.resolve(p, "housing", "Jayantinagara", "rent", "Bengaluru")


async def test_a_loose_match_in_another_city_does_not_stop_the_later_queries(nodriver):
    p = Page({"Jayantinagara": ["Jayanti Nagar, Chennai"], "Jayan": ["Jayanti Nagar, Horamavu, Bengaluru"]},
             "https://housing.com/rent/x-jayanti-nagar-P1")
    assert await p.R.resolve(p, "housing", "Jayantinagara", "rent", "Bengaluru") == p.moves_to
    assert p.queries == ["Jayantinagara", "Jayan"]


def test_a_url_word_must_be_most_of_the_name():
    from flats.resolve import url_names
    assert not url_names("https://housing.com/rent/flats-for-rent-in-btm-layout-bengaluru-P1", "HSR Layout")
    assert url_names("https://housing.com/rent/flats-for-rent-in-hsr-layout-bengaluru-P1", "HSRLayout")


async def test_area_names_survives_a_malformed_nominatim_answer(monkeypatch):
    import re as _re
    from aioresponses import aioresponses
    from flats import sources
    monkeypatch.setattr(sources, "nominatim_wait", lambda: 0)
    nom = _re.compile(r"^https://nominatim\.openstreetmap\.org/search")
    for i, body in enumerate(({"error": "x"}, ["Horamavu"], [{"address": "Horamavu", "display_name": None}])):
        with aioresponses() as m:
            m.get(nom, payload=body)
            assert await sources.area_names(f"Odd place {i}", "Bengaluru") == []
    with aioresponses() as m:
        m.get(nom, payload=[{"address": {"suburb": "Horamavu", "road": "Hennur Road"},
                             "display_name": "Jayanti Nagar, HRBR Layout, Bengaluru"}])
        assert await sources.area_names("Jayantinagara", "Bengaluru") == ["Horamavu", "HRBR Layout"]  # never the road


async def test_ensure_area_url_passes_other_names_and_keeps_the_url_under_the_typed_area(monkeypatch):
    from flats import sources
    from flats.sources import area_url, ensure_area_url
    sources._resolve_failed.clear()

    async def names(area, city):
        return ["Cox Town"]
    monkeypatch.setattr(sources, "area_names", names)
    good = "https://housing.com/rent/flats-for-rent-in-cox-town-bengaluru-P9"
    r = Resolver(good)
    r.can_resolve = True
    await ensure_area_url(r, "housing", "Bengaluru", "MSO Colony", "rent")
    assert r.names == ["Cox Town"] and area_url("housing", "Bengaluru", "MSO Colony", {}, "rent") == good


async def test_a_page_that_never_finishes_is_cut_off_and_the_browser_restarted(monkeypatch):
    from flats import browser

    class Hang(Fake):
        async def fetch(self, url, headers):
            self.urls.append(url)
            if len(self.urls) == 1:
                await asyncio.sleep(3600)
            return 200, PAGE

    monkeypatch.setattr(browser, "PAGE_TIMEOUT", 0.05)
    fake = Hang()
    f = fetcher(fake)
    with pytest.raises(RuntimeError, match="took over"):
        await f.get("https://www.99acres.com/search?x=1")
    assert fake.closed == 1  # the stuck browser was closed
    await f.get("https://www.99acres.com/search?x=2")  # the next page gets a fresh launch
    assert len(fake.launched) == 2


async def test_a_browser_that_never_starts_is_cut_off(monkeypatch):
    from flats import browser

    async def never(proxy):
        await asyncio.sleep(3600)

    monkeypatch.setattr(browser, "PAGE_TIMEOUT", 0.05)
    f = BrowserFetcher(launch=never, sleep=_nosleep, proxies=[])
    with pytest.raises(RuntimeError, match="did not start"):
        await f.get("https://www.99acres.com/search?x=1")


async def test_a_pages_own_timeout_is_a_plain_failure_not_a_restart():
    class Slow(Fake):
        async def fetch(self, url, headers):
            raise asyncio.TimeoutError("no such element")

    fake = Slow()
    f = fetcher(fake)
    with pytest.raises(RuntimeError) as e:
        await f.get("https://www.99acres.com/search?x=1")
    assert "took over" not in str(e.value) and fake.closed == 0


async def test_a_launch_that_finishes_late_is_closed(monkeypatch):
    from flats import browser
    closed = []

    class B:
        async def close(self):
            closed.append(1)

    async def slow(proxy):
        await asyncio.sleep(0.15)
        return B()

    monkeypatch.setattr(browser, "PAGE_TIMEOUT", 0.05)
    f = BrowserFetcher(launch=slow, sleep=_nosleep, proxies=[])
    with pytest.raises(RuntimeError, match="did not start"):
        await f.get("https://www.99acres.com/search?x=1")
    await asyncio.sleep(0.3)
    assert closed == [1]


async def test_a_launch_finishing_after_the_caller_was_cancelled_is_closed():
    closed = []

    class B:
        async def close(self):
            closed.append(1)

    async def slow(proxy):
        await asyncio.sleep(0.15)
        return B()

    f = BrowserFetcher(launch=slow, sleep=_nosleep, proxies=[])
    t = asyncio.ensure_future(f.get("https://www.99acres.com/search?x=1"))
    await asyncio.sleep(0.05)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    await asyncio.sleep(0.3)
    assert closed == [1]


async def test_a_launch_that_finished_as_the_caller_was_cancelled_is_closed(monkeypatch):
    from flats import browser
    closed = []

    class B:
        async def close(self):
            closed.append(1)

    async def quick(proxy):
        return B()

    real_wait = asyncio.wait

    async def cancelled_wait(tasks, timeout=None):
        await real_wait(tasks)  # the launch is done ...
        raise asyncio.CancelledError  # ... and the caller is cancelled at that moment

    monkeypatch.setattr(browser.asyncio, "wait", cancelled_wait)
    f = BrowserFetcher(launch=quick, sleep=_nosleep, proxies=[])
    with pytest.raises(asyncio.CancelledError):
        await f.get("https://www.99acres.com/search?x=1")
    await asyncio.sleep(0.05)
    assert closed == [1]


async def test_an_area_lookup_that_never_finishes_is_cut_off_and_the_browser_restarted(monkeypatch):
    from flats import browser

    class Hang(Fake):
        async def resolve(self, site, area, mode, city="", names=()):
            await asyncio.sleep(3600)

    monkeypatch.setattr(browser, "RESOLVE_TIMEOUT", 0.05)
    fake = Hang()
    f = fetcher(fake, backend="nodriver")
    f.can_resolve = True
    with pytest.raises(RuntimeError, match="area lookup took over"):
        await f.resolve("housing", "Horamavu", "rent", "Bengaluru")
    assert fake.closed == 1


async def test_a_browser_that_will_not_close_does_not_hold_the_lock(monkeypatch):
    from flats import browser

    class Wedged(Fake):
        async def fetch(self, url, headers):
            await asyncio.sleep(3600)

        async def close(self):
            await asyncio.sleep(3600)

    monkeypatch.setattr(browser, "PAGE_TIMEOUT", 0.05)
    monkeypatch.setattr(browser, "CLOSE_TIMEOUT", 0.05)
    f = fetcher(Wedged())
    with pytest.raises(RuntimeError, match="took over"):
        await asyncio.wait_for(f.get("https://www.99acres.com/search?x=1"), 5)
    assert f.session is None
