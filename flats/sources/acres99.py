"""99acres: answers automated clients with a 403, so the hub fetches it only through the browser fetcher
(flats_browser). A page the owner imports (flats/imports.py) is read from its __initialData__ JSON; a fetched page
from that JSON when present, else from its cards (`data-custominfo` JSON for the id, config cards `ccl1`/`ccl2`,
one Listing per BHK configuration)."""
from __future__ import annotations

import html as htmllib
import json
import re
from urllib.parse import urlencode

from flats.browser import BrowserFetcher, BrowserUnavailable
from flats.models import Listing, Query
from flats.sources import _city, area_url, cached_page, ensure_area_url, iso_from_ms, slug, to_int
from flats.sources.squareyards import _text

NAME = "acres99"
BROWSER = True
BASE = "https://www.99acres.com/"
CITY_IDS = {"bangalore": "22"}  # 99acres' city= id; the real Horamavu URL carries city=22
DELAY = (10.0, 15.0)  # one person reading a results page (task 122)
_MARK = "__initialData__="
_FURNISH = {"1": "furnished", "2": "unfurnished", "4": "semi"}
_TYPE = {"Residential Apartment": "apartment", "Independent/Builder Floor": "builder_floor",
         "Independent House/Villa": "independent", "Serviced Apartments": "apartment",
         "Studio Apartment": "apartment"}
_POSTER = {"Dealer": "agent", "Owner": "owner", "Builder": "builder"}
_OCC = {"FA": "family", "SM": "bachelor_male", "SW": "bachelor_female"}


def extract(html: str) -> list[dict]:
    i = html.find(_MARK)
    if i < 0:
        return []
    data, _ = json.JSONDecoder().raw_decode(html[i + len(_MARK):])
    return ((data.get("srp") or {}).get("pageData") or {}).get("properties") or []


def _coords(map_details) -> tuple[float | None, float | None]:
    # MAP_DETAILS arrives as a Python-repr string: "{'LATITUDE': '18.56', 'LONGITUDE': '73.76', ...}"
    s = str(map_details or "")
    lat, lon = re.search(r"LATITUDE'?\s*:\s*'?([\d.]+)", s), re.search(r"LONGITUDE'?\s*:\s*'?([\d.]+)", s)
    return (float(lat.group(1)), float(lon.group(1))) if lat and lon else (None, None)


def parse(items: list[dict], mode: str) -> list[Listing]:
    out = []
    for x in items:
        if "PROP_ID" not in x:  # new-launch project cards, not a flat someone is offering
            continue
        lat, lon = _coords(x.get("MAP_DETAILS"))
        desc = x.get("DESCRIPTION") or ""
        usps = " ".join(x.get("TOP_USPS") or [])
        # 99acres amenity codes aren't documented; read what the text says, and say we don't know the rest.
        amen = set()
        for k, p in (("lift", r"\blifts?\b"), ("security", r"security|gated"), ("gym", r"\bgym"),
                     ("pool", r"swimming pool"), ("clubhouse", r"club ?house"), ("power_backup", r"power back")):
            if re.search(p, desc + " " + usps, re.I):
                amen.add(k)
        if (x.get("RESERVED_PARKING") or "{}") not in ("{}", ""):
            amen.update(("parking", "car_parking") if '"C"' in x["RESERVED_PARKING"] else ("parking",))
        occ = ((x.get("RENTAL_ATTRIBUTES") or {}).get("occ_r") or "").split(",")
        name = x.get("SOCIETY_NAME") or x.get("PROP_NAME")
        out.append(Listing(
            source=NAME, id=str(x["PROP_ID"]), mode=mode,
            url=BASE + x["PROP_DETAILS_URL"] if x.get("PROP_DETAILS_URL") else BASE,
            title=x.get("PROP_HEADING") or "",
            price=to_int(x.get("MIN_PRICE")),
            bhk=to_int(x.get("BEDROOM_NUM")),
            carpet_sqft=to_int(x.get("CARPET_SQFT")),
            builtup_sqft=to_int(x.get("SUPERBUILTUP_SQFT") or x.get("BUILTUP_SQFT")),
            furnishing=_FURNISH.get(str(x.get("FURNISH"))),
            floor=to_int(x.get("FLOOR_NUM")), total_floors=to_int(x.get("TOTAL_FLOOR")),
            society_name=name,
            project_id=str(x["PROJ_ID"]) if to_int(x.get("PROJ_ID")) else None,
            building_type=_TYPE.get(x.get("PROPERTY_TYPE")),
            locality=x.get("LOCALITY_WO_CITY") or x.get("LOCALITY"), lat=lat, lon=lon,
            amenities=sorted(amen), amenities_known=False,
            tenants=[_OCC[o] for o in occ if o in _OCC],
            posted_by=_POSTER.get(x.get("CLASS_LABEL")),
            posted_at=iso_from_ms(x.get("POSTING_DATE")),
            image=x.get("MEDIUM_PHOTO_URL") or x.get("PHOTO_URL"), images=x.get("PROPERTY_IMAGES") or [],
            description=desc,
        ))
    return out


_CARD = re.compile(r'id="tuple_srp_')
_INFO = re.compile(r"""data-custominfo=(?:'([^']*)'|"([^"]*)")""")
_LINK = re.compile(r'<a [^>]*href="(https://www\.99acres\.com/[^"]+)"[^>]*>(.*?)</a>', re.S)
_CONF = re.compile(r'configs__ccl1">(.*?)</div>\s*<div class="configs__ccl2">(.*?)</div>', re.S)
_IMG = re.compile(r"<img [^>]*>")
_ATTR = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')
_UNITS = r"(?:\s*(Crore|Cr|Lakh|Lac|L|K)\b)?"
_PRICE = re.compile(r"₹\s*([\d.,]+)" + _UNITS, re.I)
_RANGE_END = re.compile(r"\s*-\s*[\d.,]+" + _UNITS, re.I)
_UNIT = {"cr": 10**7, "crore": 10**7, "lac": 10**5, "lakh": 10**5, "l": 10**5, "k": 10**3}


def rupees(text: str) -> int | None:
    """The first ₹ amount: "₹2.01 - 2.51 Cr" is 2.01 Cr (a range's unit sits at its end), "₹25,000" is 25000."""
    m = _PRICE.search(text or "")
    if not m:
        return None
    unit = m.group(2)
    if not unit and (end := _RANGE_END.match(text, m.end())):
        unit = end.group(1)
    try:
        return round(float(m.group(1).replace(",", "")) * _UNIT.get((unit or "").lower(), 1))
    except ValueError:
        return None


def _card_id(block: str) -> str | None:
    for m in _INFO.finditer(block):
        try:
            info = json.loads(htmllib.unescape(m.group(1) or m.group(2)))
            return str(info["payload"]["search_results"]["selected_entity_tuples"][0]["id"])
        except (ValueError, KeyError, IndexError, TypeError):
            continue
    return None


def _photos(block: str) -> list[str]:
    out = []
    for tag in _IMG.findall(block):
        at = {k.lower(): htmllib.unescape(v) for k, v in _ATTR.findall(tag)}
        src, alt = at.get("src", ""), at.get("alt", "").lower()
        if (src.startswith("https://") and not src.lower().split("?")[0].endswith(".svg")
                and "/universalapp/" not in src and not re.search(r"tag|icon|shortlist|logo", alt)):
            out.append(src)
    return out


def parse_cards(page: str, mode: str) -> list[Listing]:
    starts = [m.start() for m in _CARD.finditer(page)] + [len(page)]
    out = []
    for a, b in zip(starts, starts[1:]):
        block = page[a:b]
        pid = _card_id(block)
        if not pid:
            continue
        text = _text(block)
        link = _LINK.search(block)
        title = _text(link.group(2)).strip() if link else ""
        desc = re.search(r'data-label="DESCRIPTION"[^>]*>(.*?)</', block, re.S)
        builder = re.search(r'contactHeading">Builder</div>\s*<div class="[^"]*contactSubheading">(.*?)</div>', block, re.S)
        where = re.search(r"\bin\s+([^,·]+?),\s*[A-Z][a-z]+", text)
        due = re.search(r"(?:Completion|Possession)(?: in| by)?\s+([A-Z][a-z]{2},? \d{4})", text)
        notes = [f"By {_text(builder.group(1)).strip()}." if builder else "",
                 f"Possession {due.group(1)}." if due else "",
                 "RERA registered." if re.search(r'alt="Rera', block, re.I) or "RERA-registered" in text else ""]
        configs = _CONF.findall(block)
        project = bool(configs) or "npxid" in (link.group(1) if link else "")
        for c1, c2 in configs or [("", "")]:
            c1, c2 = _text(c1).strip(), _text(c2).strip()
            bhk = re.search(r"(\d+)\s*BHK", c1 or text, re.I)
            bhk = to_int(bhk.group(1)) if bhk else None
            out.append(Listing(
                source=NAME, id=f"{pid}-{bhk}" if c1 else pid, mode=mode,
                url=link.group(1) if link else BASE, title=title or c1,
                price=rupees(c2 or text), bhk=bhk,
                building_type="apartment" if "apartment" in (c1 or text).lower() else None,
                society_name=(title or None) if project else None, project_id=pid if project else None,
                locality=where.group(1).strip() if where else None,
                posted_by="builder" if builder else None,
                images=_photos(block),
                description=" ".join(n for n in [_text(desc.group(1)).strip() if desc else "", *notes] if n)[:2000],
                site_ref={"prop_id": pid, "project": project},
            ))
    return out


def parse_page(page: str, mode: str) -> list[Listing]:
    """A fetched search page: the __initialData__ JSON when the page has it, else its cards. Only the hub's own
    fetch fills site_ref (an imported page could fake its ids)."""
    try:
        items = extract(page)
    except ValueError:
        items = []
    out = parse(items, mode)
    for l in out:
        l.site_ref = {"prop_id": l.id, "project": False}
    return out or parse_cards(page, mode)


def search_url(q: Query, area: str, page: int) -> str:
    """bedroom_num, budget_min/budget_max and page are 99acres' own query keys."""
    kind = "rent" if q.mode == "rent" else "buy"
    params = {"preference": "R" if q.mode == "rent" else "S", "res_com": "R"}
    if q.bhk:
        params["bedroom_num"] = ",".join(str(b) for b in sorted(q.bhk))
    if q.price_min:
        params["budget_min"] = q.price_min
    if q.price_max:
        params["budget_max"] = q.price_max
    if page > 1:
        params["page"] = page
    city = _city(q.city)  # 99acres says bangalore, never bengaluru
    if city in CITY_IDS:
        params["city"] = CITY_IDS[city]
    return area_url(NAME, q.city, area, params, q.mode) or \
        f"{BASE}search/property/{kind}/{slug(area)}-{city}?" + urlencode(params)


async def fetch(q: Query, area: str, center, http) -> list[Listing]:
    if not isinstance(http, BrowserFetcher):
        raise BrowserUnavailable("99acres needs flats_browser (camoufox or nodriver); send its pages by import")
    await ensure_area_url(http, NAME, q.city, area, q.mode)
    out = []
    for page in range(1, q.max_pages + 1):
        got = await cached_page(http, search_url(q, area, page), lambda body: parse_page(body, q.mode), DELAY)
        if not got:  # no wall and no listings: the area is done, not an error
            break
        out += got
    return out
