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
