import re
import shutil
import subprocess
from pathlib import Path

import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from core import db, server
from core.config import config

HTML = Path(__file__).parent.parent / "desk" / "desk.html"
ACORN = Path(__file__).parent.parent.parent / "Site" / "node_modules" / "acorn"


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "x.db")
    (tmp_path / "_next").mkdir()
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "site_out_dir": str(tmp_path)})
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


@pytest.mark.asyncio
async def test_desk_is_open_and_carries_its_own_csp(client):
    resp = await client.get("/desk", allow_redirects=False)
    assert resp.status == 200
    assert resp.content_type == "text/html"
    assert "<title>Desk</title>" in await resp.text()
    csp = resp.headers["Content-Security-Policy"]
    assert csp == server.DESK_CSP
    assert "script-src 'unsafe-inline'" in csp and "connect-src 'self' ws: wss:" in csp
    icon = await client.get("/desk/icon.png")
    assert icon.status == 200 and icon.content_type == "image/png"


@pytest.mark.asyncio
async def test_desk_does_not_open_anything_beside_it(client):
    assert (await client.get("/desk/x", allow_redirects=False)).status in (302, 401, 404)
    assert (await client.get("/deskx", allow_redirects=False)).status in (302, 401)


def _script() -> str:
    # Every inline script: the stats/chat one and the bets & dares controls.
    return "\n;\n".join(re.findall(r"<script>(.*?)</script>", HTML.read_text(encoding="utf-8"), re.S))


def test_desk_script_has_no_es6_and_no_inner_html():
    js = _script()
    for bad in (r"=>", r"`", r"\blet\s", r"\bconst\s", r"\bclass\s", r"\basync\s", r"\bfetch\(", r"innerHTML"):
        assert not re.search(bad, js), bad


@pytest.mark.skipif(not shutil.which("node") or not ACORN.exists(), reason="needs node and the site's acorn")
def test_desk_script_parses_as_es5():
    check = f"require({str(ACORN)!r}).parse(require('fs').readFileSync(0, 'utf8'), {{ecmaVersion: 5}})"
    r = subprocess.run(["node", "-e", check], input=_script(), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


HARNESS = r"""
const vm = require("vm"), fs = require("fs");
const input = JSON.parse(process.argv[1]), out = {stored: null, replaced: false, reloaded: false, sent: [], calls: [], shown: "none", buttons: [], msg: ""};
const store = {}; if (input.stored !== null) store.deskControlKey = input.stored;
function el(id) {
  const e = {id, style: {}, children: [], textContent: "", className: "", offsetHeight: 50, addEventListener(n, f) { this["on" + n] = f; }, setAttribute() {},
    insertBefore(c) { this.children.unshift(c); return c; }, appendChild(c) { (c.nodeType === 11 ? c.children : [c]).forEach(x => this.children.push(x)); return c; },
    removeChild(c) { this.children.splice(this.children.indexOf(c), 1); }, get firstChild() { return this.children[0] || null; }};
  return e;
}
const els = {wrap: el("wrap")}; const doc = {getElementById: id => els[id] || (els[id] = el(id)), createElement: t => el(t), createDocumentFragment: () => Object.assign(el("frag"), {nodeType: 11})};
const listeners = {}, conns = {}, timers = []; let tick = null;
const win = {navigator: {}, innerHeight: input.height || 768, addEventListener: (n, f) => { listeners[n] = f; }, prompt: () => input.prompt};
function XHR() { this.h = {}; } XHR.prototype.open = function (m, u) { this.u = u; }; XHR.prototype.setRequestHeader = function (k, v) { this.h[k] = v; };
XHR.prototype.send = function () { out.sent.push(this.h["X-Desk-Key"]); out.calls.push([this.u, this.h["X-Desk-Key"]]); this.readyState = 4; this.status = Array.isArray(input.status) ? input.status.shift() : input.status;
  this.responseText = this.status === 200 ? JSON.stringify(input.live ? {bets: {active: {phase: "open", question: "Win?", options: [], pools: {}, seconds_left: 9}}, dares: {}} : {bets: {enabled: true, presets: {win: {question: "Win?", options: ["yes", "no"]}}}, dares: {}}) : "{}"; this.onreadystatechange(); };
const ctx = {window: win, document: doc, XMLHttpRequest: XHR, setInterval: (f, ms) => { tick = f; timers.push([f, ms]); return 0; }, setTimeout: () => 0, clearTimeout: () => 0, JSON,
  localStorage: {getItem: k => (k in store ? store[k] : null), setItem: (k, v) => { if (input.private) throw new Error("QuotaExceededError"); store[k] = v; out.stored = v; }},
  history: {replaceState: () => { out.replaced = true; }},
  location: {hash: input.hash, pathname: "/desk", reload: () => { out.reloaded = true; }}};
if (input.panel) win.desk = {connect: (tag, f) => { conns[tag] = f; }};
vm.runInNewContext(fs.readFileSync(0, "utf8"), ctx);
if (input.click) els["g-body"].children[0].onclick();
if (input.ticks) for (let i = 0; i < input.ticks; i++) tick();
out.hash = ctx.location.hash;
if (input.hashchange) { ctx.location.hash = input.hashchange; listeners.hashchange(); }
out.shown = els.games ? els.games.style.display || "none" : "none";
out.buttons = els["g-body"] ? els["g-body"].children.map(c => c.textContent) : [];
out.msg = els["g-msg"] ? els["g-msg"].textContent : "";
out.dot = els.gamesdot ? els.gamesdot.className : "";
if (input.panel) {
  const usage = () => { const c = out.calls.filter(x => x[0] === "/api/desk/claude-usage"); out.calls = []; return c; };
  out.load = usage();
  conns.claude({type: "claude_usage_changed"}); out.ping = usage();
  timers.filter(t => t[1] === 60000).forEach(t => t[0]()); out.minute = usage();
}
console.log(JSON.stringify(out));
"""


def _controls_script() -> str:
    return re.findall(r"<script>(.*?)</script>", HTML.read_text(encoding="utf-8"), re.S)[-2]


def _panel_script() -> str:
    # Everything after the stats/chat script, which the harness replaces with a stub window.desk.
    return "\n;\n".join(re.findall(r"<script>(.*?)</script>", HTML.read_text(encoding="utf-8"), re.S)[1:])


def _run(hash="", stored=None, status=200, prompt=None, click=False, hashchange=None, ticks=0, private=False, live=False, panel=False):
    import json
    if not shutil.which("node"):
        pytest.skip("node not installed")
    arg = json.dumps({"hash": hash, "stored": stored, "status": status, "prompt": prompt, "click": click, "hashchange": hashchange, "ticks": ticks, "private": private, "live": live, "panel": panel})
    r = subprocess.run(["node", "-e", HARNESS, arg], input=_panel_script() if panel else _controls_script(), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return json.loads(r.stdout)


def test_a_key_in_the_link_is_stored_and_always_removed_from_the_address():
    out = _run(hash="#key=DummyDeskKey1234")
    assert out["stored"] == "DummyDeskKey1234" and out["replaced"] and out["sent"] == ["DummyDeskKey1234"]


def test_a_mangled_link_is_no_key_and_never_kills_the_controls():
    out = _run(hash="#key=%zz")
    assert out["replaced"] and out["stored"] is None and out["sent"] == []
    assert out["shown"] == "block" and out["buttons"] == ["Enter desk key"]


def test_with_no_key_stored_the_home_screen_app_offers_to_enter_one():
    out = _run()
    assert out["shown"] == "block" and out["buttons"] == ["Enter desk key"] and out["sent"] == []
    typed = _run(prompt="DummyDeskKey1234", click=True)
    assert typed["stored"] == "DummyDeskKey1234" and typed["reloaded"]
    cancelled = _run(prompt=None, click=True)
    assert cancelled["stored"] is None and not cancelled["reloaded"]


def test_a_stored_key_is_used_without_a_link():
    out = _run(stored="DummyDeskKey1234")
    assert out["sent"] == ["DummyDeskKey1234"] and not out["replaced"]


def test_a_refused_key_offers_to_enter_it_again():
    out = _run(stored="WrongDummyKey123", status=403)
    assert out["shown"] == "block" and out["buttons"] == ["Enter desk key"] and "refused" in out["msg"]


def test_a_new_key_typed_into_an_open_page_reloads_it():
    assert _run(stored="DummyDeskKey1234", hashchange="#key=OtherDummyKey99")["reloaded"]
    assert not _run(stored="DummyDeskKey1234", hashchange="#chat")["reloaded"]


def test_a_key_the_server_could_never_accept_is_refused_with_a_word():
    smart = _run(hash="#key=" + "Dummy%E2%80%99DeskKey1")  # an iOS smart quote
    assert smart["stored"] is None and smart["sent"] == [] and "can't be right" in smart["msg"]
    short = _run(prompt="short", click=True)
    assert short["stored"] is None and not short["reloaded"] and "can't be right" in short["msg"]
    assert _run(stored="Dummy\u2019DeskKey1")["sent"] == []


def test_a_refused_key_replaces_the_drawn_controls():
    # Controls drawn by a good poll, then the key is changed in Settings (403).
    out = _run(stored="WrongDummyKey123", status=[200, 403], ticks=1)
    assert out["buttons"] == ["Enter desk key"], out


def test_a_bad_link_is_reported_even_with_a_good_key_stored():
    out = _run(stored="DummyDeskKey1234", hash="#key=short")
    assert out["sent"] == ["DummyDeskKey1234"] and "can't be right" in out["msg"]


def test_private_browsing_still_takes_the_key_for_this_visit():
    typed = _run(prompt="DummyDeskKey1234", click=True, private=True)
    assert not typed["reloaded"] and typed["hash"] == "key=DummyDeskKey1234"
    linked = _run(hash="#key=DummyDeskKey1234", private=True)
    assert linked["sent"] == ["DummyDeskKey1234"] and "private browsing" in linked["msg"]


def test_the_refusal_note_goes_once_the_key_works_again():
    out = _run(stored="DummyDeskKey1234", status=[403, 200], ticks=1)
    assert out["msg"] == "" and out["sent"] == ["DummyDeskKey1234", "DummyDeskKey1234"]


def test_claude_usage_is_fetched_with_the_key_on_load_after_a_ping_and_every_minute():
    out = _run(stored="DummyDeskKey1234", panel=True)
    want = ["/api/desk/claude-usage", "DummyDeskKey1234"]
    assert out["load"] == [want] and out["ping"] == [want] and out["minute"] == [want]


def test_a_live_bet_puts_a_dot_on_the_tab():
    assert _run(stored="DummyDeskKey1234", live=True)["dot"] == "on"
    assert _run(stored="DummyDeskKey1234")["dot"] == ""
    assert _run(stored="DummyDeskKey1234", live=True, status=[200, 403], ticks=1)["dot"] == ""


CHIPS = r"""
const vm = require("vm"), fs = require("fs");
function el(id) {
  return {id, style: {}, children: [], textContent: "", className: "", offsetHeight: 50, setAttribute() {}, addEventListener() {},
    querySelector: sel => el(sel),
    appendChild(c) { this.children.push(c); return c; }, insertBefore(c) { this.children.unshift(c); return c; },
    removeChild(c) { this.children.splice(this.children.indexOf(c), 1); }, get firstChild() { return this.children[0] || null; }};
}
const els = {}; const doc = {getElementById: id => els[id] || (els[id] = el(id)), createElement: t => el(t), createTextNode: t => ({textContent: t}),
  createDocumentFragment: () => el("frag"), body: el("body")};
const win = {navigator: {}, innerHeight: 768, addEventListener() {}, location: {protocol: "https:", host: "x"}};
const ctx = {window: win, document: doc, WebSocket: function () { this.close = () => {}; }, setInterval: () => 0, setTimeout: () => 0,
  clearTimeout: () => 0, clearInterval: () => 0, location: win.location};
vm.runInNewContext(fs.readFileSync(0, "utf8"), ctx);
win.desk.stats(JSON.parse(process.argv[1]));
console.log(JSON.stringify(els.strip.children.map(c => c.className)));
"""


def test_temperature_chips_turn_amber_then_red_ssd_included():
    import json
    if not shutil.which("node"):
        pytest.skip("node not installed")
    stats = {"ok": True, "cpu": {"temps": [{"name": "Core", "value": 96}, {"name": "CCD1", "value": 90}, {"name": "CCD2", "value": 50}]},
             "gpu": {}, "ram": {}, "drives": [{"name": "KINGSTON SNV3S2000G", "temp": 72}, {"name": "B", "temp": 63}, {"name": "C", "temp": 40},
                                              {"name": "D", "temp": None}]}
    first = re.findall(r"<script>(.*?)</script>", HTML.read_text(encoding="utf-8"), re.S)[0]
    r = subprocess.run(["node", "-e", CHIPS, json.dumps(stats)], input=first, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout) == ["chip hot", "chip warn", "chip", "chip hot", "chip warn", "chip", "chip"]
