# Prep tracker storage

`prep/prep_api.py` keeps the `/prep` interview-roadmap page's state: one JSON object the site owns, in table `prep_state` (one row) of `app.db`.
`GET /api/prep` -> `{rev, data}` (`{rev: 0, data: {}}` before the first save). `PUT /api/prep {rev, data}` saves and answers `{rev}` (rev + 1).
A `rev` that is not the stored one is a 409 `{error, rev, data}` with what is stored, so another device's save is never overwritten blindly.
`data` must be a JSON object of at most 512 KB, else 400. Admin only (403 for other roles, checked in the handler); no `OPEN_PATHS` entry.
