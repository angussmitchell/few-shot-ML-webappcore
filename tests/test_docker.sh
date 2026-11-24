#!/bin/sh
# End-to-end check of the Docker template with the demo app (needs Docker with compose):
#   sh tests/test_docker.sh
# Builds examples/demo, then checks: runs as uid 1000, root file system read only, /healthz healthy,
# a cross-site POST refused, `docker stop` during a job saves its checkpoint and marks it for a restart,
# `appcore.jobs drain` waits for a job, and a deploy-style restart keeps the data volume.
set -eu
cd "$(dirname "$0")/.."
C="docker compose -f examples/demo/docker-compose.yml"
URL=http://127.0.0.1:18000
fail() { echo "FAIL: $*" >&2; $C logs --tail 50 >&2 || true; $C down -v >/dev/null 2>&1 || true; exit 1; }
ok() { echo "ok - $*"; }
http() { python3 - "$@" <<'PY'
import json, sys, urllib.request
method, url = sys.argv[1], sys.argv[2]
data = sys.argv[3].encode() if len(sys.argv) > 3 else None
headers = {"Content-Type": "application/json"}
if len(sys.argv) > 4:
    headers["Origin"] = sys.argv[4]
req = urllib.request.Request(url, data=data, method=method, headers=headers)
op = urllib.request.build_opener(urllib.request.ProxyHandler({}))
try:
    with op.open(req, timeout=10) as r:
        print(r.status, r.read().decode())
except urllib.error.HTTPError as e:
    print(e.code, e.read().decode())
except OSError as e:  # not up yet
    print("000", type(e).__name__)
PY
}
wait_healthy() {
  i=0
  while [ $i -lt 40 ]; do
    s=$(docker inspect --format '{{.State.Health.Status}}' "$($C ps -q demo)" 2>/dev/null || echo none)
    [ "$s" = healthy ] && return 0
    i=$((i + 1)); sleep 1
  done
  return 1
}

$C down -v >/dev/null 2>&1 || true
$C up -d --build >/dev/null 2>&1 || fail "compose up"
# the health check runs every 30 s; ask for one now rather than waiting
i=0; until http GET $URL/healthz | grep -q '^200'; do i=$((i+1)); [ $i -gt 30 ] && fail "no /healthz"; sleep 1; done
$C exec -T demo python -m appcore.health >/dev/null || fail "health command"
ok "healthz answers and python -m appcore.health passes"

who=$(http GET $URL/api/whoami)
echo "$who" | grep -q '"uid": 1000' || fail "not uid 1000: $who"
echo "$who" | grep -q '"root_writable": false' || fail "root file system writable: $who"
ok "runs as uid 1000 with a read-only root file system"
[ "$($C exec -T demo id -u)" = 1000 ] || fail "docker compose exec is not uid 1000"
ok "docker compose exec runs as uid 1000 too"

r=$(http POST $URL/api/jobs '{"seconds": 2}' https://evil.example)
echo "$r" | grep -q '^403' || fail "cross-site POST not refused: $r"
ok "cross-site POST refused"

# a job, then docker stop in the middle: the job saves its checkpoint and is marked for a restart
r=$(http POST $URL/api/jobs '{"seconds": 60}')
echo "$r" | grep -q '^200' || fail "submit: $r"
sleep 4
t0=$(date +%s)
$C stop demo >/dev/null 2>&1
t1=$(date +%s)
[ $((t1 - t0)) -lt 15 ] || fail "stop took $((t1 - t0)) s (SIGTERM not handled?)"
$C logs demo 2>&1 | grep -q "SIGTERM: shutting down" || fail "no SIGTERM message"
$C start demo >/dev/null 2>&1
i=0; until http GET $URL/healthz | grep -q '^200'; do i=$((i+1)); [ $i -gt 30 ] && fail "no restart"; sleep 1; done
jobs=$(http GET $URL/api/jobs)
echo "$jobs" | grep -q '"state": "cancelled"' || fail "job not cancelled on stop: $jobs"
echo "$jobs" | grep -q 'restarted or updated' || fail "no restart message: $jobs"
ck=$($C exec -T demo sh -c 'cat /state/*.ckpt.json')
echo "$ck" | grep -q '"saved": "on stop"' || fail "checkpoint not saved on stop: $ck"
ok "docker stop took $((t1 - t0)) s; the job saved its checkpoint ($ck) and says to start it again"

# drain from outside waits for a short job, and blocks new ones meanwhile
http POST $URL/api/jobs '{"seconds": 6}' >/dev/null
sleep 2
$C exec -T demo python -m appcore.jobs drain /state/jobs --timeout 30 >/dev/null & dp=$!
sleep 1
r=$(http POST $URL/api/jobs '{"seconds": 1}')
echo "$r" | grep -q '^503' || fail "submit while draining: $r"
wait $dp || fail "drain failed"
jobs=$(http GET $URL/api/jobs)
echo "$jobs" | grep -q '"state": "done"' || fail "drained job didn't finish: $jobs"
ok "drain refused new jobs (503) and waited for the running one to finish"
$C up -d --force-recreate >/dev/null 2>&1
i=0; until http GET $URL/healthz | grep -q '^200'; do i=$((i+1)); [ $i -gt 30 ] && fail "no recreate"; sleep 1; done
r=$(http POST $URL/api/jobs '{"seconds": 1}')
echo "$r" | grep -q '^200' || fail "new container doesn't take jobs: $r"
[ "$(http GET $URL/api/jobs | grep -o '"id"' | wc -l)" -ge 3 ] || fail "jobs lost across recreate"
ok "a recreated container takes jobs again and still has the old ones (named volume)"

# revision conflicts on the doc store
http POST $URL/api/notes '{"id": "n1", "text": "a"}' | grep -q '"rev": 1' || fail "note put"
r=$(http POST $URL/api/notes '{"id": "n1", "text": "b", "rev": 0}')
echo "$r" | grep -q '^409' || fail "stale write not refused: $r"
ok "a stale write is refused with 409"

wait_healthy && ok "docker reports the container healthy" || echo "note: health status not yet 'healthy' (30 s interval)"
$C down -v >/dev/null 2>&1
echo "all Docker checks passed"
