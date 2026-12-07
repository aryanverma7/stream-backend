"""99acres: answers automated clients with a 403, so the hub never fetches it. The streamer
opens a 99acres search in their own browser and sends the page here (flats/imports.py); the
listings are in the page's __initialData__ JSON."""
from __future__ import annotations

import json
import re

from flats.models import Listing
from flats.sources import iso_from_ms, to_int

NAME = "acres99"
BASE = "https://www.99acres.com/"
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
