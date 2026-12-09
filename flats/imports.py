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

_HREF = re.compile(r'href=["\']([^"\']+)', re.I)
MAX_LD_BLOCKS = 50


def _tags(page: str, name: str, close: str | None = None):
    """(tag, body) for each <name ...> in page, scanned once with find (no regex backtracking on a 15 MB page).
    body runs to `close` when given. Stops at the first tag or close that never ends."""
    low = page.encode("utf-8", "surrogatepass").lower()  # bytes.lower is ASCII-only, so offsets stay put
    raw = page.encode("utf-8", "surrogatepass")
    i, opener, end_tag = 0, b"<" + name.encode(), close.encode() if close else None
    while (s := low.find(opener, i)) >= 0:
        e = low.find(b">", s)
        if e < 0:
            return
        tag = raw[s:e + 1].decode("utf-8", "replace")
        if end_tag is None:
            yield tag, ""
            i = e + 1
            continue
        c = low.find(end_tag, e + 1)
        if c < 0:
            return
        yield tag, raw[e + 1:c].decode("utf-8", "replace")
        i = c + len(end_tag)


def _ld_blocks(page: str) -> list[str]:
    out = []
    for tag, body in _tags(page, "script", "</script"):
        if re.search(r'type=["\']application/ld\+json["\']', tag, re.I):
            out.append(body)
            if len(out) >= MAX_LD_BLOCKS:
                break
    return out


def _canonical(page: str) -> str:
    for tag, _ in _tags(page, "link"):
        if re.search(r'rel=["\']canonical["\']', tag, re.I) and (m := _HREF.search(tag)):
            return m.group(1)
    return ""


class BadPage(ValueError):
    """A plain message for the owner: the page was read but cannot be used."""


_PLACE_TYPES = {"Apartment", "ApartmentComplex", "Residence", "House", "SingleFamilyResidence", "Accommodation", "Product"}
_PROJECT_ID = re.compile(r"housing\.com/.*?/page/(\d+)-")  # a Housing project page: /in/buy/projects/page/<id>-<name>


def _list(v) -> list:
    return v if isinstance(v, list) else [v] if v is not None else []


def _mode(url: str, page: str) -> str:
    where = f"{url} {_canonical(page)}".lower()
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
    itemOffered is one) and keeps whatever has a price or a room count. A Housing search page is a list of
    blocks, an ItemList (links only) then one ["ApartmentComplex","Product"] per project with an AggregateOffer:
    one Listing per project, id from its /page/<id>- url, price the low end, no BHK or area (the page has none)."""
    out, seen = [], set()
    for block in _ld_blocks(page):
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
            # an AggregateOffer (a project's price range) has lowPrice/highPrice; its "price" is not the low end
            price = _num(offer.get("lowPrice") or offer.get("price"))
            high = _num(offer.get("highPrice"))
            bhk = _num(item.get("numberOfRooms") or item.get("numberOfBedrooms"))
            if price is None and bhk is None:
                continue
            link = str(item.get("url") or offer.get("url") or url)
            page_id = _PROJECT_ID.search(link)
            lid = page_id.group(1) if page_id else link if link != url else \
                hashlib.sha1(json.dumps(item, sort_keys=True).encode()).hexdigest()[:16]
            if lid in seen:
                continue
            seen.add(lid)
            addr = item.get("address") if isinstance(item.get("address"), dict) else {}
            geo = item.get("geo") if isinstance(item.get("geo"), dict) else {}
            # Housing's project pages give the address as text only (no lat/lon): its first part is the locality
            # search.locate geocodes the project by
            text_addr = next((a for a in (item.get("address"), geo.get("address")) if isinstance(a, str) and a.strip()), "")
            project = "ApartmentComplex" in types
            builder = ", ".join(n for b in _list(item.get("brand")) if isinstance(b, dict) and (n := str(b.get("name") or "").strip()))
            sellers = ", ".join(n for s in _list(offer.get("seller")) if isinstance(s, dict) and (n := str(s.get("name") or "").strip()))
            notes = [str(item.get("description") or "")[:2000],
                     f"Prices up to ₹{high:,}." if high and price and high > price else "",
                     f"By {builder}." if builder else "",
                     f"Possession {p}." if (p := str(item.get("releaseDate") or "").strip()) else "",
                     f"Sellers: {sellers}." if sellers else ""]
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
                locality=addr.get("addressLocality") or addr.get("streetAddress") or text_addr.split(",")[0].strip() or None,
                society_name=(str(item.get("name") or "").strip() or None) if project else None,
                project_id=lid if project else None, posted_by="builder" if project else None,
                lat=lat, lon=lon, images=[i for i in image if isinstance(i, str)],
                description=" ".join(n for n in notes if n),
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
