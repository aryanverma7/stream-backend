# Prep tracker storage

`prep/prep_api.py` keeps the `/prep` interview-roadmap page's state: one JSON object the site owns, in table `prep_state` (one row) of `app.db`.
`GET /api/prep` -> `{rev, data, canEdit}` (`{rev: 0, data: {}, canEdit}` before the first save); anyone may read it, `canEdit` is true only for the admin. `PUT /api/prep {rev, data}` saves and answers `{rev}` (rev + 1).
A `rev` that is not the stored one is a 409 `{error, rev, data}` with what is stored, so another device's save is never overwritten blindly.
`data` must be a JSON object of at most 512 KB, else 400. `/prep` and `/api/prep` are in `OPEN_PATHS` (the page is public, view only); `PUT` is admin only, checked in the handler (401 with no session, 403 for other roles).
