"""The two shapes everything else passes around: what you asked for, and one listing."""
from __future__ import annotations

from dataclasses import asdict, dataclass, field

# Canonical must-have names. Every source maps its own amenity codes/flags onto these.
AMENITIES = ("lift", "power_backup", "security", "gym", "pool", "clubhouse",
             "play_area", "parking", "car_parking", "pets")
FURNISHING = ("furnished", "semi", "unfurnished")
SCRAPED = ("magicbricks", "nobroker", "squareyards")   # fetched by the hub itself
IMPORTED = ("acres99", "housing")   # these block automated clients; you send their pages from your own browser
SOURCES = SCRAPED + IMPORTED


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
    max_pages: int = 2                # per source, per area
    sources: list[str] = field(default_factory=lambda: list(SCRAPED))
    include_imported: bool = True     # also show pages you imported from 99acres/Housing (last 14 days)

    def __post_init__(self):
        if self.mode not in ("rent", "buy"):
            raise ValueError("mode must be rent or buy")
        self.areas = [a.strip() for a in self.areas if a and a.strip()][:10]
        self.max_pages = max(1, min(int(self.max_pages), 5))
        self.radius_km = max(0.5, min(float(self.radius_km), 15.0))
        if not self.city or not self.city.strip():
            raise ValueError("give a city")
        if not self.areas:
            raise ValueError("give at least one area")
        if self.society not in ("strict", "likely", "any"):
            raise ValueError("society must be strict, likely or any")
        bad = set(self.must_have) - set(AMENITIES)
        if bad:
            raise ValueError(f"unknown must-have: {sorted(bad)}; known: {AMENITIES}")
        bad = set(self.furnishing) - set(FURNISHING)
        if bad:
            raise ValueError(f"unknown furnishing: {sorted(bad)}")
        bad = set(self.sources) - set(SCRAPED)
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
    image: str | None = None
    description: str = ""
    # filled in by search.py
    area: str | None = None
    distance_km: float | None = None
    society_score: int = 0
    society_verdict: str = ""         # "society" | "likely" | "standalone"
    society_reasons: list[str] = field(default_factory=list)
    unverified: list[str] = field(default_factory=list)  # filters this listing passed only for lack of data
    also_on: list[dict] = field(default_factory=list)    # same flat on other sites
    first_seen: str | None = None     # when this tool first saw it; today = new since last search

    def to_dict(self) -> dict:
        return asdict(self)
