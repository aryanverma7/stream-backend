"""The two shapes everything else passes around: what you asked for, and one listing."""
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass, field

# Canonical must-have names. Every source maps its own amenity codes/flags onto these.
AMENITIES = ("lift", "power_backup", "security", "gym", "pool", "clubhouse",
             "play_area", "parking", "car_parking", "pets")
FURNISHING = ("furnished", "semi", "unfurnished")
SCRAPED = ("magicbricks", "nobroker", "squareyards")   # fetched by the hub itself
IMPORTED = ("acres99", "housing")   # these block plain requests: fetched only with flats_browser, else sent by import
SOURCES = SCRAPED + IMPORTED
NEARBY = ("gym", "atm", "salon", "grocery", "school", "hospital", "pharmacy", "park", "metro",
          "bus_stop", "restaurant", "petrol")
TRAVEL_MODES = ("car", "motorcycle")


def km(a: tuple[float, float], b: tuple[float, float]) -> float:
    la1, lo1, la2, lo2 = map(math.radians, (*a, *b))
    h = math.sin((la2 - la1) / 2) ** 2 + math.cos(la1) * math.cos(la2) * math.sin((lo2 - lo1) / 2) ** 2
    return 6371 * 2 * math.asin(math.sqrt(h))


def in_india(lat, lon) -> bool:
    """India's bounding box: anything outside is a parse or geocoding error."""
    return lat is not None and lon is not None and 6 <= lat <= 38 and 68 <= lon <= 98


def _is_num(v) -> bool:
    return not isinstance(v, bool) and isinstance(v, (int, float)) and math.isfinite(v)


def check_commute(c) -> dict | None:
    """The commute block of a Query, checked, with its defaults filled in."""
    if c is None:
        return None
    if not isinstance(c, dict):
        raise ValueError("commute must be an object or null")
    bad = set(c) - {"offices", "max_ttt_min", "max_gap_min", "travel_mode"}
    if bad:
        raise ValueError(f"unknown commute field: {sorted(bad)}")
    offices = c.get("offices")
    if not isinstance(offices, list) or len(offices) != 2:
        raise ValueError("commute needs exactly two offices")
    clean = []
    for o in offices:
        if (not isinstance(o, dict) or set(o) - {"label", "address", "place_id"}
                or not all(isinstance(o.get(k), str) and o[k].strip() for k in ("label", "address"))):
            raise ValueError("each office needs a label and an address")
        pid = o.get("place_id") or ""
        if not isinstance(pid, str) or not re.fullmatch(r"[A-Za-z0-9_-]{0,300}", pid):
            raise ValueError("place_id must be a Google place id")  # it goes into a Places URL path
        clean.append({"label": o["label"].strip()[:60], "address": o["address"].strip()[:200], "place_id": pid})
    ttt, gap = c.get("max_ttt_min", 60), c.get("max_gap_min", 10)
    if not _is_num(ttt) or not 5 <= ttt <= 240:
        raise ValueError("max_ttt_min must be a number from 5 to 240")
    if not _is_num(gap) or not 0 <= gap <= 240:
        raise ValueError("max_gap_min must be a number from 0 to 240")
    mode = c.get("travel_mode", "car")
    if mode not in TRAVEL_MODES:
        raise ValueError("travel_mode must be car or motorcycle")
    return {"offices": clean, "max_ttt_min": ttt, "max_gap_min": gap, "travel_mode": mode}


@dataclass
class Query:
    mode: str                         # "rent" | "buy"
    city: str
    areas: list[str]
    bhk: list[int] = field(default_factory=list)          # empty = any
    price_min: int | None = None      # rupees: monthly rent, or total price when buying
    price_max: int | None = None
    carpet_min: int | None = None     # sq ft
    carpet_max: int | None = None
    furnishing: list[str] = field(default_factory=list)   # subset of FURNISHING, empty = any
    must_have: list[str] = field(default_factory=list)    # subset of AMENITIES
    society: str = "likely"           # "strict" | "likely" | "any"
    tenant: str | None = None         # rent only: "family" | "bachelor_male" | "bachelor_female"
    posted_by: str | None = None      # "owner" | "agent" | None = both
    radius_km: float = 3.0            # how far from an area's centre still counts as that area
    max_pages: int | None = None      # per source, per area; default 2, or 1 in commute mode
    sources: list[str] = field(default_factory=lambda: list(SCRAPED))
    include_imported: bool = True     # also show pages you imported from 99acres/Housing (last 14 days)
    nearby_required: list[str] = field(default_factory=list)  # subset of NEARBY, each within 500 m
    commute: dict | None = None       # two-office commute search, see check_commute
    show_hidden: bool = False         # also show flats the household disliked, called or revealed (marked hidden)

    def __post_init__(self):
        # The body is untrusted JSON: a wrong type must be a 400 now, not a scrape failing minutes later.
        def strs(name):
            v = getattr(self, name)
            if not isinstance(v, list) or not all(isinstance(x, str) for x in v):
                raise ValueError(f"{name} must be a list of strings")

        def opt_int(name):
            v = getattr(self, name)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                raise ValueError(f"{name} must be a whole number")

        def num(name):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, (int, float)) or v != v or v in (float("inf"), float("-inf")):
                raise ValueError(f"{name} must be a number")

        if self.mode not in ("rent", "buy"):
            raise ValueError("mode must be rent or buy")
        if not isinstance(self.city, str):
            raise ValueError("city must be a string")
        for name in ("areas", "furnishing", "must_have", "sources", "nearby_required"):
            strs(name)
        self.commute = check_commute(self.commute)
        if self.max_pages is None:
            self.max_pages = 1 if self.commute else 2
        if not isinstance(self.bhk, list) or not all(isinstance(b, int) and not isinstance(b, bool) for b in self.bhk):
            raise ValueError("bhk must be a list of whole numbers")
        for name in ("price_min", "price_max", "carpet_min", "carpet_max"):
            opt_int(name)
        num("radius_km")
        num("max_pages")
        if not isinstance(self.include_imported, bool):
            raise ValueError("include_imported must be true or false")
        if not isinstance(self.show_hidden, bool):
            raise ValueError("show_hidden must be true or false")
        if self.tenant not in (None, "family", "bachelor_male", "bachelor_female"):
            raise ValueError("tenant must be family, bachelor_male or bachelor_female")
        if self.posted_by not in (None, "owner", "agent"):
            raise ValueError("posted_by must be owner or agent")
        # a repeated entry must never run a site or an area twice
        self.areas = list(dict.fromkeys(a.strip() for a in self.areas if a.strip()))[:10]
        for name in ("bhk", "furnishing", "must_have", "sources", "nearby_required"):
            setattr(self, name, list(dict.fromkeys(getattr(self, name))))
        self.max_pages = max(1, min(int(self.max_pages), 5))
        self.radius_km = max(0.5, min(float(self.radius_km), 15.0))
        if not self.city.strip():
            raise ValueError("give a city")
        if not self.areas and not self.commute:
            raise ValueError("give at least one area, or two offices")
        if self.society not in ("strict", "likely", "any"):
            raise ValueError("society must be strict, likely or any")
        bad = set(self.must_have) - set(AMENITIES)
        if bad:
            raise ValueError(f"unknown must-have: {sorted(bad)}; known: {AMENITIES}")
        bad = set(self.nearby_required) - set(NEARBY)
        if bad:
            raise ValueError(f"unknown nearby category: {sorted(bad)}; known: {NEARBY}")
        bad = set(self.furnishing) - set(FURNISHING)
        if bad:
            raise ValueError(f"unknown furnishing: {sorted(bad)}")
        bad = set(self.sources) - set(SOURCES)
        if bad:
            raise ValueError(f"unknown source: {sorted(bad)}")


@dataclass
class Listing:
    source: str
    id: str
    url: str
    mode: str
    price: int | None
    bhk: int | None
    title: str = ""
    deposit: int | None = None
    carpet_sqft: int | None = None
    builtup_sqft: int | None = None   # built-up or super built-up, whichever the site gives
    furnishing: str | None = None     # one of FURNISHING
    floor: int | None = None
    total_floors: int | None = None
    society_name: str | None = None
    project_id: str | None = None     # set only when the site links the listing to a project page
    building_type: str | None = None  # "apartment" | "builder_floor" | "independent" | "villa"
    locality: str | None = None
    lat: float | None = None
    lon: float | None = None
    amenities: list[str] = field(default_factory=list)  # canonical names known to be present
    amenities_known: bool = False     # False = the site gave no amenity data, absence means nothing
    tenants: list[str] = field(default_factory=list)    # rent: who the owner accepts
    posted_by: str | None = None      # "owner" | "agent" | "builder"
    posted_at: str | None = None      # ISO date
    image: str | None = None          # the cover: always images[0]
    images: list[str] = field(default_factory=list)  # the gallery, https only, at most MAX_IMAGES from a site
    description: str = ""
    # filled in by search.py
    area: str | None = None
    distance_km: float | None = None
    society_score: int = 0
    society_verdict: str = ""         # "society" | "likely" | "standalone"
    society_reasons: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)  # filters this listing passed only for lack of data
    also_on: list[dict] = field(default_factory=list)    # same flat on other sites (older pages read this)
    offers: list[dict] = field(default_factory=list)     # {source, url, price, posted_by, posted_on}, cheapest first
    price_low: int | None = None      # over the offers
    price_high: int | None = None
    first_seen: str | None = None     # when this tool first saw it; today = new since last search
    geo: str | None = None            # where lat/lon came from: "listing" | "society" | "area"
    approx: bool = False              # True when lat/lon is only the area's centre
    nearby: dict | None = None        # {category: {"count", "nearest": {"name", "m"} | None}}; None = unknown
    nearby_score: int | None = None   # categories with at least one hit within 500 m
    commute: dict | None = None       # {"people": [...], "gap_min", "worst_min"}
    site_ref: dict = field(default_factory=dict)  # the site's own ids a contact reveal needs; never sent to a page

    def __post_init__(self):
        # Every parser, and every row read back from app.db, passes through here: one bad field from
        # a site (or an older stored row) must never fail a whole search.
        for name in _TEXT:
            v = getattr(self, name)
            if isinstance(v, (dict, list)):
                v = None
            elif v is not None and not isinstance(v, str):
                v = str(v)
            setattr(self, name, "" if v is None and name in ("title", "description", "society_verdict") else v)
        for name in _INT:
            v = getattr(self, name)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int)):
                setattr(self, name, to_int(v))
        self.society_score = self.society_score or 0
        for name in ("lat", "lon", "distance_km"):
            try:
                v = float(getattr(self, name))
                setattr(self, name, v if math.isfinite(v) else None)
            except (TypeError, ValueError):
                setattr(self, name, None)
        # Outside India is a parse error, and near a pole it would break every distance step.
        if not in_india(self.lat, self.lon):
            self.lat = self.lon = None
        for name in ("amenities", "tenants", "society_reasons", "unverified"):
            v = getattr(self, name)
            setattr(self, name, [x for x in v if isinstance(x, str)] if isinstance(v, list) else [])
        for name in ("also_on", "offers"):
            v = getattr(self, name)
            setattr(self, name, [x for x in v if isinstance(x, dict)] if isinstance(v, list) else [])
        if self.geo not in ("listing", "society", "area"):
            self.geo = None
        self.approx = self.approx is True
        if not isinstance(self.site_ref, dict):
            self.site_ref = {}
        for name in ("nearby", "commute"):
            if not isinstance(getattr(self, name), dict):
                setattr(self, name, None)
        if isinstance(self.nearby_score, bool) or not isinstance(self.nearby_score, (int, type(None))):
            self.nearby_score = None
        self.url = https_only(self.url) or ""
        imgs = [self.image] + (self.images if isinstance(self.images, list) else [])
        self.images = list(dict.fromkeys(u for u in imgs if https_only(u)))[:MAX_IMAGES]
        self.image = self.images[0] if self.images else None

    def to_dict(self) -> dict:
        return asdict(self)


_TEXT = ("source", "id", "mode", "title", "furnishing", "society_name", "project_id", "building_type",
         "locality", "posted_by", "posted_at", "description", "area", "society_verdict", "first_seen")
_INT = ("price", "bhk", "deposit", "carpet_sqft", "builtup_sqft", "floor", "total_floors", "society_score",
        "price_low", "price_high")
MAX_IMAGES = 20


def to_int(v) -> int | None:
    try:
        return int(float(str(v).replace(",", "")))
    except (TypeError, ValueError, OverflowError):
        return None


def https_only(url) -> str | None:
    """Links and images go straight into the page: anything but an https:// URL is dropped."""
    return url if isinstance(url, str) and url.lower().startswith("https://") else None
