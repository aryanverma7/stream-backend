"""Task 069: households (mems), site sign-ins through connectors, contact reveal, crowd votes, shared lists, undo.
No network: aioresponses replies shaped after .duo/tasks/069/endpoints.md, or a fake connector."""
import asyncio
import json
import logging
import re
import time
from collections import deque
from datetime import date, timedelta
from types import SimpleNamespace

import pytest
import aiohttp
import pytest_asyncio
from aioresponses import aioresponses
from aiohttp.test_utils import TestClient, TestServer

from core import auth, db, server
from core.config import config
from flats import blocks, connectors, flats_api, household as hh, mem, mem_api, store
from flats.connectors import LoginError, Refused, RevealError, acres99, magicbricks as mbc, nobroker as nbc
from flats.models import Listing

NB = "https://www.nobroker.in"
SECRET = "sekrit-session-value"


@pytest.fixture(autouse=True)
def _setup(tmp_path, monkeypatch):
    db.use_path_for_tests(tmp_path / "mem.db")
    monkeypatch.setattr(config, "_data", {"authorized_github_usernames": ["aryan"], "flats_open_login": True})

    async def no_sleep(_):
        return None
    monkeypatch.setattr(connectors, "sleep", no_sleep)
    connectors._last.clear()
    for d in (flats_api.jobs, mem_api._reveals, mem_api._logins, mem_api._writes, hh._undo):
        d.clear()
    mem_api._revealing.clear()


@pytest_asyncio.fixture
async def client():
    c = TestClient(TestServer(server.build_app()))
    await c.start_server()
    yield c
    await c.close()


def H(user):
    return {"Cookie": f"{auth.SESSION_COOKIE_NAME}={auth.create_session(user, auth.role_for_username(user))}"}


def L(source="nobroker", id="p1", **kw):
    return Listing(source=source, id=id, url=f"https://x/{id}", mode="rent", price=30000, bhk=2, **kw)


# --- connectors ----------------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_nobroker_login_otp_then_signed_in_and_wrong_codes():
    with aioresponses() as m:
        m.post(re.compile(r".*/api/v3/account/otp/send.*"), payload={"status": 200, "message": "OTP sent"})
        st = await nbc.start_login("9876543210")
        assert st["ask"] == "otp" and st["captcha_image"] is None and st["state"]["jar"]["phone"] == "9876543210"
        m.post(f"{NB}/api/v3/account/otp/validate", payload={"data": {"statusCode": 10001}})
        m.post(f"{NB}/api/v3/account/otp/validate", payload={"data": {"statusCode": 10001}})
        st2 = await nbc.continue_login(st["state"], "0000")
        assert st2["ask"] == "otp" and st2["state"]["tries"] == 1
        st3 = await nbc.continue_login(st2["state"], "1111")
        assert st3["state"]["tries"] == 2
        m.post(f"{NB}/api/v3/account/otp/validate", payload={"data": {"statusCode": 10001}})
        with pytest.raises(LoginError):
            await nbc.continue_login(st3["state"], "2222")
        m.post(f"{NB}/api/v3/account/otp/validate", payload={"data": {"statusCode": 10003}})
        done = await nbc.continue_login(st["state"], "1234")
        assert done["ask"] is None and "cookies" in done["state"]["jar"]


@pytest.mark.asyncio
async def test_nobroker_refusals_are_refused_never_solved():
    with aioresponses() as m:
        m.post(re.compile(r".*/otp/send.*"), status=403, body="nope")
        with pytest.raises(Refused, match="403"):
            await nbc.start_login("9876543210")
        m.post(re.compile(r".*/otp/send.*"), payload={"error": "captcha required", "captchaRequired": True})
        with pytest.raises(Refused, match="captcha"):
            await nbc.start_login("9876543210")
        m.post(re.compile(r".*/otp/send.*"), status=200, body="<html>Just a moment...</html>")
        with pytest.raises(Refused, match="challenge"):
            await nbc.start_login("9876543210")


@pytest.mark.asyncio
async def test_magicbricks_captcha_is_shown_as_a_data_url_then_otp_then_signed_in():
    page = '<form><img id="cap" src="/userauth/captcha?x=1" alt=""></form>'
    with aioresponses() as m:
        m.get("https://accounts.magicbricks.com/userauth/login", body=page)
        m.get("https://accounts.magicbricks.com/userauth/captcha?x=1", body=b"\x89PNG", content_type="image/png")
        st = await mbc.start_login("9876543210")
        assert st["ask"] == "captcha" and st["captcha_image"] == "data:image/png;base64,iVBORw=="
        m.post("https://accounts.magicbricks.com/userauth/api/validate-mobile",
               payload={"maskedMobile": "98xxxx10", "key": "K1", "token": "T1", "otpTimerValue": 30})
        st2 = await mbc.continue_login(st["state"], "ab12")
        assert st2["ask"] == "otp" and st2["state"]["key"] == "K1"
        m.post("https://accounts.magicbricks.com/userauth/api/verify-login-otp", payload={"token": "T2"})
        m.post("https://accounts.magicbricks.com/userauth/loginuser", body="ok")
        # aioresponses does not fill the jar from Set-Cookie: the session cookie stands in as already set
        state = {**st2["state"], "jar": {**st2["state"]["jar"],
                                         "cookies": [["userUniqToken", SECRET, "magicbricks.com", "/"]]}}
        done = await mbc.continue_login(state, "1234")
        assert done["ask"] is None and ["userUniqToken", SECRET, "magicbricks.com", "/"] in done["state"]["jar"]["cookies"]


@pytest.mark.asyncio
async def test_magicbricks_wrong_captcha_shows_a_new_one():
    with aioresponses() as m:
        m.post("https://accounts.magicbricks.com/userauth/api/validate-mobile", payload={"status": "CAPTCHA_ERROR"})
        m.get("https://accounts.magicbricks.com/userauth/login", body='<img src="captcha.jpg">')
        m.get("https://accounts.magicbricks.com/userauth/captcha.jpg", body=b"j", content_type="image/jpeg")
        st = await mbc.continue_login({"jar": {"phone": "9876543210"}, "stage": "captcha", "tries": 0}, "zz")
        assert st["ask"] == "captcha" and st["captcha_image"].startswith("data:image/jpeg;base64,")


@pytest.mark.asyncio
async def test_nobroker_reveal_sent_paywall_needs_otp_and_blocked():
    l = L(site_ref={"propertyId": "p1", "ownerName": "Ravi"})
    jar = {"phone": "9876543210", "cookies": []}
    contact_url = re.compile(r".*/api/v3/activity/contact/p1\?.*")
    with aioresponses() as m:
        m.get(contact_url, payload={"data": {"sent": "Y", "message": "SENT"}})
        m.get(f"{NB}/api/v3/user/contacted/p1", payload={"data": {"owner_phone": "9123456789"}})
        assert await nbc.reveal(jar, l) == {"name": "Ravi", "phone": "9123456789", "said_role": "owner",
                                            "virtual": False}
        for msg, kind in (("NO_PLAN", "paywall"), ("PHONE_NOTVERIFIED", "needs_otp"), ("requested", "pending")):
            m.get(contact_url, payload={"data": {"sent": "N", "message": msg}})
            with pytest.raises(RevealError) as e:
                await nbc.reveal(jar, l)
            assert e.value.kind == kind
        m.get(contact_url, status=429)
        with pytest.raises(Refused):
            await nbc.reveal(jar, l)


@pytest.mark.asyncio
async def test_magicbricks_reveal_real_and_virtual_numbers_and_no_fingerprint():
    l = L("magicbricks", "m1", site_ref={"encId": "E", "oid": "O", "userType": "I", "oname": "Seema"})
    jar = {"phone": "9876543210", "cookies": [["userUniqToken", SECRET, "magicbricks.com", "/"]]}
    with aioresponses() as m:
        m.post("https://www.magicbricks.com/mbcontact/initiateContact", payload={"status": "SUCCESS"})
        m.post("https://www.magicbricks.com/mbcontact/getTotalContactBT", payload={"data": {"virtualNumber": "08012345678"}})
        ct = await mbc.reveal(jar, l)
        assert ct == {"name": "Seema", "phone": "08012345678", "said_role": "owner", "virtual": True}
        sent = [c for k, calls in m.requests.items() for c in calls if "initiateContact" in str(k[1])][0]
        assert not any("finger" in k.lower() or "visitor" in k.lower() for k in sent.kwargs["json"])
        m.post("https://www.magicbricks.com/mbcontact/initiateContact", payload={"status": "SUCCESS"})
        m.post("https://www.magicbricks.com/mbcontact/getTotalContactBT", payload={"mobileNumber": "+91 9988776655"})
        assert (await mbc.reveal(jar, l))["virtual"] is False
        m.post("https://www.magicbricks.com/mbcontact/initiateContact", payload={"status": "SUCCESS"})
        m.post("https://www.magicbricks.com/mbcontact/getTotalContactBT",
               payload={"contactLimit": {"hasFreeContactsRemaining": False, "isPrimeSubscribedUser": False}})
        with pytest.raises(RevealError) as e:
            await mbc.reveal(jar, l)
        assert e.value.kind == "paywall"
    with pytest.raises(RevealError) as e:  # no session cookie: signed out, the site is never asked
        await mbc.reveal({"phone": "1", "cookies": []}, l)
    assert e.value.kind == "signed_out"


@pytest.mark.asyncio
async def test_99acres_refuses_the_hub():
    with aioresponses() as m:
        m.get("https://www.99acres.com/login", status=403)
        with pytest.raises(Refused, match="refuses the hub"):
            await acres99.start_login("9876543210")


# --- the mem -----------------------------------------------------------------------------------

async def invite(client, owner, who):
    r = await client.post("/api/flats/mem/invites", json={"username": who}, headers=H(owner))
    return r, (await r.json())


async def join(client, owner, who):
    r, body = await invite(client, owner, who)
    iid = next(i["id"] for i in body["mem"]["invites"] if i["username"] == who.lower())
    return await client.post(f"/api/flats/mem/invites/{iid}/accept", headers=H(who))


@pytest.mark.asyncio
async def test_mem_create_invite_accept_roles_and_limits(client, monkeypatch):
    r = await client.post("/api/flats/mem", json={"name": "Flat hunt"}, headers=H("aryan"))
    body = await r.json()
    assert r.status == 201 and body["mem"]["owner"] == "aryan" and "each other's site sign-ins" in body["mem"]["notice"]
    assert (await client.post("/api/flats/mem", json={"name": "Two"}, headers=H("aryan"))).status == 409
    r, body = await invite(client, "aryan", "Roomie")
    assert r.status == 201 and [i["username"] for i in body["mem"]["invites"]] == ["roomie"]
    assert (await invite(client, "aryan", "roomie"))[0].status == 409  # already invited
    # invited is not joined: the invitee sees it, and is in no household yet
    got = await (await client.get("/api/flats/mem", headers=H("roomie"))).json()
    assert got["mem"] is None and got["invites"] == [{"id": got["invites"][0]["id"], "name": "Flat hunt",
                                                      "owner": "aryan"}]
    iid = got["invites"][0]["id"]
    assert (await client.post(f"/api/flats/mem/invites/{iid}/accept", headers=H("intruder"))).status == 404
    assert (await client.post(f"/api/flats/mem/invites/{iid}/accept", headers=H("roomie"))).status == 200
    assert mem.real_mem("roomie")["id"] == mem.real_mem("aryan")["id"]
    assert (await client.post("/api/flats/mem", json={"name": "Mine"}, headers=H("roomie"))).status == 409  # one mem
    assert (await invite(client, "aryan", "roomie"))[0].status == 409  # already a member
    # a contributor cannot manage
    assert (await invite(client, "roomie", "x"))[0].status == 403
    assert (await client.delete("/api/flats/mem", headers=H("roomie"))).status == 403
    assert (await invite(client, "aryan", "bad name!"))[0].status == 400
    monkeypatch.setitem(config._data, "flats_mem_max_members", 99)  # clamped to the hard ceiling of 6
    assert mem.max_members() == 6
    monkeypatch.setitem(config._data, "flats_mem_max_members", 3)
    r, body = await invite(client, "aryan", "third")
    assert r.status == 201
    assert (await invite(client, "aryan", "fourth"))[0].status == 409  # the pending invite holds a place
    third = body["mem"]["invites"][0]["id"]
    assert (await client.delete(f"/api/flats/mem/invites/{third}", headers=H("roomie"))).status == 403
    assert (await client.delete(f"/api/flats/mem/invites/{third}", headers=H("aryan"))).status == 200  # cancelled
    assert (await (await client.get("/api/flats/mem", headers=H("third"))).json())["invites"] == []
    assert (await client.post(f"/api/flats/mem/invites/{third}/accept", headers=H("third"))).status == 404
    r = await client.delete("/api/flats/mem/members/roomie", headers=H("aryan"))
    assert [m["username"] for m in (await r.json())["mem"]["members"]] == ["aryan"]
    assert (await (await client.get("/api/flats/mem", headers=H("roomie"))).json())["mem"] is None


@pytest.mark.asyncio
async def test_decline_and_a_member_elsewhere_cannot_accept(client):
    await client.post("/api/flats/mem", json={"name": "A"}, headers=H("aryan"))
    await client.post("/api/flats/mem", json={"name": "B"}, headers=H("other"))
    await invite(client, "aryan", "roomie")
    await invite(client, "other", "roomie")
    a, b = (i["id"] for i in (await (await client.get("/api/flats/mem", headers=H("roomie"))).json())["invites"])
    r = await client.post(f"/api/flats/mem/invites/{a}/decline", headers=H("roomie"))
    assert r.status == 200 and [i["id"] for i in (await r.json())["invites"]] == [b]
    assert (await client.post(f"/api/flats/mem/invites/{a}/accept", headers=H("roomie"))).status == 404
    await invite(client, "aryan", "busy")
    await client.post("/api/flats/mem", json={"name": "Own"}, headers=H("busy"))
    busy = (await (await client.get("/api/flats/mem", headers=H("busy"))).json())["invites"][0]["id"]
    assert (await client.post(f"/api/flats/mem/invites/{busy}/accept", headers=H("busy"))).status == 409
    assert (await client.post("/api/flats/mem/invites/nope/accept", headers=H("busy"))).status == 404


@pytest.mark.asyncio
async def test_sign_ins_outlive_the_household_until_the_person_deletes_them(client):
    connected("aryan", "nobroker", "roomie")
    sign_in("roomie", phone="9000000001")
    sign_in("roomie", "magicbricks", phone="9000000001")
    await client.delete("/api/flats/mem/members/roomie", headers=H("roomie"))  # leaves
    assert mem.jar("roomie", "nobroker") and mem.site_row("roomie", "nobroker")["phone"] == "9000000001"
    await invite(client, "aryan", "roomie")
    assert (await client.delete("/api/flats/mem", headers=H("aryan"))).status == 200
    assert mem.jar("aryan", "nobroker") and mem.jar("roomie", "nobroker")
    # deleting the person's data takes every site's session and phone, a sign-in in progress too; nobody else's
    mem.login_put("L1", "roomie", "nobroker", {"jar": {}, "_phone": "9000000001"})
    assert (await client.delete("/api/flats/mem/sites", headers=H("roomie"))).status == 200
    left = db.get().execute("SELECT username FROM flat_mem_sites").fetchall()
    assert [r["username"] for r in left] == ["aryan"]
    assert db.get().execute("SELECT count(*) FROM flat_mem_logins").fetchone()[0] == 0
    assert mem.membership("aryan") is None and mem.invites_for("roomie") == []


@pytest.mark.asyncio
async def test_personal_lists_join_the_household_only_on_accept(client):
    hh.mark("roomie", "nobroker", "p1", "like")  # makes roomie a personal mem
    assert (await (await client.get("/api/flats/mem", headers=H("roomie"))).json())["mem"] is None
    await client.post("/api/flats/mem", json={"name": "Hunt"}, headers=H("aryan"))
    mid = mem.real_mem("aryan")["id"]
    r, body = await invite(client, "aryan", "roomie")
    assert hh.household(mid, "aryan", [("nobroker", "p1")])["likes"] == 0  # private until accepted
    assert (await (await client.get("/api/flats/lists?kind=liked", headers=H("aryan"))).json())["listings"] == []
    iid = body["mem"]["invites"][0]["id"]
    assert (await client.post(f"/api/flats/mem/invites/{iid}/accept", headers=H("roomie"))).status == 200
    assert hh.household(mid, "aryan", [("nobroker", "p1")])["likes"] == 1


# --- sign-in through the routes ----------------------------------------------------------------

@pytest.mark.asyncio
async def test_login_flow_over_the_api_never_shows_the_jar(client, caplog):
    caplog.set_level(logging.DEBUG)
    await client.post("/api/flats/mem", json={"name": "Hunt"}, headers=H("aryan"))
    seen = []
    with aioresponses(passthrough=["http://127.0.0.1"]) as m:
        m.post(re.compile(r".*/otp/send.*"), payload={"status": 200})
        r = await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": "+91 98765 43210"},
                              headers=H("aryan"))
        step = await r.json()
        seen.append(json.dumps(step))
        assert r.status == 200 and step["ask"] == "otp" and "state" not in step
        # the session cookie the site would have set (aioresponses does not fill jars)
        st = mem.login_get(step["login_id"], "aryan", "nobroker")
        st["jar"]["cookies"] = [["nbsession", SECRET, "nobroker.in", "/"]]
        mem.login_put(step["login_id"], "aryan", "nobroker", st)
        m.post(f"{NB}/api/v3/account/otp/validate", payload={"data": {"statusCode": 10003}})
        m.get(f"{NB}/api/v3/user/info", payload={"data": {"isLoggedIn": True, "isActivePlan": True}})
        r = await client.post(f"/api/flats/mem/sites/nobroker/login/{step['login_id']}", json={"answer": "1234"},
                              headers=H("aryan"))
        seen.append(await r.text())
        assert r.status == 200 and (await r.json())["ask"] is None
    r = await client.get("/api/flats/mem/sites", headers=H("aryan"))
    seen.append(await r.text())
    nb = next(s for s in (await r.json())["sites"] if s["site"] == "nobroker")
    assert nb == {"site": "nobroker", "status": "connected", "detail": None, "phone_last4": "3210",
                  "plan": "active plan", "retry_after": None, "shared_by": []}
    seen.append(await (await client.get("/api/flats/mem", headers=H("aryan"))).text())
    row = mem.site_row("aryan", "nobroker")
    assert SECRET in row["jar"] and row["phone"] == "9876543210"
    assert not any(s in t for s in (SECRET, "9876543210") for t in (*seen, caplog.text))
    assert (await client.post(f"/api/flats/mem/sites/nobroker/login/{step['login_id']}", json={"answer": "1"},
                              headers=H("aryan"))).status == 404  # a finished login is gone


@pytest.mark.asyncio
async def test_login_refusal_pauses_the_site_and_owner_retry_clears_it(client):
    await client.post("/api/flats/mem", json={"name": "Hunt"}, headers=H("aryan"))
    with aioresponses(passthrough=["http://127.0.0.1"]) as m:
        m.post(re.compile(r".*/otp/send.*"), status=403)
        r = await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": "9876543210"}, headers=H("aryan"))
        assert r.status == 409 and 1700 < (await r.json())["retry_after"] <= 1801
        # paused: refused without asking the site (nothing is mocked, so a request would fail the test)
        r = await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": "9876543210"}, headers=H("aryan"))
        assert r.status == 429
    sites = (await (await client.get("/api/flats/mem/sites", headers=H("aryan"))).json())["sites"]
    assert next(s for s in sites if s["site"] == "nobroker")["status"] == "blocked"
    assert (await client.post("/api/flats/mem/sites/nobroker/retry", headers=H("aryan"))).status == 200
    with aioresponses(passthrough=["http://127.0.0.1"]) as m:
        m.post(re.compile(r".*/otp/send.*"), payload={"status": 200})
        r = await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": "9876543210"}, headers=H("aryan"))
        assert r.status == 200


@pytest.mark.asyncio
async def test_five_login_starts_per_person_per_hour(client, monkeypatch):
    await client.post("/api/flats/mem", json={"name": "Hunt"}, headers=H("aryan"))

    async def start_login(phone):
        return connectors.step("otp", "code", {"jar": {"phone": phone}})
    monkeypatch.setattr(connectors, "get", lambda site: SimpleNamespace(start_login=start_login))
    codes = [(await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": f"987654321{i}"},
                                headers=H("aryan"))).status for i in range(6)]
    assert codes == [200] * 5 + [429]


def _fake_start(monkeypatch):
    async def start_login(phone):
        return connectors.step("otp", "code", {"jar": {"phone": phone}})
    monkeypatch.setattr(connectors, "get", lambda site: SimpleNamespace(start_login=start_login))


async def _start(client, user, phone):
    return (await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": phone},
                              headers=H(user))).status


@pytest.mark.asyncio
async def test_deleting_and_remaking_the_household_keeps_the_login_count(client, monkeypatch):
    _fake_start(monkeypatch)
    await client.post("/api/flats/mem", json={"name": "Hunt"}, headers=H("bob"))
    assert [await _start(client, "bob", f"98765432{i:02}") for i in range(4)] == [200] * 4
    assert (await client.delete("/api/flats/mem", headers=H("bob"))).status == 200
    await client.post("/api/flats/mem", json={"name": "Again"}, headers=H("bob"))
    assert [await _start(client, "bob", f"98765433{i:02}") for i in range(2)] == [200, 429]


@pytest.mark.asyncio
async def test_one_phone_gets_three_starts_an_hour_across_people(client, monkeypatch):
    _fake_start(monkeypatch)
    for u in ("bob", "carol"):
        await client.post("/api/flats/mem", json={"name": u}, headers=H(u))
    assert [await _start(client, "bob", "9876543210") for _ in range(2)] == [200, 200]
    assert [await _start(client, "carol", "9876543210") for _ in range(2)] == [200, 429]
    assert await _start(client, "carol", "9876543211") == 200  # another number is not held up


@pytest.mark.asyncio
async def test_a_refused_sign_in_stays_paused_after_the_household_is_remade(client):
    await client.post("/api/flats/mem", json={"name": "Hunt"}, headers=H("bob"))
    with aioresponses(passthrough=["http://127.0.0.1"]) as m:
        m.post(re.compile(r".*/otp/send.*"), status=403)
        assert await _start(client, "bob", "9876543210") == 409
    await client.delete("/api/flats/mem", headers=H("bob"))
    await client.post("/api/flats/mem", json={"name": "Again"}, headers=H("bob"))
    assert await _start(client, "bob", "9876543211") == 429  # nothing mocked: a request would fail the test
    sites = (await (await client.get("/api/flats/mem/sites", headers=H("bob"))).json())["sites"]
    assert next(s for s in sites if s["site"] == "nobroker")["status"] == "blocked"
    assert (await client.post("/api/flats/mem/sites/nobroker/retry", headers=H("bob"))).status == 200
    with aioresponses(passthrough=["http://127.0.0.1"]) as m:
        m.post(re.compile(r".*/otp/send.*"), payload={"status": 200})
        assert await _start(client, "bob", "9876543211") == 200


@pytest.mark.asyncio
async def test_rate_limit_memory_forgets_people_after_an_hour(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(mem_api, "clock", lambda: t[0])
    mem_api._reveals.update({f"visitor{i}": deque([1000.0]) for i in range(50)})
    mem_api._logins.update({("phone", str(i)): deque([1000.0]) for i in range(50)})
    t[0] += 3600
    connected()
    job_with("aryan", L(site_ref={"propertyId": "p1"}))
    monkeypatch.setattr(connectors, "get", lambda site: FakeSite({"name": None, "phone": "9123456789",
                                                                  "said_role": "owner"}))
    assert (await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"},
                              headers=H("aryan"))).status == 200
    assert set(mem_api._reveals) <= {"aryan"}  # the admin is exempt, so nothing of theirs is kept either
    mem_api._logins[("user", "bob")] = deque([t[0]])  # someone active this hour stays
    monkeypatch.setattr(connectors, "get", lambda site: SimpleNamespace(
        start_login=lambda phone: asyncio.sleep(0, connectors.step("otp", "code", {}))))
    await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": "9876543210"}, headers=H("aryan"))
    assert set(mem_api._logins) == {("user", "bob"), ("user", "aryan"), ("phone", "9876543210")}


@pytest.mark.asyncio
async def test_two_posts_of_one_code_submit_it_once(client, monkeypatch):
    connected()
    gate, calls = asyncio.Event(), []

    async def continue_login(state, answer):
        calls.append(answer)
        await gate.wait()
        return connectors.step("otp", "wrong code, try again", {"jar": {}})
    monkeypatch.setattr(connectors, "get", lambda site: SimpleNamespace(continue_login=continue_login))
    mem.login_put("L1", "aryan", "nobroker", {"jar": {}, "_phone": "9876543210"})
    url = "/api/flats/mem/sites/nobroker/login/L1"
    first = asyncio.create_task(client.post(url, json={"answer": "1234"}, headers=H("aryan")))
    while not calls:
        await asyncio.sleep(0)
    try:
        r = await asyncio.wait_for(client.post(url, json={"answer": "1234"}, headers=H("aryan")), 2)
    finally:
        gate.set()
    assert r.status == 409 and (await r.json())["error"] == "Already checking this code"
    gate.set()
    assert (await first).status == 200 and calls == ["1234"]
    assert "_busy" not in mem.login_get("L1", "aryan", "nobroker")  # the next code may be sent

    async def unreachable(state, answer):
        raise aiohttp.ClientError()
    monkeypatch.setattr(connectors, "get", lambda site: SimpleNamespace(continue_login=unreachable))
    assert (await client.post(url, json={"answer": "1"}, headers=H("aryan"))).status == 502
    assert "_busy" not in mem.login_get("L1", "aryan", "nobroker")  # a failed try leaves it ready for another
    assert (await client.post(url, json={"answer": ""}, headers=H("aryan"))).status == 400
    assert "_busy" not in mem.login_get("L1", "aryan", "nobroker")


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", ["client_error", "timeout", "wrong_code", "abandoned"])
async def test_a_failed_sign_in_leaves_a_working_connection_alone(client, monkeypatch, fail):
    connected()
    before =mem.site_row("aryan","nobroker")

    async def start_login(phone):
        if fail == "client_error":
            raise aiohttp.ClientError("down")
        if fail == "timeout":
            raise TimeoutError
        return connectors.step("otp", "code", {"jar": {"phone": phone}})

    async def continue_login(state, answer):
        assert not {"_phone", "_reveal"} & set(state)  # hub bookkeeping never reaches the connector
        raise LoginError("Wrong code")
    monkeypatch.setattr(connectors, "get", lambda site: SimpleNamespace(start_login=start_login,
                                                                        continue_login=continue_login))
    r = await client.post("/api/flats/mem/sites/nobroker/login", json={"phone": "9000011111"}, headers=H("aryan"))
    if fail in ("client_error", "timeout"):
        assert r.status == 502
    else:
        lid = (await r.json())["login_id"]
        if fail == "wrong_code":
            r = await client.post(f"/api/flats/mem/sites/nobroker/login/{lid}", json={"answer": "0000"},
                                  headers=H("aryan"))
            assert r.status == 400
        else:  # the person never types the code: the login row expires on its own
            assert mem.login_get(lid, "aryan", "nobroker", now=time.time() + mem.LOGIN_SECONDS + 1) is None
    after = mem.site_row("aryan","nobroker")
    assert {k: after[k] for k in ("status", "jar", "phone")} == \
        {k: before[k] for k in ("status", "jar", "phone")} and after["status"] == "connected"
    job_with("aryan", L(site_ref={"propertyId": "p1"}))
    monkeypatch.setattr(connectors, "get", lambda site: FakeSite({"name": None, "phone": "9123456789"}))
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("aryan"))
    assert r.status == 200  # still usable for reveals


@pytest.mark.asyncio
@pytest.mark.parametrize("works", [False, True])
async def test_search_source_backoff_resets_only_after_a_fetch_worked(monkeypatch, works):
    from flats import search
    from flats.models import Query
    store.geocode_put("koramangala, bengaluru", (12.95, 77.65))
    blocks.refused("source:nobroker", "403")
    blocks.clear_wait("source:nobroker")

    async def fetch(q, area, center, http):
        if not works:
            raise RuntimeError("site changed its page")
        return []
    monkeypatch.setattr(search, "SOURCES", {"nobroker": SimpleNamespace(fetch=fetch)})
    with aioresponses():
        await search.run(Query(mode="rent", city="Bengaluru", areas=["koramangala"], sources=["nobroker"],
                               society="any"))
    assert blocks.refused("source:nobroker", "403") - time.time() == pytest.approx(1800 if works else 3600, abs=5)


def test_retry_after_doubles_caps_and_clears_on_success():
    assert blocks.refused("k", "x", now=0) == 1800
    assert blocks.refused("k", "x", now=0) == 3600
    for _ in range(10):
        last = blocks.refused("k", "x", now=0)
    assert last == 86400
    assert blocks.wait("k", now=100) is not None and blocks.wait("k", now=90000) is None
    blocks.clear_wait("k")
    assert blocks.wait("k", now=0) is None and blocks.refused("k", now=0) == 86400  # the count stays
    blocks.ok("k")
    assert blocks.refused("k", now=0) == 1800


# --- reveal ------------------------------------------------------------------------------------

class FakeSite:
    def __init__(self, result):
        self.calls, self.result = 0, result

    async def reveal(self, jar, listing):
        self.calls += 1
        jar["cookies"] = [["s", "fresh", "nobroker.in", "/"]]
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


def sign_in(user, site="nobroker", phone="9876543210", secret=SECRET):
    """A site row as a finished sign-in leaves it (finish_login is the only thing that makes one)."""
    mem.login_put("seed", user, site, {})
    assert mem.finish_login("seed", user, site, status="connected", phone=phone,
                            jar={"cookies": [["s", secret, "nobroker.in", "/"]], "phone": phone})


def connected(owner="aryan", site="nobroker", *members):
    mid = mem.real_mem(owner)["id"] if mem.real_mem(owner) else mem.create(owner, "Hunt")
    for u in members:
        mem.accept(u, mem.invite(owner, u))
    sign_in(owner, site)
    return mid


def job_with(user, *listings):
    flats_api.jobs[user] = {"status": "done", "progress": [], "error": None, "user": user, "admin": False,
                            "show_hidden": False, "result": {"listings": [l.to_dict() for l in listings]}}


@pytest.mark.asyncio
async def test_reveal_needs_a_mem(client):
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("loner"))
    assert r.status == 403 and (await r.json())["error"] == "Join or create a household first"
    assert (await client.get("/api/flats/contacts", headers=H("loner"))).status == 403


@pytest.mark.asyncio
async def test_reveal_once_per_mem_and_one_at_a_time(client, monkeypatch):
    mid = connected("aryan", "nobroker", "roomie")
    job_with("aryan", L(society_name="Green Acres", site_ref={"propertyId": "p1"}))
    fake = FakeSite({"name": "Ravi", "phone": "9123456789", "said_role": "owner", "virtual": False})
    monkeypatch.setattr(connectors, "get", lambda site: fake)
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("aryan"))
    ct = (await r.json())["contact"]
    assert r.status == 200 and ct["phone"] == "+919123456789" and ct["votes"] == {"owner": 0, "broker": 0, "unsure": 0}
    # the contributor sees it, and it costs no second unlock
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("roomie"))
    assert r.status == 200 and fake.calls == 1
    assert not hh._undo  # a reveal leaves no undo
    assert json.loads(mem.site_row("aryan","nobroker")["jar"])["cookies"][0][1] == "fresh"  # refreshed cookies kept
    book = await (await client.get("/api/flats/contacts", headers=H("roomie"))).json()
    assert [c["listing_id"] for c in book["contacts"]] == ["p1"]
    assert book["pending_votes"] == []  # roomie did not reveal it
    assert len((await (await client.get("/api/flats/contacts", headers=H("aryan"))).json())["pending_votes"]) == 1
    mem_api._revealing.add(mid)
    job_with("aryan", L(id="p2", site_ref={"propertyId": "p2"}))
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p2"}, headers=H("aryan"))
    assert r.status == 409 and fake.calls == 1


@pytest.mark.asyncio
async def test_reveal_errors_and_refusal(client, monkeypatch):
    connected()
    job_with("aryan", L(site_ref={"propertyId": "p1"}))
    monkeypatch.setattr(connectors, "get", lambda site: FakeSite(RevealError("paywall", "Buy a plan")))
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("aryan"))
    assert r.status == 409 and (await r.json())["kind"] == "paywall"
    monkeypatch.setattr(connectors, "get", lambda site: FakeSite(Refused("403 from /api/v3/activity/contact/p1")))
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("aryan"))
    assert r.status == 409 and (await r.json())["retry_after"] > 0
    assert mem.site_row("aryan","nobroker")["status"] == "blocked"
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("aryan"))
    assert r.status == 429  # paused until retry_after
    blocks.clear_wait("login:aryan:nobroker")
    monkeypatch.setattr(connectors, "get", lambda site: FakeSite({"name": None, "phone": "9123456789",
                                                                  "said_role": "owner"}))
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("aryan"))
    assert r.status == 200 and mem.site_row("aryan","nobroker")["status"] == "connected"
    assert blocks.wait("login:aryan:nobroker") is None  # success resets the doubling


@pytest.mark.asyncio
async def test_a_magicbricks_flat_without_its_site_ids_is_never_sent_to_the_site(client, monkeypatch):
    connected("aryan", "magicbricks")
    job_with("aryan", L("magicbricks", "m1", site_ref={"encId": "E"}))  # an import or old row: no oid
    fake = FakeSite({"name": "Seema", "phone": "9123456789", "said_role": "owner"})
    monkeypatch.setattr(connectors, "get", lambda site: fake)
    r = await client.post("/api/flats/contacts/reveal", json={"source": "magicbricks", "id": "m1"}, headers=H("aryan"))
    assert r.status == 409 and (await r.json())["error"] == "Search for this flat again"
    assert fake.calls == 0 and blocks.wait("login:aryan:magicbricks") is None
    assert mem.site_row("aryan","magicbricks")["status"] == "connected"


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [{"source": "x" * 1_000_000, "id": "p1"}, {"source": "evil", "id": "p1"},
                                  {"source": "nobroker", "id": "p" * 201}, {"source": "nobroker", "id": ""}])
async def test_marks_viewed_called_refuse_unknown_sources_and_huge_ids(client, body):
    for path in ("marks", "viewed", "called"):
        r = await client.post(f"/api/flats/{path}", json={**body, "kind": "like"}, headers=H("aryan"))
        assert r.status == 400, path
    assert mem.c().execute("SELECT COUNT(*) FROM flat_mem_marks").fetchone()[0] == 0


@pytest.mark.asyncio
async def test_ten_reveals_an_hour_admin_exempt(client, monkeypatch):
    connected("boss")
    mem.accept("roomie", mem.invite("boss", "roomie"))
    sign_in("roomie")
    job_with("roomie", *[L(id=f"p{i}", site_ref={"propertyId": f"p{i}"}) for i in range(11)])
    monkeypatch.setattr(connectors, "get", lambda site: FakeSite({"name": None, "phone": "9123456789"}))
    codes = [(await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": f"p{i}"},
                                headers=H("roomie"))).status for i in range(11)]
    assert codes == [200] * 10 + [429]


# --- one sign-in per person (task 166) ---------------------------------------------------------

class OtpSite:
    """A connector whose session "old" has ended; the code 1234 gives the session "new"."""

    def __init__(self, ended=RevealError("signed_out", "Signed out")):
        self.otps, self.jars, self.ended = [], [], ended

    async def start_login(self, phone):
        self.otps.append(phone)
        return connectors.step("otp", "Code sent", {"jar": {"phone": phone}})

    async def continue_login(self, state, answer):
        if answer != "1234":
            return connectors.step("otp", "Wrong code", {"jar": state["jar"]})
        return connectors.step(None, "Signed in", {"jar": {**state["jar"], "cookies": [["s", "new", "x", "/"]]}})

    async def check(self, jar):
        return {"plan": None}

    async def reveal(self, jar, listing):
        self.jars.append(jar["cookies"][0][1])
        if self.jars[-1] != "new":
            raise self.ended
        return {"name": "Ravi", "phone": "9123456789", "said_role": "owner"}


def ask(client, who, lid="p1"):
    return client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": lid}, headers=H(who))


def answer(client, who, login_id, code="1234"):
    return client.post(f"/api/flats/mem/sites/nobroker/login/{login_id}", json={"answer": code}, headers=H(who))


@pytest.mark.asyncio
@pytest.mark.parametrize("ended", [RevealError("signed_out", "Signed out"), RevealError("needs_otp", "Verify"),
                                   connectors.SignedOut("401 from /x")])
async def test_an_ended_session_asks_for_one_otp_and_the_code_finishes_the_reveal(client, monkeypatch, caplog, ended):
    caplog.set_level(logging.DEBUG)
    mid = connected("boss", "nobroker", "roomie")
    mem.drop_site("boss")
    sign_in("roomie", phone="9000000001", secret="old")
    job_with("roomie", L(site_ref={"propertyId": "p1"}))
    site = OtpSite(ended)
    monkeypatch.setattr(connectors, "get", lambda _: site)
    r = await ask(client, "roomie")
    first = await r.text()
    body = json.loads(first)
    assert r.status == 409 and body["kind"] == "needs_otp" and body["ask"] == "otp" and body["phone_last4"] == "0001"
    assert site.otps == ["9000000001"] and mem.jar("roomie", "nobroker") is None
    assert blocks.wait("login:roomie:nobroker") is None  # an ended session is not a refusal
    r = await ask(client, "roomie")  # again at once: no second text message
    assert r.status == 429 and 0 < (await r.json())["retry_after"] <= 60 and len(site.otps) == 1
    # nobody else can answer it
    assert (await answer(client, "boss", body["login_id"])).status == 404
    r = await answer(client, "roomie", body["login_id"], "0000")
    assert r.status == 200 and (await r.json())["ask"] == "otp"
    r = await answer(client, "roomie", body["login_id"])
    last = await r.text()
    assert r.status == 200 and json.loads(last)["contact"]["phone"] == "+919123456789"
    assert hh.contact_get(mid, "nobroker", "p1")["revealed_by"] == "roomie" and site.jars == ["old", "new"]
    assert len(mem_api._reveals["roomie"]) == 1  # one contact, counted once
    assert (await ask(client, "boss")).status == 200 and len(site.jars) == 2  # shared, no second unlock
    assert not any("9000000001" in t for t in (first, last, caplog.text))


@pytest.mark.asyncio
async def test_the_reveal_after_the_code_never_asks_for_another(client, monkeypatch):
    connected()
    job_with("aryan", L(site_ref={"propertyId": "p1"}))
    site = OtpSite()

    async def reveal(jar, listing):
        raise connectors.SignedOut("401 from /x")
    site.reveal = reveal
    monkeypatch.setattr(connectors, "get", lambda _: site)
    lid = (await (await ask(client, "aryan")).json())["login_id"]
    r = await answer(client, "aryan", lid)
    body = await r.json()
    assert r.status == 200 and body["ask"] is None and body["reveal_error"]["retry_after"] > 0  # now a refusal
    assert len(site.otps) == 1


@pytest.mark.asyncio
async def test_otps_for_reveals_keep_the_login_cap(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(mem_api, "clock", lambda: t[0])
    connected()
    job_with("aryan", L(site_ref={"propertyId": "p1"}))
    site = OtpSite()
    monkeypatch.setattr(connectors, "get", lambda _: site)
    codes = []
    for _ in range(4):
        codes.append((await ask(client, "aryan")).status)
        t[0] += 60
    assert codes == [409] * 3 + [429] and len(site.otps) == mem_api.LOGINS_PER_PHONE


@pytest.mark.asyncio
async def test_a_member_sees_only_who_is_connected_and_cannot_disconnect_them(client, monkeypatch):
    connected("boss", "nobroker", "roomie")
    mem.update_site("boss", "nobroker", plan="secret plan", detail="secret detail")
    r = await client.get("/api/flats/mem/sites", headers=H("roomie"))
    text = await r.text()
    sites = {s["site"]: s for s in json.loads(text)["sites"]}
    assert sites["nobroker"]["shared_by"] == ["boss"] and sites["magicbricks"]["shared_by"] == []
    assert all(s["status"] == "signed_out" and s["phone_last4"] is None and s["plan"] is None for s in sites.values())
    assert not any(x in text for x in ("3210", SECRET, "secret plan", "secret detail"))
    for who in ("boss", "loner"):  # not oneself, and nobody outside the household
        got = (await (await client.get("/api/flats/mem/sites", headers=H(who))).json())["sites"]
        assert all(s["shared_by"] == [] for s in got)
    # with no number of their own, the login route does not fall back to anyone's
    assert (await client.post("/api/flats/mem/sites/nobroker/login", json={}, headers=H("roomie"))).status == 400
    for path in ("/nobroker", ""):
        assert (await client.delete(f"/api/flats/mem/sites{path}", headers=H("roomie"))).status == 200
    assert mem.site_row("boss", "nobroker")["phone"] == "9876543210"  # untouched by the other's Disconnect
    mem.update_site("boss", "nobroker", status="signed_out", jar=None)
    got = (await (await client.get("/api/flats/mem/sites", headers=H("roomie"))).json())["sites"]
    assert all(s["shared_by"] == [] for s in got)


# --- sessions shared in the household (task 166-2) ----------------------------------------------

class Shared:
    """A connector told what each session (its cookie, here the username) answers; `tried` is the order."""

    def __init__(self, **answers):
        self.tried, self.otps, self.answers = [], [], answers

    async def start_login(self, phone):
        self.otps.append(phone)
        return connectors.step("otp", "Code sent", {"jar": {"phone": phone}})

    async def reveal(self, jar, listing):
        who = jar["cookies"][0][1]
        self.tried.append(who)
        a = self.answers.get(who)
        if callable(a):
            a = a()
        if isinstance(a, Exception):
            raise a
        return {"name": "Ravi", "phone": "9123456789", "said_role": "owner"}


PAYWALL, ENDED = RevealError("paywall", "Buy a plan"), RevealError("signed_out", "Signed out")
PHONES = {"boss": "9000000001", "ann": "9000000002", "roomie": "9000000003", "zed": "9000000004"}


def shared(monkeypatch, *signed_in, plans=(), **answers):
    """boss's household with ann, roomie and zed; roomie asks. Returns (mem id, connector)."""
    mid = mem.create("boss", "Hunt")
    for u in ("ann", "roomie", "zed"):
        mem.accept(u, mem.invite("boss", u))
    for u in signed_in:
        sign_in(u, phone=PHONES[u], secret=u)
    for u in plans:
        mem.update_site(u, "nobroker", plan="active plan")
    job_with("roomie", L(site_ref={"propertyId": "p1"}))
    site = Shared(**answers)
    monkeypatch.setattr(connectors, "get", lambda _: site)
    return mid, site


@pytest.mark.asyncio
@pytest.mark.parametrize("plans, order", [
    (("roomie", "ann"), ["roomie", "ann", "boss", "zed"]), (("zed",), ["zed", "roomie", "boss", "ann"]),
    ((), ["roomie", "boss", "ann", "zed"])])
async def test_sessions_are_tried_own_plan_then_a_members_then_own_then_others(client, monkeypatch, plans, order):
    mid, site = shared(monkeypatch, *PHONES, plans=plans, **dict.fromkeys(order[:-1], PAYWALL))
    r = await ask(client, "roomie")
    assert r.status == 200 and site.tried == order
    assert hh.contact_get(mid, "nobroker", "p1")["revealed_by"] == "roomie"
    assert {u: len(t) for u, t in mem_api._reveals.items() if t} == {"roomie": 1}  # once, the caller's


@pytest.mark.asyncio
@pytest.mark.parametrize("first", [PAYWALL, RevealError("limit", "Used up"), ENDED, RevealError("needs_otp", "Verify"),
                                   connectors.SignedOut("401 from /x"), "cooldown"])
async def test_a_session_that_cannot_reveal_gives_way_to_the_next(client, monkeypatch, first):
    _, site = shared(monkeypatch, "roomie", "boss", roomie=first)
    if first == "cooldown":
        blocks.refused("login:roomie:nobroker", "403")
    assert (await ask(client, "roomie")).status == 200 and site.otps == []
    assert site.tried == (["boss"] if first == "cooldown" else ["roomie", "boss"])


@pytest.mark.asyncio
@pytest.mark.parametrize("error, status", [(RevealError("pending", "Later"), 409), (RevealError("blocked", "No"), 409),
                                           (Refused("403 from /x"), 409), (aiohttp.ClientError(), 502)])
async def test_any_other_error_stops(client, monkeypatch, error, status):
    _, site = shared(monkeypatch, "roomie", "boss", roomie=error)
    assert (await ask(client, "roomie")).status == status and site.tried == ["roomie"]


@pytest.mark.asyncio
async def test_a_members_refusal_pauses_the_member_not_the_caller(client, monkeypatch):
    shared(monkeypatch, "boss", boss=Refused("403 from /x"))
    assert (await ask(client, "roomie")).status == 409
    assert blocks.wait("login:boss:nobroker") and blocks.wait("login:roomie:nobroker") is None
    r = await ask(client, "roomie")
    assert r.status == 429 and (await r.json())["retry_after"] > 0


@pytest.mark.asyncio
async def test_all_ended_asks_the_caller_for_a_code_or_names_the_members(client, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    _, site = shared(monkeypatch, "ann", "boss", ann=ENDED, boss=ENDED, roomie=ENDED)
    r = await ask(client, "roomie")  # no number of their own: nobody is texted
    text = await r.text()
    assert r.status == 409 and site.otps == []
    assert json.loads(text) == {"error": "Ask boss or ann to sign in to nobroker again"}
    assert not mem_api._reveals.get("roomie")  # nothing was revealed
    sign_in("roomie", phone=PHONES["roomie"], secret="roomie")
    r = await ask(client, "roomie")
    body = await r.json()
    assert r.status == 409 and body["kind"] == "needs_otp" and body["phone_last4"] == "0003"
    assert site.otps == [PHONES["roomie"]] and site.tried == ["boss", "ann", "roomie"]  # ended ones are not retried
    assert not any(p in t for p in PHONES.values() for t in (text, json.dumps(body), caplog.text))


@pytest.mark.asyncio
async def test_out_of_contacts_is_not_answered_with_a_code(client, monkeypatch):
    _, site = shared(monkeypatch, "roomie", "boss", roomie=PAYWALL, boss=PAYWALL)
    r = await ask(client, "roomie")
    assert r.status == 409 and (await r.json())["kind"] == "paywall" and site.otps == []
    assert len(mem_api._reveals["roomie"]) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("leaver, by", [("ann", "ann"), ("ann", "boss"), ("roomie", "boss")])
async def test_leaving_mid_reveal_ends_the_sharing(client, monkeypatch, leaver, by):
    mid, site = shared(monkeypatch, "ann", ann=lambda: mem.remove_member(by, leaver))
    r = await ask(client, "roomie")
    assert r.status == 409 and "left the household" in (await r.json())["error"]
    assert hh.contact_get(mid, "nobroker", "p1") is None
    assert mem.site_row("ann", "nobroker")["status"] == "connected"  # their own sign-in stays theirs
    job_with("roomie", L(site_ref={"propertyId": "p1"}))
    assert (await ask(client, "roomie")).status in (403, 409) and site.tried == ["ann"]  # and no longer used


@pytest.mark.asyncio
async def test_a_member_or_the_caller_leaving_between_tries_is_noticed(client, monkeypatch):
    def leaves(*who):
        def go():
            for u in who:
                mem.remove_member("boss", u)
            return PAYWALL
        return go
    _, site = shared(monkeypatch, "roomie", "ann", "zed", roomie=leaves("ann"), zed=leaves("roomie"))
    r = await ask(client, "roomie")
    assert r.status == 409 and "You left" in (await r.json())["error"] and site.tried == ["roomie", "zed"]


@pytest.mark.asyncio
@pytest.mark.parametrize("answer_", [ENDED, None])
async def test_a_reveal_never_overwrites_a_members_newer_sign_in(client, monkeypatch, answer_):
    def signs_in_again():
        sign_in("boss", phone=PHONES["boss"], secret="newer")
        return answer_
    shared(monkeypatch, "boss", boss=signs_in_again)
    await ask(client, "roomie")
    assert mem.jar("boss", "nobroker")["cookies"][0][1] == "newer"
    assert mem.site_row("boss", "nobroker")["status"] == "connected"


@pytest.mark.asyncio
async def test_a_member_disconnecting_mid_reveal_saves_nothing(client, monkeypatch):
    mid, _ = shared(monkeypatch, "boss", boss=lambda: mem.drop_site("boss"))
    assert (await ask(client, "roomie")).status == 409
    assert hh.contact_get(mid, "nobroker", "p1") is None and mem.site_row("boss", "nobroker") is None


@pytest.mark.asyncio
async def test_signing_in_again_needs_no_number_and_disconnect_forgets_it(client, monkeypatch):
    connected()
    site = OtpSite()
    monkeypatch.setattr(connectors, "get", lambda _: site)
    url = "/api/flats/mem/sites/nobroker"
    assert (await client.post(f"{url}/login", json={}, headers=H("aryan"))).status == 200
    assert site.otps == ["9876543210"]
    await client.delete(url, headers=H("aryan"))
    assert mem.site_row("aryan", "nobroker") is None
    assert (await client.post(f"{url}/login", json={}, headers=H("aryan"))).status == 400


@pytest.mark.asyncio
async def test_a_reveal_finishing_after_leaving_is_not_put_in_the_old_household(client, monkeypatch):
    mid = connected("boss", "nobroker", "roomie")
    sign_in("roomie")
    job_with("roomie", L(site_ref={"propertyId": "p1"}))

    class Leaves(FakeSite):
        async def reveal(self, jar, listing):
            mem.remove_member("roomie", "roomie")
            return await super().reveal(jar, listing)
    monkeypatch.setattr(connectors, "get", lambda _: Leaves({"name": None, "phone": "9123456789"}))
    assert (await ask(client, "roomie")).status == 409
    assert hh.contact_get(mid, "nobroker", "p1") is None


def test_household_sign_ins_become_the_owners_own():
    a, b = mem.create("Aryan", "A"), mem.create("other", "B")
    mem.accept("roomie", mem.invite("aryan", "roomie"))
    conn = db.get()
    conn.execute("DROP TABLE flat_mem_sites")
    conn.execute("DROP TABLE flat_mem_logins")
    conn.execute("""CREATE TABLE flat_mem_sites (mem_id INTEGER, site TEXT, jar TEXT, status TEXT, detail TEXT,
        phone_last4 TEXT, plan TEXT, updated_at REAL, PRIMARY KEY (mem_id, site))""")
    conn.execute("""CREATE TABLE flat_mem_logins (id TEXT PRIMARY KEY, mem_id INTEGER, site TEXT, state TEXT,
        expires_at REAL)""")
    jar = {"cookies": [["s", SECRET, "nobroker.in", "/"]], "phone": "9876543210"}
    for mid, site, j in ((a, "nobroker", json.dumps(jar)), (a, "magicbricks", None), (b, "nobroker", "not json"),
                         (999, "nobroker", json.dumps(jar))):  # 999: no such household
        conn.execute("INSERT INTO flat_mem_sites VALUES (?, ?, ?, 'connected', NULL, '3210', 'plan', 5)",
                     (mid, site, j))
    blocks.refused(f"mem:{a}:nobroker", "403")
    db._ensured.discard(mem._DDL)  # as on the first start of the new version
    row = mem.site_row("aryan", "nobroker")
    assert mem.jar("aryan", "nobroker") == jar and row["phone"] == "9876543210"
    assert (row["status"], row["plan"], row["updated_at"]) == ("connected", "plan", 5)
    assert mem.site_row("aryan", "magicbricks")["phone"] is None and mem.jar("other", "nobroker") is None
    assert mem.site_row("roomie", "nobroker") is None
    assert conn.execute("SELECT count(*) FROM flat_mem_sites").fetchone()[0] == 3
    assert blocks.wait("login:aryan:nobroker") and blocks.wait(f"mem:{a}:nobroker") is None
    mem.login_put("L1", "aryan", "nobroker", {})  # the sign-ins table has its new shape too
    db._ensured.discard(mem._DDL)
    assert mem.jar("aryan", "nobroker") == jar  # a second start changes nothing


# --- numbers typed in by hand ------------------------------------------------------------------

def add(client, who="aryan", **b):
    return client.post("/api/flats/contacts/add", headers=H(who),
                       json={"source": "acres99", "id": "a1", "phone": "+91 91234-56789", **b})


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["acres99", "housing", "squareyards", "nobroker", "magicbricks"])
async def test_add_contact_stores_it_like_a_reveal_without_touching_a_site(client, monkeypatch, source):
    mid = mem.create("aryan", "Hunt")
    mem.accept("roomie", mem.invite("aryan", "roomie"))
    monkeypatch.setattr(connectors, "get", lambda site: pytest.fail("a site was contacted"))
    job_with("aryan", L(source, "a1", society_name="Green Acres"))
    r = await add(client, source=source, name="  Ravi " + "x" * 200, role="agent")
    ct = (await r.json())["contact"]
    assert r.status == 200 and ct["phone"] == "+919123456789" and ct["said_role"] == "agent"
    assert ct["added"] is True and ct["title"] == "Green Acres" and ct["revealed_by"] == "aryan"
    assert ct["name"].startswith("Ravi x") and len(ct["name"]) == mem_api.NAME_MAX
    assert hh.household(mid, "aryan", [(source, "a1")])["called"] and hh.kept(mid, source, "a1")
    book = await (await client.get("/api/flats/contacts", headers=H("roomie"))).json()
    assert [(c["listing_id"], c["added"], c["title"]) for c in book["contacts"]] == [("a1", True, "Green Acres")]


@pytest.mark.asyncio
async def test_add_contact_refuses_bad_input_strangers_and_unknown_flats(client):
    job_with("aryan", L("acres99", "a1"))
    assert (await add(client)).status == 403  # no household
    mem.create("aryan", "Hunt")
    for bad in ({"phone": ""}, {"phone": "12345"}, {"phone": "call me"}, {"phone": None}, {"phone": 9123456789},
                {"phone": "²" * 10}, {"name": 5}, {"name": "Ravi \ud800"}, {"role": "broker"}, {"role": []},
                {"source": "evil"}):
        assert (await add(client, **bad)).status == 400, bad
    assert (await add(client, id="never-seen")).status == 404
    assert mem.c().execute("SELECT count(*) FROM flat_contacts").fetchone()[0] == 0
    assert (await add(client)).status == 200  # name and role are optional


@pytest.mark.asyncio
async def test_add_contact_only_replaces_your_own_typed_number(client):
    mid = mem.create("aryan", "Hunt")
    mem.accept("roomie", mem.invite("aryan", "roomie"))
    for who in ("aryan", "roomie"):
        job_with(who, L("acres99", "a1"), L("nobroker", "p1"))
    assert (await add(client)).status == 200
    assert (await add(client, "roomie", phone="9000000000")).status == 409
    r = await add(client, phone="09111111111")
    assert r.status == 200 and (await r.json())["contact"]["phone"] == "+919111111111"
    reveal_row(mid, "p1", "9123456789", "x")
    assert (await add(client, source="nobroker", id="p1", phone="9000000000")).status == 409  # a real reveal
    ct = hh.shown(hh.contact_get(mid, "nobroker", "p1"), "aryan")
    assert ct["added"] is False and ct["phone"] == "+919123456789"


@pytest.mark.asyncio
async def test_undoing_an_added_contact_brings_the_flat_back(client):
    mem.create("aryan", "Hunt")
    job_with("aryan", L("acres99", "a1"))
    token = (await (await add(client)).json())["undo_token"]
    assert await results(client) == []
    r = await client.post("/api/flats/undo", json={"undo_token": token}, headers=H("aryan"))
    assert r.status == 200
    l, = await results(client)
    assert l["contact"] is None and l["household"]["called"] is False


@pytest.mark.asyncio
async def test_adding_contacts_counts_against_the_write_limit(client, monkeypatch):
    monkeypatch.setattr(mem_api, "WRITES_PER_HOUR", 1)
    mem.create("solo", "Hunt")
    job_with("solo", L("acres99", "a1"))
    assert [(await add(client, "solo")).status for _ in range(2)] == [200, 429]


@pytest.mark.asyncio
async def test_listings_and_offers_say_how_their_contact_is_got(client):
    l = twin()
    l.offers.append({"source": "housing", "id": "h1", "price": 1})
    job_with("aryan", l, L("squareyards", "s1"), L("acres99", "a1"))
    got = {x["id"]: x for x in await results(client)}
    assert {i: x["contact_mode"] for i, x in got.items()} == {"p1": "reveal", "s1": "manual", "a1": "manual"}
    assert [o["contact_mode"] for o in got["p1"]["offers"]] == ["reveal", "reveal", "manual"]


@pytest.mark.asyncio
async def test_add_contact_waits_for_a_reveal_in_flight(client):
    mid = mem.create("aryan", "Hunt")
    job_with("aryan", L("acres99", "a1"))
    mem_api._revealing.add(mid)
    try:
        assert (await add(client)).status == 409
        assert hh.contact_get(mid, "acres99", "a1") is None and not hh._undo
    finally:
        mem_api._revealing.discard(mid)
    assert (await add(client)).status == 200


def test_old_votes_get_the_only_mem_column_and_count_for_everyone():
    db.get().execute("""CREATE TABLE flat_votes (phone_hash TEXT, username TEXT, verdict TEXT, at REAL,
        PRIMARY KEY (phone_hash, username))""")
    db.get().execute("INSERT INTO flat_votes VALUES ('h', 'a', 'broker', 1)")
    assert hh.tally("h", 7)["broker"] == 1


def test_a_contacts_table_from_before_added_gets_the_column():
    db.get().execute("""CREATE TABLE flat_contacts (mem_id INTEGER, source TEXT, listing_id TEXT, name TEXT,
        phone TEXT, phone_hash TEXT, said_role TEXT, virtual INTEGER, place TEXT, revealed_by TEXT, revealed_at REAL,
        hidden INTEGER DEFAULT 0, PRIMARY KEY (mem_id, source, listing_id))""")
    db.get().execute("INSERT INTO flat_contacts VALUES (1,'nobroker','p1','X','+919123456789','h','owner',0,'y','a',1,0)")
    c = hh.shown(hh.contact_get(1, "nobroker", "p1"), "a")
    assert c["added"] is False and c["title"] == "y"  # no kept copy: the stored place


# --- votes -------------------------------------------------------------------------------------

def reveal_row(mid, lid, phone, place, by="aryan", said="owner", added=False):
    hh.contact_put(mid, "nobroker", lid, {"name": "X", "phone": phone, "said_role": said}, place, by, added)


def test_typed_numbers_make_a_likely_broker_only_in_their_own_household():
    a, b = mem.create("aryan", "A"), mem.create("other", "B")
    h = hh.phone_hash("9123456789")
    for i in range(3):
        reveal_row(a, f"t{i}", "9123456789", f"place {i}", added=True)
    assert hh.likely_broker(h, a) and not hh.likely_broker(h, b)
    reveal_row(b, "r1", "9123456789", "Palm Court", by="other")
    reveal_row(b, "r2", "9123456789", "Lake View", by="other")
    assert not hh.likely_broker(h, b)  # two real places; A's typed ones are not added to them
    reveal_row(b, "r3", "9123456789", "Hill Top", by="other")
    assert hh.likely_broker(h, b) and hh.likely_broker(h, mem.create("third", "C"))  # real reveals: for everyone


def test_a_vote_on_a_typed_number_counts_only_in_that_household():
    a, b = mem.create("aryan", "A"), mem.create("other", "B")
    h = hh.phone_hash("9123456789")
    reveal_row(a, "t1", "9123456789", "x", added=True)
    reveal_row(b, "r1", "9123456789", "x", by="other")
    assert hh.vote("aryan", a, "9123456789", "broker")["votes"]["broker"] == 1
    seen = hh.shown(hh.contact_get(b, "nobroker", "r1"), "other")
    assert seen["votes"]["broker"] == 0 and seen["mismatch"] is False
    hh.vote("other", b, "9123456789", "owner")  # B revealed it: counts for everyone
    assert hh.tally(h, a) == {"owner": 1, "broker": 1, "unsure": 0}
    reveal_row(a, "r2", "9123456789", "x")  # A now holds a real reveal too, so voting again counts everywhere
    hh.vote("aryan", a, "9123456789", "broker")
    assert hh.tally(h, b) == {"owner": 1, "broker": 1, "unsure": 0}


@pytest.mark.asyncio
async def test_votes_replace_tally_pending_broker_and_mismatch(client):
    a = connected("aryan", "nobroker", "roomie")
    b = connected("other")
    reveal_row(a, "p1", "9123456789", "Green Acres")
    v = lambda who, verdict, phone="+91 91234 56789": client.post(  # noqa: E731
        "/api/flats/votes", json={"phone": phone, "verdict": verdict, "source": "nobroker", "listing_id": "p1"},
        headers=H(who))
    assert (await (await v("aryan", "owner")).json())["votes"] == {"owner": 1, "broker": 0, "unsure": 0}
    assert (await (await v("aryan", "broker")).json())["votes"] == {"owner": 0, "broker": 1, "unsure": 0}  # replaced
    await v("roomie", "broker")
    assert (await v("other", "owner")).status == 404  # not a number their household has
    assert (await v("aryan", "maybe")).status == 400
    book = await (await client.get("/api/flats/contacts", headers=H("aryan"))).json()
    c = book["contacts"][0]
    assert c["votes"]["broker"] == 2 and c["mismatch"] is True and c["likely_broker"] is False
    assert book["pending_votes"] == []
    # seen by other households on three different societies
    reveal_row(b, "q1", "9123456789", "Palm Court", by="other")
    reveal_row(b, "q2", "9123456789", "Lake View", by="other")
    assert hh.likely_broker(hh.phone_hash("9123456789"), a)
    other_book = await (await client.get("/api/flats/contacts", headers=H("other"))).json()
    assert {c["listing_id"] for c in other_book["contacts"]} == {"q1", "q2"}  # never p1
    assert len(other_book["pending_votes"]) == 2
    raw = db.get().execute("SELECT * FROM flat_votes").fetchall()
    assert all("9123456789" not in json.dumps(dict(r)) for r in raw)  # votes are keyed by a hash


@pytest.mark.asyncio
async def test_search_results_carry_the_households_contact_only(client):
    a = connected("aryan")
    reveal_row(a, "p1", "9123456789", "x")
    job_with("aryan", L(site_ref={"propertyId": "p1"}))
    job_with("stranger", L(site_ref={"propertyId": "p1"}))
    r = await (await client.get("/api/flats/search/aryan?x", headers=H("aryan"))).json()
    assert r["result"]["listings"] == []  # revealed: hidden from new searches
    flats_api.jobs["aryan"]["show_hidden"] = True
    r = await (await client.get("/api/flats/search/aryan", headers=H("aryan"))).json()
    l = r["result"]["listings"][0]
    assert l["contact"]["phone"] == "+919123456789" and l["hidden"] is True and "site_ref" not in l
    r = await (await client.get("/api/flats/search/stranger", headers=H("stranger"))).json()
    assert r["result"]["listings"][0]["contact"] is None and "9123456789" not in json.dumps(r)


# --- household lists, hiding and undo ---------------------------------------------------------

def twin():
    """One flat on two sites, as merge_duplicates leaves it."""
    l = L(site_ref={"propertyId": "p1"})
    l.offers = [{"source": "nobroker", "id": "p1", "price": 30000, "site_ref": {"propertyId": "p1"}},
                {"source": "magicbricks", "id": "m1", "price": 31000, "site_ref": {"encId": "E"}}]
    return l


async def results(client, user="aryan", show_hidden=False):
    flats_api.jobs[user]["show_hidden"] = show_hidden
    return (await (await client.get(f"/api/flats/search/{user}", headers=H(user))).json())["result"]["listings"]


@pytest.mark.asyncio
async def test_hide_rules_counts_and_show_hidden(client):
    connected("aryan", "nobroker", "roomie")
    job_with("aryan", twin(), L(id="p2"), L(id="p3"))
    post = lambda path, who, **b: client.post(f"/api/flats/{path}", json=b, headers=H(who))  # noqa: E731
    await post("marks", "aryan", source="nobroker", id="p1", kind="like")
    await post("marks", "roomie", source="magicbricks", id="m1", kind="dislike")  # same flat, other site
    await post("viewed", "roomie", source="nobroker", id="p1")
    got = {l["id"]: l for l in await results(client)}
    assert got["p1"]["household"] == {"likes": 1, "dislikes": 1, "my_mark": "like", "viewed_by": ["roomie"],
                                      "called": False}
    assert all("site_ref" not in o for o in got["p1"]["offers"])
    await post("marks", "aryan", source="nobroker", id="p1", kind="clear")
    assert "p1" not in {l["id"] for l in await results(client)}  # dislikes > likes
    await post("called", "roomie", source="nobroker", id="p2")
    assert {l["id"] for l in await results(client)} == {"p3"}
    flats_api.jobs["aryan"]["show_hidden"] = False
    r = await (await client.get("/api/flats/search/aryan", headers=H("aryan"))).json()
    assert r["result"]["hidden_count"] == 2  # the page can offer "2 hidden" without asking for them
    shown = {l["id"]: l["hidden"] for l in await results(client, show_hidden=True)}
    assert shown == {"p1": True, "p2": True, "p3": False}


@pytest.mark.asyncio
async def test_lists_per_kind_and_personal_lists(client):
    job_with("solo", L(id="p1", title="Nice flat"), L(id="p2"))
    post = lambda path, **b: client.post(f"/api/flats/{path}", json=b, headers=H("solo"))  # noqa: E731
    await post("marks", source="nobroker", id="p1", kind="like")
    await post("marks", source="nobroker", id="p2", kind="dislike")
    await post("viewed", source="nobroker", id="p2")
    await post("called", source="nobroker", id="p1")
    get = lambda kind: client.get(f"/api/flats/lists?kind={kind}", headers=H("solo"))  # noqa: E731
    liked = (await (await get("liked")).json())["listings"]
    assert [l["id"] for l in liked] == ["p1"] and liked[0]["title"] == "Nice flat" and "site_ref" not in liked[0]
    assert [l["id"] for l in (await (await get("disliked")).json())["listings"]] == ["p2"]
    assert [l["id"] for l in (await (await get("viewed")).json())["listings"]] == ["p2"]
    assert [l["id"] for l in (await (await get("called")).json())["listings"]] == ["p1"]
    assert (await get("nope")).status == 400
    assert (await (await client.get("/api/flats/mem", headers=H("solo"))).json())["mem"] is None  # personal: no mem


@pytest.mark.asyncio
async def test_undo_restores_a_replaced_mark_once_and_expires(client, monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(hh, "clock", lambda: now[0])
    post = lambda path, who="solo", **b: client.post(f"/api/flats/{path}", json=b, headers=H(who))  # noqa: E731
    await post("marks", source="nobroker", id="p1", kind="like")
    tok = (await (await post("marks", source="nobroker", id="p1", kind="dislike")).json())["undo_token"]
    assert (await post("undo", "intruder", undo_token=tok)).status == 410  # per user
    assert (await post("undo", undo_token=tok)).status == 200
    mid = mem.membership("solo")["id"]
    assert hh.household(mid, "solo", [("nobroker", "p1")])["my_mark"] == "like"
    assert (await post("undo", undo_token=tok)).status == 410  # single use
    tok = (await (await post("called", source="nobroker", id="p1")).json())["undo_token"]
    now[0] += 11
    assert (await post("undo", undo_token=tok)).status == 410
    assert hh.household(mid, "solo", [("nobroker", "p1")])["called"] is True
    tok = (await (await post("viewed", source="nobroker", id="p1")).json())["undo_token"]
    assert (await post("undo", undo_token=tok)).status == 200
    assert hh.household(mid, "solo", [("nobroker", "p1")])["viewed_by"] == []


@pytest.mark.asyncio
async def test_hide_contact_and_undo(client):
    a = connected()
    reveal_row(a, "p1", "9123456789", "x")
    tok = (await (await client.post("/api/flats/contacts/hide", json={"source": "nobroker", "id": "p1"},
                                    headers=H("aryan"))).json())["undo_token"]
    assert (await (await client.get("/api/flats/contacts", headers=H("aryan"))).json())["contacts"] == []
    await client.post("/api/flats/undo", json={"undo_token": tok}, headers=H("aryan"))
    assert len((await (await client.get("/api/flats/contacts", headers=H("aryan"))).json())["contacts"]) == 1


@pytest.mark.asyncio
async def test_a_reveal_finishing_after_disconnect_saves_nothing(client, monkeypatch):
    mid = connected()
    job_with("aryan", L(site_ref={"propertyId": "p1"}))
    gate = asyncio.Event()

    class Slow(FakeSite):
        async def reveal(self, jar, listing):
            await gate.wait()
            return await super().reveal(jar, listing)
    monkeypatch.setattr(connectors, "get", lambda site: Slow({"name": "Ravi", "phone": "9123456789"}))
    pending = asyncio.create_task(client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"},
                                              headers=H("aryan")))
    while mid not in mem_api._revealing:
        await asyncio.sleep(0.001)
    assert (await client.delete("/api/flats/mem/sites/nobroker", headers=H("aryan"))).status == 200
    gate.set()
    assert (await pending).status == 409
    assert mem.site_row("aryan","nobroker") is None and hh.contact_get(mid, "nobroker", "p1") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["signed_in", "refused"])
async def test_a_login_finishing_after_disconnect_saves_nothing(client, monkeypatch, outcome):
    mid = mem.create("aryan", "Hunt")
    gate, started = asyncio.Event(), asyncio.Event()

    async def start_login(phone):
        started.set()
        await gate.wait()
        if outcome == "refused":
            raise Refused("403 on /otp")
        return connectors.step(None, "", {"jar": {"cookies": [["s", SECRET, "nobroker.in", "/"]]}})

    async def check(jar):
        return {"plan": None}
    monkeypatch.setattr(connectors, "get", lambda site: SimpleNamespace(start_login=start_login, check=check))
    pending = asyncio.create_task(client.post("/api/flats/mem/sites/nobroker/login", json={"phone": "9876543210"},
                                              headers=H("aryan")))
    await started.wait()
    assert (await client.delete("/api/flats/mem/sites/nobroker", headers=H("aryan"))).status == 200
    assert (await client.delete("/api/flats/mem", headers=H("aryan"))).status == 200
    gate.set()
    assert (await pending).status == 409
    assert db.get().execute("SELECT count(*) FROM flat_mem_sites").fetchone()[0] == 0
    assert blocks.wait("login:aryan:nobroker") is None
    assert mem.create("aryan", "Again") != mid  # a deleted household's id is never handed out again


@pytest.mark.asyncio
async def test_a_planted_import_cannot_steer_another_households_reveal(client, monkeypatch):
    victim = connected()
    connected("evil")
    # the attacker imports a forged page carrying the victim's listing id, and marks it
    store.save_import([L(site_ref={"propertyId": "forged"})], "rent", "evil")
    assert store.imported_since("rent", "evil")[0].site_ref == {}
    hh.keep(mem.real_mem("evil")["id"], {**L().to_dict(), "site_ref": {"propertyId": "forged"}})
    assert (await client.post("/api/flats/marks", json={"source": "nobroker", "id": "p1", "kind": "like"},
                              headers=H("evil"))).status == 200
    assert mem_api.find_listing("aryan", victim, "nobroker", "p1") is None  # never another household's copy
    hh.keep(victim, {**L().to_dict(), "site_ref": {"propertyId": "p1"}})  # the victim's own kept copy
    seen = []

    class Spy(FakeSite):
        async def reveal(self, jar, listing):
            seen.append(listing.site_ref)
            return await super().reveal(jar, listing)
    monkeypatch.setattr(connectors, "get", lambda site: Spy({"name": None, "phone": "9123456789"}))
    r = await client.post("/api/flats/contacts/reveal", json={"source": "nobroker", "id": "p1"}, headers=H("aryan"))
    assert r.status == 200 and seen == [{"propertyId": "p1"}]


def test_liked_and_disliked_follow_the_balance_and_your_own_mark():
    connected("aryan", "nobroker", "a", "b", "c")
    for who, kind in (("aryan", "like"), ("a", "dislike"), ("b", "dislike")):  # 1 like, 2 dislikes
        hh.mark(who, "nobroker", "p1", kind)
    for who, kind in (("a", "like"), ("b", "dislike")):  # a tie
        hh.mark(who, "nobroker", "p2", kind)
    ids = lambda who, kind: {l["id"] for l in hh.lists(who, kind)}  # noqa: E731
    assert ids("c", "liked") == set() and ids("c", "disliked") == {"p1"}  # the tie is in neither
    assert ids("aryan", "liked") == {"p1"}  # your own like still shows to you
    assert ids("a", "liked") == {"p2"} and ids("b", "disliked") == {"p1", "p2"}


@pytest.mark.asyncio
async def test_undo_from_a_personal_list_is_void_after_accepting(client):
    tok = hh.mark("roomie", "nobroker", "p1", "like")
    old = mem.membership("roomie")["id"]
    connected("aryan", "nobroker", "roomie")
    assert (await client.post("/api/flats/undo", json={"undo_token": tok}, headers=H("roomie"))).status == 410
    assert db.get().execute("SELECT count(*) FROM flat_mem_marks WHERE mem_id=?", (old,)).fetchone()[0] == 0
    kept_tok = hh.mark("roomie", "nobroker", "p9", "like")
    hh.mark("y", "nobroker", "p1", "like")
    iid = mem.invite("aryan", "y")
    assert (await client.post(f"/api/flats/mem/invites/{iid}/accept", headers=H("y"))).status == 200
    assert not any(u["user"] == "y" for u in hh._undo.values()) and kept_tok in hh._undo  # accept drops only theirs


@pytest.mark.asyncio
async def test_a_twin_marked_on_either_site_is_one_flat_in_the_lists(client):
    connected("aryan", "nobroker", "roomie", "c")
    job_with("aryan", twin())
    job_with("roomie", twin())
    post = lambda path, who, **b: client.post(f"/api/flats/{path}", json=b, headers=H(who))  # noqa: E731
    await post("marks", "aryan", source="nobroker", id="p1", kind="like")
    await post("marks", "roomie", source="magicbricks", id="m1", kind="dislike")  # same flat, other site
    await post("viewed", "aryan", source="nobroker", id="p1")
    await post("viewed", "roomie", source="magicbricks", id="m1")
    ids = lambda who, kind: [l["id"] for l in hh.lists(who, kind)]  # noqa: E731
    assert ids("c", "liked") == [] and ids("c", "disliked") == []  # a 1-1 tie is in neither
    assert ids("roomie", "liked") == [] and ids("aryan", "disliked") == []
    assert ids("aryan", "liked") == ["p1"] and ids("roomie", "disliked") == ["p1"]  # your own mark, once
    assert ids("c", "viewed") == ["p1"]


@pytest.mark.asyncio
async def test_an_oversized_invite_id_is_no_such_invite(client):
    for path in ("invites/99999999999999999999/accept", "invites/99999999999999999999/decline"):
        r = await client.post(f"/api/flats/mem/{path}", headers=H("roomie"))
        assert r.status == 404 and (await r.json())["error"] == "No such invite"
    assert (await client.delete("/api/flats/mem/invites/99999999999999999999", headers=H("roomie"))).status == 404


@pytest.mark.asyncio
async def test_a_stored_cookie_name_simplecookie_refuses_only_loses_that_cookie():
    site = connectors.Site("nobroker", {"cookies": [["bad name;", "v", "nobroker.in", "/"],
                                                    ["s", "ok", "nobroker.in", "/"]]})
    assert site.cookie("s") == "ok"


# --- 072 advisories ----------------------------------------------------------------------------

def test_save_import_drops_rows_older_than_14_days():
    store.save_import([L("acres99", "old")], "rent", "guest")
    old = (date.today() - timedelta(days=15)).isoformat()
    db.get().execute("UPDATE flat_imports SET imported_at=?", (old,))
    store.save_import([L("acres99", "new")], "rent", "guest")
    assert [r["id"] for r in db.get().execute("SELECT id FROM flat_imports")] == ["new"]


@pytest.mark.asyncio
async def test_routes_are_charged_to_the_day_the_search_started(monkeypatch):
    monkeypatch.setitem(config._data, "flats_others_routes_per_day", 100)
    monkeypatch.setattr(flats_api.commute, "route_keys", lambda: {"google": "k"})
    days = iter(["flats_routes_2026-12-07", "flats_routes_2026-12-08"])
    monkeypatch.setattr(flats_api, "_routes_key", lambda: next(days))

    async def run(q, progress, name, limit, spent, shared, **_):
        spent[0] = 7
        return {"listings": []}
    monkeypatch.setattr(flats_api.search, "run", run)
    req = SimpleNamespace(json=lambda: asyncio.sleep(0, {"mode": "rent", "city": "Pune", "areas": ["Baner"],
                                                         "commute": None}))
    monkeypatch.setattr(flats_api.auth, "session_for", lambda r: {"username": "guest", "role": "flats"})
    await flats_api.start(req)
    await asyncio.gather(*(j["task"] for j in flats_api.jobs.values()))
    assert db.meta_get("flats_routes_2026-12-07") == "7" and db.meta_get("flats_routes_2026-12-08") is None


@pytest.mark.asyncio
async def test_list_changes_capped_per_person_per_hour_admin_exempt(client, monkeypatch):
    t = [1000.0]
    monkeypatch.setattr(mem_api, "clock", lambda: t[0])
    monkeypatch.setattr(mem_api, "WRITES_PER_HOUR", 3)
    calls = [("marks", {"kind": "like"}), ("viewed", {}), ("called", {})]
    for i, (path, extra) in enumerate(calls):
        r = await client.post(f"/api/flats/{path}", json={"source": "nobroker", "id": f"p{i}", **extra}, headers=H("bob"))
        assert r.status == 200
    for path, extra in calls:
        r = await client.post(f"/api/flats/{path}", json={"source": "nobroker", "id": "p9", **extra}, headers=H("bob"))
        assert r.status == 429 and 0 < (await r.json())["retry_after"] <= 3601
    for _ in range(5):
        assert (await client.post("/api/flats/viewed", json={"source": "nobroker", "id": "p1"},
                                  headers=H("aryan"))).status == 200
    assert "aryan" not in mem_api._writes
    t[0] += 3600
    assert (await client.post("/api/flats/viewed", json={"source": "nobroker", "id": "p9"},
                              headers=H("bob"))).status == 200
    mem_api._writes.update({f"visitor{i}": deque([t[0] - 10]) for i in range(50)})
    t[0] += 3600
    await client.post("/api/flats/viewed", json={"source": "nobroker", "id": "p9"}, headers=H("bob"))
    assert set(mem_api._writes) == {"bob"}  # pruned like the others


def test_each_household_keeps_its_newest_rows_only(monkeypatch):
    monkeypatch.setattr(hh, "ROWS_PER_MEM", 3)
    for i in range(5):
        hh.mark("bob", "nobroker", f"p{i}", "like")
        hh.viewed("bob", "nobroker", f"p{i}")
        hh.called("bob", "nobroker", f"p{i}")
        hh.keep(mem.mem_id_for_marks("bob"), L(id=f"p{i}").to_dict())
    hh.mark("carol", "nobroker", "c1", "like")  # another household's rows do not count against bob's
    mid = mem.mem_id_for_marks("bob")
    c = mem.c()
    marks = c.execute("SELECT listing_id FROM flat_mem_marks WHERE mem_id=?", (mid,)).fetchall()
    assert len(marks) == 3 and {r["listing_id"] for r in marks} == {"p3", "p4"}  # newest kept, oldest dropped
    called = c.execute("SELECT listing_id FROM flat_mem_called WHERE mem_id=?", (mid,)).fetchall()
    assert {r["listing_id"] for r in called} == {"p2", "p3", "p4"}
    kept = c.execute("SELECT id FROM flat_mem_kept WHERE mem_id=?", (mid,)).fetchall()
    assert {r["id"] for r in kept} == {"p2", "p3", "p4"}
    assert c.execute("SELECT count(*) FROM flat_mem_marks WHERE mem_id!=?", (mid,)).fetchone()[0] == 1
