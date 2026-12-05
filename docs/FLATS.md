# Flat finder

A personal flat search (rent or buy) on the hub. It gathers listings from Indian property sites,
filters them, and tells a real **society** apart from a **standalone building**. Only you (the
admin login) can use it; the editor account cannot.

## Searching

Open the Flats page on the site, pick rent or buy, the city and up to 10 areas, then the filters
(BHK, price, carpet area, furnishing, must-have amenities, tenant type, owner or agent) and
**Search**. A search takes a minute or more: the hub waits several seconds between pages so the
sites do not block it. Progress shows while it runs; only one search runs at a time.

- **Searched by the hub:** MagicBricks, NoBroker, SquareYards.
- **Imported by you:** 99acres and Housing.com (Makaan too). These sites block automated
  visitors, and the hub does not try to get around that. See "Importing" below.
- A page fetched in the last 6 hours is reused, so changing a filter and searching again is
  fast and costs the sites nothing.
- If MagicBricks shows its "We'll be back soon!" page, the hub waits once (75 s) and tries
  again; if it is still blocked, MagicBricks is skipped for that search and the result says
  so. Try again later; the other sites still give results.
- A listing is kept only if it sits within the chosen distance of an area (default 3 km), or,
  where the site gives no map position (SquareYards), if its locality names the area.
- Missing data never hides a listing: a flat that might fit is shown with a note saying which
  filters could not be checked (for example "furnishing", or carpet area estimated from built-up).
- The same flat posted on several sites is shown once, with the other sites listed under it.

## Importing 99acres and Housing.com

1. Open the search on 99acres or Housing.com in your own browser, with the filters you want.
2. Send the page to the hub from the Flats page's import box (the page's address and its HTML).
   Say rent or buy if the address does not make it obvious.
3. The hub reads the listings out of the page and keeps them for 14 days. Every search in the
   same mode (rent or buy) includes them, unless you switch imported listings off.

A saved MagicBricks or SquareYards page can be imported the same way. Housing.com reading is
best effort: the hub reads the standard listing data in the page, and if a Housing page shows
"No listings found", that page does not carry it.

## What the society verdict means

The sites' own "society" tick boxes are filled in by whoever posted the listing and are ignored.
Each listing gets a score from evidence instead, and every point is listed under the flat:

- linked to the site's project page: +3
- building height: 10+ floors +2, 5-9 floors +1, 3 floors or fewer -2
- building type is an independent house, villa or builder floor: -4
- society amenities (pool, gym, clubhouse, play area, security, lift): 4 or more +2, some +1,
  none listed -1
- the description says "standalone", "builder floor", "independent building"...: -4;
  "gated community", "township", "towers"...: +1
- no society name: -1; the same society name on several listings or sites: +1

**Society** is a score of 4 or more, **likely** 2 or 3, **standalone** below that. The Society
filter shows "strict" = society only, "likely" = society or likely, "any" = everything.

## For developers (copy of the CLAUDE.md "Flat finder" section)

`flats/` (admin only, routes `/api/flats/*` from `flats/flats_api.py`, page `/flats` redirects to login without a
session and gets `FLATS_CSP` = `PAGE_CSP` plus `img-src https:`). Scraped by the hub with plain aiohttp (`Http` in
`flats/sources/__init__.py`, every page through `cached_page()`, 6 h cache in `flat_pages`): magicbricks (6-10 s
between pages; its block page gets one `BLOCK_RETRY_SECONDS` wait, then `Blocked` stops that source for the run),
nobroker, squareyards. **Imported, never fetched**: 99acres and Housing/Makaan block automated clients; never add a
headless browser, TLS impersonation or any other way around a block. The owner posts the page to
`/api/flats/import` (`flats/imports.py` detects the site by host, then page markers; Housing via generic ld+json,
untested against a real page); rows get `imported=1` and join searches of that mode for 14 days. Searches are
in-memory jobs (`POST /api/flats/search` 202, poll `GET .../{id}`, 409 while one runs). Tables `flat_listings`,
`flat_geocode`, `flat_pages` in `app.db` (`flats/store.py`). Geocoding is Nominatim, 1 request/s, cached forever.
Society scoring lives in `flats/society.py`; the sites' own society flags are ignored.
