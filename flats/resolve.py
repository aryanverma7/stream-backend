"""Find a site's own search-results URL for an area by using its home-page search box, like a person would.

Used by the hub (BrowserFetcher.resolve, flats/sources ensure_area_url) and by scripts/resolve_probe.py. The pure
helpers (input picking, suggestion reading) are tested on saved HTML; the browser part runs on a nodriver Browser."""
from __future__ import annotations

import json
import os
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
QUERIES_MAX = 4  # the area, a shortened prefix of it, then other names of the place
PREFIX_MIN = 5
LOOSE_MIN = 6


class NoInput(LookupError):
    """The page shows no text input to type into."""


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


def _compact(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def loose_same(a: str, b: str) -> bool:
    """Spaces, hyphens and punctuation ignored, one contains the other or they share an 80% prefix ("Jayantinagara"
    is "Jayanti Nagar"). Both must be at least 6 characters, the shorter at least 80% of the longer ("layout" is not
    "HSR Layout"), and hold the same numbers (Sector 1 is not Sector 10)."""
    a, b = _compact(a), _compact(b)
    short, long_ = sorted((len(a), len(b)))
    if short < LOOSE_MIN or short < 0.8 * long_ or re.findall(r"\d+", a) != re.findall(r"\d+", b):
        return False
    return a in b or b in a or len(os.path.commonprefix([a, b])) >= 0.8 * long_


def match_suggestion(texts: list[str], area: str, city: str = "") -> int | None:
    """The suggestion that names the area as whole words, case, spaces and punctuation ignored, else one that names
    it loosely (loose_same, the whole text or one comma part; with a city given, only where the city shows, so a
    same-sounding place elsewhere is passed over and the next query still runs). Best first: the area is the whole
    first part of the text and the city shows, then the city shows, then the area is the whole first part, then the
    first that names it; a text that starts with the area beats all of those when it shows the city or names
    nothing after a comma (so "Ramamurthy Nagar, Chennai" never wins a Bengaluru search on that alone)."""
    want = _norm(area)
    for same in (lambda t: has_words(t, want),
                 lambda t: (not city or has_city(t, city)) and any(loose_same(p, area) for p in (t, *t.split(",")))):
        hits = [i for i, t in enumerate(texts) if same(t)]
        if hits:
            return max(hits, key=lambda i: (f"{_norm(texts[i])} ".startswith(want + " ")
                                            and (not city or "," not in texts[i] or has_city(texts[i], city)),
                                            2 * has_city(texts[i], city) + (_norm(texts[i].split(",")[0]) == want), -i))
    return None


def url_names(url: str, place: str) -> bool:
    """The URL's path names the place: its slug as whole words, or loosely (loose_same) a run of up to 4 of its words."""
    u = urlsplit(url)
    path = f"{u.path}?{u.query}".lower()
    s = "-".join(re.findall(r"[a-z0-9]+", place.lower()))
    if s and re.search(rf"(?<![a-z0-9]){re.escape(s)}(?![a-z0-9])", path):
        return True
    w = re.findall(r"[a-z0-9]+", path)
    return any(loose_same("".join(w[i:j]), place) for i in range(len(w)) for j in range(i + 1, min(i + 5, len(w) + 1)))


def queries(area: str, names=()) -> list[tuple[str, str]]:
    """(text to type, what the suggestion must name), at most QUERIES_MAX: the area, a prefix of it (a site may
    spell it apart, "Jayan" finds "Jayanti Nagar"), then the place's other names (its suburb, road, layout)."""
    a = " ".join(area.split())
    out = [(a, a)]
    p = a[:max(PREFIX_MIN, len(a) // 3)].strip()
    if len(p) >= PREFIX_MIN and p != a:
        out.append((p, a))
    seen = {_norm(a)}
    for n in names:
        n = " ".join(str(n).split())
        if _norm(n) and _norm(n) not in seen:
            seen.add(_norm(n))
            out.append((n, n))
    return out[:QUERIES_MAX]


INPUTS_JS = """JSON.stringify(Array.from(document.querySelectorAll('input')).map(e => {
  const r = e.getBoundingClientRect(), s = getComputedStyle(e);
  return {type: (e.getAttribute('type') || '').toLowerCase(), placeholder: e.placeholder || '',
          aria: e.getAttribute('aria-label') || '', name: e.name || '', id: e.id || '',
          visible: r.width > 0 && r.height > 0 && s.visibility !== 'hidden' && s.display !== 'none'};
}))"""

# The suggestion box: the first typeahead-like element naming the word, when options inside it name it too. Housing's
# only such element is one <li> itself, so then the list around it, else the list of the first visible option on the
# page naming the word, else the element as it is.
BOX_JS = """(() => {
  document.querySelectorAll('[data-hub-probe-box]').forEach(e => e.removeAttribute('data-hub-probe-box'));
  const word = %s, opt = 'li,[role=option]', list = 'ul,ol,[role=listbox]';
  const names = e => { const r = e.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && (e.innerText || '').toLowerCase().includes(word); };
  const first = (root, s) => Array.from(root.querySelectorAll(s)).find(names);
  const near = first(document, '[role=listbox]')
    || first(document, '[class*=suggest i],[id*=suggest i],[class*=autocomplete i],[id*=autocomplete i],'
                       + '[class*=typeahead i],[class*=dropdown i]');
  let c = near;
  if (!near || !first(near, opt)) {
    const o = first(document, opt);
    c = (near && near.closest(list)) || (o && o.closest(list)) || near;
    if (c && !first(c, opt)) c = near;
  }
  if (!c) return '';
  c.setAttribute('data-hub-probe-box', '1'); return c.outerHTML;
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

CLICK_TAB_JS = """(() => {
  const e = document.querySelector('[data-hub-probe-tab]');
  if (!e) return false; e.click(); return true;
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


async def _choose_tab(tab, mode: str) -> bool:
    """Click the tab whose text is exactly the mode ("rent"/"buy"); when nodriver's click fails (Housing's:
    "Could not find node") the element is clicked from the page's own JS. False when neither worked."""
    try:
        if not await tab.evaluate(TAB_JS % json.dumps(mode)):
            return False
        try:
            await (await tab.select("[data-hub-probe-tab]")).click()
        except Exception:
            if not await tab.evaluate(CLICK_TAB_JS):
                return False
        await tab.sleep(1)
        return True
    except Exception:
        return False


async def _type(el, text: str, tab) -> None:
    for ch in text:
        await el.send_keys(ch)
        await tab.sleep(KEY_DELAY)


async def _suggest(tab, el, area: str, city: str, names=()) -> tuple[int, list[str]]:
    """Type each query (queries()) into the box until a suggestion names its place: (its index, the suggestions)."""
    for typed, target in queries(area, names):
        await el.click()
        try:
            await el.clear_input()
        except Exception:
            pass
        await _type(el, typed, tab)
        await tab.sleep(SUGGEST_WAIT)
        word = _norm(typed).split(" ")[0] if _norm(typed) else ""
        box = await tab.evaluate(BOX_JS % json.dumps(word))
        texts = suggestion_texts(box) if box else []
        i = match_suggestion(texts, target, city)
        if i is not None:
            return i, texts
    raise LookupError(f"no suggestion names the area ({len(queries(area, names))} queries)")


async def _pick_input(tab):
    """The search box element and why. A box that only hints (99acres shows its locality box after the city box
    is focused) gets one click and a second look."""
    for attempt in (0, 1):
        inputs = json.loads(await tab.evaluate(INPUTS_JS))
        i, why = pick_input(inputs)
        if i is None:
            raise NoInput(why)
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


async def _check_drawn(tab) -> None:
    """Raise ScreenLocked when Chrome draws nothing (a locked or sleeping screen: the front tab stays "hidden")."""
    from flats.browser import ScreenLocked
    for wait in (1, 0):  # a new tab may need a moment to come to the front
        if await tab.evaluate("document.visibilityState") != "hidden":
            return
        await tab.sleep(wait)
    raise ScreenLocked()


async def _open_home(tab, site: str, mode: str):
    """Load the site's home page, choose Rent/Buy and return the search box."""
    from flats.browser import check
    await tab.get(HOME[site])
    await tab.sleep(4)
    check(None, await tab.get_content(), HOME[site])  # a wall or captcha is Blocked, as for any page
    # Housing lands on its buy pages (/in/buy/...) unless Rent is chosen, so its rent lookup needs the tab
    if not await _choose_tab(tab, mode) and mode == "rent" and site == "housing":
        await _wait_input(tab)  # no text input either: the page was not drawn (NoInput, loaded once more)
        raise LookupError("the Rent tab could not be clicked")
    return (await _wait_input(tab))[0]


async def resolve(browser, site: str, area: str, mode: str, city: str = "", names=()) -> str:
    """Open the site's home page in a new tab, choose Rent/Buy, type the area (then a prefix of it, then its other
    `names`, at most QUERIES_MAX in all, in the same page), click the suggestion that names it and return the URL the site moves to (the city must show in that suggestion or URL). Raises LookupError when a step finds nothing, ScreenLocked when Chrome draws nothing; cookies are never read."""
    from nodriver import cdp
    from flats.browser import TIMEZONE

    tab = await browser.get("about:blank", new_tab=True)
    try:
        await tab.send(cdp.emulation.set_timezone_override(TIMEZONE))
        try:
            await tab.bring_to_front()  # a background tab is throttled and may draw nothing
        except Exception:
            pass
        await _check_drawn(tab)  # before the site is asked for anything
        try:
            el = await _open_home(tab, site, mode)
        except NoInput:  # the first page after a launch may never draw its box: load it once more, then give up
            el = await _open_home(tab, site, mode)
        i, texts = await _suggest(tab, el, area, city, names)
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
