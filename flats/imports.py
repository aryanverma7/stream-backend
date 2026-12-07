"""Pages the owner's own browser sent: 99acres and Housing.com (also Makaan) block automated
clients, and the hub never fetches them or works around that. A saved MagicBricks or
SquareYards page is read too. The HTML is untrusted data: it is only parsed, never run or
followed."""
from __future__ import annotations

import hashlib
import html as htmllib
import json
import re
from urllib.parse import urlparse

from flats.models import Listing
from flats.sources import acres99, magicbricks, squareyards, to_int

_LD = re.compile(r'<script[^>]*type=["\']application/ld\+json["\'][^>]*>(.*?)</script>', re.S | re.I)
_CANON = re.compile(r'<link[^>]*rel=["\']canonical["\'][^>]*href=["\']([^"\']+)', re.I)


class BadPage(ValueError):
    """A plain message for the owner: the page was read but cannot be used."""


_PLACE_TYPES = {"Apartment", "Residence", "House", "SingleFamilyResidence", "Accommodation", "Product"}


def _mode(url: str, page: str) -> str:
    m = _CANON.search(page)
    where = f"{url} {m.group(1) if m else ''}".lower()
    # whole words only: "parent", "current", "preleased" in an address must not make a buy page rent
    rent = re.search(r"(?<![a-z])(?:rent|rental|lease)(?![a-z])", where)
    buy = re.search(r"(?<![a-z])(?:sale|resale|buy)(?![a-z])", where)
    if bool(rent) == bool(buy):
        raise BadPage("say rent or buy")
    return "rent" if rent else "buy"


def _site(url: str, page: str) -> str | None:
    host = (urlparse(url).hostname or "").lower()
    for domain, name in (("99acres.com", "acres99"), ("magicbricks.com", "magicbricks"),
                         ("squareyards.com", "squareyards"), ("housing.com", "housing"), ("makaan.com", "housing")):
        if host == domain or host.endswith("." + domain):
            return name
    if acres99._MARK in page:
        return "acres99"
    if "SERVER_PRELOADED_STATE_" in page:
        return "magicbricks"
    if 'class="listing-card ' in page and "squareyards" in page.lower():
        return "squareyards"
    return None


def _types(x: dict) -> set[str]:
    t = x.get("@type")
    return set(t) if isinstance(t, list) else {t}


def _walk(node):
    """Every dict in an ld+json document: @graph, ItemList elements, offers' itemOffered..."""
    if isinstance(node, list):
        for v in node:
            yield from _walk(v)
    elif isinstance(node, dict):
        yield node
        for v in node.values():
            if isinstance(v, (dict, list)):
                yield from _walk(v)


def _num(v) -> int | None:
    if isinstance(v, dict):
        v = v.get("value")
    return to_int(re.sub(r"[^\d.]", "", str(v))) if v not in (None, "") else None


def read_ld_json(page: str, url: str, mode: str) -> list[Listing]:
    """Housing.com / Makaan. Best effort: neither site could be fetched to test against, so this
    reads generic schema.org listing data (an Apartment/Residence/House, or an Offer whose
    itemOffered is one) and keeps whatever has a price or a room count."""
    out, seen = [], set()
    for block in _LD.findall(page):
        try:
            doc = json.loads(htmllib.unescape(block.strip()))
        except ValueError:
            continue
        for x in _walk(doc):
            types = _types(x)
            if "Offer" in types and isinstance(x.get("itemOffered"), dict):
                item, offer = x["itemOffered"], x
            elif types & _PLACE_TYPES:
                item = x
                offer = x.get("offers") if isinstance(x.get("offers"), dict) else \
                    (x["offers"][0] if isinstance(x.get("offers"), list) and x["offers"] and isinstance(x["offers"][0], dict) else {})
            else:
                continue
            price, bhk = _num(offer.get("price") or offer.get("lowPrice")), _num(item.get("numberOfRooms") or item.get("numberOfBedrooms"))
            if price is None and bhk is None:
                continue
            link = str(item.get("url") or offer.get("url") or url)
            lid = link if link != url else hashlib.sha1(json.dumps(item, sort_keys=True).encode()).hexdigest()[:16]
            if lid in seen:
                continue
            seen.add(lid)
            addr = item.get("address") if isinstance(item.get("address"), dict) else {}
            geo = item.get("geo") if isinstance(item.get("geo"), dict) else {}
            try:
                lat, lon = float(geo["latitude"]), float(geo["longitude"])
            except (KeyError, TypeError, ValueError):
                lat = lon = None
            image = item.get("image")
            image = [image] if isinstance(image, str) else image if isinstance(image, list) else []
            out.append(Listing(
                source="housing", id=lid, mode=mode, url=link if link.startswith("https://") else url,
                title=str(item.get("name") or ""), price=price, bhk=bhk,
                carpet_sqft=_num(item.get("floorSize")),
                locality=addr.get("addressLocality") or addr.get("streetAddress"),
                lat=lat, lon=lon, images=[i for i in image if isinstance(i, str)],
                description=str(item.get("description") or "")[:2000],
            ))
    return out


def import_page(html: str, url: str, mode: str | None) -> tuple[str, list[Listing]]:
    site = _site(url, html)
    mode = mode or _mode(url, html)
    if mode not in ("rent", "buy"):
        raise BadPage("say rent or buy")
    if site == "acres99":
        listings = acres99.parse(acres99.extract(html), mode)
    elif site == "magicbricks":
        listings = magicbricks.parse(magicbricks.extract(html), mode)
    elif site == "squareyards":
        listings = squareyards.parse(html, mode)
    else:
        site, listings = "housing", read_ld_json(html, url, mode)
    if not listings:
        raise BadPage("No listings found on this page")
    return site, listings
