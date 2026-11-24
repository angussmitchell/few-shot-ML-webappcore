"""Shared core for the web apps: the native grass apps (labeler, ML workbench, region mapper, field
site), the sporophyte counter and the family tree site. Standard library only.

Each app carries a copy of this folder and of web/core/, made by tools/vendor.py in the appcore
repository (https://github.com/angussmitchell/few-shot-ML-webappcore). Don't edit the copies: change appcore,
then vendor it into every app. `appcore/VENDORED.json` says which version an app has.

Serving
  httpbase.py  apps on your own computer or LAN: JSON helpers, static files and mounts, Host and
               Origin checks (no DNS rebinding or cross-site posts), an optional access token
  secure.py    password-protected sites on the internet (behind Cloudflare): login page, signed
               session cookies, failed-login bans, trusted-proxy client address, security headers,
               cross-site refusal, streamed downloads with Range, /healthz
  bodies.py    request bodies: Content-Length checks, gzip inflated only up to a limit
  auth.py      password hashing (scrypt), session cookies, API tokens, ban list
  envfile.py   KEY=value settings files that git never sees
  health.py    `python -m appcore.health`: the container health check

Data
  storage.py   safe_join for outside names, atomic writes, cross-process locks, staged folders,
               a trash instead of deleting
  jsonio.py    JSON files: atomic writes, locked read-modify-write, damaged files kept aside
  docstore.py  SQLite (WAL) documents with revision checks (409 on a conflict) and history
  backup.py    `python -m appcore.backup`: hard-linked snapshots with checksums, verify, restore, prune

Jobs
  jobs.py      one-at-a-time background job queue; each job runs in its own Python process;
               drains and stops cleanly when the container stops
  worker.py    the job side of that queue: progress, cancel, result, errors

  errors.py    ValidationError (answered as 400, or its .status)
  _vendor.py   checks that an app's copy matches what was vendored

The shared browser modules live in web/core/ (charts, statistics, API client, small UI helpers).
Each app serves them at /core/.

Keep this package free of anything app-specific.
"""

__version__ = "0.1.1"
