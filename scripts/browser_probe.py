"""Open one URL with nodriver, headless and then with a window, and save what the site actually sent.

    venv/bin/python scripts/browser_probe.py <url> [--out DIR]

Same launch as the hub (flats/browser.py _Nodriver: en-IN, Asia/Kolkata, no proxy). For each run, DIR/<mode>/
gets summary.json (final URL, title, status of the first document, HTML length, first 300 characters of visible
text, whether it looks like a challenge page, every XHR/fetch/document response with status and size),
page.html, screenshot.png and xhr-<n>.json (the body of each response matching XHR_KEYS). Cookies are never read, printed or saved. Exits 0 even when the site blocks.
"""
from __future__ import annotations

import argparse
import base64
import asyncio
import json
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from flats import browser  # noqa: E402

SETTLE_SECONDS = 8
KINDS = ("XHR", "Fetch", "Document")


def default_out(url: str, now: float) -> Path:
    host = urlsplit(url).hostname or "page"
    return Path(f"probe-{host}-{time.strftime('%Y%m%d-%H%M%S', time.localtime(now))}")


def table(rows: list[dict]) -> str:
    cols = ("mode", "status", "html", "blocked", "xhr", "wanted", "title")
    lines = ["  ".join(c.ljust(8) for c in cols)]
    for r in rows:
        lines.append("  ".join(str(r.get(c, "")).ljust(8) for c in cols[:-1]) + "  " + str(r.get("title", ""))[:60])
    return "\n".join(lines)


def save_body(d: Path, n: int, got) -> str:
    """Write one getResponseBody answer (body, base64_encoded) to d/xhr-<n>.json; returns the file name."""
    body, b64 = got
    name = f"xhr-{n}.json"
    (d / name).write_bytes(base64.b64decode(body) if b64 else body.encode("utf-8"))
    return name


async def run(url: str, out: Path, headless: bool) -> dict:
    from nodriver import cdp

    mode = "headless" if headless else "window"
    d = out / mode
    d.mkdir(parents=True, exist_ok=True)
    row = {"mode": mode}
    responses: dict[str, dict] = {}
    session = None
    try:
        session = await browser._Nodriver.launch(None, headless=headless)
        tab = await session.browser.get("about:blank")
        await tab.send(cdp.emulation.set_timezone_override(browser.TIMEZONE))
        await tab.send(cdp.network.enable())

        def on_response(e):
            kind = getattr(e.type_, "value", str(e.type_))
            if kind in KINDS:
                responses[e.request_id] = {"kind": kind, "url": e.response.url, "status": e.response.status,
                                           "size": None, "wanted": browser.wanted_xhr(e.response.url)}

        def on_finished(e):
            if e.request_id in responses:
                responses[e.request_id]["size"] = int(e.encoded_data_length)

        tab.add_handler(cdp.network.ResponseReceived, on_response)
        tab.add_handler(cdp.network.LoadingFinished, on_finished)
        await tab.get(url)
        await tab.sleep(SETTLE_SECONDS)
        html = await tab.get_content()
        text = await tab.evaluate("document.body ? document.body.innerText : ''") or ""
        docs = [r for r in responses.values() if r["kind"] == "Document"]
        nets = [r for r in responses.values() if r["kind"] != "Document"]
        row.update(final_url=await tab.evaluate("location.href"), title=await tab.evaluate("document.title"),
                   status=docs[0]["status"] if docs else None, html=len(html), text=str(text)[:300],
                   blocked=browser._wall(html), xhr=len(nets), wanted=sum(r["wanted"] for r in nets),
                   responses=list(responses.values()))
        (d / "page.html").write_text(html, encoding="utf-8")
        for n, (rid, r) in enumerate((k, v) for k, v in list(responses.items()) if v["wanted"]):
            try:
                r["body_file"] = save_body(d, n, await tab.send(cdp.network.get_response_body(rid)))
            except Exception as e:  # an evicted or failed body: say so and carry on
                r["body_file"] = f"{type(e).__name__}: {e}"
        await tab.save_screenshot(str(d / "screenshot.png"))
    except Exception as e:  # report and carry on: a failed run is evidence too
        row["error"] = f"{type(e).__name__}: {e}"
    finally:
        if session is not None:
            await session.close()
    (d / "summary.json").write_text(json.dumps(row, indent=2, ensure_ascii=False), encoding="utf-8")
    return row


async def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("url")
    ap.add_argument("--out", type=Path)
    a = ap.parse_args(argv)
    out = a.out or default_out(a.url, time.time())
    rows = [await run(a.url, out, h) for h in (True, False)]
    for r in rows:
        print(f"\n[{r['mode']}] {r.get('final_url', '')}\n  {r.get('error') or r.get('text', '')[:300]!r}")
        for x in r.get("responses", []):
            if x["kind"] != "Document" or x["wanted"]:
                print(f"  {'*' if x['wanted'] else ' '} {x['status']} {x['size']} {x['url'][:150]}")
    print("\n" + table(rows) + f"\n\nSaved in {out}/ (* = matches XHR_KEYS)")
    return 0


if __name__ == "__main__":
    import nodriver  # its own loop, as scripts/install_browser.sh uses

    sys.exit(nodriver.loop().run_until_complete(main()))
