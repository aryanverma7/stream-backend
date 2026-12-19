import pytest
import pytest_asyncio
from aiohttp.test_utils import TestClient, TestServer

from core import auth
from core import db
from core import server
from core.config import config

PAGE_CSP_EXPECTED = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/client; "
              "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
              "img-src 'self' data: blob:; media-src 'self' blob: https://www.googleapis.com https://*.googleusercontent.com; connect-src 'self' https://accounts.google.com/gsi/ https://oauth2.googleapis.com https://www.googleapis.com https://*.googleusercontent.com; "
              "frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


@pytest_asyncio.fixture
async def client(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "x.db")
    out = tmp_path / "out"
    (out / "_next").mkdir(parents=True)
    (out / "editor").mkdir()
    (out / "editor" / "media-sw.js").write_text("//sw")
    (out / "editor" / "other.js").write_text("//x")
    for name in ("index.html", "editor.html", "admin.html"):
        (out / name).write_text("<!doctype html><p>hi</p>")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"],
                                          "editor_github_username": "cutguy", "site_out_dir": str(out)})
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def _cookie(user, role):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, role)}"}


@pytest.mark.asyncio
async def test_editor_and_admin_pages_carry_the_full_csp(client):
    for path, who, csp in (("/editor", ("cutguy", "editor"), YOUTUBE_CSP), ("/admin", ("aryan", "admin"), PAGE_CSP_EXPECTED),
                           ("/editor.html", ("aryan", "admin"), YOUTUBE_CSP),
                           ("/admin.html", ("aryan", "admin"), PAGE_CSP_EXPECTED)):
        resp = await client.get(path, headers=_cookie(*who), allow_redirects=False)
        assert resp.status == 200 and resp.content_type == "text/html", path
        assert resp.headers["Content-Security-Policy"] == csp, path
        assert resp.headers["X-Content-Type-Options"] == "nosniff", path


# Recommended reels (references.py): YouTube's IFrame API, its player scripts, thumbnails and the
# no-cookie embed, on editor pages only.
YOUTUBE_CSP = ("default-src 'self'; script-src 'self' 'unsafe-inline' https://accounts.google.com/gsi/client "
               "https://www.youtube.com/iframe_api https://www.youtube.com/s/player/; "
               "style-src 'self' 'unsafe-inline' https://fonts.googleapis.com; font-src https://fonts.gstatic.com; "
               "img-src 'self' data: blob: https://i.ytimg.com; media-src 'self' blob: https://www.googleapis.com https://*.googleusercontent.com; connect-src 'self' https://accounts.google.com/gsi/ https://oauth2.googleapis.com https://www.googleapis.com https://*.googleusercontent.com; "
               "frame-src 'self' https://www.youtube-nocookie.com https://www.instagram.com; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


@pytest.mark.asyncio
async def test_homepage_and_api_only_forbid_framing(client):
    resp = await client.get("/")
    assert resp.status == 200
    assert resp.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    resp = await client.get("/index.html", headers=_cookie("aryan", "admin"))
    assert resp.status == 200 and resp.content_type == "text/html"
    assert resp.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    resp = await client.get("/api/editor/me", headers=_cookie("cutguy", "editor"))
    assert resp.status == 200
    assert resp.headers["Content-Security-Policy"] == "frame-ancestors 'none'"
    assert resp.headers["X-Content-Type-Options"] == "nosniff"
    resp = await client.get("/api/editor/me")  # refused by auth: still headed
    assert resp.status == 401 and resp.headers["X-Content-Type-Options"] == "nosniff"


def test_page_csp_allows_googleusercontent():
    assert "https://*.googleusercontent.com" in server.PAGE_CSP


@pytest.mark.asyncio
async def test_media_sw_gets_service_worker_allowed(client):
    resp = await client.get("/editor/media-sw.js", headers=_cookie("cutguy", "editor"))
    assert resp.status == 200 and resp.headers["Service-Worker-Allowed"] == "/editor"


@pytest.mark.asyncio
async def test_other_editor_files_do_not(client):
    resp = await client.get("/editor/other.js", headers=_cookie("cutguy", "editor"))
    assert resp.status == 200 and "Service-Worker-Allowed" not in resp.headers


def test_csp_connect_src_lists_each_google_origin_separately():
    """A missing space once glued two origins into one token, blocking every Drive fetch."""
    from core.server import PAGE_CSP
    connect = next(d for d in PAGE_CSP.split(";") if d.strip().startswith("connect-src")).split()
    for origin in ("https://www.googleapis.com", "https://*.googleusercontent.com",
                   "https://oauth2.googleapis.com", "https://accounts.google.com/gsi/"):
        assert origin in connect
