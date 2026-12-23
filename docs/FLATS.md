# Flat finder

A personal flat search (rent or buy) on the hub. It gathers listings from Indian property sites,
filters them, and tells a real **society** apart from a **standalone building**.

## Who can use it

By default only you (the admin login) can. Turn on Settings > Flat finder > **Open to any GitHub
account** to let anyone sign in with GitHub and use the flat finder, and only that: the dashboard,
Settings and the editor pages stay closed to them (the editor account also gets the flat finder
while this is on). The Flats page then opens for everyone and shows "Sign in with GitHub" to a
visitor; searching and importing still need a sign-in. Turning it off again signs those people out.

- Each person may start **Searches per hour per person** searches an hour (default 6); you are not
  limited.
- Two searches can run at once: one of yours, and one shared by everyone else (so they never
  hold up yours). While the shared one runs, another person's search is refused until it ends.
- Searching by commute time spends your paid route keys, so others get **Route requests per day
  for others** a day between them (default 0: only you can search by commute).
- A search's results are seen only by the person who started it.
- An imported page belongs to whoever imported it: their searches include it, nobody else's do.
  Each person may import 20 pages an hour (you are not limited) and keeps their newest 2000
  imported listings.
- The "new" mark (first seen) follows your searches only. Someone else's search shows the dates
  your searches recorded but never changes them, and their imported listings never get one.

## Searching

Open the Flats page on the site, pick rent or buy, the city and up to 10 areas, then the filters
(BHK, price, carpet area, furnishing, must-have amenities, tenant type, owner or agent) and
**Search**. A search takes a minute or more: the hub waits several seconds between pages so the
sites do not block it. Progress shows while it runs; see "Who can use it" for how many run at once.

- **Searched by the hub:** MagicBricks, NoBroker, SquareYards.
- **Headless browser (optional):** Settings > Flat finder > Browser fetcher (Camoufox or Nodriver,
  installed once with `sh scripts/install_browser.sh` in the Stream folder, optionally through proxies) is used only by sources that opt in with
  `BROWSER = True`: 99acres and Housing.com, which block plain automated visitors. Tick them as sources;
  without the browser each says "needs flats_browser" in the result and the other sites still search,
  and you can still **import** their pages (see "Importing" below). Two options: **Camoufox**
  (`sh scripts/install_browser.sh`, downloads its own browser) needs macOS 13.5 or newer, so it cannot run on
  the 2012 Mac Mini (Catalina); **nodriver** (`sh scripts/install_browser.sh nodriver`) drives an installed
  Google Chrome (on Catalina the newest is Chrome 128, install that first) and does run there. Either script
  opens a blank page and says OK or why not; then set Browser fetcher to match. Makaan has no source. A source on the
  browser is paced (4-9 s between pages) and, if a site still refuses, paused with the same 30 min to 24 h
  wait as any other. The browser speaks en-IN in Asia/Kolkata, but that does not move its IP: the exit
  country is set in the proxy string by your provider, usually in the user name (for example
  `http://user-country-in-session-ab12:pass@gate.example:8000`, or `customer-USER-cc-in-sessid-x_1:pw@host:port`;
  no `http://` means http). Percent-encode `@ : / # ?` in the user name or password (`p@ss` is `p%40ss`).
  The proxy's user name and password are never logged or shown in an error, only its host:port.
  Only the streamer can tick 99acres and Housing: they run the browser through the streamer's paid proxies.
  Nodriver opens a **visible Chrome window** by default (Settings > Flat finder > Hide the browser window, off),
  because both sites refuse headless Chrome (Housing answers 406, 99acres 403). A window needs the Mac Mini
  logged in to its desktop (automatic login does this after a power cut); leave the window alone while it works.
  Keep the Mac's screen on and unlocked too: with it locked or off Chrome draws nothing. Looking up a
  new area then reports the locked screen and stops that site for the rest of the search. Areas whose link the hub
  already knows are not checked for this.
  Housing gives one result per project (a new-launch building) with its lowest price and the price range,
  builder and possession date in the description; it does not say which BHKs or sizes a project has, so a BHK or
  area filter cannot narrow Housing results. The hub never opens each project's own page to find out.
- A page fetched in the last 6 hours (Settings > Flat finder > Keep fetched pages) is reused, so changing a filter and searching again is
  fast and costs the sites nothing.
- If MagicBricks shows its "We'll be back soon!" page, the hub waits once (75 s) and tries
  again; if it is still blocked, MagicBricks is skipped for that search and the result says
  so. Try again later; the other sites still give results.
- A listing is kept only if it sits within the chosen distance of an area (default 3 km), or,
  where the site gives no map position (SquareYards), if its locality names the area.
- Missing data never hides a listing: a flat that might fit is shown with a note saying which
  filters could not be checked (for example "furnishing", or carpet area estimated from built-up).
- The same flat posted on several sites is shown once, with its price on every site, cheapest
  first, and who posted each (owner or agent): "₹X on NoBroker · ₹Y on MagicBricks".
- Every photo each site gives is shown, the same flat's photos from all its sites together, and
  each picture only once: a photo that is the same picture as one already shown (even resized or
  recompressed) is left out.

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
localities with the most balanced real drive times to both offices (it tries points every 3 km,
then every 1 km around the best ones, and asks Google which locality each point is in),
searches those (and any areas you gave), and keeps flats where both
of you have a short commute of about the same length. Defaults: at most 60 minutes each, at
most 10 minutes apart, by car (or motorcycle).

Each person's time is the average of the drive in (leaving 09:30) and the drive back
(leaving 16:30) on the coming Wednesday, with typical traffic for those hours from
Google.
Flats are sorted by the longer of the two commutes. A commute search takes a few minutes.

**Setup**: one key, Google Routes (`google_routes_api_key`). Without it, a commute search says
"Add a Google Routes key in Settings". In the Google Cloud console
(https://console.cloud.google.com/), create a project, enable the Routes API, turn on billing
(needed even inside the monthly free allowance), also enable the Geocoding API (it names the
places between the two offices; without it the search says "enable the Geocoding API"), create
an API key restricted to the Routes API and the Geocoding API, and paste it into
Settings > Flat finder > Google Routes API key.

One flat costs 8 requests; flats in one society share them, and every answer is
remembered for 7 days (traffic changes). Finding the localities costs more route requests
(no per-search limit: the daily route limit and the monthly spend limit apply) and at most 40
locality lookups (their own daily limit, Locality lookups per day, default 150). One search makes at most 1,200 (Settings >
Flat finder > Route requests per search); past that, or if Google says the day's limit is
used up, the remaining flats are left out and the result says how many.

## Importing 99acres and Housing.com (the fallback)

Use this for 99acres and Housing.com when the browser fetcher is off, or when a site has paused itself.

1. Open the search on 99acres or Housing.com in your own browser, with the filters you want.
2. Send the page to the hub from the Flats page's import box (the page's address and its HTML).
   Say rent or buy if the address does not make it obvious.
3. The hub reads the listings out of the page and keeps them for 14 days. Every one of your own
   searches in the same mode (rent or buy) includes them, unless you switch imported listings off.

A saved MagicBricks or SquareYards page can be imported the same way. Housing.com reading is
best effort: the hub reads the standard listing data in the page, and if a Housing page shows
"No listings found", that page does not carry it.

If the browser fetcher finds nothing on 99acres or Housing.com for an area you know has flats, the
hub's guessed address for that area is probably wrong. Open the area's search on the site in your
own browser, copy the address bar, and add it in Settings > Flat finder > Area links, like
`{"bangalore|horamavu-agara": {"acres99": "https://www.99acres.com/...", "housing": "https://housing.com/..."}}`.
A link is used only for its own kind of search: a rent link is skipped on a buy search (and the
reverse), and the hub's guess is used there instead.
Housing.com rent pages are read from the page's own listing data, checked against one real page
(Horamavu, 2026-12-09): each card gives its rent, BHK, size, map position, photo and the agent's name.
Showing the owner's or agent's phone number for Housing is not built yet.

## Households, site sign-ins and owner contacts

A **household** is one flat hunt shared by a few people (you and a roommate, say): up to
**People per household** (default 4, at most 6, owner included). Anyone signed in can create
one and becomes its owner; the owner invites people by GitHub username (an invite holds a place
until it is accepted, declined or cancelled), and removes them (anyone may also leave). The
invited person sees the invite on the Flats page and joins only by accepting it; their own likes
and views join the household then, not before. **Members can use each other's
site sign-ins**, so one person's membership may serve the whole household, and the contacts anyone reveals are
shared. A person is in at most one household.

**Connecting a site** (each person connects their own account; one connected member is enough, Flats page > Household > Sites): type the phone number of
your NoBroker or MagicBricks account, once. The site sends you a code by SMS; type it into the page.
The hub remembers the number (pages only ever show its last 4 digits) and no password. When the site
has ended your session and nobody else's works, revealing a contact sends a new code to that number by itself: type
the code and the same contact opens. **Disconnect** deletes the session and the number; only you can disconnect
yours. Other members see that you are connected, never your number, session or plan. Leaving a household, being
removed or deleting it ends the sharing both ways at once and keeps your own sign-ins. MagicBricks first shows a picture with characters (a captcha): the hub shows you the picture and
you type what it says. The hub never reads, solves or skips a captcha or a code for you, and
never fakes the browser checks these sites run. 99acres and Housing.com have no sign-in
connector.

**The risk.** This is you using the sites from a server instead of your browser. They may notice
and suspend or ban the account. If a site refuses the hub, it is paused (30 minutes, then an
hour, doubling up to a day; a success resets it) and nothing retries on its own. After the wait
the next reveal or sign-in tries once more; **Try again now** ends the wait at once.

**Revealing a contact**: a listing's "Show owner's number" spends one unlock: on your plan if
you have one, else on another member's, else on a sign-in without a plan (yours first). When one is out of contacts,
signed out or paused, the next is tried. The hub never texts a code to another member; it says whom to ask to sign
in again. The
household's contact book keeps it, so nobody in the household ever spends a second unlock on the
same flat. One reveal runs at a time per household; each person may reveal 10 an hour (you are
not limited). Someone in no household is told to join or create one first.

**Adding a number yourself.** The hub can fetch numbers from NoBroker and MagicBricks only. 99acres
and Housing.com refuse the hub, and SquareYards has no connector, so there you open the listing in
your own browser, read the number on the site and save it here (with a name, and owner, agent or
builder, if you know them). The household's contact book keeps it like a revealed one, marked as
added by hand, and new searches then leave the flat out. You can correct a number you typed
yourself; nobody can type over one that was revealed or that somebody else added. Adding can be
undone for 10 seconds.

**Who answered?** After a call, the page asks whether the owner or a broker picked up. Votes
from every household add up per number (no names kept; a number is stored as a hash in votes).
A number seen on listings in three or more different societies or areas is marked **likely a
broker**; a site that said "owner" while the votes say broker is flagged too. Only the
household that revealed or added a number sees the number itself. Numbers typed in by hand are no
proof for others: they count towards "likely a broker" only in the household that typed them, and
votes from a household that only typed the number in count only there. Revealed numbers, and votes
on them, count for everyone.

**Lists.** Like, dislike, "we called this owner" and "viewed" are shared within the household,
and every listing shows the household's likes, dislikes and who viewed it. New searches leave
out flats the household dislikes more than likes, and flats already called or revealed (the
same flat on another site counts too); tick **Show hidden** to bring them back, marked. The
Liked (more likes than dislikes) / Disliked (more dislikes than likes) / Viewed / Called lists show
those flats; a tie is in neither, but your own like or dislike always shows in your list. Without a household your marks are
just yours. Every mark can be undone for 10 seconds.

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

## For developers (the source of the CLAUDE.md "Flat finder" section: edit here, then mirror it there)

`flats/` (routes `/api/flats/*` from `flats/flats_api.py`, page `/flats` gets `FLATS_CSP` = `PAGE_CSP` plus `img-src
https:`). **Access** (`core/auth.py`): admin always. Config `flats_open_login` (bool, default false) adds a third role
`flats`, given by `role_for_username` to any other non-empty GitHub login while it is on (re-derived per request, so
switching it off ends those sessions; the `sessions` CHECK was widened by a one-time table copy, meta
`sessions_reviewer_role`, which also covers the later `reviewer` role of docs/REELS.md). `allowed_paths(role)`: admin None (everything), editor `EDITOR_PATHS` (+ `FLATS_PATHS` while
open), flats `FLATS_PATHS` (`/flats`, `/api/flats`, `/auth/logout`); outside them APIs get 403 JSON and pages a 302 to
`home_path(role)`, and the callback clamps `next` the same way. While open, `FLATS_OPEN_PATHS` (`/flats`,
`/api/flats/options`) need no session; with it off `/flats` still redirects to login. `GET /api/flats/me` ->
`{username, role}`. Per-user limit `flats_searches_per_hour` (default 6, admin exempt, in memory, 429 with
`retry_after`); the 409 is per slot (the admin's slot and one slot shared by everyone else). Jobs carry their user
(lowercased) and another user's job id is a 404. Each import is that user's own copy in `flat_imports (username,
source, id, mode, data, imported_at)`; `search.run(q, progress, user)` includes only that user's imports of that mode
from the last 14 days.
**Photos**: every parser fills `Listing.images` (https, max 20, `image` = `images[0]`): MagicBricks `allImgPath`,
NoBroker `photos[].imagesMap.medium`, 99acres `PROPERTY_IMAGES`, SquareYards every `img.squareyards.com` URL in the
card (one per picture), Housing ld+json `image` string or list. `merge_duplicates` unions twins' images (kept copy's
first). `flats/photos.py` runs last on the result only: exact-URL dedupe, then a 64-bit `dhash` (Pillow, gray 9x8)
of photos on the sources' CDNs (`HOSTS`), 2 MB / 10 s / 4 at a time / no redirects / 300 downloads per search; a
photo within Hamming 6 of a kept one is dropped. Hashes in `flat_image_hash` (hex, kept 90 days; a failed download is NULL
for a day and the photo kept); image bytes never stored. **Offers**: `Listing.offers` `[{source, url, price,
posted_by, posted_on}]` for the kept copy and every twin, `search.sort_offers` (cheapest first, unknown last), and
`price_low`/`price_high`; `also_on` stays for older pages. Scraped by the hub with plain aiohttp (`Http` in
`flats/sources/__init__.py`, every page through `cached_page()`, cache in `flat_pages` for `flats_page_ttl_hours`, default 6): magicbricks (6-10 s
between pages; its block page gets one `BLOCK_RETRY_SECONDS` wait, then `Blocked` stops that source for the run),
nobroker, squareyards. **Two fetchers (decision 2026-12-08, replaces the old "never a headless browser" rule)**: a source's
`fetch()` takes either the aiohttp `Http` or `flats/browser.py`'s `BrowserFetcher` (config `flats_browser`: `off` (default),
`camoufox` or `nodriver`; both are optional installs, never in `requirements.txt`, and the 2012 Mac Mini may not run one).
Either way every page goes through `cached_page()` (the `flat_pages` check comes *before* any browser is launched),
every source is paced with its own jittered delay, and a 403/406/429, a challenge page or an empty/unreadable page raises
`Blocked`, which `search.run` turns into `blocks.refused("source:<name>")` (30 min doubling to 24 h; a `BROWSER` source
6 h doubling to 48 h, `blocks.BROWSER_FIRST`/`BROWSER_MAX`) and skips that source. **Browser pacing (task 122)**: 99acres
and Housing wait 10-15 s (`DELAY`) before every real page, plus `browser.AREA_GAP` (10-15 s) before the first real load
of each area after the first (`search.run` calls `BrowserFetcher.new_area`); `flats_browser_pages_per_hour` (default 40,
0 = those sources off) caps real page loads and area-URL lookups per source over every user and search
(`browser.take_page`, table `flat_browser_loads`, rolling hour, checked before the wait; cache hits never count). Spent
raises `PageLimit`: that source stops for the search with `errors[name]` "Hourly page limit for <site> reached; try again
later (pages already fetched are still used)", no alert, no backoff.
The hub never solves a captcha. Proxies (`flats_proxies`, a list or one rotating endpoint; `flats_proxy_mode` `sticky` per
search or `retry` = a new one only after a block; the browser runs en-IN / Asia/Kolkata (camoufox `locale`,
`new_page(locale, timezone_id)`; nodriver `--lang` and a CDP timezone override), but geoip and the locale never move
the IP: the exit country is chosen in the proxy string by the provider (e.g. `user-country-in-session-ab12`); one
launch keeps one user agent (camoufox's fingerprint; nodriver keeps Chrome's own, never a forced one; a caller's
User-Agent header is dropped), a retry rotation is a fresh launch; credentials must be percent-encoded and are
decoded once for the backend (`_split`: server without credentials, username, password; no scheme = `http://`;
provider user names with `- _ .` and digits pass through), a proxy that does not parse cleanly is skipped with a
warning naming only its position; `browser.redact` strips the full URL, the userinfo and the user name and password
(raw and decoded; under 3 characters only their `user:pass@` form) from every error the fetcher raises, so logs and
`errors[]` never carry them, only `host:port`) belong to the browser fetcher. A source opts in with `BROWSER = True` (`search.fetcher_for`): `acres99`
and `housing` (Query.sources may name them, the admin only: anyone else gets a 400 from `POST /api/flats/search`;
the default stays the three plain ones). An empty parse is never cached, from either fetcher (a missed XHR, a soft
block or a wrong URL must not hide the page for the TTL; an empty row left by an older build is read as a miss), and
`cached_page` logs it at info: the URL path (no query), the HTML length and whether `browser._wall` matched, once per
source and area (the fetch loops stop at the first empty page), so the log tells a block from a wrong URL.
**Owner area URLs** (`flats_area_urls`, Settings > Flat finder, JSON): `{"<city>|<area>": {"acres99": url, "housing":
url}}`, matched by `sources.slug` (city `bangalore` and `bengaluru` are one). The guessed URLs are wrong for some
areas (99acres needs `city=`/`locality=` ids, e.g. Horamavu Agara is
`/search/property/rent/horamavu-agara-bangalore?city=22&locality=11330&preference=R&res_com=R`; Housing's rent pages
are `/rent/flats-for-rent-in-<area>-<place>-bengaluru-<id>`), so `sources.area_url` is used instead of the guess when
an entry exists: the hub's own query keys (`page` > 1; for 99acres also `preference`, `res_com`, `bedroom_num`,
`budget_min`, `budget_max`) are added only where the link lacks them, the link's own values win. A link whose kind disagrees with `q.mode` (`sources.link_mode`: 99acres `preference=R|S` first, else a `rent`/`buy`
path segment; a link saying neither is used) is skipped and the guess used, so a buy search never gets rent pages. Only `https` with
netloc exactly `www.99acres.com` / `housing.com` (no user, password or port) is accepted, at save
(`sources.check_area_urls`) and again at use (an entry failing it falls back to the guess). The browser itself may
still follow a site's own redirect.
**No entry needed (task 094 stage 2)**: for an area with no entry, `sources.ensure_area_url` (called first in the 99acres and Housing `fetch`) asks `BrowserFetcher.resolve` (nodriver only; `flats/resolve.py`): a new tab on the site's home page, the Rent/Buy tab, the search box (`pick_input`: a visible text input naming a locality/project/landmark/society/builder, else one hinting at search/city/area, never 99acres' property-code box; a hint-only pick is clicked once and looked at again), the area typed slowly, the first suggestion naming the area clicked (task 100: as whole words, else loosely, `resolve.loose_same`: spaces/hyphens/punctuation ignored, one contains the other or an 80% shared prefix, both >= 6 characters, the shorter at least 80% of the longer, same numbers, so "Jayantinagara" finds "Jayanti Nagar" but Sector 1 never Sector 10 and "btm-layout" never HSR Layout; a loose hit counts only where the city shows, so "Jayanti Nagar, Chennai" is passed over and the next query runs; with no such suggestion the same page retries a prefix of the area (`PREFIX_MIN` 5, e.g. "Jayan"), then the place's other names (`sources.area_names`: one Nominatim lookup with addressdetails, suburb, neighbourhood, quarter, residential, any "layout" part (never the road: a road runs through other localities); 1 request/s shared with `search.geocode` (`sources.nominatim_wait`); cached 30 days in `flat_places` as `names|<city>|<area>`, a failure is none and uncached, a malformed answer none; asked only by a fetcher that `can_resolve`), at most `QUERIES_MAX` 4 queries in all), then the URL the site moves to (Enter or the search button when the click only filled the box). The URL must pass `area_url_ok`, agree with the mode (`link_mode`) and name the area or one of those other names (`resolve.url_names`: the slug, else loosely), while the cache key stays the typed area, and the city (or its other spelling, `resolve.CITY_NAMES`) must show in the clicked suggestion or the URL (a same-named locality elsewhere is refused), and is kept 30 days in `flat_area_urls` (key `source|mode|city|area`, a `store.CACHE_TABLES` table); `area_url` reads the owner's table first, then that cache. A failed lookup only logs and is not retried for an hour (in memory), and the hub's guess is used; a `Blocked` goes up like any page; camoufox cannot do it and falls back to the guess. `scripts/resolve_probe.py` shares the helpers (`flats/resolve.py`). Given plain `Http` they raise
`BrowserUnavailable`, which `search.run` records as `errors[name]` without a backoff, and the search goes on.
Housing (`flats/sources/housing.py`, buy guess `/in/buy/{city}/{area}-gid/?page=N`, no BHK/price in the URL; **rent has
no guess** (task 148: `/in/rent/...-gid/` is a 404): only a found or owner link of the form `/rent/flats-for-rent-in-...`
(`sources.mode_url_ok`, also refusing older cached finds), else `NoAreaPage` and the area is skipped; the lookup must click
the Rent tab (nodriver, else the element's own JS `click()`) or it fails) reads the
page's `bulkPropertyDetails` XHR: the fetcher records JSON answers whose URL contains an `XHR_KEYS` entry (camoufox
`page.on("response")`, nodriver CDP best effort) and appends them as `<script type="application/json" id="hub-xhr">`
(failed, empty, non-JSON or "Checksum Missing" answers dropped, never raised); a project is one Listing per BHK of
`meta.paymentPlanBreakup` (`<listingId>-<bhk>`, BHK the leading number of its name, the first at `price`, the others
estimated at the "Avg. Price" per sq ft x area and said so, else no price), `coords`, `details.images` (no video entries, no youtube), builder, possession and RERA in
the description; no XHR falls back to `imports.read_ld_json`, which is what a real visit gave (2026-12-09, a Chrome
window, K R Puram: no `bulkPropertyDetails` at all). That page's ld+json is one script holding a **list**: an
`ItemList` (`numberOfItems` 1132, links only, the first 30 on the page) then one block per project with `@type`
`["ApartmentComplex","Product"]` (a list; a string is read too), `url` `/page/<id>-...`, `name`, `description`,
`releaseDate`, `image`, `geo.address`/`address` as text (no lat/lon), `offers` AggregateOffer `{lowPrice, highPrice,
price, seller[{name}]}`, `brand[{name}]`. Each becomes one Listing: id the `<id>` from the url, `price` = `lowPrice`
(a higher `highPrice` goes in the description), `society_name`/`project_id` set, `posted_by` builder, `locality` the
address's first comma part (so `search.locate` geocodes the project), builder/possession/sellers in the description,
**no BHK and no area** (not on the page; each project's own page is never fetched for them), no `site_ref`. Paging
is the same `?page=N` loop up to `max_pages`, stopping at the first empty page, which is never cached. **Rent pages** (`/rent/flats-for-rent-in-...`, verified
from one real visible-window page, Horamavu, 2026-12-09, no XHR) are read by `housing._rent_ld` first: the ld+json
list is an `ItemList` (links only) then one block per card (30 per page), `@type` `["Product","Apartment"]` (list or
string), `url` `/rent/<id>-<sqft>-sqft-<n>-bhk-apartment-on-rent-in-<locality>-bengaluru`, `name`, `address` text,
`photo`/`image`, `geo.latitude`/`longitude` as strings, `offers` `{price, seller[{@type, name, url}]}`. One Listing per
block whose url matches: id/sqft/BHK from the url, rent `offers.price`, coords (bad values dropped), https images,
`posted_by` agent only for a `RealEstateAgent` seller (never guessed owner), seller name in the description, locality
the title's place (`... for rent in <place>`), else the url slug after `-on-rent-in-` without the city, else the address's first part up to a price or size such as `48k`, `2 BHK` or `1200 sqft` (case-insensitive), at most 40 characters cut at a space (never `containedInPlace`, often a project or block), `site_ref {listing_id, url, seller_url}` for a later contact reveal (not built).
ItemList/Breadcrumb/FAQ blocks are skipped; a page with no card is empty, never cached, and ends paging. 99acres (`flats/sources/acres99.py`,
`search/property/{buy|rent}/{area}-{city}?preference=S|R&res_com=R&bedroom_num&budget_min&budget_max&page`) reads
`__initialData__` when present, else the cards (`id="tuple_srp_`, id from `data-custominfo` JSON, one Listing per
`configs__ccl1`/`ccl2` config, `<id>-<bhk>`). Both fill `site_ref` (imports never do) and stop paging at an empty page
(no wall, no listings = an empty result). A backend that is not installed
logs a warning and the search runs without the browser. `/api/flats/import` stays as the fallback for any site, whichever fetcher
is configured. The owner posts the page to
`/api/flats/import` (`flats/imports.py` detects the site by host, then page markers; Housing via generic ld+json,
untested against a real page); rows go to `flat_imports (username, source, id)` and join that user's searches of that
mode for 14 days. Searches are
in-memory jobs (`POST /api/flats/search` 202, poll `GET .../{id}`) in two slots: the admin's and one shared by
everyone else (409 while that slot's job runs). The poll answers `progress` (text lines, kept for older pages) and
`sources` (every role): `{name: {state, area, areas_done, areas_total, listings, error}}`, filled through `search.run`'s
`source_status(name, **fields)` callback; `state` is `waiting` (at the source's start), `fetching` (with `area`),
`done`, `failed` (`error` "blocked by the site", "no browser on this machine", the locked-screen text or "every area failed to load"; never a
URL) or `skipped` (cooldown or `PageLimit`, `error` the same message as `errors[name]`). Non-admins: `flats_searches_per_hour`, commute only within the shared
daily `flats_others_routes_per_day` (0 = refused) and locality lookups within the shared daily
`flats_others_geocode_per_day` (default 40; 0 = no lookups, typed areas only; no lookups either when no area route is
left), imports `IMPORTS_PER_HOUR` (20) per hour and `store.IMPORTS_PER_USER`
(2000) stored; their searches run with `search.run(shared=False)`, which never writes `flat_listings` and only reads
`first_seen` (`store.first_seen`), and their imports join only their own searches, a scraped copy winning. Tables `flat_listings`,
`flat_imports`, `flat_geocode`, `flat_pages` in `app.db` (`flats/store.py`); `flat_listings.imported_at` is unused
(left from before `flat_imports`; never released, so no migration). Geocoding is Nominatim, 1 request/s, cached forever.
Society scoring lives in `flats/society.py`; the sites' own society flags are ignored.
**Nearby** (`flats/nearby.py`): Overpass, one POST per <=13x13 block of 0.01 deg cells (at most 6 per search, 2 s
apart), cached per cell for 30 days in `flat_pois`; Overpass failing sets `errors["nearby"]` and `nearby: null`.
`Listing.geo` is `listing`/`society`/`area` (`search.locate`, after `store.save`, so a stand-in position is never
stored; society lookups capped at 40 uncached ones per search (a cached position is always used) and must fall within `radius_km` of the area). **Commute**
(`flats/commute.py`): `Query.commute` (two offices, each `{label, address, place_id}` (`place_id` optional, letters/digits/`-_` only); position from Google first (task 099, `search.google_office`): Place Details (`GET places.googleapis.com/v1/places/<place_id>`, field mask `location` only, counted as `places`) when the office box's suggestion carried a place id (no position from it: retried once as the typed address below), else the Geocoding API (`GET geocode.googleapis.com/v4/geocode/address/<address, city>?regionCode=in`, counted as `geocode`; an answer no finer than a city/state/postcode is no hit); cached in `flat_places` as `pid|<id>` / `addr|<city>|<address>` for at most 30 days (Google's terms; a miss cached as []), key in `X-Goog-Api-Key` only, failures log the error type or status only. With no key, Google stopped, capped or failing, or no hit, OpenStreetMap is used: `search.geocode_office` tries the address as typed, then with its leading parts dropped, then its last part, then that last part with trailing words cut one at a time down to two ("Bagmane Constellation Service Road" -> "Bagmane Constellation"), at most 6 tries, a fallback hit must lie 0.5 to 60 km from the city's own position (so not the city point itself, nor a state or country centre far away; a neighbouring real place such as "New Delhi" passes), so an unknown building falls back to its park or area; the result says `office <label>: exact address not found; placed at "<text>"`); localities by grid search (task 098, `commute.candidate_areas`, no Overpass): reach = `max_ttt_min` x 40 km/h, a 3 km grid
over the points within reach (straight line) of both offices, most balanced by straight line first; a point is kept only with
a known locality within 1.5 km (`commute.Namer`, one per search: Google Geocoding v4 reverse, `GET geocode.googleapis.com/v4/geocode/location/<lat>,<lon>`,
key in `X-Goog-Api-Key`, types sublocality/neighborhood/locality, counted as its own api `geocode` in `flat_google_usage`
(cap `flats_google_geocode_per_day`, default 150; price `google_price_geocode_per_1000_inr` 440, free
`google_free_geocode_per_month` 10000; in the spend estimate, monthly limit and stop switch), at most `GEOCODE_MAX` (40)
requests per search, name cached 30 days in `flat_places` as `rev|<point>`, "" = none; a point that cannot be named (cap,
error, non-200) is dropped, uncached; a 401/403 stops every later lookup and sets `errors["commute_areas"]` = enable the
Geocoding API for the key) until 30 are kept; each routed point -> office in the login slot (09:30); score
`max(t1, t2) + 0.5 * |t1 - t2|`; the best 4 refined with a 1 km grid around them (same rules); the best 12 distinct names returned
as `[name, lat, lon, t1, t2]`. Its `Router` has no per-search cap (task 132; bounded by `flats_route_per_day` and the monthly spend
limit via `usage.blocked`; a non-admin gets half their daily allowance, `route_limit // 2`, so the rest is left for
the flats, and that stop reads "half the daily route allowance used on localities"), separate from `flats_route_budget` for flats; both add their real calls to the caller's `spent` once
(a non-admin's flat budget is what remains of the allowance). A route stop sets `errors["commute_areas"]` and
ends the lookups too (no more points are named, no refine pass), since an unrouted point is never used.
No Google key: no localities ("no Google key in Settings; add areas by hand" when no area was typed). One `Router` (provider
Google Routes, `POST
routes.googleapis.com/directions/v2:computeRoutes`, `X-Goog-Api-Key` + `X-Goog-FieldMask: routes.duration`,
`TRAFFIC_AWARE_OPTIMAL`, RFC3339 `departureTime`, `DRIVE`/`TWO_WHEELER`, 10/s), next Wednesday (IST), 2 calls per
person per flat (login 09:30, logout 16:30), cached in `flat_routes` by provider + origin/destination rounded to 0.002 deg + slot +
travel mode, a row used only while under 7 days old (`ROUTE_MAX_AGE`; older is a miss, fetched again and overwritten); straight-line prefilter, at most 4 concurrent, one shared per-search cap
`flats_route_budget` (default 150); a 429 gets one retry after 2 s, a second 429 or a 401/403 stops it. Each person in
`commute.people` has `by_provider {google}` (an object, so the page can show more providers later) and top-level
minutes from Google. Config: `google_routes_api_key` (sent in a header, never logged: failures log only the error
type and the URL), section "Flat finder". TomTom was dropped 2026-12-08 (its key could only travel in the URL).
**Households and connectors (task 069)**: `flats/connectors/` (one module per site: `NAME`, `start_login(phone)`,
`continue_login(state, answer)` -> Step `{ask otp|captcha|None, captcha_image, message, state}`, `check(jar)`,
`reveal(jar, listing)` -> Contact or `RevealError(kind)`; `Refused` = the site refused). `Site` paces 3 s per site,
keeps the whole cookie jar (`{"cookies": [[name, value, domain, path]], "phone"}`) and raises `Refused` on
403/406/429, a challenge page or an unreadable reply; errors carry a status and a path only. Parsers keep reveal ids in
`Listing.site_ref` (stripped by `household.public` before any page sees a listing; imports never keep one, so only
the hub's own scrape steers a reveal). `flats/blocks.py`: refusal backoff
per key (`source:<name>` for search sources, `login:<username>:<site>` for a person's sign-ins and reveals), 30 min doubling to 24 h (6 h to 48 h for a browser source), `ok()` resets,
`clear_wait()` is the person's retry. `flats/mem.py`: tables `flat_mems` (id AUTOINCREMENT, never reused; `personal=1` = an invisible mem of one made on
a first mark; it becomes real on create, or merges into a household when the person accepts its invite),
`flat_mem_members` (username PRIMARY KEY), `flat_mem_invites` (pending; counted against the size limit),
`flat_mem_sites` (task 166: one row per (username, site), jar JSON, status, `phone` in full, `plan`; older per-household rows went to the household's owner; made only by a finished sign-in whose login row still exists, then only UPDATEd, so a reveal or sign-in
finishing after Disconnect writes nothing; leaving or deleting a household leaves it alone), `flat_mem_logins`
(per username, 10 min; the only record of a sign-in in progress), `flat_contacts`
(phone as +91XXXXXXXXXX plus its sha256, `place` = society or area for the broker check, `hidden`, `added` = typed in by a member), `flat_votes`
(phone sha256, username, `only_mem` = 0 when the vote counts for everyone, else the one household it counts in), `flat_mem_marks`, `flat_mem_called` (`revealed`|`called`), `flat_mem_kept` (per household: a
listing snapshot taken on a mark or reveal, for the lists, since non-admin searches write no `flat_listings`; a twin's
mark keeps the whole flat with its offers under every twin's id, and the lists show a flat once). `flats/household.py`
holds counts, hide rules, lists, contacts, votes and the in-memory 10 s undo (a snapshot of the rows a change touches,
put back exactly; void once the user's household changed, and dropped when they accept an invite). `flats/mem_api.py` routes: `mem` (GET also lists the user's `invites`), `mem/invites` (POST invite, DELETE `/{id}` cancel,
`/{id}/accept`, `/{id}/decline`), `DELETE mem/members/{username}`, `mem/sites[/{site}/login[/{id}]|/retry]`,
`contacts`, `contacts/add`, `contacts/reveal`, `contacts/hide`, `votes`, `marks`, `viewed`, `called`, `lists`, `undo`. Reveal finds the
listing in the user's jobs (offers included), `flat_listings`, their imports (no `site_ref`) or their household's `flat_mem_kept`. `GET search/{id}`
annotates on every poll (`household`, `contact`, `hidden`), drops hidden flats unless `Query.show_hidden`, and reports
`result.hidden_count` (how many the household rules hid). A search source's backoff resets only when at least one of
its area fetches succeeded. Limits
(in memory): 10 reveals per user per hour (admin exempt), 5 login starts per user and 3 per phone number per hour, 300 mark/viewed/called/added-contact
writes per user per hour (admin exempt, 429 with `retry_after`). Stored: each household keeps its newest 5000 rows in
each of `flat_mem_marks`, `flat_mem_called` and `flat_mem_kept` (`household.ROWS_PER_MEM`; the oldest go on insert).
**One sign-in per person per site (task 166)**: the `mem/sites` routes need no household and act on the caller's own rows
only; `GET` shows `phone_last4`. `POST mem/sites/{site}/login` with no `phone` uses the remembered one. `DELETE mem/sites`
deletes every session and phone the caller has. **Shared sessions (task 166-2)**: `contacts/reveal` tries the rows of the household's current members
(`mem.accounts`, read again before each try): the caller's own with a `plan`, a member's with a `plan`, the caller's
own, the other members'. `paywall`, `limit`, a cooldown already running and an ended session (`RevealError`
`signed_out` or `needs_otp`, a 401 (`connectors.SignedOut`), or a row already signed out; the jar is dropped) go on to
the next; every other error, a fresh refusal included, stops. A reveal counts once, against the caller (not when it met
only ended sessions). If the caller or the session's person left the household, or that person disconnected, while the
site answered, nothing is saved (409). `mem/sites` rows carry `shared_by`: the usernames of the *other* members
connected there. When none worked and the caller's own session has ended, the hub starts a sign-in with the caller's
remembered phone (below); else, when a member's has ended, 409 "Ask <name> to sign in to <site> again"; else the
caller's own error, or the first member's. The sign-in: 409 `{kind: "needs_otp", site, login_id, ask,
captcha_image, message, phone_last4, error}` (`ask` is `otp`, or `captcha` first on MagicBricks, which sends no code
before it). At most one such start per number per 60 s, inside the login caps: else 429 with `retry_after`. Answers go
to `POST mem/sites/{site}/login/{login_id}` as in any sign-in; the login state carries the listing (`_reveal`), so the
one that signs in goes on with the reveal and answers `{ask: null, contact}`, or `{ask: null, reveal_error: {error,
kind?, retry_after?}}` when the sign-in worked and the reveal did not. That reveal never starts another sign-in.
**Numbers typed in by hand (task 162)**: `POST contacts/add` `{source, id, phone, name?, role? owner|agent|builder}` takes
every source and contacts no site: the listing must pass `find_listing` (404), the phone must normalise to +91 and 10
digits (400), the name is cut to 80 characters. It stores what a reveal stores (contact, `revealed` call record, kept
listing) with `added` 1 and answers `{contact, undo_token}`; the undo takes the contact and its call record back
together. 409 when the household already has a contact for the listing, unless this user typed that one in, and while the
household has a reveal in flight. Typed numbers are trusted only at home: `likely_broker(hash, mid)` counts `added=0`
rows of every household plus household `mid`'s own typed ones, and a vote cast while the voter's household holds the
number only as typed in is stored with `only_mem` = that household (`tally(hash, mid)` counts 0 and `mid`). It is set
at vote time, so voting again after a real reveal makes it count for everyone. A contact as
shown carries `added` and `title` (society or area of the kept listing, else the stored `place`). Every listing and
offer a page gets carries `contact_mode`: `reveal` for `connectors.REVEALS` (nobroker, magicbricks), else `manual`.
**Type-ahead and the folded form**: `GET /api/flats/suggest?kind=area|place&q=&city=` (`flats/suggest.py`, any signed-in role, 40 per user per minute, then quietly `{items: []}`) asks Google Places Autocomplete (New) first (task 099; `POST places.googleapis.com/v1/places:autocomplete`, India only, areas limited to sublocality/neighborhood/locality, field mask text + placeId only) with the existing `google_routes_api_key` (needs Places API (New) enabled on that key's project; the key goes in the `X-Goog-Api-Key` header, never a URL), at most `flats_google_suggest_per_day` (default 100; 0 = Google off) Google requests per local calendar day, counted in `flat_google_usage` (see Google usage) over every user right before the request (cache hits do not count; the cap is logged once a day; no `sessionToken`). Each Google item is `{value, label, place_id}`; the office box should send that `place_id` back with the office (`Query.commute.offices[].place_id`) so the search asks Place Details for its position. When Google is off (empty key, cap reached, monthly limit, `flats_google_enabled` off) or fails, Photon answers instead (photon.komoot.io, OpenStreetMap, India only; Nominatim forbids type-ahead; items without `place_id`), keeping Indian localities for `area` and any place for `place` (office address). After a Photon failure (from the Mac Mini it times out on IPv4) Photon is skipped for 10 minutes, so each keystroke is not held up by its timeout. Answers are cached a day in memory; a failure of both is an empty list, uncached. Both get 4 s. Route and type-ahead requests are both billed Google calls, so their defaults are kept small; also set a per-day quota on the Routes API and Places API (New) in the Cloud Console (APIs & Services, Quotas) so a bug can never run up a bill. A failure logs only the exception type, never a body or header. Nominatim is never used for type-ahead, so keystrokes cannot get the geocoding IP banned. The page (stream-site, merged together with this route) has a `Suggest` box that suggests cities from `lib/flatPlaces.ts`, areas and office addresses from the hub, and stays a plain text box when nothing comes. The search form shows only rent/buy, city, areas (or offices and max travel time), BHK and price; everything else sits under "More filters" (a count shows what is set), and the import panel is folded behind a button (it opens by itself when the bookmarklet delivers a page). The radius applies to an areas search only (a commute search keeps the 3 km default around each locality); "Max difference" lives under More filters.
**Browser setup (optional)**: `requirements-browser.txt` + `scripts/install_browser.sh` (pip install, `camoufox fetch`, a blank-page launch test; it says OK or why not, and the backend never installs anything itself). Camoufox needs macOS 13.5+ (Playwright's node), so the Catalina Mac Mini uses `scripts/install_browser.sh nodriver` (`requirements-nodriver.txt`; exits 1 unless Chrome is at `/Applications/Google Chrome.app` or `google-chrome` is on PATH, Catalina's newest being 128; then a headless blank-page test). `browser.status()` -> `{mode, installed}` (`installed` None while off; for nodriver it also needs `browser.chrome_found()`) rides on `GET /api/flats/admin/health` as `browser`; `GET /api/flats/options` lists `browser: ["acres99", "housing"]` only while `flats_browser` is set and installed (`browser.usable()`), and the page then offers those two as extra Sites checkboxes for the admin, off by default.
`scripts/browser_probe.py <url> [--out DIR]` (venv python) opens one page with the hub's nodriver launch twice, headless then with a window, waits 8 s after load, and saves per run `summary.json` (final URL, title, document status, HTML length, first 300 characters of text, challenge check `browser._wall`, every XHR/fetch with status and size, `XHR_KEYS` matches starred), `page.html` and `screenshot.png`; it never reads cookies and always exits 0.
`scripts/resolve_probe.py <acres99|housing> "<area>" "<city>" [--mode rent|buy] [--out DIR]` (venv python, task 094 stage 1, evidence only; no hub behaviour) opens the site's home page in a visible nodriver window, clicks a Rent/Buy tab if visible, picks the search input (`pick_input`: a visible text input whose placeholder/aria-label/name/id says search/locality/city/area, else the first visible one), types the area slowly, waits 4 s, saves `suggestions.html` (the dropdown, else the page) and `screenshot.png`, clicks the first suggestion containing the area (`match_suggestion`), clicks a search button or presses Enter, waits 8 s and writes `summary.json` (steps with ok/error, input picked, suggestion texts, every XHR/fetch after typing with suggest-like URLs starred, final URL, title); never reads cookies, always exits 0.
`flats_browser_headless` (bool, **default false** since 2026-12-09): `_Nodriver.launch` opens a visible Chrome window (needs the logged-in desktop), because headless Chrome is refused (Housing 406, 99acres 403); true hides it. `browser.quiet_nodriver()` (run on every nodriver launch, so the probe too) puts a filter on nodriver's loggers that drops only its `KeyError: 'localNetworkAccessRequestPolicy'` tracebacks (nodriver 0.50 cannot parse that Chrome 128 event and carries on); every other record passes.
**Search box (task 165)**: `resolve.BOX_JS` reads the first typeahead-like element naming the typed word when it holds `li`/`[role=option]` items naming it; otherwise (Housing, where that element is one `<li>` itself) the list around it, else the list of the first visible option on the page naming the word; `MARK_OPTION_JS` indexes the same element. A home page with no text input (with or without its Rent tab) is loaded once more, then the lookup fails (a block page is never reloaded). With the Mac's screen locked or off Chrome draws nothing (`document.visibilityState` stays `hidden`): the lookup checks this in its new tab before opening the site and raises `browser.ScreenLocked`, "The Mac's screen is locked or off, so the browser cannot draw pages", which stops that source for the search with `errors[name]` and a `browser_unavailable` alert, no backoff and no failed-lookup count. Only a new area's lookup checks: an area whose URL is already known is fetched without the check, unless an earlier area's lookup in the same search has already stopped the source.
**Hang guard and names**: a browser page that gives no answer in `browser.PAGE_TIMEOUT` (90 s; an area-URL lookup `RESOLVE_TIMEOUT`, 150 s) raises, the browser is closed and the next page launches a fresh one (one stuck page held the lock and froze a whole search). `commute.Namer` asks Google for English names (`languageCode=en`) and `commute.name_ok` drops names in another script or a bare "2nd Stage" (also from the cache), so the sites are only asked for names they can know. MagicBricks gets `cityName=Bangalore` for Bengaluru (`magicbricks.city_name`; its answer to Bengaluru is a 500, which had every area come back with 0 listings).
**Quiet 404s and Overpass mirrors**: a plain-site `ClientResponseError` 404 for one area (SquareYards has no page for small OSM localities) is "nothing there": no `errors[]` row, no alert, and it counts as a fetched page; a source with 0 listings over every area still raises `empty_result`. `nearby.overpass` tries `OVERPASS`, then `MIRRORS`, on a non-200, a connection error or a timeout; a query the server gave up on (`QueryFailed`) is not retried.
**Scraper alerts (task 079, `flats/alerts.py`)**: table `flat_alerts (id, at, source, kind, message, acked)`. `add(source,
kind, message)` redacts proxy URLs/userinfo/passwords (`browser.redact` over `flats_proxies`, plus `password=`/`key=`/
`token=` values), caps the message at 300 chars, records the same source+kind at most once per 10 min, and prunes to the
newest 500 rows of the last 30 days. Kinds, raised by `search.run`'s `one_source`: `blocked` (a `Blocked`; message "<source> blocked by the site, backing off until HH:MM", no URL; a search source's first `blocked` or `proxy_exhausted` per local day also DMs the streamer through `notify_outbox` (`alerts.notify_blocked`, called from `search.run` only, so `mem_api` sign-in refusals never DM), dedupe `flats_blocked:<source>:<day>`; Housing's HTTP-200 "Request Blocked" / "Security Alert" page counts as a block), `proxy_exhausted`
(a `Blocked` after the browser fetcher in `retry` mode already rotated proxy), `cooldown` (skipped while `blocks.wait`),
`fetch_failed` (any other error on an area), `browser_unavailable` (also a locked screen), `empty_result` (pages came back but 0 listings over
every area). `mem_api._paused` (a site refusing a sign-in or reveal) adds `blocked` under the site name. A source's last
success is meta `flats_last_ok_<name>`. Admin-only routes (role checked inside the handler, 403 for editor/flats):
`GET /api/flats/admin/health` -> `{sources: [{name, wait_seconds|null, blocked_n, last_alert, last_ok}], alerts: [newest
100], unacked}`, `POST /api/flats/admin/alerts/ack {ids: [..]} | {all: true}`, `DELETE /api/flats/admin/alerts` (clear),
`POST /api/flats/admin/sources/{name}/clear-wait` (`blocks.clear_wait`; a name outside `search.SOURCES` is a 404).
**Google usage (task 087, `flats/usage.py`)**: our own count of billed Google requests, not Google's billing (an API key can neither read billing nor set Cloud quotas, so also set a hard daily quota in the Cloud Console). Table `flat_google_usage (day, api, n)` in `app.db`, `api` `routes` (counted in `commute.Router` right before each POST, a 429 retry counting again; cache and memo hits never count) or `places` (`suggest.py`, right before the Google POST; survives restarts) or `geocode` (`commute.Namer`, right before each reverse lookup), local day, rows older than 120 days pruned on each add. Daily caps: `flats_route_per_day` (default 300, 0 = commute search off; over every search, on top of the per-search `flats_route_budget`; a refused route leaves the flat out like the budget, and the result says "daily route limit reached") and `flats_google_suggest_per_day` (default 100, 0 = off). Admin-only (role checked in the handler, 403 otherwise): `GET /api/flats/admin/google` -> `{routes: {today, month, cap_day}, places: {...}, geocode: {...}, note}`, `PUT` the same path `{routes_per_day, places_per_day}` (optional `geocode_per_day`, same range) (whole numbers 0..100000, both required, 400 otherwise) writes both config keys and saves.
**Spend estimate, limits, stop switch (task 087-2)**: every rupee figure is an ESTIMATE from our own counts, never Google's billing (check Google's pricing page and set a Cloud Console quota too). Settings (section "Flat finder"): `google_price_routes_per_1000_inr` (880), `google_price_places_per_1000_inr` (250), `google_free_routes_per_month` (5000), `google_free_places_per_month` (10000), `google_spend_limit_month_inr` (500, 0 = none), `flats_google_enabled` (true; off is the stop switch). `usage.estimate(api, n)` = `max(0, n - free) * price / 1000` for one month's count; today's cost is month-to-date minus month-to-yesterday; total = routes + places, INR only. `usage.blocked(api)` -> `stopped` (switch off) | `monthly` (limit > 0 and estimated month total >= it, both APIs) | `daily` (today's count >= that API's cap) | None, in that order; `allow()` = None. A refused route leaves the flat out and the commute note says why; a refused type-ahead returns no suggestions. The first `daily` refusal per API per day and the first `monthly` refusal per month DM the streamer on Discord through `notify_outbox` (dedupe `google_cap:<api>:<day>`, `google_spend:<YYYY-MM>`; plain text, no keys); `stopped` never does, and an outbox failure is logged (type only), never raised. `GET /api/flats/admin/google` adds `enabled`, `spend {today_inr, month_inr, routes_month_inr, places_month_inr, geocode_month_inr, month_limit_inr}`, `blocked {routes, places}` and per-API `month_free_left`; `PUT` also takes optional `enabled` (bool) and `month_limit_inr` (0..10000000), saving once.
