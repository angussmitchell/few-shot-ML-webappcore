#!/bin/sh
# Rebuild and restart an app without cutting off a job:
#
#   appcore/docker/deploy.sh SERVICE [--now] [--wait SECONDS]
#
# 1. builds the new image while the old container keeps serving;
# 2. asks the app to start no new jobs and waits for the running one (python -m appcore.jobs drain),
#    up to --wait seconds (default 6 hours); --now skips the wait (the job is asked to save and stop);
# 3. recreates the container (the new one takes jobs again) and waits for it to be healthy.
#
# Run it from the app's folder (next to docker-compose.yml). JOBS_DIR is the jobs folder inside the
# container (default /state/jobs).
set -eu
SERVICE=${1:?usage: deploy.sh SERVICE [--now] [--wait SECONDS]}
shift
NOW=0
WAIT=21600
while [ $# -gt 0 ]; do
  case "$1" in
    --now) NOW=1 ;;
    --wait) WAIT=${2:?}; shift ;;
    *) echo "unknown option $1" >&2; exit 2 ;;
  esac
  shift
done
JOBS_DIR=${JOBS_DIR:-/state/jobs}

echo "== building $SERVICE"
docker compose build "$SERVICE"

if [ "$NOW" = 0 ] && [ -n "$(docker compose ps -q "$SERVICE" 2>/dev/null)" ]; then
  echo "== waiting for running jobs (up to $WAIT s; Ctrl-C and run with --now to skip)"
  if ! docker compose exec -T "$SERVICE" python -m appcore.jobs drain "$JOBS_DIR" --timeout "$WAIT"; then
    docker compose exec -T "$SERVICE" python -m appcore.jobs resume "$JOBS_DIR" || true
    echo "a job is still running; nothing was restarted" >&2
    exit 3
  fi
fi

echo "== restarting $SERVICE"
docker compose up -d --no-deps "$SERVICE"

echo "== waiting for it to be healthy"
i=0
while [ $i -lt 60 ]; do
  state=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
          "$(docker compose ps -q "$SERVICE")" 2>/dev/null || echo unknown)
  case "$state" in
    healthy|running) echo "$SERVICE is $state"; exit 0 ;;
    unhealthy|exited|dead) echo "$SERVICE is $state:" >&2; docker compose logs --tail 40 "$SERVICE" >&2; exit 1 ;;
  esac
  i=$((i + 1))
  sleep 5
done
echo "$SERVICE didn't become healthy in 5 minutes" >&2
docker compose logs --tail 40 "$SERVICE" >&2
exit 1
