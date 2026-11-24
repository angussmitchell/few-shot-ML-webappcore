# Running an app in Docker on Debian

Every app runs in a container from the same Debian 13 base (`python:3.12-slim-trixie`, pinned by
digest), as the unprivileged user `app` (uid 1000), on any host that runs Docker.

## The image: app.Dockerfile

Copy it to the app's `Dockerfile` and fill in the parts marked APP: the lock file, the code folders,
the port and the module. Python packages come from a lock file with hashes:

```sh
uv pip compile --generate-hashes --python-version 3.12 requirements.in -o requirements.lock
```

so a rebuild installs exactly what was tested. Model weights are not part of the image; the app
downloads them into /cache the first time they are needed.

## The service: compose.base.yml

The app's `docker-compose.yml` extends it:

```yaml
services:
  sporo:
    extends: { file: appcore/docker/compose.base.yml, service: app }
    build: .
    ports: ["127.0.0.1:8780:8000"]   # only this computer; the Cloudflare tunnel connects here
    volumes:
      - sporo-state:/state
      - sporo-data:/data
      - sporo-cache:/cache
      - ${SPORO_IMAGES:-./images}:/images:ro
    secrets: [session_secret]
volumes: { sporo-state: {}, sporo-data: {}, sporo-cache: {} }
secrets:
  session_secret: { file: ./secrets/session_secret }
```

It sets: `user: 1000:1000` (so `docker compose exec` can't leave root-owned files), a read-only root
file system with /tmp in memory, no Linux capabilities, `no-new-privileges`, memory and process
limits, rotated logs, `init: true`, and a 2-minute stop grace so jobs can save. The image's
HEALTHCHECK runs `python -m appcore.health`.

## Deploying: deploy.sh

```sh
appcore/docker/deploy.sh sporo            # build, wait for a running job, restart, check health
appcore/docker/deploy.sh sporo --now      # don't wait: the job is asked to save and stop
```

## Backups

Snapshot the state and data volumes every night to a volume on another disk, and copy that off the
machine (restic or rclone):

```sh
docker compose run --rm --entrypoint python -v /mnt/backupdisk/sporo:/backup sporo \
  -m appcore.backup snapshot --src state=/state --src data=/data --to /backup --prune
docker compose run --rm --entrypoint python -v /mnt/backupdisk/sporo:/backup sporo -m appcore.backup verify --to /backup
```

(The backup folder must belong to uid 1000: `sudo install -d -o 1000 -g 1000 /mnt/backupdisk/sporo`.)

`restore` only writes into a new folder, so a restore can't overwrite the live data by mistake.
