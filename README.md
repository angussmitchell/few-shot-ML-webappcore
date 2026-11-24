# few-shot-ML-webappcore

The shared core ("appcore") of the few-shot ML web apps: the native grass apps (labeler, ML
workbench, region mapper, field site), the sporophyte counter and the family tree site. Python
standard library only, so it adds nothing to an app's dependencies.

Each app carries a copy of `appcore/` and `web/core/`, made by `tools/vendor.py`. This repository is
where they change; the apps never edit their copies (their tests check that).

## What it gives an app

| Part | What it does |
|---|---|
| `appcore/secure.py` | Password-protected site for the internet (behind Cloudflare): login page, signed session cookies, failed-login bans, security headers, cross-site refusal, streamed downloads with Range and ETag, `/healthz` |
| `appcore/httpbase.py` | App on your own computer or LAN: JSON helpers, static files, Host check (no DNS rebinding), Origin check, optional access token |
| `appcore/bodies.py` | Request bodies: Content-Length checks, gzip inflated only up to a limit |
| `appcore/storage.py` | `safe_join` for names from outside (uploads, Google Drive, zips), atomic writes with fsync, locks that hold across processes, staged folders, a trash instead of deleting |
| `appcore/jsonio.py` | JSON files: atomic writes, `update_json` (locked read-modify-write), damaged files kept aside instead of replaced |
| `appcore/docstore.py` | JSON documents in SQLite (WAL): revision checks (409 on a conflict), history, undo, consistent backups |
| `appcore/jobs.py`, `worker.py` | One-at-a-time background jobs in their own processes; on `docker stop` the running job is asked to save and stop, and a deploy can wait for it |
| `appcore/backup.py` | Hard-linked nightly snapshots with checksums: `snapshot`, `verify`, `restore`, `prune` |
| `appcore/health.py` | Container health check without curl |
| `appcore/auth.py`, `envfile.py` | scrypt password hashes, session cookies, API tokens, ban list; settings files git never sees |
| `appcore/docker/` | Debian 13 image template (pinned digest, non-root user), hardened compose settings, `deploy.sh` |
| `web/core/` | Browser modules: API client, charts, statistics, small UI helpers, base CSS |

## Data zones

Every app keeps the same zones, each on its own Docker volume (ext4), never on a folder shared from Windows:

| Zone | Mount | What | Rules |
|---|---|---|---|
| raw | `/data` | inputs: photos, imagery, uploads | written once, then read only; checksums in a manifest |
| state | `/state` | what people make: labels, datasets, settings | SQLite doc store or `update_json`; history kept |
| derived | `/data/derived` or `/state/runs` | models, predictions, exports | built in a staged folder, renamed when complete |
| scratch | `/scratch` | job working files | safe to lose |
| cache | `/cache` | downloaded model weights | safe to lose; never backed up |
| secrets | compose secrets | keys, password hashes | never in a data folder or in git |
| backup | `/backup` (another disk) | snapshots | `python -m appcore.backup`, plus an off-site copy |

## Using it in an app

```sh
git clone https://github.com/angussmitchell/few-shot-ML-webappcore
python few-shot-ML-webappcore/tools/vendor.py into ../sporophyte-counter   # copy and stamp VENDORED.json
python few-shot-ML-webappcore/tools/vendor.py check ../sporophyte-counter  # anything edited locally?
```

and in the app's tests:

```python
from appcore._vendor import check
assert check() == []
```

For the container, copy `appcore/docker/app.Dockerfile` to the app's `Dockerfile` and fill in the
parts marked APP, and extend `appcore/docker/compose.base.yml` from the app's `docker-compose.yml`
(see [appcore/docker/README.md](appcore/docker/README.md)).

## Tests

```sh
python -m unittest discover -s tests   # the core (any Linux with Python 3.12+)
sh tests/test_docker.sh                # the Docker template, with the demo app in examples/demo
```

The Docker test checks that the app runs as uid 1000 with a read-only root file system, that a
cross-site POST is refused, that `docker stop` during a job lets it save a checkpoint, that a
deploy waits for a running job, and that the data survives the container being recreated.
