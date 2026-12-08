"""MagicBricks sign-in (captcha typed by the person, then OTP) and contact reveal. Endpoints read from the site's
public JS on 2026-12-07 (.duo/tasks/069/endpoints.md), not tried live: field values marked "unverified" are guesses
from the bundle. The site's browser fingerprint (FingerprintJS) is never sent and never faked."""
from __future__ import annotations

import base64
import re
from urllib.parse import urljoin

from flats.connectors import LoginError, Refused, RevealError, Site, contact, step

NAME = "magicbricks"
AUTH = "https://accounts.magicbricks.com/userauth/"
WWW = "https://www.magicbricks.com/"
MAX_TRIES = 3
_ROLE = {"I": "owner", "A": "agent", "B": "builder", "Owner": "owner", "Agent": "agent", "Builder": "builder"}
_CAPTCHA = re.compile(r"""<img[^>]+src=["']([^"']*captcha[^"']*)["']""", re.I)


def _status(r) -> str:
    return str(r.get("status") or r.get("message") or "").upper() if isinstance(r, dict) else str(r).upper()


def _find(obj, key):
    """The first value under `key` anywhere in a JSON reply (its exact nesting is unverified)."""
    if isinstance(obj, dict):
        if obj.get(key) not in (None, ""):
            return obj[key]
        obj = list(obj.values())
    if isinstance(obj, list):
        for v in obj:
            if (hit := _find(v, key)) is not None:
                return hit
    return None


async def _captcha(s: Site) -> str:
    """The captcha the login page shows, fetched with the same cookies, as a data URL for the person to read."""
    html = await s.call("GET", AUTH + "login", "text")
    m = _CAPTCHA.search(html)
    if not m:
        raise Refused("unknown reply: no captcha on the login page")
    ctype, raw = await s.call("GET", urljoin(AUTH + "login", m.group(1)), "bytes")
    if not ctype.startswith("image/"):
        raise Refused("unknown reply: the captcha is not an image")
    return f"data:{ctype};base64,{base64.b64encode(raw).decode()}"


async def start_login(phone: str) -> dict:
    async with Site(NAME, {"phone": phone}) as s:
        img = await _captcha(s)
        return step("captcha", "Type the characters in the picture.", {"jar": s.saved(), "stage": "captcha",
                                                                         "tries": 0}, img)


async def continue_login(state: dict, answer: str) -> dict:
    answer, tries = answer.strip(), state.get("tries", 0) + 1
    async with Site(NAME, state["jar"]) as s:
        if state.get("stage") == "captcha":
            r = await s.call("POST", AUTH + "api/validate-mobile", data={"ubimobile": s.phone, "captchaCode": answer})
            st = _status(r)
            if "CAPTCHA" in st:
                if tries >= MAX_TRIES:
                    raise LoginError("Wrong picture text too many times; start again.")
                img = await _captcha(s)
                return step("captcha", "That did not match; type the new picture.",
                            {"jar": s.saved(), "stage": "captcha", "tries": tries}, img)
            if "ERROR" in st or not isinstance(r, dict) or not r.get("key") or not r.get("token"):
                raise LoginError("MagicBricks did not accept this number.")
            return step("otp", "MagicBricks sent a code by SMS; type it in.",
                        {"jar": s.saved(), "stage": "otp", "tries": 0, "key": r["key"], "token": r["token"]})
        r = await s.call("POST", AUTH + "api/verify-login-otp", data={
            "ubiemail": state["key"], "ubipass": state["token"], "loginType": "login-by-mobile",
            "otpEntered": answer, "mobNum": s.phone, "signupflag": "", "refnum": ""})
        if "ERROR" in _status(r) or not isinstance(r, dict) or not r.get("token"):
            if tries >= MAX_TRIES:
                raise LoginError("Wrong code too many times; start again.")
            return step("otp", "That code did not work; try again.", {**state, "jar": s.saved(), "tries": tries})
        await s.call("POST", AUTH + "loginuser", "text", data={"username": state["key"], "password": r["token"]})
        if not s.cookie("userUniqToken"):
            raise Refused("unknown reply: no session after sign-in")
        return step(None, "Signed in to MagicBricks.", {"jar": s.saved()})


async def check(jar: dict) -> dict:
    async with Site(NAME, jar) as s:
        r = await s.call("GET", WWW + "loginingo")
    return {"signed_in": _find(r, "isUserLoggedIn") == "Y", "plan": None}


async def reveal(jar: dict, listing) -> dict:
    ref = listing.site_ref or {}
    async with Site(NAME, jar) as s:
        token = s.cookie("userUniqToken")
        if not token:
            raise RevealError("signed_out", "MagicBricks is signed out; connect it again.")
        headers = {"userUniqToken": token, "access_token": token, "token_type": "Bearer",
                   "hmacCode": s.cookie("hmacCode") or ""}
        body = {  # no fingerprint field: never sent, never faked
            "propertyId": f"{ref.get('encId') or ''}|{listing.id}",  # "encId|suffix": suffix unverified
            "advertisers": [f"{ref.get('oid') or ''}|{ref.get('userType') or ''}"],  # unverified
            "oid": ref.get("oid"), "encID": ref.get("encId"), "city": ref.get("ct"), "propTypeD": ref.get("propTypeD"),
            "sid": ref.get("sid"), "searchType": "srp", "requestInterface": "web",
            "userName": "", "userMobile": s.phone, "userMobileIsd": "91", "userEmail": "", "userAcceptance": "Y",
            "optIn": "Y", "otpLength": "4", "buttonName": "Get Phone No."}
        r = await s.call("POST", WWW + "mbcontact/initiateContact", json=body, headers=headers)
        jar.update(s.saved())
        if any(_find(r, k) in (True, "Y", "true") for k in ("otpRequired", "isOtpRequired", "verifyMobile")) \
                or "OTP" in _status(r):
            raise RevealError("needs_otp", "MagicBricks wants your number verified by OTP first.")
        r2 = await s.call("POST", WWW + "mbcontact/getTotalContactBT", json=body, headers=headers)
        jar.update(s.saved())
        role = _ROLE.get(ref.get("userType")) or _ROLE.get(_find(r2, "userType"))
        name = _find(r2, "name") or ref.get("oname")
        if phone := _find(r2, "mobileNumber"):
            return contact(name, phone, role)
        if phone := _find(r2, "virtualNumber"):  # a masked relay number: kept as such, marked virtual
            return contact(name, phone, role, virtual=True)
        limit = _find(r2, "contactLimit") or _find(r, "contactLimit") or {}
        if isinstance(limit, dict) and limit.get("hasFreeContactsRemaining") is False:
            if limit.get("isPrimeSubscribedUser"):
                raise RevealError("limit", "MagicBricks says this plan's contacts are used up.")
            raise RevealError("paywall", "MagicBricks wants a paid plan for more contacts.")
        raise Refused("unknown reply: no phone number in the contact reply")
