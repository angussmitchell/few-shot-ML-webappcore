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
# Run it from the app's folder (next to docker-compose.yml). The jobs folder inside the container is
# the image's $APPCORE_JOBS_DIR (default /state/jobs); JOBS_DIR=... here overrides it.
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
JOBS_DIR=${JOBS_DIR:-}

echo "== building $SERVICE"
docker compose build "$SERVICE"

if [ "$NOW" = 0 ] && [ -n "$(docker compose ps -q "$SERVICE" 2>/dev/null)" ]; then
  echo "== waiting for running jobs (up to $WAIT s; Ctrl-C and run with --now to skip)"
  # shellcheck disable=SC2086  # JOBS_DIR is empty or one path
  if docker compose exec -T "$SERVICE" python -m appcore.jobs drain $JOBS_DIR --timeout "$WAIT"; then
    :
  else
    code=$?
    docker compose exec -T "$SERVICE" python -m appcore.jobs resume $JOBS_DIR || true
    if [ "$code" = 3 ]; then
      echo "a job is still running after $WAIT s; nothing was restarted (run with --now to restart anyway)" >&2
    else
      echo "couldn't check the app's jobs (exit $code); nothing was restarted (run with --now to restart anyway)" >&2
    fi
    exit 3
  fi
fi

echo "== restarting $SERVICE"
# --force-recreate: a new container even when the image didn't change (it also clears the drain)
docker compose up -d --no-deps --force-recreate "$SERVICE"

echo "== waiting for it to be healthy"
i=0
while [ $i -lt 60 ]; do
  state=$(docker inspect --format '{{if .State.Health}}{{.State.Health.Status}}{{else}}{{.State.Status}}{{end}}' \
          "$(docker compose ps -q "$SERVICE")" 2>/dev/null || echo unknown)
  case "$state" in
    healthy|running)
      # shellcheck disable=SC2086
      docker compose exec -T "$SERVICE" python -m appcore.jobs resume $JOBS_DIR >/dev/null 2>&1 || true
      echo "$SERVICE is $state"; exit 0 ;;
    unhealthy|exited|dead) echo "$SERVICE is $state:" >&2; docker compose logs --tail 40 "$SERVICE" >&2; exit 1 ;;
  esac
  i=$((i + 1))
  sleep 5
done
echo "$SERVICE didn't become healthy in 5 minutes" >&2
docker compose logs --tail 40 "$SERVICE" >&2
exit 1
