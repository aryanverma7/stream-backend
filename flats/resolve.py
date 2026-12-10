"""Find a site's own search-results URL for an area by using its home-page search box, like a person would.

Used by the hub (BrowserFetcher.resolve, flats/sources ensure_area_url) and by scripts/resolve_probe.py. The pure
helpers (input picking, suggestion reading) are tested on saved HTML; the browser part runs on a nodriver Browser."""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser
from urllib.parse import urlsplit

HOME = {"acres99": "https://www.99acres.com/", "housing": "https://housing.com/"}
TEXTISH = {"", "text", "search"}
HINT = re.compile(r"search|locality|city|area", re.I)
STRONG = re.compile(r"locality|landmark|project|society|builder", re.I)  # the box that takes an area
NOT_AREA = re.compile(r"property code|prop_id", re.I)  # 99acres' other search box
CITY_NAMES = ({"bengaluru", "bangalore"}, {"gurugram", "gurgaon"}, {"mumbai", "bombay"}, {"kolkata", "calcutta"},
              {"chennai", "madras"})
KEY_DELAY = 0.15
SUGGEST_WAIT = 4
MOVE_WAIT = 15


def _visible_attr(a: dict) -> bool:
    style = (a.get("style") or "").replace(" ", "").lower()
    return a.get("type", "").lower() != "hidden" and "hidden" not in a and "display:none" not in style


def inputs_from_html(html: str) -> list[dict]:
    """Every <input> as the picker sees it (the live page gives the same shape, with real visibility)."""
    found = []

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            if tag == "input":
                a = {k: v or "" for k, v in attrs}
                found.append({"type": a.get("type", "").lower(), "placeholder": a.get("placeholder", ""),
                              "aria": a.get("aria-label", ""), "name": a.get("name", ""), "id": a.get("id", ""),
                              "visible": _visible_attr(a)})
        handle_startendtag = handle_starttag

    P().feed(html)
    return found


def pick_input(inputs: list[dict]) -> tuple[int | None, str]:
    """Index of the search box: a visible text input whose placeholder/aria-label/name/id names a locality, project,
    landmark... (STRONG), else one that merely hints at search/city/area, else the first visible text input.
    A property-code box is never it."""
    ok = [(i, x) for i, x in enumerate(inputs) if x.get("visible") and x.get("type", "") in TEXTISH
          and not any(NOT_AREA.search(x.get(k) or "") for k in ("placeholder", "aria", "name", "id"))]
    for rx in (STRONG, HINT):
        for i, x in ok:
            for k in ("placeholder", "aria", "name", "id"):
                if rx.search(x.get(k) or ""):
                    return i, f"{k} {x[k]!r}"
    if ok:
        return ok[0][0], "first visible text input"
    return None, "no visible text input"


def suggestion_texts(html: str) -> list[str]:
    """Text of every <li> and role=option element inside the box's outerHTML, in document order. The box (the first
    element) itself never counts, matching MARK_OPTION_JS's box.querySelectorAll('li,[role=option]'), which searches
    descendants only, so index i here is the element the probe clicks."""
    items: list[list[str]] = []
    open_: list[list] = []  # [item index, tag, depth of that tag]
    root = [True]

    class P(HTMLParser):
        def handle_starttag(self, tag, attrs):
            for o in open_:
                if o[1] == tag:
                    o[2] += 1
            if root[0]:
                root[0] = False
            elif tag == "li" or dict(attrs).get("role") == "option":
                items.append([])
                open_.append([len(items) - 1, tag, 0])

        def handle_endtag(self, tag):
            for o in list(open_):
                if o[1] == tag:
                    if o[2] == 0:
                        open_.remove(o)
                    else:
                        o[2] -= 1

        def handle_data(self, data):
            for o in open_:
                items[o[0]].append(data)

    P().feed(html)
    return [" ".join(" ".join(t).split()) for t in items]


def _norm(s: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", s.lower()))


def city_words(city: str) -> set[str]:
    """The city as a site may spell it: its own name plus a known second spelling (Bengaluru/Bangalore)."""
    c = _norm(city)
    return next((g for g in CITY_NAMES if c in g), {c}) if c else set()


CITY_PREFIX = {"greater", "navi"}  # "Greater Noida" is not "Noida"


def has_city(text: str, city: str) -> bool:
    """The city as a whole word, not as the end of another city's name."""
    t = f" {_norm(text)} "
    for w in city_words(city):
        for m in re.finditer(f" {re.escape(w)}(?= )", t):
            prev = t[:m.start()].split()[-1:]
            if not prev or prev[0] not in CITY_PREFIX:
                return True
    return False


def has_words(text: str, words: str) -> bool:
    """`words` (already normalised) as whole words of the text: "sector 1" is not in "sector 10"."""
    return bool(words) and f" {words} " in f" {_norm(text)} "


def match_suggestion(texts: list[str], area: str, city: str = "") -> int | None:
    """The suggestion that names the area as whole words, case, spaces and punctuation ignored. Best first: the
    area is the whole first part of the text and the city shows, then the city shows, then the area is the whole
    first part, then the first that merely names it."""
    want = _norm(area)
    hits = [i for i, t in enumerate(texts) if has_words(t, want)]
    if not hits:
        return None
    return max(hits, key=lambda i: (2 * (_norm(texts[i].split(",")[0]) == want) + has_city(texts[i], city), -i))


INPUTS_JS = """JSON.stringify(Array.from(document.querySelectorAll('input')).map(e => {
  const r = e.getBoundingClientRect(), s = getComputedStyle(e);
  return {type: (e.getAttribute('type') || '').toLowerCase(), placeholder: e.placeholder || '',
          aria: e.getAttribute('aria-label') || '', name: e.name || '', id: e.id || '',
          visible: r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'};
}))"""

BOX_JS = """(() => {
  const vis = e => { const r = e.getBoundingClientRect(); return r.width > 0 && r.height > 0; };
  const word = %s;
  const sel = ['[role=listbox]', '[class*=suggest i],[id*=suggest i],[class*=autocomplete i],[id*=autocomplete i],'
               + '[class*=typeahead i],[class*=dropdown i]'];
  for (const s of sel) {
    const c = Array.from(document.querySelectorAll(s)).filter(vis)
      .find(e => (e.innerText || '').toLowerCase().includes(word));
    if (c) { c.setAttribute('data-hub-probe-box', '1'); return c.outerHTML; }
  }
  return '';
})()"""

MARK_OPTION_JS = """(() => {
  const o = document.querySelector('[data-hub-probe-box]').querySelectorAll('li,[role=option]')[%d];
  if (!o) return false; o.setAttribute('data-hub-probe-pick', '1'); return true;
})()"""

TAB_JS = """(() => {
  const want = %s;
  const e = Array.from(document.querySelectorAll('a,button,li,span,div,label,[role=tab]')).find(e => {
    const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && (e.innerText || '').trim().toLowerCase() === want;
  });
  if (!e) return '';
  e.setAttribute('data-hub-probe-tab', '1'); return e.tagName.toLowerCase() + ' ' + (e.className || '');
})()"""

BUTTON_JS = """(() => {
  const e = Array.from(document.querySelectorAll('button,[role=button],input[type=submit],a')).find(e => {
    const r = e.getBoundingClientRect();
    const t = (e.innerText || '') + ' ' + (e.getAttribute('aria-label') || '') + ' ' + (e.value || '');
    return r.width > 0 && r.height > 0 && /search/i.test(t);
  });
  if (!e) return '';
  e.setAttribute('data-hub-probe-go', '1'); return e.tagName.toLowerCase() + ' ' + (e.innerText || '').trim().slice(0, 40);
})()"""


async def _type(el, text: str, tab) -> None:
    for ch in text:
        await el.send_keys(ch)
        await tab.sleep(KEY_DELAY)


async def _pick_input(tab):
    """The search box element and why. A box that only hints (99acres shows its locality box after the city box
    is focused) gets one click and a second look."""
    for attempt in (0, 1):
        inputs = json.loads(await tab.evaluate(INPUTS_JS))
        i, why = pick_input(inputs)
        if i is None:
            raise LookupError(why)
        el = (await tab.select_all("input"))[i]
        if attempt or STRONG.search(why):
            return el, why, inputs[i]
        await el.click()
        await tab.sleep(1)


async def press_search(tab, cdp) -> str:
    hit = await tab.evaluate(BUTTON_JS)
    if hit:
        await (await tab.select("[data-hub-probe-go]")).click()
        return f"clicked {hit}"
    for kind in ("keyDown", "keyUp"):
        await tab.send(cdp.input_.dispatch_key_event(kind, key="Enter", code="Enter",
                                                     windows_virtual_key_code=13, text="\r"))
    return "pressed Enter"


def _tid(t):
    """The tab's own CDP target id (None when it has none: such a tab is never trusted as new)."""
    return getattr(getattr(t, "target", None), "target_id", None) or getattr(t, "tid", None)


async def _tab_ids(browser) -> set | None:
    """The ids of the tabs open now; None when that cannot be read (then no new-tab result is trusted)."""
    try:
        await browser.update_targets()
        ids = {_tid(t) for t in browser.tabs}
        return None if None in ids else ids
    except Exception:
        return None


async def _other_tab_url(browser, start: str, known: set) -> str | None:
    """A site that opens its results in a new tab: the URL of a tab that was not open before the click (the
    fetcher's own tabs never count), on the page's own host. The tab is closed once its URL is read."""
    try:
        await browser.update_targets()
        host = urlsplit(start).netloc
        for t in browser.tabs:
            u = getattr(t, "url", "") or ""
            if _tid(t) is not None and _tid(t) not in known and urlsplit(u).netloc == host and urlsplit(u).path.strip("/") and u != start:
                try:
                    await t.close()
                except Exception:
                    pass
                return u
    except Exception:
        pass
    return None


async def _moved(browser, tab, start: str, seconds: int, known: set | None) -> str | None:
    for _ in range(seconds):
        await tab.sleep(1)
        now = await tab.evaluate("location.href")
        if now != start and urlsplit(now).path.strip("/"):
            return now
        if known is not None and (other := await _other_tab_url(browser, start, known)) is not None:
            return other
    return None


async def _wait_input(tab, seconds: int = 12):
    """The search box, waiting for a slow page to draw it."""
    for n in range(seconds):
        try:
            return await _pick_input(tab)
        except LookupError:
            if n == seconds - 1:
                raise
            await tab.sleep(1)


async def resolve(browser, site: str, area: str, mode: str, city: str = "") -> str:
    """Open the site's home page in a new tab, choose Rent/Buy, type the area, click the suggestion that names it
    and return the URL the site moves to (the city must show in that suggestion or URL). Raises LookupError when a step finds nothing; cookies are never read."""
    from nodriver import cdp
    from flats.browser import TIMEZONE, check

    tab = await browser.get("about:blank", new_tab=True)
    try:
        await tab.send(cdp.emulation.set_timezone_override(TIMEZONE))
        await tab.get(HOME[site])
        try:
            await tab.bring_to_front()  # a background tab is throttled and may draw nothing
        except Exception:
            pass
        await tab.sleep(4)
        check(None, await tab.get_content(), HOME[site])  # a wall or captcha is Blocked, as for any page
        if await tab.evaluate(TAB_JS % json.dumps(mode)):
            await (await tab.select("[data-hub-probe-tab]")).click()
            await tab.sleep(1)
        el, _, _ = await _wait_input(tab)
        await el.click()
        await _type(el, area, tab)
        await tab.sleep(SUGGEST_WAIT)
        word = _norm(area).split(" ")[0] if _norm(area) else ""
        box = await tab.evaluate(BOX_JS % json.dumps(word))
        texts = suggestion_texts(box) if box else []
        i = match_suggestion(texts, area, city)
        if i is None:
            raise LookupError(f"no suggestion contains the area ({len(texts)} suggestions)")
        start = await tab.evaluate("location.href")
        known = await _tab_ids(browser)  # anything opened after this is the site's doing
        if await tab.evaluate(MARK_OPTION_JS % i):
            await (await tab.select("[data-hub-probe-pick]")).click()
        else:
            await (await tab.find(texts[i], best_match=True)).click()
        url = await _moved(browser, tab, start, 3, known)
        if url is None:  # the suggestion only filled the box: search
            await press_search(tab, cdp)
            url = await _moved(browser, tab, start, MOVE_WAIT, known)
        if url is None:
            raise LookupError("the site did not leave the home page")
        if city and not (has_city(texts[i], city) or has_city(url, city)):  # same-named locality in another city
            raise LookupError("the suggestion and the URL do not name the city")
        return url
    finally:
        try:
            await tab.close()
        except Exception:
            pass
