"""Is this flat in a real society, or a standalone building?

The sites' own "society" flags are self-declared by whoever posted the listing (MagicBricks
sets `soc: "Y"` on a 3-floor roadside building), so they are ignored. The verdict is built
from evidence the poster cannot just tick: a link to the site's project page, the building's
height, society-grade amenities, the building type, what the description says, and whether
the same society name turns up in several listings. Every point is recorded as a reason, so
a wrong verdict can be traced to the evidence behind it.
"""
from __future__ import annotations

import re
from collections import defaultdict

from flats.models import Listing

SOCIETY_AMENITIES = {"pool", "gym", "clubhouse", "play_area", "security", "lift"}

NEGATIVE = re.compile(
    r"\b(stand[\s-]?alone|independent (building|house|bunglow|bungalow)|bungalow|bunglow|"
    r"row ?house|builder floor|chawl|single building|no society|without society|"
    r"individual building|owner'?s building|landlord stays)\b", re.I)
POSITIVE = re.compile(
    r"\b(gated (community|society|complex)|township|club ?house|society amenities|"
    r"(residential|housing) (complex|project)|towers?\b|wing [a-z]\b|[a-z] wing\b)", re.I)
# Names that are not a society: placeholders posters type into the "society" box.
JUNK_NAME = re.compile(r"^\s*(on request|na|n/?a|none|high end|independent|-|\.|\d+)?\s*$", re.I)

SOCIETY_AT = 4   # score >= this: "society"
LIKELY_AT = 2    # score >= this: "likely"


def norm_name(name: str | None) -> str:
    """'Belvalkar Mitrangan, Baner' and 'belvalkar mitrangan' are one society."""
    if not name or JUNK_NAME.match(name):
        return ""
    n = name.lower().split(",")[0]
    n = re.sub(r"\b(chs|co[- ]?op(erative)?|housing|society|apartments?|apts?|phase\s*\w+|ltd)\b", " ", n)
    return re.sub(r"[^a-z0-9]+", " ", n).strip()


def same_society(a: str, b: str) -> bool:
    """On normalized names. One site says 'Kolte Patil 24k Sereno', another '24K Sereno':
    the shorter name's words all inside the longer one counts, if it has 2+ words
    (one word, like 'park', is too common to mean anything)."""
    if not a or not b:
        return False
    if a == b:
        return True
    sa, sb = set(a.split()), set(b.split())
    small, big = (sa, sb) if len(sa) <= len(sb) else (sb, sa)
    return len(small) >= 2 and small <= big


def corroboration(listings: list[Listing]) -> dict[str, tuple[int, int]]:
    """normalized society name -> (listing count, distinct site count), name variants pooled."""
    seen: dict[str, set] = defaultdict(set)
    for l in listings:
        n = norm_name(l.society_name)
        if n:
            seen[n].add((l.source, l.id))
    pooled = {n: set().union(*(v for m, v in seen.items() if same_society(n, m))) for n in seen}
    return {n: (len(v), len({s for s, _ in v})) for n, v in pooled.items()}


def classify(l: Listing, corr: dict[str, tuple[int, int]] | None = None) -> None:
    """Sets society_score, society_verdict and society_reasons on the listing."""
    score, why = 0, []

    def add(points: int, reason: str):
        nonlocal score
        score += points
        why.append(f"{points:+d} {reason}")

    if l.project_id:
        add(3, f"linked to a project page on {l.source}")

    f = l.total_floors
    if f is not None:
        if f >= 10:
            add(2, f"{f}-floor building")
        elif f >= 5:
            add(1, f"{f}-floor building")
        elif f <= 3:
            add(-2, f"only {f} floors")

    if l.building_type in ("independent", "villa", "builder_floor"):
        add(-4, f"building type is {l.building_type.replace('_', ' ')}")

    if l.amenities_known:
        have = SOCIETY_AMENITIES & set(l.amenities)
        if len(have) >= 4:
            add(2, "society amenities: " + ", ".join(sorted(have)))
        elif have:
            add(1, "some amenities: " + ", ".join(sorted(have)))
        else:
            add(-1, "no society amenities listed")

    text = f"{l.title} {l.description}"
    if m := NEGATIVE.search(text):
        add(-4, f'description says "{m.group(0)}"')
    elif m := POSITIVE.search(text):
        add(1, f'description says "{m.group(0)}"')

    n = norm_name(l.society_name)
    if not n:
        add(-1, "no society name")
    elif corr and n in corr:
        count, sites = corr[n]
        if sites >= 2 or count >= 3:
            add(1, f"'{l.society_name}' appears in {count} listings on {sites} site(s)")

    l.society_score = score
    l.society_verdict = "society" if score >= SOCIETY_AT else "likely" if score >= LIKELY_AT else "standalone"
    l.society_reasons = why


def passes(l: Listing, wanted: str) -> bool:
    if wanted == "any":
        return True
    if wanted == "strict":
        return l.society_verdict == "society"
    return l.society_verdict in ("society", "likely")
