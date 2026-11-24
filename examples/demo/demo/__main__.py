"""A tiny app on appcore, used to test the Docker template: python -m demo serve | job DIR.

  GET  /api/whoami         uid, gid and whether / is writable
  POST /api/jobs           {"seconds": N} queues a job that counts to N and saves a checkpoint each second
  GET  /api/jobs           the jobs
"""
from __future__ import annotations

import os
import sys
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

from appcore import docstore, jobs, jsonio, worker
from appcore.httpbase import BaseHandler

STATE = Path(os.environ.get("DEMO_STATE", "/state"))
JOBS = STATE / "jobs"


def command(d: Path) -> list[str]:
    return [sys.executable, "-u", "-m", "demo", "job", str(d)]


def count(spec, progress, cancel):
    ckpt = Path(spec["checkpoint"])
    done = (jsonio.read_json(ckpt, {}) or {}).get("n", 0)
    for i in range(done, int(spec.get("seconds", 5))):
        if cancel():
            jsonio.write_json(ckpt, {"n": i, "saved": "on stop"})
            raise worker.Cancelled()
        time.sleep(1)
        jsonio.write_json(ckpt, {"n": i + 1})
        progress((i + 1) / spec["seconds"], f"counted {i + 1}")
    return {"n": int(spec.get("seconds", 5))}


class Manager(jobs.JobManager):
    def on_submit(self, jtype, jid, spec):
        spec["checkpoint"] = str(STATE / f"{jid}.ckpt.json")
        return spec


class Handler(BaseHandler):
    web_dir = Path(__file__).parent
    manager: Manager = None
    store: docstore.DocStore = None

    def _api(self, method, path, query):
        if path == "/api/whoami":
            try:
                Path("/probe").write_text("x")
                root_writable = True
            except OSError:
                root_writable = False
            return self._json(200, {"uid": os.getuid(), "gid": os.getgid(), "root_writable": root_writable})
        if path == "/api/jobs" and method == "POST":
            body = self._body()
            return self._json(200, self.manager.submit("count", {"seconds": int(body.get("seconds", 5))}))
        if path == "/api/jobs":
            return self._json(200, self.manager.list())
        if path == "/api/notes" and method == "POST":
            body = self._body()
            doc = self.store.put("note", body["id"], {"text": body["text"]}, rev=body.get("rev"))
            return self._json(200, {"rev": doc["_rev"]})
        return self._error(404, "not found")


def main(argv):
    cmd = argv[0] if argv else "serve"
    if cmd == "job":
        return worker.run_job(argv[1], {"count": count})
    STATE.mkdir(parents=True, exist_ok=True)
    Handler.manager = Manager(JOBS, ("count",), command, cwd=Path(__file__).parent.parent)
    Handler.store = docstore.DocStore(STATE / "demo.sqlite")
    port = int(os.environ.get("PORT", "8000"))
    srv = ThreadingHTTPServer(("0.0.0.0", port), Handler)
    jobs.install_signal_handlers(Handler.manager, srv, tag="[demo]")
    print(f"[demo] serving on {port} as uid {os.getuid()}", flush=True)
    srv.serve_forever()
    print("[demo] stopped", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
