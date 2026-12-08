"""SquareYards: plain HTTP; each listing card carries its data in HTML attributes, and floor,
area type and parking in its visible text. No coordinates: listings are placed by locality."""
from __future__ import annotations

import html as htmllib
import re

from flats.models import Listing, Query
from flats.sources import Http, cached_page, slug, to_int

NAME = "squareyards"
BASE = "https://www.squareyards.com"
DELAY = (3.0, 5.0)
_CARD = re.compile(r'class="listing-card ')
_ATTR_TAG = re.compile(r'<div class="favorite-btn[^>]*>', re.S)
_IMG = re.compile(r'"(https://img\.squareyards\.com/[^"\s]+)"')
_ATTR = re.compile(r'([\w-]+)\s*=\s*"([^"]*)"')
_FURNISH = {"Furnished": "furnished", "Fully Furnished": "furnished", "Semi-Furnished": "semi",
            "Unfurnished": "unfurnished"}
_TYPE = {"Apartment": "apartment", "Penthouse": "apartment", "Studio Apartment": "apartment",
         "Builder Floor": "builder_floor", "Independent House": "independent", "Villa": "villa"}
_POSTER = {"Owner": "owner", "CP": "agent", "EMPLOYEE": "agent", "Builder": "builder"}


def _text(block: str) -> str:
    """Visible text: tags, scripts and styles become spaces. One find scan; an unclosed tag ends the text."""
    out, i = [], 0
    while (lt := block.find("<", i)) >= 0:
        out.append(block[i:lt])
        close = "</script>" if block.startswith("<script", lt) else "</style>" if block.startswith("<style", lt) else ">"
        e = block.find(close, lt + 1)
        if e < 0:
            i = len(block)
            break
        out.append(" ")
        i = e + len(close)
    out.append(block[i:])
    return re.sub(r"\s+", " ", htmllib.unescape("".join(out)))


def parse(page: str, mode: str) -> list[Listing]:
    starts = [m.start() for m in _CARD.finditer(page)] + [len(page)]
    out = []
    for a, b in zip(starts, starts[1:]):
        block = page[a:b]
        tag = _ATTR_TAG.search(block)
        if not tag:
            continue
        at = {k.lower(): htmllib.unescape(v).strip() for k, v in _ATTR.findall(tag.group(0))}
        ptype = at.get("data-propertytype", "")
        if not at.get("data-propertyid") or ptype not in _TYPE:  # offices, shops, plots
            continue
        text = _text(block)
        area = re.search(r"(Carpet|Super|Built-?up|Plot) Area ([\d,]+) Sq", text, re.I)
        floor = re.search(r"Floor (Ground|\d+)(?:st|nd|rd|th)? of (\d+) Floors?", text, re.I)
        parking = re.search(r"Parking (\d+ \w+(?: Parking)?)", text)
        amen = set()
        if parking:
            amen.add("parking")
            if re.search(r"Covered|Open", parking.group(1)):
                amen.add("car_parking")
        size = to_int(area.group(2)) if area else to_int(re.sub(r"[^\d]", "", at.get("data-area", "")))
        is_carpet = bool(area and area.group(1).lower() == "carpet")
        out.append(Listing(
            source=NAME, id=at["data-propertyid"], mode=mode,
            url=at.get("data-url") or at.get("data-propertylink") or BASE,
            title=at.get("data-property-title") or at.get("data-name") or "",
            price=to_int(at.get("data-price")),
            bhk=to_int(at.get("data-unittype", "").split()[0] if at.get("data-unittype") else None),
            carpet_sqft=size if is_carpet else None, builtup_sqft=None if is_carpet else size,
            furnishing=_FURNISH.get(at.get("data-propstatus", "")),
            floor=(0 if floor.group(1).lower() == "ground" else to_int(floor.group(1))) if floor else None,
            total_floors=to_int(floor.group(2)) if floor else None,
            society_name=at.get("data-projectname") or None,
            building_type=_TYPE[ptype],
            locality=at.get("data-locality") or at.get("data-sublocalityname"),
            amenities=sorted(amen), amenities_known=False,
            posted_by=_POSTER.get(at.get("data-user-type", "")),
            image=at.get("data-image"),
            # each photo appears twice, bare and with a ?aio= resize; one of each picture is enough
            images=list({u.split("?")[0]: u for u in reversed(_IMG.findall(block))}.values())[::-1],
        ))
    return out


def search_url(q: Query, area: str, page: int) -> str:
    kind = "rent" if q.mode == "rent" else "sale"
    url = f"{BASE}/{kind}/property-for-{kind}-in-{slug(area)}-{slug(q.city)}"
    return url + (f"?page={page}" if page > 1 else "")


async def fetch(q: Query, area: str, center, http: Http) -> list[Listing]:
    out = []
    for page in range(1, q.max_pages + 1):
        got = await cached_page(http, search_url(q, area, page), lambda body: parse(body, q.mode), DELAY)
        if not got:
            break
        out += got
    return out
