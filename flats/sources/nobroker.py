"""NoBroker: a public JSON filter API, searched by coordinates and radius."""
from __future__ import annotations

import base64
import json
import re
from urllib.parse import urlencode

from flats.models import Listing, Query
from flats.sources import Http, cached_page, iso_from_ms, to_int

NAME = "nobroker"
BASE = "https://www.nobroker.in"
_FURNISH = {"FULLY_FURNISHED": "furnished", "SEMI_FURNISHED": "semi", "NOT_FURNISHED": "unfurnished"}
# AP apartment, IH independent house, IF independent floor, GC gated community villa, ST standalone
_TYPE = {"AP": "apartment", "IH": "independent", "IF": "builder_floor", "BH": "independent",
         "GC": "villa", "ST": "independent"}
_AMEN = {"LIFT": "lift", "PB": "power_backup", "SECURITY": "security", "GYM": "gym",
         "POOL": "pool", "CLUB": "clubhouse", "CPA": "play_area"}
_TENANT = {"FAMILY": ["family"], "BACHELOR": ["bachelor_male", "bachelor_female"],
           "BACHELOR_MALE": ["bachelor_male"], "BACHELOR_FEMALE": ["bachelor_female"],
           "ANYONE": ["family", "bachelor_male", "bachelor_female"], "COMPANY": []}


def _photos(photos) -> list[str]:
    """Gallery file names -> URLs, as thumbnailImage spells them: /images/<id before the first _>/<file>."""
    out = []
    for p in photos if isinstance(photos, list) else []:
        m = (p.get("imagesMap") or {}).get("medium") if isinstance(p, dict) else None
        if isinstance(m, str) and re.fullmatch(r"[\w.-]+", m):
            out.append(f"{BASE.replace('www.', 'assets.')}/images/{m.split('_')[0]}/{m}")
    return out


def parse(items: list[dict], mode: str) -> list[Listing]:
    out = []
    for x in items:
        amap = x.get("amenitiesMap") or {}
        amen = {v for k, v in _AMEN.items() if amap.get(k)}
        gated = ((x.get("aea__") or {}).get("GATED_SECURITY") or {}).get("display_value") == "Yes"
        if gated:
            amen.add("security")
        parking = x.get("parking") or "NONE"
        if parking != "NONE":
            amen.add("parking")
        if parking in ("FOUR_WHEELER", "BOTH"):
            amen.add("car_parking")
        out.append(Listing(
            source=NAME, id=str(x["id"]), mode=mode,
            url=BASE + x["detailUrl"] if x.get("detailUrl") else BASE,
            title=x.get("propertyTitle") or x.get("title") or "",
            price=to_int(x.get("rent") if mode == "rent" else x.get("price")),
            deposit=to_int(x.get("deposit")),
            bhk=to_int((x.get("type") or "").replace("BHK", "").replace("RK1", "1")),
            # NoBroker's propertySize is built-up area; it has no separate carpet figure
            builtup_sqft=to_int(x.get("propertySize")), carpet_sqft=to_int(x.get("carpetArea")),
            furnishing=_FURNISH.get(x.get("furnishing")),
            floor=to_int(x.get("floor")), total_floors=to_int(x.get("totalFloor")),
            society_name=x.get("society") or x.get("buildingName"),
            # buildingId exists for any building NoBroker has mapped, standalone ones too;
            # projectUrl is the actual project/society page.
            project_id=x.get("projectUrl") or None,
            building_type=_TYPE.get(x.get("buildingType")),
            locality=x.get("locality"), lat=x.get("latitude"), lon=x.get("longitude"),
            amenities=sorted(amen), amenities_known=bool(amap),
            tenants=_TENANT.get(x.get("leaseType") or "", []),
            posted_by="owner",  # NoBroker is owner-listed by design (a builder sometimes posts as owner)
            posted_at=iso_from_ms(x.get("lastUpdateDate") or x.get("activationDate")),
            image=x.get("thumbnailImage"), images=_photos(x.get("photos")),
            description=" ".join(filter(None, [x.get("description"), x.get("ownerDescription")])),
            site_ref={"propertyId": str(x["id"]), "ownerName": x.get("ownerName")},
        ))
    return out


def search_url(q: Query, area: str, center: tuple[float, float], page: int) -> str:
    sp = base64.b64encode(json.dumps([{"lat": center[0], "lon": center[1], "placeName": area}]).encode()).decode()
    params = {"pageNo": page, "searchParam": sp, "radius": q.radius_km, "city": q.city.lower()}
    if q.mode == "rent":
        params["sharedAccomodation"] = 0
    if q.bhk:
        params["type"] = ",".join(f"BHK{b}" if b < 5 else "BHK4PLUS" for b in q.bhk)
    if q.price_min or q.price_max:
        params["rent" if q.mode == "rent" else "price"] = f"{q.price_min or 0},{q.price_max or 999999999}"
    kind = "RENT" if q.mode == "rent" else "BUY"
    return f"{BASE}/api/v3/multi/property/{kind}/filter?{urlencode(params)}"


async def fetch(q: Query, area: str, center, http: Http) -> list[Listing]:
    if not center:  # NoBroker searches by coordinates only
        return []
    out = []
    for page in range(1, q.max_pages + 1):
        got = await cached_page(http, search_url(q, area, center, page),
                                lambda body: parse(json.loads(body).get("data") or [], q.mode), (2.0, 4.0))
        if not got:
            break
        out += got
    return out
