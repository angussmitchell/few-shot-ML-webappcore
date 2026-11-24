"""Background job queue for the web apps. Standard library only.

Each job runs in its own Python process, one at a time, so long training runs never block the web
server and a crash can't take it down. Progress is exchanged through small JSON files in the job
folder, always changed under a lock that holds across processes (jsonio.update_json):

  <jobs_dir>/<job_id>/job.json     {id, type, spec, created}
  <jobs_dir>/<job_id>/status.json  state, progress 0..1, message, result / error
  <jobs_dir>/<job_id>/output.log   the worker's console output
  <jobs_dir>/<job_id>/cancel       created to ask the worker to stop

The worker side is appcore.worker. An app makes a JobManager with its jobs folder, its job types and
the command that runs one job folder, e.g.
    JobManager(paths.jobs_dir, ("train", "predict"), lambda d: [python, "-u", "-m", "myapp", "job", str(d)], cwd=ROOT)
and may subclass it: `on_submit` prepares a job, `on_status` reacts to status changes, `on_interrupted`
cleans up after a job that was cut off (e.g. moves its half-written outputs to the trash).

Stopping without losing work (a redeploy, `docker stop`):

  drain(timeout)      take no new jobs, wait for the running one to finish  (the app's `drain` command)
  stop(grace)         take no new jobs, ask the running one to stop (it saves what it can), wait up to
                      `grace` seconds, then end it; queued jobs stay queued for the next start
  install_signal_handlers(manager, server)   SIGTERM / SIGINT -> stop(), then shut the web server down

In Docker, compose runs the app with `init: true` and a stop_grace_period longer than the grace
($APPCORE_STOP_GRACE, default 90 s); the signal handlers make SIGTERM work even as PID 1.

A deploy can also wait for a running job from outside the app process (appcore/docker/deploy.sh):

  python -m appcore.jobs status [jobs_dir]              what is running and queued
  python -m appcore.jobs drain  [jobs_dir] [--timeout S] no new jobs start (a DRAINING file), wait for the running one
  python -m appcore.jobs resume [jobs_dir]              take jobs again (also happens when the app restarts)

jobs_dir defaults to $APPCORE_JOBS_DIR (set it in the app's image), else /state/jobs.
"""
from __future__ import annotations

import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable

from . import jsonio
from .errors import ValidationError

FINAL = ("done", "failed", "cancelled")
DRAIN_FILE = "DRAINING"
SHUTDOWN_MSG = "Stopped because the app was restarted or updated. Start it again when the app is back."


class NotAccepting(ValidationError):
    """The app is shutting down or draining: no new jobs (answered with 503)."""

    def __init__(self, message: str = "The app is about to restart for an update, so it isn't taking new jobs. "
                                      "Try again in a few minutes."):
        super().__init__(message)
        self.status = 503


def venv_python(root: Path) -> Path | None:
    """The project's .venv Python, if there is one (running outside a container)."""
    p = Path(root) / ".venv" / "bin" / "python"
    return p if p.exists() else None


def stop_grace() -> float:
    try:
        return max(5.0, float(os.environ.get("APPCORE_STOP_GRACE", "90")))
    except ValueError:
        return 90.0


class JobManager:
    def __init__(self, jobs_dir: Path | Callable[[], Path], job_types: tuple[str, ...],
                 command: Callable[[Path], list[str]], cwd: Path, thread_name: str = "jobs", start: bool = True):
        self._jobs_dir = jobs_dir
        self.job_types = tuple(job_types)
        self.command = command
        self.cwd = Path(cwd)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self._proc: subprocess.Popen | None = None
        self._current: str | None = None
        self.accepting = True
        self._stopping = False
        try:  # a new start takes jobs again
            (self.jobs_dir() / DRAIN_FILE).unlink()
        except FileNotFoundError:
            pass
        self._recover()
        if start:
            threading.Thread(target=self._loop, daemon=True, name=thread_name).start()

    # ------------------------------------------------------------ app hooks
    def on_submit(self, jtype: str, jid: str, spec: dict) -> dict:
        """Called before a job is queued; may change and must return the spec."""
        return spec

    def on_status(self, jid: str, job: dict, status: dict) -> None:
        """Called after every status change (e.g. to mirror it into a run folder)."""

    def on_interrupted(self, jid: str, job: dict) -> None:
        """Called at start-up for a job that was running when the app last stopped without finishing it."""

    # ------------------------------------------------------------ folders
    def jobs_dir(self) -> Path:
        d = Path(self._jobs_dir() if callable(self._jobs_dir) else self._jobs_dir)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def job_dir(self, jid: str) -> Path:
        if not jid or any(c in jid for c in "/\\.:\x00"):
            raise KeyError(jid)
        return self.jobs_dir() / jid

    # ------------------------------------------------------------ queue
    def _recover(self):
        for d in self.jobs_dir().iterdir():
            if not d.is_dir():
                continue
            st = jsonio.read_json(d / "status.json", {}) or {}
            if st.get("state") == "running":
                self._set(d.name, {"state": "failed", "message": "Interrupted: the app stopped while this was running.",
                                   "interrupted": True, "finished": time.time()})
                try:
                    self.on_interrupted(d.name, jsonio.read_json(d / "job.json", {}) or {})
                except Exception as e:  # noqa: BLE001
                    print(f"[jobs] clean-up after {d.name} failed: {e}", flush=True)

    def _set(self, jid: str, status: dict):
        d = self.job_dir(jid)

        def change(cur):
            cur = cur if isinstance(cur, dict) else {}
            cur.update(status)
            cur["updated"] = time.time()
            return cur

        cur = jsonio.update_json(d / "status.json", change, default={})
        job = jsonio.read_json(d / "job.json", {}) or {}
        self.on_status(jid, job, cur)

    def submit(self, jtype: str, spec: dict, prefix: str | None = None) -> dict:
        if jtype not in self.job_types:
            raise ValueError(f"unknown job type {jtype}")
        if not self.accepting or self.draining_from_outside():
            raise NotAccepting()
        jid = jsonio.new_id(prefix or jtype)
        spec = dict(spec or {})
        spec["created"] = time.strftime("%Y-%m-%d %H:%M:%S")
        spec = self.on_submit(jtype, jid, spec)
        d = self.job_dir(jid)
        d.mkdir(parents=True, exist_ok=True)
        jsonio.write_json(d / "job.json", {"id": jid, "type": jtype, "spec": spec, "created": spec["created"]})
        self._set(jid, {"state": "queued", "progress": 0, "message": "Waiting to start", "created": time.time()})
        self._wake.set()
        return self.get(jid)

    def get(self, jid: str, log_lines: int = 40) -> dict:
        d = self.job_dir(jid)
        job = jsonio.read_json(d / "job.json")
        if not job:
            raise KeyError(jid)
        st = jsonio.read_json(d / "status.json", {}) or {}
        return {**job, "status": st, "log": jsonio.tail(d / "output.log", log_lines) if log_lines else ""}

    def list(self, limit: int = 60) -> list[dict]:
        out = []
        for d in sorted((p for p in self.jobs_dir().iterdir() if p.is_dir()), reverse=True)[:limit]:
            try:
                out.append(self.get(d.name, log_lines=0))
            except KeyError:
                continue
        return out

    def busy(self) -> bool:
        return self._current is not None

    def running(self) -> str | None:
        return self._current

    def cancel(self, jid: str, reason: str = "1") -> dict:
        d = self.job_dir(jid)
        st = jsonio.read_json(d / "status.json", {}) or {}
        if st.get("state") == "queued":
            self._set(jid, {"state": "cancelled", "message": "Cancelled before it started"})
        elif st.get("state") == "running":
            (d / "cancel").write_text(reason)
            proc = self._proc

            def hard_stop():
                time.sleep(15)
                if self._current == jid and proc and proc.poll() is None:
                    proc.terminate()

            if reason != "shutdown":  # stop() handles its own timing
                threading.Thread(target=hard_stop, daemon=True).start()
        return self.get(jid)

    def delete(self, jid: str) -> None:
        st = jsonio.read_json(self.job_dir(jid) / "status.json", {}) or {}
        if st.get("state") in ("running", "queued"):
            raise ValueError("Cancel the job first.")
        shutil.rmtree(self.job_dir(jid), ignore_errors=True)

    def prune(self, days: float = 60) -> int:
        """Remove finished job folders older than `days` (their logs). Returns how many."""
        limit = time.time() - days * 86400
        n = 0
        for d in self.jobs_dir().iterdir():
            st = jsonio.read_json(d / "status.json", {}) or {}
            if st.get("state") in FINAL and (st.get("finished") or st.get("updated") or time.time()) < limit:
                shutil.rmtree(d, ignore_errors=True)
                n += 1
        return n

    # ------------------------------------------------------------ stopping
    def draining_from_outside(self) -> bool:
        """True while `python -m appcore.jobs drain` is waiting for this app's jobs."""
        return (self.jobs_dir() / DRAIN_FILE).exists()

    def drain(self, timeout: float | None = None) -> bool:
        """Take no new jobs and wait (up to timeout seconds, None = for ever) for the running one to end.
        True when nothing is running. Queued jobs stay queued."""
        with self._lock:  # after this the loop can't pick up another job
            self.accepting = False
            self._stopping = True
        return self._idle.wait(timeout)

    def resume(self) -> None:
        """Take jobs again after drain()."""
        self.accepting = True
        self._stopping = False
        self._wake.set()

    def stop(self, grace: float | None = None) -> bool:
        """Take no new jobs; ask the running job to stop and wait up to `grace` seconds, then end it.
        True if it stopped by itself."""
        grace = stop_grace() if grace is None else grace
        with self._lock:
            self.accepting = False
            self._stopping = True
            jid, proc = self._current, self._proc
        if not jid:
            return True
        if not proc:  # chosen but not started: _run puts it back in the queue
            return self._idle.wait(10)
        print(f"[jobs] stopping: asking {jid} to save and stop (up to {grace:.0f} s)", flush=True)
        self.cancel(jid, "shutdown")
        if self._idle.wait(grace):
            return True
        if proc.poll() is None:
            print(f"[jobs] {jid} didn't stop in time: ending it", flush=True)
            proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        self._idle.wait(15)
        return False

    # ------------------------------------------------------------ worker
    def _next(self) -> str | None:
        queued = []
        for d in self.jobs_dir().iterdir():
            st = jsonio.read_json(d / "status.json", {}) or {}
            if st.get("state") == "queued":
                queued.append((st.get("created", 0), d.name))
        return min(queued)[1] if queued else None

    def _loop(self):
        while True:
            jid = None
            with self._lock:  # choosing a job and marking it current is one step for drain() and stop()
                if not self._stopping and not self.draining_from_outside():
                    try:
                        jid = self._next()
                    except OSError:
                        pass
                if jid:
                    self._idle.clear()
                    self._current = jid
            if not jid:
                self._wake.wait(3)
                self._wake.clear()
                continue
            self._run(jid)

    def _run(self, jid: str):
        d = self.job_dir(jid)
        self._idle.clear()
        self._current = jid
        try:
            self._set(jid, {"state": "running", "progress": 0, "message": "Starting", "started": time.time()})
            env = {**os.environ, "PYTHONIOENCODING": "utf-8", "PYTHONUNBUFFERED": "1"}
            try:
                with open(d / "output.log", "a", encoding="utf-8") as log:
                    with self._lock:  # stop() either sees the process, or we see that it was called
                        if self._stopping:
                            self._set(jid, {"state": "queued", "message": "Waiting to start"})
                            return
                        self._proc = subprocess.Popen(self.command(d), cwd=str(self.cwd), stdout=log,
                                                      stderr=subprocess.STDOUT, env=env)
                    code = self._proc.wait()
            except OSError as e:
                code = -1
                self._set(jid, {"state": "failed", "message": f"Could not start Python: {e}"})
            st = jsonio.read_json(d / "status.json", {}) or {}
            reason = ""
            try:
                reason = (d / "cancel").read_text().strip()
            except OSError:
                pass
            if reason == "shutdown":
                self._set(jid, {"state": "cancelled", "message": SHUTDOWN_MSG, "interrupted": True})
            elif st.get("state") not in FINAL:
                if reason:
                    self._set(jid, {"state": "cancelled", "message": "Cancelled"})
                else:
                    self._set(jid, {"state": "failed", "message": f"Worker exited with code {code}. See the log.",
                                    "error": jsonio.tail(d / "output.log", 30)})
            self._set(jid, {"finished": time.time()})
        finally:
            self._proc = None
            self._current = None
            self._idle.set()


def python_for(root: Path) -> str:
    v = venv_python(root)
    return str(v) if v else sys.executable


def install_signal_handlers(manager: JobManager | None = None, server=None, grace: float | None = None,
                            tag: str = "[app]") -> None:
    """On SIGTERM or SIGINT: stop the job queue gracefully, then shut the HTTP server down.

    Call it from the main thread before serving. `server` is anything with .shutdown()
    (an http.server ThreadingHTTPServer)."""
    done = threading.Event()

    def go(signum, _frame):
        if done.is_set():
            return
        done.set()
        print(f"{tag} {signal.Signals(signum).name}: shutting down", flush=True)

        def work():
            if manager is not None:
                manager.stop(grace)
            if server is not None:
                server.shutdown()

        threading.Thread(target=work, name="shutdown", daemon=True).start()

    signal.signal(signal.SIGTERM, go)
    signal.signal(signal.SIGINT, go)


# ---------------------------------------------------------------------------- command line
def _states(jobs_dir: Path) -> dict:
    out = {"running": [], "queued": [], "draining": (Path(jobs_dir) / DRAIN_FILE).exists()}
    if Path(jobs_dir).is_dir():
        for d in sorted(Path(jobs_dir).iterdir()):
            st = (jsonio.read_json(d / "status.json", {}) or {}) if d.is_dir() else {}
            if st.get("state") in ("running", "queued"):
                out[st["state"]].append({"id": d.name, "progress": st.get("progress"), "message": st.get("message")})
    return out


def main(argv: list[str] | None = None) -> int:
    import argparse
    import json as _json

    ap = argparse.ArgumentParser(prog="python -m appcore.jobs")
    ap.add_argument("cmd", choices=("status", "drain", "resume"))
    ap.add_argument("jobs_dir", nargs="?", default=os.environ.get("APPCORE_JOBS_DIR") or "/state/jobs")
    ap.add_argument("--timeout", type=float, default=6 * 3600, help="drain: give up after this many seconds")
    a = ap.parse_args(argv)
    d = Path(a.jobs_dir)
    if a.cmd == "status":
        print(_json.dumps(_states(d), indent=1))
        return 0
    if a.cmd == "resume":
        try:
            (d / DRAIN_FILE).unlink()
        except FileNotFoundError:
            pass
        print("taking jobs again")
        return 0
    d.mkdir(parents=True, exist_ok=True)
    (d / DRAIN_FILE).write_text(time.strftime("%Y-%m-%d %H:%M:%S"))
    end = time.time() + a.timeout
    last = None
    while True:
        st = _states(d)
        if not st["running"]:
            print(f"no job running ({len(st['queued'])} queued; they start again after the restart)", flush=True)
            return 0
        if time.time() > end:
            print("still running after the timeout: run `resume` to take jobs again, or stop anyway", flush=True)
            return 3
        r = st["running"][0]
        note = f"waiting for {r['id']}: {r.get('message') or ''}"
        if note != last:
            print(note, flush=True)
            last = note
        time.sleep(5)


if __name__ == "__main__":
    sys.exit(main())
