"""Flat finder: a site's search box (flats/resolve.py): the page JS on saved HTML, the reload, the locked screen."""
import json
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

import pytest

from core import db
from flats import alerts, resolve, search, sources
from flats.browser import BrowserFetcher, ScreenLocked
from flats.sources import Blocked
from tests.test_flats_browser import HOUSING_BLOCK, Fake, Page, _nosleep, nodriver  # noqa: F401 (fixture)

FX = Path(__file__).parent / "fixtures" / "flats"
URL = "https://housing.com/rent/flats-for-rent-in-horamavu-bengaluru-P9"

# Just enough DOM for BOX_JS and MARK_OPTION_JS: tag, [a], [a=v] and [a*=v i] selectors, every element visible.
DOM_JS = r"""
class E {
  constructor([tag, attrs, kids], parent) {
    this.tag = tag; this.a = attrs; this.parent = parent;
    this.kids = kids.map(k => typeof k === 'string' ? k : new E(k, this));
  }
  get innerText() { return this.kids.map(k => typeof k === 'string' ? k : k.innerText).join(' '); }
  get outerHTML() {
    return '<' + this.tag + Object.entries(this.a).map(([k, v]) => ` ${k}="${v}"`).join('') + '>'
      + this.kids.map(k => typeof k === 'string' ? k : k.outerHTML).join('') + '</' + this.tag + '>';
  }
  getBoundingClientRect() { return {width: 1, height: 1}; }
  setAttribute(k, v) { this.a[k] = v; }
  removeAttribute(k) { delete this.a[k]; }
  matches(sel) {
    return sel.split(',').some(s => {
      const m = s.trim().match(/^(?:([a-z]+)|\[([\w-]+)(?:(\*?=)([\w-]+)(?: i)?)?\])$/);
      if (!m) throw new Error('selector ' + s);
      if (m[1]) return this.tag === m[1];
      const v = this.a[m[2]];
      return v !== undefined && (!m[3] || (m[3] === '=' ? v === m[4] : v.toLowerCase().includes(m[4])));
    });
  }
  closest(sel) { return this.matches(sel) ? this : this.parent ? this.parent.closest(sel) : null; }
  querySelectorAll(sel) {
    return this.kids.filter(k => typeof k !== 'string')
      .flatMap(k => [...(k.matches(sel) ? [k] : []), ...k.querySelectorAll(sel)]);
  }
  querySelector(sel) { return this.querySelectorAll(sel)[0] || null; }
}
const document = new E(TREE, null);
"""


def tree(html):
    root = ["document", {}, []]
    stack = [root]

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            node = [tag, dict(attrs), []]
            stack[-1][2].append(node)
            stack.append(node)

        def handle_endtag(self, tag):
            stack.pop()

        def handle_data(self, data):
            stack[-1][2].append(data)
    P().feed(html)
    return root


def pick(html, word, i=0):
    """(the suggestion texts the hub reads, the text of the element it would click for index i)"""
    if not shutil.which("node"):
        pytest.skip("node is not installed")
    js = "\n".join((
        DOM_JS.replace("TREE", json.dumps(tree(html))),
        "const box = " + resolve.BOX_JS % json.dumps(word) + ";",
        "const ok = box && " + resolve.MARK_OPTION_JS % i + ";",
        "console.log(JSON.stringify([box, ok ? document.querySelector('[data-hub-probe-pick]').innerText : null]));"))
    out = subprocess.run(["node", "-"], input=js, capture_output=True, text=True, timeout=30)
    assert out.returncode == 0, out.stderr
    box, clicked = json.loads(out.stdout)
    return resolve.suggestion_texts(box), clicked


def test_housing_list_is_read_not_its_first_item():
    texts, clicked = pick((FX / "housing_typeahead.html").read_text(), "horamavu", 1)
    assert len(texts) == 4 and texts[0].startswith("Horamavu, Bengaluru")
    assert resolve.match_suggestion(texts, "Horamavu Agara", "Bengaluru") == 1
    assert clicked == "Horamavu Agara, Horamavu, Bengaluru"  # the clicked element is the one that was read


def test_a_suggestion_box_with_options_inside_is_kept_whole():
    box = '<div class="Suggest"><ul><li>Cox Town, Pune</li></ul><ul><li>Cox Town, Bengaluru</li></ul></div>'
    texts, clicked = pick("<ul><li>Cox Town flats</li></ul>" + box, "cox", 1)
    assert texts == ["Cox Town, Pune", "Cox Town, Bengaluru"] and clicked == texts[1]


def test_a_list_with_no_typeahead_class_is_found_and_no_match_is_empty():
    html = "<ul><li>Buy</li></ul><div><ul><li>Cox Town, Bengaluru</li></ul></div>"
    assert pick(html, "cox") == (["Cox Town, Bengaluru"], "Cox Town, Bengaluru")
    assert pick(html, "hebbal") == ([], None)


class Home(Page):
    """Page that counts loads of the home page and has no text input for the first `blank` of them."""

    def __init__(self, blank=0, state="visible"):
        super().__init__({"Horamavu": ["Horamavu, Bengaluru"]}, URL)
        self.blank, self.state, self.loads = blank, state, 0

    async def get(self, url, new_tab=False):
        self.loads += not new_tab
        return self

    async def evaluate(self, js):
        if js == "document.visibilityState":
            return self.state
        if js == resolve.INPUTS_JS and self.loads <= self.blank:
            return "[]"
        return await super().evaluate(js)


async def lookup(p):
    return await resolve.resolve(p, "housing", "Horamavu", "rent", "Bengaluru")


@pytest.mark.asyncio
async def test_a_page_without_its_box_is_loaded_once_more_only(nodriver):  # noqa: F811
    p = Home()
    assert await lookup(p) == URL and p.loads == 1
    p = Home(blank=1)
    assert await lookup(p) == URL and p.loads == 2
    p = Home(blank=9)
    with pytest.raises(LookupError, match="no visible text input"):
        await lookup(p)
    assert p.loads == 2


class NoTab(Home):
    """Home whose blank loads have no Rent tab either."""

    async def evaluate(self, js):
        self.tab = self.loads > self.blank
        return await super().evaluate(js)


@pytest.mark.asyncio
async def test_a_page_with_neither_rent_tab_nor_box_is_loaded_once_more_only(nodriver):  # noqa: F811
    p = NoTab(blank=1)
    assert await lookup(p) == URL and p.loads == 2 and p.tab_clicked
    p = NoTab(blank=9)
    with pytest.raises(resolve.NoInput):
        await lookup(p)
    assert p.loads == 2


@pytest.mark.asyncio
async def test_a_page_with_its_box_but_no_rent_tab_is_not_reloaded(nodriver):  # noqa: F811
    p = Home()
    p.tab = False
    with pytest.raises(LookupError, match="Rent tab could not be clicked"):
        await lookup(p)
    assert p.loads == 1


@pytest.mark.asyncio
async def test_a_block_page_is_never_reloaded(nodriver):  # noqa: F811
    p = Home(blank=9)

    async def blocked():
        return HOUSING_BLOCK
    p.get_content = blocked
    with pytest.raises(Blocked):
        await lookup(p)
    assert p.loads == 1


@pytest.mark.asyncio
async def test_a_locked_screen_stops_before_the_site_is_opened(nodriver):  # noqa: F811
    p = Home(state="hidden")
    with pytest.raises(ScreenLocked, match="screen is locked or off"):
        await lookup(p)
    assert p.loads == 0


@pytest.mark.asyncio
async def test_a_locked_screen_is_an_error_and_an_alert_but_no_backoff_or_failure(monkeypatch, tmp_path):
    db.use_path_for_tests(tmp_path / "flats.db")
    sources._resolve_failed.clear()
    fake = Fake()

    async def locked(*a):
        raise ScreenLocked()
    fake.resolve = locked
    f = BrowserFetcher(launch=fake.launch, sleep=_nosleep, proxies=[])

    async def geocode(http, a, city):
        return (12.9, 77.6)

    async def nothing(*a, **k):
        return []
    monkeypatch.setattr(search, "browser_fetcher", lambda: f)
    monkeypatch.setattr(search, "geocode", geocode)
    monkeypatch.setattr(sources, "area_names", nothing)
    monkeypatch.setattr(search.nearby, "annotate", nothing)
    monkeypatch.setattr(search.photos, "dedupe", nothing)
    seen = {}
    q = search.Query(mode="rent", city="Bengaluru", areas=["Horamavu", "Hebbal"], sources=["housing"], society="any")
    res = await search.run(q, source_status=lambda name, **kw: seen.update(kw))
    text = str(ScreenLocked())
    assert res["errors"]["housing"] == text == seen["error"] and seen["state"] == "failed"
    assert [(a["source"], a["kind"], a["message"]) for a in alerts.recent()] == [("housing", "browser_unavailable", text)]
    assert search.blocks.wait("source:housing") is None
    assert f.lookup_failures == {} and sources._resolve_failed == {} and fake.urls == []
