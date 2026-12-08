"""Each picture once: a flat's gallery (its own photos plus those of its twins on other sites) loses
repeats by exact URL, then by picture, using a 64-bit difference hash of each photo. Hashes are kept
in flat_image_hash for 90 days; the image bytes are never stored."""
from __future__ import annotations

import asyncio
import io
from urllib.parse import urlparse

import aiohttp
from PIL import Image

from core.logger import get_logger
from flats import store
from flats.models import MAX_IMAGES, Listing

log = get_logger("flats")
HOSTS = ("staticmb.com", "nobroker.in", "99acres.com", "squareyards.com", "housingcdn.com")  # the sources' own CDNs
MAX_BYTES = 2 * 1024 * 1024
MAX_PIXELS = 40_000_000  # a small file can still decode to a huge bitmap
TIMEOUT = 10
CONCURRENT = 4
MAX_DOWNLOADS = 300  # per search; past it the rest are kept by the URL check only
NEAR = 6  # Hamming distance at or under which two photos are the same picture


def dhash(img: Image.Image) -> int:
    """Grayscale, 9x8, one bit per pair of horizontal neighbours: survives resizing and recompression."""
    g = img.convert("L").resize((9, 8), Image.Resampling.LANCZOS)
    px = g.tobytes()
    h = 0
    for r in range(8):
        for c in range(8):
            h = h << 1 | (px[r * 9 + c] > px[r * 9 + c + 1])
    return h


def hash_bytes(data: bytes) -> int | None:
    try:
        img = Image.open(io.BytesIO(data))
        if img.width * img.height > MAX_PIXELS:
            return None
        img.draft("L", (64, 64))  # JPEG decodes at a fraction of its size
        return dhash(img)
    except Exception:  # not an image, truncated, unsupported: kept, unhashed
        return None


def allowed(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return url.startswith("https://") and any(host == d or host.endswith("." + d) for d in HOSTS)


async def download(session: aiohttp.ClientSession, url: str) -> bytes | None:
    """The photo's bytes, or None. No redirects: a CDN URL must not lead the hub anywhere else."""
    try:
        async with session.get(url, allow_redirects=False, timeout=aiohttp.ClientTimeout(total=TIMEOUT)) as r:
            if r.status != 200 or (r.content_length or 0) > MAX_BYTES:
                return None
            data = bytearray()
            async for chunk in r.content.iter_chunked(1 << 16):
                data += chunk
                if len(data) > MAX_BYTES:
                    return None
            return bytes(data)
    except Exception as e:
        log.info("flats: photo download failed: %s", type(e).__name__)
        return None


async def dedupe(listings: list[Listing], fetch, now: float | None = None) -> None:
    """Rewrite each listing's images (and its cover, images[0]) without repeats. fetch(url) -> bytes | None."""
    for l in listings:
        l.images = list(dict.fromkeys(l.images))
    hashes: dict[str, int | None] = {}
    todo: list[str] = []
    for u in dict.fromkeys(u for l in listings for u in l.images if allowed(u)):
        known, h = store.image_hash_get(u, now)
        if known:
            hashes[u] = h
        elif len(todo) < MAX_DOWNLOADS:
            todo.append(u)
    sem = asyncio.Semaphore(CONCURRENT)

    async def one(u):
        async with sem:
            try:
                data = await fetch(u)
            except Exception:
                data = None
        return u, await asyncio.to_thread(hash_bytes, data) if data else None

    fresh = dict(await asyncio.gather(*(one(u) for u in todo)))
    if fresh:
        store.image_hash_put(fresh, now)
    hashes |= fresh
    for l in listings:
        kept, seen = [], []
        for u in l.images:
            h = hashes.get(u)
            if h is not None and any((h ^ k).bit_count() <= NEAR for k in seen):
                continue
            kept.append(u)
            if h is not None:
                seen.append(h)
        kept = kept[:MAX_IMAGES]  # merged twins can bring several sites' galleries
        l.images, l.image = kept, kept[0] if kept else None
