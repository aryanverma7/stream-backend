# Reel ratings (`/reels`)

Friends rate clip-pipeline reels, with reasons, before they are posted. Code: `reel_review/reels_api.py`, roles in
`core/auth.py`, tests in `tests/test_reels.py`. Tables `reels`, `reel_versions`, `reel_ratings`, `reel_notes` in `app.db`;
the videos are in `reels/` beside `app.db` (git-ignored, **not** in the nightly backup: upload a lost file again).

## Setup

Settings > Reel ratings:

- **People who rate reels** (`reel_reviewer_usernames`): GitHub usernames. Removing one ends that person's access on their
  next request; the ratings they gave stay and still count.
- **Pipeline secret** (`reels_secret`, 12+ characters): the same value goes into clip-pipeline. Empty refuses every upload.

Then send friends `https://<hub>/reels`. They sign in with GitHub once (30 days).

## Who sees what

The admin and editor roles win over the reviewer list. A `reviewer` reaches `/reels`, `/api/reels`, `/auth/logout`, and the
flat finder while `flats_open_login` is on. The editor and flat-finder accounts get nothing here: they are "not listed".

**Ratings are blind.** Until the caller has rated a version, its `revealed` is false and `ratings` and `average` are `null`;
only the counts `rated` and `total` are sent. This holds per version (a new version is blind again) and on closed reels.
The admin sees everything at once. The admin's own rating has `owner: true` and is left out of `average`, `rated` and `total`.
`total` is everyone listed now plus anyone removed who had rated.

## Page API

JSON everywhere except the video, `Cache-Control: no-store`. Every error is `{"error": "<text to show>"}`, sometimes with
more keys. Times are Unix seconds. Session cookie, same origin.

| Status | Meaning for the page |
|---|---|
| 400 | Something in the form is wrong; show `error` |
| 401 | Session ended or name removed: keep the text, offer sign-in, then ask `me` again |
| 403 | Signed in, but not allowed here: ask `me` |
| 404 | No such reel, version or video file |
| 409 | `kind: "closed"`, or `kind: "new_version"` with the newest `version` |
| 413 | Too much text (over 256 KB) |
| 429 | Over 120 saves an hour; `retry_after` in seconds |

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

Oldest reel first. The fields describe the newest version, the one to rate.

```json
{"reels": [{
  "key": "2026-12-20-vod_3", "title": "Clutch", "type": "valorant", "open": true, "created_at": 1798000000.0,
  "version": 2, "duration_s": 30.5, "what_changed": "Shorter intro", "uploaded_at": 1798090000.0,
  "rated": 3, "total": 5, "average": null, "my_score": null, "status": "new_version"
}]}
```

`status`: `to_do`, `new_version` (the caller rated an older version, not this one), `done`. A reel with `open: false` can be
watched but not rated, so leave it out of "to do". `what_changed` is `""` for version 1.

### `GET /api/reels/{key}`

`versions` is newest first; the first one is the one to rate.

```json
{"key": "2026-12-20-vod_3", "title": "Clutch", "type": "valorant", "open": true, "created_at": 1798000000.0,
 "versions": [{
   "version": 2, "duration_s": 30.5, "size": 8123456, "what_changed": "Shorter intro", "uploaded_at": 1798090000.0,
   "video_url": "/api/reels/2026-12-20-vod_3/versions/2/video",
   "rated": 3, "total": 5, "mine": null, "revealed": false, "average": null, "ratings": null
 }, {
   "version": 1, "duration_s": 34.0, "size": 9123456, "what_changed": "", "uploaded_at": 1798000000.0,
   "video_url": "/api/reels/2026-12-20-vod_3/versions/1/video",
   "rated": 2, "total": 5, "revealed": true, "average": 6.5,
   "mine": {"name": "Asha", "owner": false, "score": 7, "reason": "Good hook", "would_share": true,
            "notes": [{"start_s": 22.5, "text": "Too long here"}], "updated_at": 1798001000.0},
   "ratings": [{"name": "bela", "owner": false, "score": 6, "reason": "Slow start", "would_share": false,
                "notes": [], "updated_at": 1798002000.0}]
 }]}
```

`ratings` never includes the caller's own (that is `mine`). `average` is `null` when hidden or when no friend has rated.

### `PUT /api/reels/{key}/versions/{version}/rating`

Creates or replaces the caller's whole rating, notes included (leaving `notes` out removes them).

```json
{"score": 7, "reason": "Good hook", "would_share": true, "notes": [{"start_s": 22.5, "text": "Too long here"}]}
```

`score` a whole number 1-10; `reason` required, up to 2000 characters; `would_share` true or false; up to 50 notes of up to
1000 characters each, `start_s` inside the video. Answers the version object above, now revealed, so no second request is needed.

Safe to retry: the same body again changes nothing and is a 200, even if the reel has closed or moved on since. Any other
change to a closed reel or an older version is a 409; the page keeps the text.

### `GET /api/reels/{key}/versions/{version}/video`

The mp4, with `Range` support (206, 416). A version's file never changes, so `video_url` can go straight into `<video src>`.

### `GET /api/reels/overview` (admin only)

The same JSON as `feedback` below.

## Pipeline API

Header `X-Reels-Secret`. Without the right one every route answers 401.

### `POST /api/reels-agent/reels/{key}/versions`

`key` is `<vod>_<row>` (letters, digits, `-`, `_`, with a `_` between non-empty parts of up to 60). Multipart form:
`title` (200 characters), `type` (40), `duration_s` (seconds, up to 600), `what_changed` (2000; required from version 2 on),
`file` (mp4, up to 40 MB; a QuickTime `.mov` is refused).

```bash
curl -H "X-Reels-Secret: $REELS_SECRET" -F title="Clutch" -F type=valorant -F duration_s=30.5 \
  -F what_changed="Shorter intro" -F file=@reel.mp4 "https://<hub>/api/reels-agent/reels/2026-12-20-vod_3/versions"
```

```json
{"key": "2026-12-20-vod_3", "version": 2, "sha256": "ab12...", "created": true, "open": true}
```

201 for a new version, which also updates the reel's title and type. The same file again (same sha256 on this reel, any
version) is a 200 with `created: false` and changes nothing, so a retry is safe. Uploading does not reopen a closed reel.
Export with `+faststart` so playback starts at once.

### `POST /api/reels-agent/reels/{key}/state`

`{"open": false}` closes, `{"open": true}` reopens. Answers `{"key": "...", "open": false}`.

### `GET /api/reels-agent/feedback`

```json
{"reels": [{
  "key": "2026-12-20-vod_3", "title": "Clutch", "type": "valorant", "open": true, "created_at": 1798000000.0,
  "not_rated": ["chen"],
  "versions": [{
    "version": 1, "sha256": "ab12...", "duration_s": 34.0, "size": 9123456, "what_changed": "", "uploaded_at": 1798000000.0,
    "video_url": "/api/reels/2026-12-20-vod_3/versions/1/video", "rated": 1, "total": 2, "average": 7.0,
    "ratings": [{"name": "Asha", "owner": false, "score": 7, "reason": "Good hook", "would_share": true,
                 "notes": [{"start_s": 22.5, "text": "Too long here"}], "updated_at": 1798001000.0}]
  }]
}]}
```

`not_rated` is about the newest version. Here `ratings` holds everyone, the owner included. For notes by time across people,
flatten `ratings[].notes` and sort by `start_s`.
