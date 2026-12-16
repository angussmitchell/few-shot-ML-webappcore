# Changelog

## 0.1.3 (2026-12-16)

Security
- Logins sent all at once can no longer get round the failed-login limit. Every one of them used to pass
  the ban check before any was counted (12 parallel guesses against a limit of 2 were all checked). Now
  an address gets one password check at a time, and a check holds one of its remaining tries while it
  runs (`Guard.reserve` / `Guard.release`); a login that arrives meanwhile gets 429 "wait a few
  seconds", which doesn't count as a failure. Bearer tokens (`check_bearer`) work the same way.
- At most `secure.PASSWORD_CHECKS` (4) scrypt checks run at once, so a flood of logins from many
  addresses can't use up the server's memory (16 MB each); a login that can't start one within
  5 seconds gets the same 429.

## 0.1.2 (2026-11-24)

- `python -m appcore.jobs` takes the jobs folder from `$APPCORE_JOBS_DIR` when none is given, so
  `deploy.sh` works for apps whose jobs aren't in /state/jobs (the sporophyte counter's are in /data/jobs).
- `deploy.sh` says whether a job is still running or the check itself failed.

## 0.1.1 (2026-11-24)

- `storage.file_lock` can be nested in one thread (it used to wait for itself), so an app can hold
  the lock around a bigger change that also calls `update_json` on the same file.

## 0.1.0 (2026-11-24)

First release as its own repository, from the copies in the sporophyte counter and the native grass
apps, with the fixes from the data and permissions review.

Security
- Login bodies are limited to 64 KB and never gzip; other bodies are inflated only up to a limit
  (a 50 KB gzip request could make the server build gigabytes in memory).
- Content-Length is checked (bad values 400, chunked 411, too large 413, unknown encodings 415).
- Cross-site POST, PUT and DELETE are refused (403) by both handlers; local apps also check the Host
  header (421), so a web page can't reach them through DNS rebinding.
- `storage.safe_join` for file names from outside (Google Drive, uploads, zips).
- Access tokens compared in constant time; handler sockets time out.

Data safety
- Atomic writes use a temp file of the writer's own and fsync; `update_json` does read-modify-write
  under a lock that holds across processes, so the web server and a job can't lose each other's changes.
- A damaged JSON file is moved aside and its `.bak` used, or an error raised; never replaced by an empty one.
- New `docstore`: SQLite documents with revisions (409 on a stale write) and history.
- New `Trash` instead of deleting, `staged_dir` for outputs built in one go.
- New `backup`: hard-linked snapshots with checksums, SQLite copied with its backup API.
- Jobs: drain and stop on SIGTERM (the running job saves and is marked to start again), no new jobs
  while stopping, `python -m appcore.jobs drain` for deploys, `on_interrupted` hook; status writes locked.
- Files are sent in pieces with Range and ETag support instead of read whole into memory.

Containers
- `appcore/docker/`: Debian 13 (python:3.12-slim-trixie, pinned digest) image template running as
  uid 1000, hardened compose settings (read-only root, no capabilities, limits, log rotation,
  health check, init), `deploy.sh` that waits for jobs. `/healthz` and `python -m appcore.health`.

Tooling
- `tools/vendor.py` and `appcore/_vendor.py`: vendor into an app with a VENDORED.json stamp and catch local edits.
