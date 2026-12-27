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
win.desk = {wait() {}, load() {}, loaded() {}, ready() {}, connect: (tag, f) => { conns[tag] = f; }};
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


def test_a_lockout_hides_the_controls_and_its_note_goes_when_it_ends():
    locked = _run(stored="DummyDeskKey1234", status=[200, 429], ticks=1)
    assert locked["buttons"] == [] and "wrong keys" in locked["msg"].lower(), locked
    over = _run(stored="DummyDeskKey1234", status=[429, 200], ticks=1)
    assert over["msg"] == "" and over["buttons"] and over["buttons"] != ["Enter desk key"], over


def test_a_refusal_after_a_lockout_offers_the_key_button_again():
    out = _run(stored="WrongDummyKey123", status=[403, 429, 403], ticks=2)
    assert out["buttons"] == ["Enter desk key"] and "refused" in out["msg"], out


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


# The whole page's scripts with sockets, requests and timers driven by hand.
PAGE = r"""
const vm = require("vm"), fs = require("fs"), assert = require("assert");
function el(id) {
  const e = {id, style: {}, children: [], textContent: "", className: "", setAttribute() {}, addEventListener(n, f) { this["on" + n] = f; },
    querySelector: sel => el(sel), appendChild(c) { (c.nodeType === 11 ? c.children : [c]).forEach(x => this.children.push(x)); return c; },
    insertBefore(c) { this.children.unshift(c); return c; }, removeChild(c) { this.children.splice(this.children.indexOf(c), 1); },
    get firstChild() { return this.children[0] || null; }};
  return e;
}
const els = {}, socks = [], xhrs = [], timeouts = [], win = {addEventListener() {}};
const $ = id => els[id] || (els[id] = el(id));
const doc = {getElementById: $, createElement: el, createTextNode: t => ({textContent: t}), createDocumentFragment: () => Object.assign(el(), {nodeType: 11}), body: el()};
function XHR() { xhrs.push(this); } XHR.prototype = {open(m, u) { this.m = m; this.u = u; }, setRequestHeader() {}, send() {}};
const answer = (x, status, body) => { xhrs.splice(xhrs.indexOf(x), 1); x.readyState = 4; x.status = status; x.responseText = JSON.stringify(body || {}); x.onreadystatechange(); };
const find = u => xhrs.find(x => x.u === "/api/desk/" + u);
const ctx = {window: win, document: doc, XMLHttpRequest: XHR, WebSocket: function (u) { this.u = u; socks.push(this); this.close = () => {}; },
  setInterval: () => 0, setTimeout: (f, ms) => { timeouts.push([f, ms]); return 0; }, clearTimeout() {}, history: {replaceState() {}},
  localStorage: {getItem: k => k === "deskControlKey" ? "DummyDeskKey1234" : null, setItem() {}}, location: {hash: "", host: "x", protocol: "https:", pathname: "/desk"}};
vm.runInNewContext(fs.readFileSync(0, "utf8"), ctx);
const sock = tag => socks.find(s => s.u.endsWith("=" + tag));
const cap = timeouts.find(t => t[1] === 10000)[0];
eval(process.argv[1]);
"""


def _page(js):
    if not shutil.which("node"):
        pytest.skip("node not installed")
    r = subprocess.run(["node", "-e", PAGE, js], input=_script(), capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_the_page_loader_is_first_in_the_body_and_needs_no_script():
    html = HTML.read_text(encoding="utf-8")
    assert html.index("#loader {") < html.index("fonts.googleapis.com") < html.index("<body")
    assert re.search(r'<body[^>]*>\s*<div id="loader"', html) and 'media="print" onload=' in html


@pytest.mark.parametrize("event", [
    'sock("chat").onopen()', 'sock("stats").onmessage({data: JSON.stringify({type: "x"})})', 'answer(find("minigames"), 200)', "cap()"])
def test_the_page_loader_goes_on_the_first_sign_of_life_or_after_ten_seconds(event):
    _page('assert.equal($("loader").className, ""); ' + event + '; assert.equal($("loader").className, "gone");')


def test_an_error_answer_is_not_data_and_the_rig_says_so_after_the_cap():
    _page("""answer(find("minigames"), 500); assert.equal($("loader").className, "");
      assert.equal($("pcerr").textContent, ""); cap(); assert.equal($("pcerr").textContent, "No data from the PC");""")


def test_widget_loaders_wait_for_data_then_show_reloads():
    _page("""const cls = id => $("wl-" + id).className;
      sock("chat").onopen(); assert.equal(cls("chat"), "wl"); assert.equal($("empty").textContent, "No messages yet.");
      sock("chat").onclose(); assert.equal(cls("chat"), "wl on");
      win.desk.stats({ok: false, error: "PC unreachable"}); assert.equal(cls("rig"), "wl"); assert.equal($("pcerr").textContent, "PC unreachable");
      answer(find("claude-usage"), 200); assert.equal(cls("claude"), "wl");
      sock("claude").onopen(); assert.equal(cls("claude"), "wl on late");
      answer(find("claude-usage"), 0); assert.equal(cls("claude"), "wl");
      answer(find("minigames"), 500); assert.equal(cls("games"), "wl on"); assert.ok($("g-msg").textContent);
      win.desk.channel({type: "stream_stats"}); assert.equal(cls("channel"), "wl");
      win.desk.show("tunes"); assert.equal(cls("music"), "wl on"); assert.equal(cls("queue"), "wl on");
      answer(find("spotify/queue"), 200, {queue: []}); assert.equal(cls("queue"), "wl");
      timeouts.filter(t => t[1] === 10000).pop()[0]();  // Spotify not connected: the wait ends
      assert.equal(cls("music"), "wl"); assert.equal($("m-title").textContent, "Nothing playing");""")


@pytest.mark.parametrize("status", [200, 500, 0])
def test_a_music_button_is_busy_until_the_answer_and_taps_once(status):
    _page("""const b = $("m-next"); b.onclick(); b.onclick(); $("m-up").onclick();
      assert.equal(xhrs.filter(x => x.m === "POST").length, 1); assert.ok(xhrs.find(x => x.m === "POST").timeout > 0);
      assert.ok(b.className.includes("busy")); assert.equal($("m-buttons").className, "working");
      answer(find("spotify/next"), %d, {}); assert.equal(b.className, ""); assert.equal($("m-buttons").className, "");""" % status)


@pytest.mark.parametrize("status", [200, 500, 0])
def test_a_game_button_stays_busy_through_a_poll_and_clears_on_the_answer(status):
    _page("""const bets = {bets: {enabled: true, presets: {win: {}}}, dares: {}};
      answer(find("minigames"), 200, bets);
      const b = $("g-body").children[0].children[1]; assert.equal(b.textContent, "win");
      b.onclick(); b.onclick(); assert.equal(xhrs.filter(x => x.m === "POST").length, 1);
      assert.ok(b.className.includes("busy")); assert.equal($("g-body").className, "working");
      answer(find("bets/open"), %d, {}); assert.ok(!b.className.includes("busy")); assert.equal($("g-body").className, "");
      assert.ok(find("minigames"));""" % status)


def test_a_poll_answered_during_a_request_does_not_redraw_the_busy_button():
    _page("""const bets = {bets: {enabled: true, presets: {win: {}}}, dares: {}}; const x = find("minigames");
      answer(x, 200, bets); const b = $("g-body").children[0].children[1]; b.onclick();
      x.onreadystatechange(); assert.equal($("g-body").children[0].children[1], b);
      answer(find("bets/open"), 200, {}); assert.notEqual($("g-body").children[0].children[1], b);""")


def test_the_game_switch_shows_the_game_posts_a_pick_and_says_why_it_failed():
    _page("""const sw = $("gameswitch"), btns = $("gs-row").children, on = () => btns.map(b => b.className).join(",");
      assert.deepEqual(btns.map(b => b.textContent), ["Valorant", "Deadlock", "GTA 6"]);
      const m = find("minigames"); answer(m, 200, {bets: {}, dares: {}}); assert.notEqual(sw.style.display, "block");  // older backend
      m.responseText = JSON.stringify({bets: {}, dares: {}, game: "valorant"}); m.onreadystatechange();
      assert.equal(sw.style.display, "block"); assert.equal(on(), "on,,");
      btns[0].onclick(); assert.ok(!find("game"));  // already playing it
      btns[2].onclick(); btns[1].onclick(); assert.equal(xhrs.filter(x => x.m === "POST").length, 1);
      const x = find("game"); assert.equal(x.m, "POST"); assert.ok(btns[2].className.includes("busy"));
      assert.ok($("gs-row").className.includes("working")); assert.equal($("gs-msg").textContent, "…");
      answer(x, 400, {reason: "game must be one of valorant, deadlock, gta6"});
      assert.equal($("gs-msg").textContent, "game must be one of valorant, deadlock, gta6"); assert.equal(on(), "on,,");
      assert.ok(!$("gs-row").className.includes("working"));
      btns[2].onclick(); answer(find("game"), 200, {game: "gta6"}); assert.equal(on(), ",,on"); assert.equal($("gs-msg").textContent, "");
      answer(find("minigames"), 403); assert.equal(sw.style.display, "none");""")


def test_the_game_switch_stays_hidden_without_a_key():
    html = HTML.read_text(encoding="utf-8")
    assert "#gameswitch { display: none;" in html  # shown only by showGame, after a poll with the key
    assert html.index("if (!key) { askKey(badNote); return; }") < html.index("function showGame(")


def test_the_gemini_card_shows_the_balance_or_says_it_is_not_set():
    _page("""const all = e => [e.textContent].concat((e.children || []).map(all)).filter(Boolean).join(" ");
      const role = {five_hour: null, seven_day: null, forecast: null, signed_out: false};
      const say = gemini => { win.desk.claude({type: "claude_usage", mode: "solo", roles: {primary: role}, gemini}); return all($("roles")); };
      const g = {requests_today: 1234, day_resets_at: null, today_usd: 0, month_usd: 0.31, left_usd: 9.69, credit_usd: 10,
        refresh_at: new Date(2027, 0, 15).getTime() / 1000, blocked_at: null};
      let t = say(g);
      for (const s of ["$9.69 left of $10", "refreshes 15 Jan", "Requests today 1,234", "Spent this month $0.31", "Estimate"]) assert.ok(t.includes(s), t);
      assert.ok(!t.includes("refused") && !t.includes("not set"));
      t = say(Object.assign({}, g, {left_usd: null, credit_usd: null, refresh_at: null, blocked_at: 1798000000}));
      assert.ok(t.includes("Balance not set") && t.includes("Google refused the last call (limit reached)") && !t.includes("left of"), t);
      assert.ok(!say(null).includes("Gemini")); assert.ok(!say(undefined).includes("Gemini"));""")


def test_the_gemini_card_shows_the_chat_checks_and_the_typed_in_percentages():
    _page("""const all = e => [e.textContent].concat((e.children || []).map(all)).filter(Boolean).join(" ");
      const role = {five_hour: null, seven_day: null, forecast: null, signed_out: true};
      const say = gemini_chat => { win.desk.claude({type: "claude_usage", mode: "solo", roles: {primary: role}, gemini: null, gemini_chat}); return all($("roles")); };
      const at = new Date().setHours(9, 5, 0, 0) / 1000, c = {checks_5h: 2, checks_week: 9, used_5h_pct: 35, used_week_pct: 60, set_at: at};
      let t = say(c);
      for (const s of ["Gemini", "Chat", "2 checks in 5 h, 9 this week", "5 hours 35%", "Week 60%", "typed in 09:05"]) assert.ok(t.includes(s), t);
      t = say(Object.assign({}, c, {used_5h_pct: null})); assert.ok(!t.includes("5 hours") && t.includes("Week 60%"), t);
      t = say(Object.assign({}, c, {checks_5h: 1, used_5h_pct: null, used_week_pct: null, set_at: null}));
      assert.ok(t.includes("1 check in 5 h, 9 this week") && !t.includes("%") && !t.includes("typed"), t);
      assert.ok(!say(null).includes("Chat")); assert.ok(!say(undefined).includes("Gemini"));""")


def test_follower_change_says_today_or_since():
    _page("""const box = el(), parts = {}; box.querySelector = s => parts[s] || (parts[s] = el(s)); els["p-twitch"] = box;
      const mid = new Date().setHours(0, 0, 0, 0) / 1000;
      const say = since => { win.desk.channel({type: "stream_stats", growth: {twitch: {change_today: 12, since}}}); return parts[".change"].textContent; };
      assert.equal(say(mid - 300), "+12 today"); assert.equal(say(mid), "+12 today");
      assert.equal(say(mid + 14 * 3600 + 300), "+12 since 14:05"); assert.ok(/ since \\w+ /.test(say(mid - 3 * 86400)));""")
