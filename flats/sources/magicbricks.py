"""MagicBricks: plain HTTP, listings are in the page's SERVER_PRELOADED_STATE_ JSON."""
from __future__ import annotations

import json
from urllib.parse import urlencode

from flats.models import Listing, Query
from flats.sources import Http, amenities_from_text, cached_page, to_int

NAME = "magicbricks"
BASE = "https://www.magicbricks.com/"
_MARK = "SERVER_PRELOADED_STATE_ = "
_FURNISH = {"Furnished": "furnished", "Semi-Furnished": "semi", "Unfurnished": "unfurnished"}
_TYPE = {"Apartment": "apartment", "Studio Apartment": "apartment", "Penthouse": "apartment",
         "Builder Floor": "builder_floor", "Builder Floor Apartment": "builder_floor",
         "Independent House": "independent", "Villa": "villa"}
_POSTER = {"Agent": "agent", "Owner": "owner", "Builder": "builder"}
_POSTER_CODE = {"Owner": "I", "Agent": "A", "Builder": "B"}


def extract(html: str) -> list[dict]:
    i = html.find(_MARK)
    if i < 0:
        return []
    data, _ = json.JSONDecoder().raw_decode(html[i + len(_MARK):])
    return data.get("searchResult") or []


def parse(items: list[dict], mode: str) -> list[Listing]:
    out = []
    for x in items:
        if not x.get("id"):
            continue
        lat = lon = None
        if geo := x.get("ltcoordGeo"):  # pmtLat/pmtLong is sometimes the city centre, this is the building
            try:
                lat, lon = (float(v) for v in geo.split(","))
            except ValueError:
                pass
        amen_names = [v for k in ("luxAmenMap", "nonluxAmenMap") if isinstance(x.get(k), dict)
                      for v in x[k].values()]
        amen = amenities_from_text(*amen_names, x.get("luxAmenitiesD", ""))
        parking = x.get("parkingD") or ""
        if parking and parking != "None":
            amen.add("parking")
            if "Covered" in parking or "Open" in parking:  # MB parking is cars; bikes aren't listed here
                amen.add("car_parking")
        tp = (x.get("tenantsPreference") or "").lower()
        tenants = (["family"] if "family" in tp else []) + (["bachelor_male", "bachelor_female"] if "bachelor" in tp else [])
        out.append(Listing(
            source=NAME, id=str(x["id"]), mode=mode,
            url=BASE + x["seoURL"] if x.get("seoURL") else BASE,
            title=x.get("propertyTitle") or "",
            price=to_int(x.get("price")), deposit=to_int(x.get("bookingAmtExact")),
            bhk=to_int(x.get("bedroomD")),
            carpet_sqft=to_int(x.get("carpetArea")), builtup_sqft=to_int(x.get("coveredArea") or x.get("caSqFt")),
            furnishing=_FURNISH.get(x.get("furnishedD")),
            floor=to_int(x.get("floorNo")), total_floors=to_int(x.get("floors")),
            society_name=x.get("prjname"), project_id=str(x["psmid"]) if x.get("psmid") else None,
            building_type=_TYPE.get(x.get("propTypeD")),
            locality=x.get("lmtDName"), lat=lat, lon=lon,
            amenities=sorted(amen), amenities_known=bool(amen_names),
            tenants=tenants, posted_by=_POSTER.get(x.get("userType")),
            posted_at=(x.get("postDateT") or "")[:10] or None,
            image=x.get("image"), images=x.get("allImgPath") or [],
            description=" ".join(filter(None, [x.get("dtldesc"), x.get("seoDesc")])),
            # the contact form's ids (initiateContact); userType as the site's I/A/B code
            site_ref={**{k: x.get(k) for k in ("encId", "oid", "ct", "ctName", "propTypeD", "sid", "oname")},
                      "userType": _POSTER_CODE.get(x.get("userType"), "")},
        ))
    return out


# MagicBricks still files these cities under their old names: cityName=Bengaluru is a 500, Bangalore works
_CITY = {"bengaluru": "Bangalore", "bangalore": "Bangalore", "gurugram": "Gurgaon", "bombay": "Mumbai"}


def city_name(city: str) -> str:
    return _CITY.get(city.strip().lower(), city.strip().title())


def search_url(q: Query, area: str, page: int) -> str:
    params = {
        "proptype": "Multistorey-Apartment,Builder-Floor-Apartment,Penthouse,Studio-Apartment",
        "cityName": city_name(q.city), "Locality": area, "page": page,
    }
    if q.bhk:
        params["bedroom"] = ",".join(str(b) for b in q.bhk)
    if q.price_min:
        params["BudgetMin"] = q.price_min
    if q.price_max:
        params["BudgetMax"] = q.price_max
    kind = "rent" if q.mode == "rent" else "sale"
    return f"{BASE}property-for-{kind}/residential-real-estate?{urlencode(params)}"


DELAY = (6.0, 10.0)  # MagicBricks rate-limits the hardest of the three


async def fetch(q: Query, area: str, center, http: Http) -> list[Listing]:
    out = []
    for page in range(1, q.max_pages + 1):
        got = await cached_page(http, search_url(q, area, page), lambda html: parse(extract(html), q.mode), DELAY)
        if not got:
            break
        out += got
    return out
