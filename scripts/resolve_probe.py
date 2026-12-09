"""Type an area into 99acres' or Housing's own search box and save what the site suggests and where it leads.

    venv/bin/python scripts/resolve_probe.py <acres99|housing> "<area>" "<city>" [--mode rent|buy] [--out DIR]

Stage 1 of resolving a site's area URL by itself (task 094): evidence only, no hub behaviour. Same nodriver launch
as the hub (flats/browser.py _Nodriver), always with a visible window. Opens the site's home page, clicks a Rent/Buy
tab if one is visible, picks the search input heuristically, types "<area>" slowly (the city is only recorded), waits, saves
suggestions.html (the dropdown's outer HTML, else the page) and screenshot.png, clicks the first suggestion that
contains the area, presses the search button or Enter, waits, and writes summary.json: the steps (each with ok and
what it did or why it failed), the input picked, suggestion texts, every XHR/fetch after typing (starred when the
URL holds suggest/autocomplete/search/locality/gql), final URL and title. Cookies are never read. Exits 0 always.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flats import browser  # noqa: E402
from flats.resolve import (BOX_JS, BUTTON_JS, HOME, INPUTS_JS, KEY_DELAY, MARK_OPTION_JS, SUGGEST_WAIT,  # noqa: E402,F401
                           TAB_JS, TEXTISH, HINT, _norm, _type, _visible_attr, inputs_from_html, match_suggestion,
                           pick_input, suggestion_texts)

STAR = ("suggest", "autocomplete", "search", "locality", "gql")
KINDS = ("XHR", "Fetch")
SETTLE_SECONDS = 8


def starred(url: str) -> bool:
    u = url.lower()
    return any(k in u for k in STAR)


async def run(site: str, area: str, city: str, mode: str, out: Path) -> dict:
    from nodriver import cdp

    out.mkdir(parents=True, exist_ok=True)
    s: dict = {"site": site, "area": area, "city": city, "mode": mode, "steps": [], "suggestions": [], "xhr": []}
    state: dict = {}
    responses: dict[str, dict] = {}
    after = {"typing": False}

    async def step(name, fn):
        try:
            res = await fn()
            s["steps"].append({"step": name, "ok": True, "result": res})
            return res
        except Exception as e:  # report and carry on: a failed step is evidence too
            s["steps"].append({"step": name, "ok": False, "error": f"{type(e).__name__}: {e}"})
            return None

    session = None
    try:
        session = await browser._Nodriver.launch(None, headless=False)
        tab = await session.browser.get("about:blank")
        await tab.send(cdp.emulation.set_timezone_override(browser.TIMEZONE))
        await tab.send(cdp.network.enable())

        def on_response(e):
            kind = getattr(e.type_, "value", str(e.type_))
            if after["typing"] and kind in KINDS:
                responses[e.request_id] = {"url": e.response.url, "status": e.response.status, "size": None,
                                           "star": starred(e.response.url)}

        def on_finished(e):
            if e.request_id in responses:
                responses[e.request_id]["size"] = int(e.encoded_data_length)

        tab.add_handler(cdp.network.ResponseReceived, on_response)
        tab.add_handler(cdp.network.LoadingFinished, on_finished)

        async def open_home():
            await tab.get(HOME[site])
            await tab.sleep(4)
            return await tab.evaluate("location.href")

        async def pick_tab():
            hit = await tab.evaluate(TAB_JS % json.dumps(mode))
            if not hit:
                return f"no visible {mode!r} tab (left as is)"
            await (await tab.select("[data-hub-probe-tab]")).click()
            await tab.sleep(1)
            return f"clicked {hit.strip()}"

        async def find_input():
            inputs = json.loads(await tab.evaluate(INPUTS_JS))
            i, why = pick_input(inputs)
            s["input_candidates"] = inputs
            if i is None:
                raise LookupError(why)
            state["input"] = (await tab.select_all("input"))[i]
            s["input"] = {**inputs[i], "index": i, "why": why}
            print(f"input #{i}: {why}")
            return s["input"]

        async def type_area():
            el = state["input"]
            await el.click()
            after["typing"] = True
            await _type(el, area, tab)
            await tab.sleep(SUGGEST_WAIT)
            return "typed"

        async def save_suggestions():
            word = json.dumps(_norm(area).split(" ")[0] if _norm(area) else "")
            box = await tab.evaluate(BOX_JS % word)
            (out / "suggestions.html").write_text(box or await tab.get_content(), encoding="utf-8")
            await tab.save_screenshot(str(out / "screenshot.png"))
            texts = suggestion_texts(box) if box else []
            state["by_index"] = bool(texts)
            if not texts and box:  # no li/option inside: one line of the box per suggestion
                texts = [t.strip() for t in (await tab.evaluate(
                    "document.querySelector('[data-hub-probe-box]').innerText") or "").splitlines() if t.strip()]
            s["suggestions"] = texts
            return f"{'dropdown' if box else 'no dropdown found, saved the page'}, {len(texts)} suggestions"

        async def click_suggestion():
            i = match_suggestion(s["suggestions"], area)
            if i is None:
                raise LookupError("no suggestion contains the area")
            if state.get("by_index") and await tab.evaluate(MARK_OPTION_JS % i):
                await (await tab.select("[data-hub-probe-pick]")).click()
            else:
                await (await tab.find(s["suggestions"][i], best_match=True)).click()
            state["clicked_at"] = await tab.evaluate("location.href")
            await tab.sleep(2)
            return s["suggestions"][i]

        async def press_search():
            if state.get("clicked_at") and await tab.evaluate("location.href") != state["clicked_at"]:
                return "page already moved after the suggestion click"
            hit = await tab.evaluate(BUTTON_JS)
            if hit:
                await (await tab.select("[data-hub-probe-go]")).click()
                return f"clicked {hit}"
            for kind in ("keyDown", "keyUp"):
                await tab.send(cdp.input_.dispatch_key_event(kind, key="Enter", code="Enter",
                                                             windows_virtual_key_code=13, text="\r"))
            return "pressed Enter"

        if await step("open home", open_home) is not None:
            await step("rent/buy tab", pick_tab)
            if await step("find input", find_input) is not None and await step("type area", type_area):
                await step("save suggestions", save_suggestions)
                if await step("click suggestion", click_suggestion) is not None:
                    await step("search", press_search)
        await tab.sleep(SETTLE_SECONDS)
        s["final_url"] = await tab.evaluate("location.href")
        s["title"] = await tab.evaluate("document.title")
        if not (out / "screenshot.png").exists():
            await tab.save_screenshot(str(out / "screenshot.png"))
    except Exception as e:
        s["error"] = f"{type(e).__name__}: {e}"
    finally:
        if session is not None:
            try:
                await session.close()
            except Exception:
                pass
    s["xhr"] = list(responses.values())
    (out / "summary.json").write_text(json.dumps(s, indent=2, ensure_ascii=False), encoding="utf-8")
    return s


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("site", choices=sorted(HOME))
    ap.add_argument("area")
    ap.add_argument("city")
    ap.add_argument("--mode", choices=("rent", "buy"), default="rent")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    out = a.out or Path(f"resolve-{a.site}-{_norm(a.area).replace(' ', '-')}-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        s = await run(a.site, a.area, a.city, a.mode, out)
    except Exception as e:
        print(f"probe failed: {type(e).__name__}: {e}")
        return 0
    for st in s["steps"]:
        print(f"  {'ok ' if st['ok'] else 'ERR'} {st['step']}: {st.get('result') or st.get('error')}")
    for t in s["suggestions"]:
        print(f"  - {t}")
    for x in s["xhr"]:
        print(f"  {'*' if x['star'] else ' '} {x['status']} {x['size']} {x['url'][:150]}")
    print(f"\nfinal: {s.get('final_url')}\n{s.get('error') or ''}\nSaved in {out}/ (* = suggest-like URL)")
    return 0


if __name__ == "__main__":
    import nodriver  # its own loop, as scripts/browser_probe.py uses

    sys.exit(nodriver.loop().run_until_complete(main()))
