# Reel ratings (`/reels`)

The owner reviews clip-pipeline reels, and friends rate them, with reasons, before they are posted. Code:
`reel_review/reels_api.py`, roles in `core/auth.py`, tests in `tests/test_reels.py`. Tables `reels`, `reel_versions`,
`reel_ratings`, `reel_notes`, `reel_comments` in `app.db`; the videos are in `reels/` beside `app.db` (git-ignored, **not** in
the nightly backup: upload a lost file again).

## Setup

Settings > Reel ratings:

- **People who rate reels** (`reel_reviewer_usernames`): GitHub usernames. Removing one ends that person's access on their
  next request; the ratings they gave stay and still count.
- **Pipeline secret** (`reels_secret`, 12+ characters): the same value goes into clip-pipeline. Empty refuses every upload.

Then send friends `https://<hub>/reels`. They sign in with GitHub once (30 days).

## Who sees what

The admin and editor roles win over the reviewer list. A `reviewer` reaches `/reels`, `/api/reels`, `/auth/logout`, and the
flat finder while `flats_open_login` is on. The editor and flat-finder accounts get nothing here: they are "not listed".

**Every upload starts in testing**: only the admin and the pipeline see it, until the admin releases it ("Show to friends").
For a reviewer an unreleased version does not exist. It is in no list, count or error, its routes answer the same 404 as
a made-up version, and a reel without a released version is a 404. Their "newest version" is the newest *released* one, so
friends go on rating v2 while v3 is in testing. Title, type and game also come from the newest released version, and `created_at`
is the upload time of the oldest released one. The one visible trace is the number: a first release can be version 3.
(Versions uploaded before this stage existed were all marked released, once, when the database was upgraded.)

**Never sent to a reviewer**: owner comments, the pipeline's replies, verdicts. `released_at` reaches them in one place, the
rows of `GET /api/reels`, and only for the released version the row shows. The owner's *rating* of a released
version is sent to them once they have rated it, as before, so a score the owner saved during testing shows up there too.

**Ratings are blind.** Until the caller has rated a version, its `revealed` is false and `ratings` and `average` are `null`;
only the counts `rated` and `total` are sent. This holds per version (a new version is blind again) and on closed reels.
The admin sees everything at once. The admin's own rating has `owner: true` and is left out of `average`, `rated` and `total`.
`total` is everyone listed now plus anyone removed who had rated. An unreleased version has `rated` 0, `total` 0.

## Page API

JSON everywhere except the video, `Cache-Control: no-store`. Every error is `{"error": "<text to show>"}`, sometimes with
more keys. Times are Unix seconds. Session cookie, same origin.

| Status | Meaning for the page |
|---|---|
| 400 | Something in the form is wrong; show `error` |
| 401 | Session ended or name removed: keep the text, offer sign-in, then ask `me` again |
| 403 | Signed in, but not allowed here: ask `me` |
| 404 | No such reel, version, comment or video file (for a reviewer also: not released) |
| 409 | `kind: "closed"`; `kind: "new_version"` with the newest `version`; `kind: "rated"` (hiding a version a friend rated) |
| 413 | Too much text (over 256 KB) |
| 429 | A reviewer's 121st save in an hour; `retry_after` in seconds. The admin has no limit |

Sign-in link: `/auth/login?next=/reels`. A deep link works too, percent-encoded: `?next=%2Freels%23%2Fr%2Fabc_3`. Sign-in
from `/reels` always comes back to `/reels`: listed, not listed, or cancelled at GitHub. Sign out: `POST /auth/logout`.
"Use a different account": `/auth/login?next=/reels&switch=1`, which makes GitHub show its account picker. Someone not
listed has no session, so for them sign-out answers 401; use this link instead.

### `GET /api/reels/me` (no session needed)

```json
{"state": "reviewer", "username": "Asha"}
```

`state`: `signed_out` (`username` null), `not_listed` (show the name and "ask DualBladeX to add you"), `reviewer`, `admin`.
Someone who is added after being told `not_listed` may get `signed_out` next: they sign in once more and are in.

### `GET /api/reels`

Oldest reel first. The fields describe the newest version the caller can see, the one to rate. `game` is `""` when unknown,
here and everywhere else.

```json
{"reels": [{
  "key": "2026-12-20-vod_3", "title": "Clutch", "type": "valorant", "game": "Valorant", "open": true, "created_at": 1798000000.0,
  "version": 2, "duration_s": 30.5, "what_changed": "Shorter intro", "uploaded_at": 1798090000.0,
  "rated": 3, "total": 5, "average": null, "my_score": null, "status": "new_version",
  "released_at": 1798095000.0
}]}
```

`status`: `to_do`, `new_version` (the caller rated an older version, not this one), `done`. A reel with `open: false` can be
watched but not rated by friends, so leave it out of "to do". `what_changed` is `""` for version 1. `released_at`
is when the version in the row was shown to the friends; hiding it and showing it again gives a new time. It is never `null`
for a reviewer; for the admin `null` = in testing. The admin's home is better served by `GET /api/reels/home`.

### `GET /api/reels/{key}`

`versions` is newest first; the first one is the one to rate.

```json
{"key": "2026-12-20-vod_3", "title": "Clutch", "type": "valorant", "game": "Valorant", "open": true, "created_at": 1798000000.0,
 "versions": [{
   "version": 2, "duration_s": 30.5, "size": 8123456, "what_changed": "Shorter intro", "uploaded_at": 1798090000.0,
   "video_url": "/api/reels/2026-12-20-vod_3/versions/2/video?v=cd34ef56ab78",
   "rated": 3, "total": 5, "mine": null, "revealed": false, "average": null, "ratings": null
 }, {
   "version": 1, "duration_s": 34.0, "size": 9123456, "what_changed": "", "uploaded_at": 1798000000.0,
   "video_url": "/api/reels/2026-12-20-vod_3/versions/1/video?v=ab12cd34ef56",
   "rated": 2, "total": 5, "revealed": true, "average": 6.5,
   "mine": {"name": "Asha", "owner": false, "score": 7, "reason": "Good hook", "would_share": true,
            "notes": [{"start_s": 22.5, "text": "Too long here"}], "updated_at": 1798001000.0},
   "ratings": [{"name": "bela", "owner": false, "score": 6, "reason": "Slow start", "would_share": false,
                "notes": [], "updated_at": 1798002000.0}]
 }]}
```

`ratings` never includes the caller's own (that is `mine`). `average` is `null` when hidden or when no friend has rated.
In an `owner: true` rating `reason` can be `""` and `would_share` can be `null` (not said): show nothing for them.

For the **admin** each version has four more fields, and the reel two:

```json
{"versions": [{"version": 2, "...": "as above",
   "released_at": null, "verdict": "none", "owner_score": 8,
   "owner_comments": [{"id": 12, "version": 2, "start_s": 4.2, "text": "Zoom comes late", "reply": null, "done_in": null,
                       "created_at": 1798091000.0, "updated_at": 1798091000.0}]}],
 "carried_comments": [{"id": 7, "version": 1, "start_s": 22.5, "text": "Cut this", "reply": "Cut 2 s", "done_in": 2,
                       "created_at": 1798001000.0, "updated_at": 1798092000.0}],
 "reviewers": ["Asha", "bela", "chen"]}
```

- `released_at`: `null` = in testing. `verdict`: `none`, `changes` ("Needs changes"), `approved` ("Good to go").
- `owner_score`: the score of the admin who saved last. The caller's own is `mine.score`; with one admin they are the same.
- `owner_comments`: the comments written on that version, by time, those without a time (`start_s` null) first. `done_in` null
  = open, else the version the pipeline says it is fixed in. `reply` is the pipeline's answer or `null`; it can come without
  `done_in`.
- `carried_comments`: comments of **older** versions to show with the **newest** version, marked with `version` (where they come
  from): the open ones, and the ones done in the newest version, so the fix can be checked. They are also in
  their own version's `owner_comments`, with the same `id`. A `start_s` is a moment in the version it was written on.
- `reviewers`: everyone who sees a version once it is released; name them in the "Show to friends" confirm.

### `PUT /api/reels/{key}/versions/{version}/rating`

Creates or replaces the caller's whole rating, notes included (leaving `notes` out removes them).

```json
{"score": 7, "reason": "Good hook", "would_share": true, "notes": [{"start_s": 22.5, "text": "Too long here"}]}
```

`score` a whole number 1-10; `reason` required, up to 2000 characters; `would_share` true or false; up to 50 notes of up to
1000 characters each, `start_s` inside the video. Answers the version object above, now revealed, so no second request is needed.

Safe to retry: the same body again changes nothing and is a 200, even if the reel has closed or moved on since. Any other
change to a closed reel or an older version is a 409; the page keeps the text.

**The admin** may rate any version at any time, closed or not, and never gets those 409s. `{"score": 8}` alone is enough and
changes only the score: a reason, `would_share` and notes saved earlier stay. With any of those three keys in the body it is
a whole rating again, where `reason` and `would_share` may be left out.

### `GET /api/reels/{key}/versions/{version}/video`

The mp4, with `Range` support (206, 416). Put `video_url` into `<video src>` as it is: its `?v=` changes with the
file, so a browser never plays a deleted reel from its cache after the same key is uploaded again.

### `GET /api/reels/overview` (admin only)

The same JSON as `feedback` below: the full feedback of every reel.

## The owner's API (admin only; 403 for anyone else)

### `GET /api/reels/home`

```json
{"waiting_review": [{"key": "2026-12-20-vod_3", "title": "Clutch", "game": "Valorant", "version": 2, "uploaded_at": 1798090000.0}],
 "approved_not_shown": [],
 "new_ratings": [{"key": "2026-12-20-vod_3", "title": "Clutch", "version": 1, "name": "bela", "score": 6,
                  "updated_at": 1798002000.0}],
 "seen_up_to": 1798002000.0,
 "reels": [{
   "key": "2026-12-20-vod_3", "title": "Clutch", "type": "valorant", "game": "Valorant", "open": true, "created_at": 1798000000.0,
   "version": 2, "uploaded_at": 1798090000.0, "stage": "testing", "verdict": "none", "released_at": null,
   "my_score": null, "open_comments": 1,
   "friends": {"version": 1, "average": 7.5, "rated": 2, "total": 3,
               "votes": [{"name": "Asha", "score": 9}, {"name": "bela", "score": 6}], "not_rated": ["chen"]}
 }],
 "people": [{"name": "Asha", "listed": true, "given": 1, "average": 9.0, "to_rate": 0}]}
```

- `waiting_review`: open reels whose newest version is in testing without a verdict. `approved_not_shown`: open reels whose newest
  version is approved but in testing. Both have the same row shape.
- `new_ratings`: friends' ratings saved or changed since this admin's last visit, newest first. **Reading does not mark them
  seen**: once the page has shown them, send `seen_up_to` back (next route). On the very first visit every rating is new.
- `reels`: one row per reel, oldest first; the page filters and sorts. `version`, `uploaded_at`, `stage`, `verdict`, `released_at` and
  `my_score` (the caller's) are about the **newest** version. `stage`: `closed`, `with_friends` (newest version released, whatever
  its verdict), `testing`, `changes` ("Changes asked"), `approved` ("Good to go"). `open_comments` counts all versions.
- `friends` is about the newest **released** version, whose number is in `friends.version` and may be older than `version`; `null`
  when nothing is released. Sort "by average" on `friends.average`, which is `null` while nobody has rated.
- `people`: everyone listed, then removed people who had rated (`listed: false`, `to_rate` 0). `given` and `average` cover all
  released versions; `to_rate` counts open reels whose newest released version they have not rated.

### `POST /api/reels/home/seen`

`{"up_to": <seen_up_to from the home that was shown>}`. Answers `{"seen_up_to": ...}`. It never moves back, and a rating
that came in after that home was loaded stays new.

### `POST /api/reels/{key}/versions/{version}/release`

`{"released": true}` shows the version to the friends, `{"released": false}` hides it again. Repeating either is a 200.
Only the newest version can be released: else 409 `kind: "new_version"` with the newest `version`, for example when the pipeline
uploaded one while the confirm was open. Hiding is refused with 409 `kind: "rated"` once a friend has rated it; the
reel is then closed instead, from the pipeline (`state` below). After hiding, friends see the previous released
version, or no reel. Answers the version object.

### `PUT /api/reels/{key}/versions/{version}/verdict`

`{"verdict": "none" | "changes" | "approved"}`, on any version. Approving does not release. Answers the version object.

### Comments

| Request | Body | Answer |
|---|---|---|
| `POST /api/reels/{key}/versions/{version}/comments` | `{"client_id": "...", "text": "Cut this", "start_s": 22.5}` | the comment, 201 |
| `PATCH /api/reels/comments/{id}` | `text`, `start_s` or both | the comment |
| `DELETE /api/reels/comments/{id}` | none | `{"id": 7, "deleted": true}`; 404 when already gone |
| `POST /api/reels/comments/{id}/reopen` | none | the comment, `done_in` null, `reply` kept |

`text` up to 2000 characters; `start_s` inside the video, or `null`/left out for a comment about the whole reel. Allowed on every
version, closed reels too. `client_id` (1-64 letters, digits, `-`, `_`; `crypto.randomUUID()` fits) makes adding safe to retry:
the same `client_id` again answers the comment already saved, with a 200, and **ignores a changed text** (use `PATCH`).
Make one new `client_id` per comment and keep it with the unsent draft.

## Pipeline API

Header `X-Reels-Secret`. Without the right one every route answers 401.

### `POST /api/reels-agent/reels/{key}/versions`

`key` is `<vod>_<row>` (letters, digits, `-`, `_`, with a `_` between non-empty parts of up to 60). Multipart form:
`title` (200 characters), `type` (40), `game` (40, optional), `duration_s` (seconds, up to 600), `what_changed` (2000; required from version 2 on),
`file` (mp4, up to 40 MB; a QuickTime `.mov` is refused).

```bash
curl -H "X-Reels-Secret: $REELS_SECRET" -F title="Clutch" -F type=valorant -F game=Valorant -F duration_s=30.5 \
  -F what_changed="Shorter intro" -F file=@reel.mp4 "https://<hub>/api/reels-agent/reels/2026-12-20-vod_3/versions"
```

```json
{"key": "2026-12-20-vod_3", "version": 2, "sha256": "ab12...", "created": true, "open": true}
```

201 for a new version, which also updates the reel's title, type and game (no `game` field = the previous version's). **It is in testing until the admin releases it on the
site**; the pipeline cannot release. The same file again (same sha256 on this reel, any version) is a 200 with
`created: false` and changes nothing, so a retry is safe. Uploading does not reopen a closed reel. Friends read
`what_changed` once the version is released. Export with `+faststart` so playback starts at once.

### `POST /api/reels-agent/reels/{key}/state`

`{"open": false}` closes, `{"open": true}` reopens. `{"game": "Valorant"}` (up to 40 characters, `""` = unknown) sets the
game on every version of the reel, released or not. Send either key or both; one left out stays as it is. Answers
`{"key": "...", "open": false, "game": "Valorant"}`.

### `DELETE /api/reels-agent/reels/{key}`

Deletes the reel **for good**, with no undo: every version, rating, note and owner comment, and the video files. No body.
Answers `{"key": "...", "deleted": true}`; 404 when there is no such reel, so also when a retry finds it already gone. A
video file that is missing or cannot be removed is only logged. The same key uploaded later starts again at version 1 with
nothing from before; so does an upload that was still running during the delete.

### `GET /api/reels-agent/feedback`

```json
{"reels": [{
  "key": "2026-12-20-vod_3", "title": "Clutch", "type": "valorant", "game": "Valorant", "open": true, "created_at": 1798000000.0,
  "not_rated": ["chen"],
  "versions": [{
    "version": 1, "sha256": "ab12...", "duration_s": 34.0, "size": 9123456, "what_changed": "", "uploaded_at": 1798000000.0,
    "video_url": "/api/reels/2026-12-20-vod_3/versions/1/video?v=ab12cd34ef56", "rated": 1, "total": 2, "average": 7.0,
    "ratings": [{"name": "Asha", "owner": false, "score": 7, "reason": "Good hook", "would_share": true,
                 "notes": [{"start_s": 22.5, "text": "Too long here"}], "updated_at": 1798001000.0}],
    "released_at": 1798000500.0, "verdict": "changes", "owner_score": 6,
    "owner_comments": [{"id": 7, "version": 1, "start_s": 22.5, "text": "Cut this", "reply": null, "done_in": null,
                        "created_at": 1798001000.0, "updated_at": 1798001000.0}]
  }]
}]}
```

`not_rated` is about the newest released version (`[]` when there is none). Here `ratings` holds everyone, the owner included. For
notes by time across people, flatten `ratings[].notes` and sort by `start_s`. Each owner comment is listed once, on the version
it was written on; what is left to do on a reel is every comment with `done_in` null, across all its versions.

### `POST /api/reels-agent/comments/{id}`

`{"reply": "Cut 2 seconds", "done_in": 2}`: either key or both; a key left out stays as it is, `null` clears it. `reply` up to
2000 characters. `done_in` is a later version of the same reel, already uploaded: upload first, then answer. Answers the
comment. 404 when the owner has deleted it. If the owner reopens it, `done_in` is null again in the next `feedback`.

## Auto-posting

Good-to-go reels go to YouTube Shorts and Instagram at fixed times. Code: `reel_review/posting.py` (tables, queue, slots, the
running of a post), `reel_review/posting_api.py` (routes), `post_youtube.py` and `post_instagram.py` (login, posting; each names
the official pages it follows), `post_common.py` (what they share), `post_stats.py` (statistics), tests in `tests/test_posting.py`
and `tests/test_posting_platforms.py`. Files are in `reels/posting/`, `reels/covers/` and `reels/screenshots/`, git-ignored and
not in the backup. Friends never see any of it: every page route below is admin only (403).

**Logins** (setup: `docs/POSTING_SETUP.md`): the owner opens `/auth/youtube/login` and `/auth/instagram/login`, and comes back to
`/reels`. A login that stops working is one DM a day, and so is one that is missing when a slot comes while posting is switched
on (Settings allows that; the slot is then lost). Instagram's is Meta's "Unified Login" (`graph.facebook.com`), for exactly one
account. Whether it ever ends is set in the Meta app's configuration; one that does is not renewed by the hub, which sends the
same daily DM from 7 days before. Tokens and secrets go only in headers and POST bodies, never in an address; a test checks it.

**The queue.** A reel is `ready` when its newest version is released, good to go, has a title, a cover and a complete posting
file, no comment of any of its versions is open, it is not held back, and it has never been posted. `left` counts the reels whose
newest *released* version is good to go and that were never posted, whatever else is missing, except those held back.
Closing a reel changes nothing here. Newest reel first, skipping the game that was posted last unless only that game is left.

**Slots** (India time; Settings > Reel ratings). `left` over `posting_many_above` (14): `posting_slots_many` (10:00, 14:00, 18:00,
22:00), else `posting_slots_few` (10:00, 18:00). A slot is decided once, up to 90 minutes late, then never again. A slot that comes
while posting is paused is gone: switching on at 10:30 does not use the 10:00 slot. Pausing stops new slots; a post already
running finishes.

**A post** has one row per platform, and neither waits for the other. `state`: `running`, `done`, `failed` (not published, for
sure) or `unsure` (it may be published). Nothing leaves `failed` or `unsure` except by the owner's Posted or Try again.
Times are Unix seconds. Errors as above, sometimes with `kind`.

### `GET /api/reels/posting`

```json
{"enabled": false, "connected": true, "left": 15, "titled": 9,
 "accounts": {"youtube": {"connected": true, "name": "DualBladeX", "ok": true, "checked_at": 1798600000.0},
              "instagram": {"connected": true, "name": "dualbladex", "ok": null, "checked_at": null}},
 "schedule": [{"at": 1798605000.0, "key": "2026-12-20-vod_3", "title": "He never saw it coming", "game": "Valorant",
               "youtube_title": "He never saw it coming #valorant #valorantclips"},
              {"at": 1798633800.0, "key": null, "title": null, "game": null, "youtube_title": null}],
 "texts": {"description": "Live on Twitch: DualBladeX", "hashtags": {"Valorant": ["valorant", "valorantclips"]},
           "default_hashtags": ["gaming", "shorts"]},
 "reels": [{
   "key": "2026-12-20-vod_3", "name": "Clutch", "title": "He never saw it coming", "own_title": "",
   "suggested_title": "He never saw it coming", "game": "Valorant", "version": 2,
   "duration_s": 30.5, "created_at": 1798000000.0, "ai_made": false, "held": false,
   "cover": {"s": 12.4, "x": 0.5, "by": "antigravity", "url": "/api/reels/2026-12-20-vod_3/covers/ab12cd34ef56ab12.jpg"},
   "file": {"sha256": "cd34...", "size": 91234567, "received": 91234567, "done": true},
   "good_to_go": true, "missing": [], "ready": true
 }],
 "posts": [{
   "id": 4, "key": "2026-12-19-vod_1", "name": "Ace", "game": "Valorant", "slot_at": 1798518600.0,
   "platforms": {
     "youtube": {"state": "done", "version": 1, "url": "https://www.youtube.com/shorts/abc", "remote_id": "abc",
       "posted_at": 1798518700.0, "error": null, "warning": "The cover was refused", "updated_at": 1798518700.0,
       "title": "Ace with a knife", "text": "Live on Twitch: DualBladeX", "hashtags": ["valorant"], "ai_made": false,
       "cover": {"s": 3.0, "x": 0.5, "by": "owner", "url": "/api/reels/2026-12-19-vod_1/covers/0011223344556677.jpg"}},
     "instagram": {"state": "unsure", "error": "Instagram did not answer", "...": "same keys"}
   },
   "screenshots": [{"id": "0123456789abcdef", "platform": "instagram", "added_at": 1798700000.0,
     "url": "/api/reels/posts/4/screenshots/0123456789abcdef", "read_from_screenshot": null, "read_at": null}]}]}
```

- `connected` false: one of the two `accounts` is not connected, and switching on is refused.
- `accounts`: `connected` only says that a login is saved. `ok` is what the last check (below) found: true, false, or null when the
  platform gave no answer. `checked_at` null: never checked since this login was made.
- `youtube_title`: `title` with as many of the game's hashtags as fit in 100 characters, whole ones only. Instagram has them in its
  caption.
- `titled`: how many of `left` have a title. Below 8 the owner gets a Discord DM, at most one a day.
- `schedule`: what would be posted if nothing changed, worked out as if posting were on, so it is right while paused too. It ends
  with the first empty slot (`key` null) or after 14 days.
- `reels`: every reel never posted, newest first. `name` is the pipeline's working title. `title` is the one the post gets: `own_title`
  (what the owner typed), else `suggested_title` (the pipeline's idea); `""` = none. `version` is the newest version, the one a cover or file is for. `file` is null when none was started.
- `missing`: any of `release`, `approval` (both about the newest version), `title`, `cover`, `file`, `comments`, `held`.
- `posts`: the newest 50. `title`, `text`, `hashtags` and `cover` are what was sent to that platform. `text` on
  YouTube is the description exactly as saved, blank lines included, with no hashtags added. On Instagram it is the caption: the
  title, four lines with only `•`, then the game's hashtags, one line each and no description; without hashtags only the title.

### `GET /api/reels/{key}/posting` and `PATCH /api/reels/{key}/posting`

Both answer one object of `reels` above (for a posted reel too). The PATCH body is any of
`{"title": "He never saw it coming", "ai_made": true, "held": false}`. `title` is at most 100 characters (counted as JavaScript's
`length`), one line, no `<` or `>`. It is saved as `own_title`, also when it equals the suggestion; `""` removes it, so the
suggestion counts again.

### `PUT /api/reels/posting/texts`

Any of `description`, `hashtags`, `default_hashtags`, shaped as above; answers all three. `hashtags` replaces every list. A leading
`#` is dropped, so are repeats; at most 15 per list. A game without a list, or with an empty one, uses `default_hashtags`. Game
names match without regard to case. 400 when a platform would refuse a post: Instagram's caption (title and hashtags) takes at
most 2200 characters, 30 hashtags and 20 `@`; YouTube's description takes 5000 bytes, and neither it nor a title `<` or `>`. A
hashtag keeps its upper and lower case (`#REPO`).

### `PUT /api/reels/posting/enabled`

`{"enabled": true}`; answers `{"enabled": true}`. The same switch as `posting_enabled` in Settings. 409 `kind: "not_connected"`.

### `POST /api/reels/posting/accounts/{youtube|instagram}/check`

Asks the platform now whether the saved login works. It only reads, and never posts. YouTube: a fresh access token, then the
channel's name. Instagram: the username, and that every permission posting needs is granted. No body. Answers

```json
{"ok": false, "name": "DualBladeX", "checked_at": 1798600000.0, "error": "YouTube no longer accepts the saved login. Connect it again."}
```

- `ok` true: it works, `error` is null. False: a definite no, `error` says why. Null: not known (no answer, too many calls, YouTube's
  daily quota used up, or Meta did not list the permissions); this is not a lost login.
- Within 10 s of a platform's last check the last answer comes again and nothing is asked. A new login clears it, so the first
  check after connecting always asks.
- Not connected: `ok` false, `name` and `checked_at` null, and nothing is asked.

### `PUT /api/reels/{key}/versions/{version}/cover?s=12.4&x=0.5`

The body is the JPEG itself (`Content-Type: image/jpeg`, 1080x1920, sRGB, under 8 MB). `s` is the moment in the reel, `x` (0-1) where
the 9:16 window sits. Answers `{"changed": true, "cover": {...}}`. 409 `kind: "new_version"` with `version` when that is no longer
the newest one. A new version of the reel starts without a cover; both titles stay.

### `GET /api/reels/{key}/covers/{id}.jpg`

The `url` of a cover. The picture behind one address never changes.

### `POST /api/reels/posts/{id}/{platform}/posted` and `.../retry`

`platform`: `youtube` or `instagram`. Only for `failed` or `unsure`, else 409 `kind: "state"`. Both answer the post object.

- `posted`: "it is there". Body `{}` or `{"url": "https://www.instagram.com/reel/abc/"}`.
- `retry`: "it is not there, post it". Starts again from nothing within 30 seconds, also while paused, with the title, texts, cover
  and newest version as they are now. 409 `kind: "not_ready"` with `missing` when something is not there (`held` does not count).

### `GET /api/reels/posting/statistics`

The same JSON as the pipeline's `statistics` below.

### Screenshots of the apps' statistics

For what no API gives. Optional; nothing waits for them. All three answer or concern the `screenshots` list of a post, above.

- `POST /api/reels/posts/{id}/{platform}/screenshots`: the body is the picture itself, PNG, JPEG or WebP, under 10 MB. Answers
  `{"screenshots": [...]}`. At most 8 per posted reel, both platforms together (409 `kind: "full"`); the same picture twice counts
  once. 409 `kind: "state"` when the reel is not `done` on that platform.
- `GET /api/reels/posts/{id}/screenshots/{screenshot}`: the picture.
- `DELETE /api/reels/posts/{id}/screenshots/{screenshot}`: answers the list without it. What was read from it goes too.

`read_from_screenshot` is what the pipeline read off the picture. It is never mixed into a snapshot's `values`.

### Pipeline side (`X-Reels-Secret`)

**`GET /api/reels-agent/posting`**: `{"texts": {...}, "reels": [...], "owner_titles": [...]}`. The first two as above: what
still needs a title, a cover or a file. `owner_titles` is for learning how the owner writes: every reel with an `own_title`, posted
ones too, newest first, as `{"key": "2026-12-20-vod_3", "name": "Clutch", "game": "Valorant", "suggested": "He never saw it coming",
"own": "Blink and he is gone"}` (`suggested` is `""` when there was none).

**`PUT /api/reels-agent/reels/{key}/title`** with `{"title": "He never saw it coming"}` sets `suggested_title`, replacing the last
one, and answers the object of `reels`. Same rules as the owner's title (400), `""` removes it, 404 for an unknown reel. The
owner's own title is never touched and always wins.

**`PUT /api/reels-agent/reels/{key}/versions/{version}/cover?s=12.4&x=0.5`**: as the page's. A cover the owner chose for this version
is never replaced: 200 with `"changed": false` and the owner's cover.

**The posting file**, at most 300 MB, in parts of at most 50 MB:

1. `POST /api/reels-agent/reels/{key}/versions/{version}/file` with `{"sha256": "<of the whole file>", "size": 91234567}` answers
   `{"received": 0, "done": false}`. The same file again answers how far it got; another file starts over in its place.
2. `PUT /api/reels-agent/reels/{key}/versions/{version}/file?sha256=<same>&offset=<received>` with the raw bytes and a
   `Content-Length` answers `{"received": 52428800, "done": false}`. A part counts only once it is all there. `done` is true after
   the last one, when the whole file's sha256 was right.

After any other answer or none, do step 1 again and go on from `received`. 409 kinds: `new_version`, `start` (step 1 first),
`offset` (with `received`), `busy` (another part is still coming in), `posting` (a post is using the file), `posted` (no file
needed any more). 400 `kind: "sha256"`: the file arrived wrong and `received` is 0 again.

**`GET /api/reels-agent/statistics`**

```json
{"posts": [{"id": 4, "key": "2026-12-19-vod_1", "name": "Ace", "game": "Valorant", "slot_at": 1798518600.0,
  "platforms": {"youtube": {"state": "done", "...": "as in posts above",
    "snapshots": [{"age_h": 48, "taken_at": 1798691500.0, "values": {"views": 1200, "likes": null}}]}}}]}
```

Every post, newest first. `age_h`: 24, 48, 96, 168, 672. A value the platform did not give is `null`, never 0. What is missing is
asked again every hour, on Instagram for 24 hours and on YouTube for 6 days; `taken_at` is the last time it was asked. An age whose
time was over before it was ever asked (the hub was off, or the post is older than the 24 h snapshot, added 2027-01-02) stays `null`
on Instagram. On YouTube, Analytics is asked for it until it answers (every hour, 24 times at most), since its numbers end on that
age's day however late it is asked.

- YouTube `values`: `views`, `engagedViews`, `estimatedMinutesWatched`, `averageViewDuration` (seconds), `averageViewPercentage`,
  `likes`, `dislikes`, `comments`, `shares`, `subscribersGained`, `subscribersLost`, `videosAddedToPlaylists`, counted up to that age's
  day (Pacific time). YouTube Analytics is about 3 days late, so at first only `views`, `likes` and `comments` are there: the
  public counts, read once within 24 hours of the age. Everything else is `null` until Analytics has the channel's numbers of that
  day; its totals then replace the three, unless it says `null` or 0 views. If it is still behind after 6 days, what has views is
  taken as it is; if it gives no answer then, it is asked until it does, with the same limit of 24. Lists of rows, or `null`:
  `retention` (`elapsedVideoTimeRatio`, `audienceWatchRatio`, `relativeRetentionPerformance` and, if YouTube allows, `startedWatching`,
  `stoppedWatching`, `totalSegmentImpressions`), `traffic_sources` (`insightTrafficSourceType`), `countries` (`country`), `devices`
  (`deviceType`), `subscribed_status` (`subscribedStatus`), each with `views`, `engagedViews`, `estimatedMinutesWatched`, and
  `age_gender` (`ageGroup`, `gender`, `viewerPercentage`).
- Instagram `values`: `views`, `reach`, `likes`, `comments`, `shares`, `saved`, `total_interactions`, `ig_reels_avg_watch_time`,
  `ig_reels_video_view_total_time`, `reels_skip_rate`, `reposts`, `follows`. Its page says the last one is not given for reels,
  so expect `null`. There is no retention curve.

Each platform also has `nightly`, for now: see "Nightly numbers (temporary)" at the end.

**`GET /api/reels-agent/posts/{id}/screenshots/{screenshot}`**: the picture. **`PUT .../{screenshot}/values`** with
`{"values": {"skip_rate": 41.5}}` (any object) stores what was read from it as `read_from_screenshot`, replacing what was there.

### `GET /api/reels-media/{token}`

For Instagram, which fetches the cover itself (the video is sent to it); no session. Works (Range and HEAD too) only while that
post is running and at most 6 hours after it began; otherwise 404. While the stream is live it is slowed to `posting_live_mbps`.

### Deleting a reel

Refused with 409 `kind: "posting"` while a post of it is running. Its titles, cover and file go; its posts, statistics and
screenshots stay, so the same key uploaded again counts as posted and is never posted twice.

### For the code that talks to the platforms

`posting.set_step(fn)`, with `async fn(platform, job, ask) -> posting.Step`. One call does **one** thing at the platform and
returns `Step("running", data={...})`; `data` is saved before the next call and comes back in `job["data"]`. `wait_s` = not before
that many seconds. `ask` true means the last call's answer was lost (crash, exception, power cut): only ask the platform what
happened, change nothing there, and return `running` (safe to go on from `data`), `done`, `failed` or `unsure`. `data` can still be
`{}` then. An exception is a lost answer: it is asked about with growing waits, 6 times, then `unsure`. `failed` only when it is
certain nothing was published. `error` and `warning` are shown to the owner: no tokens in them. `posting.media_url(...)` makes
Instagram's link to the cover, and an upload sends `post_common.chunks(...)`, which calls `await posting.pace(len(chunk))` before
each chunk: that waits only while the stream is live.

**Instagram's video** is sent by the hub to `rupload.facebook.com` (`upload_type=resumable`), so Instagram never has to fetch it
over the owner's line while live. After a break or a restart it goes on from the `bytes_transferred` Instagram reports; six breaks
without getting further end the post as `failed`, not `unsure`: nothing can be public before the publish call. When Instagram
refuses the container or the video, a second container is made with the same cover, then a third with `thumb_offset` (the cover's
second, so without the owner's crop) and a warning. `share_to_feed` is not sent: a resumable upload does not support it. The token
goes only to `graph.facebook.com` and `rupload.facebook.com`; any other upload address is refused.

## Nightly numbers (temporary)

**Why.** Only while the retention experiments run (since 2027-01-02): the five snapshots stop at 28 days and are far apart, so a reel
that grows slowly or late is not seen. The page that uses these numbers is `experiments.md` in clip-pipeline. Everything is in
`reel_review/nightly.py`, with its own table `reel_nightly`; it does not touch the `snapshots`.

**What.** Both statistics routes give each platform of a post, beside `snapshots`, oldest first:

```json
"nightly": [{"day": "2026-12-29", "taken_at": 1798565400.0, "values": {"views": 310, "likes": 12, "comments": 0}}]
```

The numbers of every `done` post of any age, once per night from 23:00 India time. `day` is that evening's date, also when the hub
was off at 23:00 and asked later, until 05:00. Until then what got no answer is asked again every hour; a night without any answer
has no entry, so days can be missing, and nothing is ever filled in as 0. A post made after midnight begins with the next evening.
YouTube `values`: the public `views`, `likes`, `comments` of that moment. Instagram `values`: the same names as in the snapshots.
`null`: the platform refused it or does not show it; a name that is not there got no answer that night. `taken_at` is when the last
of the values came.

**How to remove it**, once the owner says the experiments are over:

1. Copy the last numbers from `GET /api/reels-agent/statistics` into clip-pipeline's `experiments.md`, and stop whatever there
   still reads `nightly`.
2. Delete `reel_review/nightly.py`.
3. Delete its two calls, each with the import line above it: in `work` of `reel_review/post_stats.py` and in `_post_view` of
   `reel_review/posting.py`.
4. Delete `tests/test_nightly.py`, and in `tests/test_posting_platforms.py` the import of `nightly` and the line of the `net`
   fixture that switches it off.
5. Delete this section and the line in "`GET /api/reels-agent/statistics`" that points here.
6. Run the whole suite, deploy, restart the hub.
7. Only then, and only after step 1: `DROP TABLE reel_nightly;` in `app.db`. Before the restart the old code would still use it.
