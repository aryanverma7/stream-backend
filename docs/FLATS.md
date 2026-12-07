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

## Nearby essentials

Every flat lists what is within 500 m of it (straight line): gym, ATM or bank, salon, grocery,
school, hospital or clinic, pharmacy, park, metro, bus stop, restaurant or cafe, petrol pump,
with how many and the nearest one. The number beside it is how many of those 12 kinds are close.
"Must be nearby" drops flats missing any kind you tick. The places come from OpenStreetMap, so a
small shop nobody mapped is missing; a newly asked part of the city takes a few extra seconds,
after which it is remembered for 30 days. If OpenStreetMap does not answer, the result says so
and the flats are shown without this.

A flat's map position comes from the site, or else from looking up its society's name, or else
it is the area's centre; the last is marked **approximate**, and its nearby list and commute are
only a guide.

## Two-office commute

Instead of areas, give the two offices (a name and an address each). The hub finds the
localities between them, searches those (and any areas you gave), and keeps flats where both
of you have a short commute of about the same length. Defaults: at most 60 minutes each, at
most 10 minutes apart, by car (or motorcycle).

Each person's time is the average of the drive in (leaving 09:00 and 10:00) and the drive back
(leaving 16:30 and 17:30) on the coming Wednesday, with typical traffic for those hours from
TomTom, Google, or both. With both keys set, each person shows both providers' times side by
side, and the longer one is the one used for the limits and the sort (the cautious side). If one
provider has no answer, the other's time is used.
Flats are sorted by the longer of the two commutes. A commute search takes a few minutes.

**Setup** (at least one key; without any, a commute search says "Add a TomTom or Google Routes
key in Settings"):
- TomTom: sign up free at https://developer.tomtom.com/, create an app, and paste its key into
  Settings > Flat finder > TomTom API key. The free key allows 2,500 route requests a day.
- Google: in the Google Cloud console (https://console.cloud.google.com/), create a project,
  enable the Routes API, turn on billing (needed even inside the monthly free allowance), create
  an API key restricted to the Routes API, and paste it into Settings > Flat finder > Google
  Routes API key.

One flat costs 8 requests per provider; flats in one society share them, and every answer is
remembered for 30 days. One search makes at most 1,200, both providers together (Settings >
Flat finder > Route requests per search); past that, or if a provider says the day's limit is
used up, the remaining flats are left out and the result says how many.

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
**Nearby** (`flats/nearby.py`): Overpass, one POST per <=13x13 block of 0.01 deg cells (at most 6 per search, 2 s
apart), cached per cell for 30 days in `flat_pois`; Overpass failing sets `errors["nearby"]` and `nearby: null`.
`Listing.geo` is `listing`/`society`/`area` (`search.locate`, after `store.save`, so a stand-in position is never
stored; society lookups capped at 40 per search and must fall within `radius_km` of the area). **Commute**
(`flats/commute.py`): `Query.commute` (two offices); localities from Overpass `place=suburb|neighbourhood|quarter`
inside the ellipse d1 + d2 <= d + 8 km, 12 most balanced (`flat_places`, 30 days). One `Router` per configured
provider: TomTom (`GET calculateRoute`, `departAt`, 4/s) and Google Routes (`POST
routes.googleapis.com/directions/v2:computeRoutes`, `X-Goog-Api-Key` + `X-Goog-FieldMask: routes.duration`,
`TRAFFIC_AWARE_OPTIMAL`, RFC3339 `departureTime`, `DRIVE`/`TWO_WHEELER`, 10/s), next Wednesday (IST), 4 calls per
person per flat per provider, cached in `flat_routes` by provider + origin/destination rounded to 0.002 deg + slot +
travel mode; straight-line prefilter, at most 4 concurrent per provider, one shared per-search cap
`flats_route_budget`; a 429 gets one retry after 2 s, a second 429 or a 401/403 stops that provider. Each person in
`commute.people` has `by_provider {tomtom, google}` (null when that provider had no answer or no key) and top-level
minutes from the longer provider. Config: `tomtom_api_key`, `google_routes_api_key` (never logged: TomTom's is in
the URL, Google's in a header, so failures log only the error type and the URL without its query), section
"Flat finder".
