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

**Never sent to a reviewer**: owner comments, the pipeline's replies, verdicts, `released_at`. The owner's *rating* of a released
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
  "rated": 3, "total": 5, "average": null, "my_score": null, "status": "new_version"
}]}
```

`status`: `to_do`, `new_version` (the caller rated an older version, not this one), `done`. A reel with `open: false` can be
watched but not rated by friends, so leave it out of "to do". `what_changed` is `""` for version 1. The admin's rows also
have `released_at` (`null` = in testing); the admin's home is better served by `GET /api/reels/home`.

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
