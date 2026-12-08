"""NoBroker sign-in (phone + OTP) and owner-contact reveal. Endpoints read from the site's public JS on 2026-12-07
(.duo/tasks/069/endpoints.md), not tried live. NoBroker lists owners only, so a contact always says "owner";
crowd votes are what check that."""
from __future__ import annotations

from flats.connectors import LoginError, Refused, RevealError, Site, contact, step

NAME = "nobroker"
BASE = "https://www.nobroker.in"
FORM = {"Content-Type": "application/x-www-form-urlencoded"}
MAX_TRIES = 3


def _data(r) -> dict:
    d = r.get("data") if isinstance(r, dict) else None
    return d if isinstance(d, dict) else {}


async def start_login(phone: str) -> dict:
    async with Site(NAME, {"phone": phone}) as s:
        r = await s.call("POST", f"{BASE}/api/v3/account/otp/send?isOTPMandatory=true",
                         data={"phone": phone, "countryCode": "IN"}, headers=FORM)
        if "captcha" in str(r).lower():  # their captcha widget: the hub cannot show it, and never solves it
            raise Refused("this site wants a captcha the hub cannot show")
        return step("otp", "NoBroker sent a code by SMS; type it in.", {"jar": s.saved(), "tries": 0})


async def continue_login(state: dict, answer: str) -> dict:
    async with Site(NAME, state["jar"]) as s:
        r = await s.call("POST", f"{BASE}/api/v3/account/otp/validate",
                         data={"phone": s.phone, "countryCode": "IN", "otp": answer.strip()}, headers=FORM)
        if _data(r).get("statusCode") == 10003:
            return step(None, "Signed in to NoBroker.", {"jar": s.saved()})
        tries = state.get("tries", 0) + 1
        if tries >= MAX_TRIES:
            raise LoginError("Wrong code too many times; start again.")
        return step("otp", "That code did not work; try again.", {"jar": s.saved(), "tries": tries})


async def check(jar: dict) -> dict:
    async with Site(NAME, jar) as s:
        d = _data(await s.call("GET", f"{BASE}/api/v3/user/info"))
    return {"signed_in": d.get("isLoggedIn") is True, "plan": "active plan" if d.get("isActivePlan") else None}


async def reveal(jar: dict, listing) -> dict:
    pid = (listing.site_ref or {}).get("propertyId") or listing.id
    async with Site(NAME, jar) as s:
        r = await s.call("GET", f"{BASE}/api/v3/activity/contact/{pid}?_nbfr=srp&deferBasicPlan=true"
                                "&isPreSchedule=false&v=v4")
        d = _data(r)
        msg = str(d.get("message") or (r.get("message") if isinstance(r, dict) else "") or "")
        jar.update(s.saved())  # the site may refresh cookies
        name = (listing.site_ref or {}).get("ownerName")
        if d.get("sent") == "Y" or msg in ("SENT", "SENT_NEW"):
            phone = d.get("owner_phone") or _data(
                await s.call("GET", f"{BASE}/api/v3/user/contacted/{pid}")).get("owner_phone")
            jar.update(s.saved())
            if not phone:
                raise Refused("unknown reply: no phone after a sent contact")
            return contact(name, phone, "owner")
        if msg == "PHONE_NOTVERIFIED":
            raise RevealError("needs_otp", "NoBroker wants your number verified; sign in to NoBroker again.")
        if msg.startswith("BROKER_NOTVERIFIED") or msg.lower() == "requested":
            raise RevealError("pending", "NoBroker is still processing this contact; try again later.")
        if msg == "ACCOUNT_NOT_IDENTIFIED":
            raise RevealError("signed_out", "NoBroker does not know this sign-in any more; connect it again.")
        raise RevealError("paywall", "NoBroker wants a plan (or the plan's contacts are used up).")
