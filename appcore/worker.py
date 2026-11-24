"""The worker side of appcore.jobs: runs one job folder in its own process.

An app's `python -m <app> job <job_dir>` calls `run_job(job_dir, handlers)`, where
handlers maps a job type to `fn(spec, progress, cancel) -> result`. `progress(frac, msg)`
reports 0..1 progress; `cancel()` is True once the user asked to stop (raise
`Cancelled` to stop cleanly).

When the app shuts down (or the job is cancelled) the `cancel` file appears; a SIGTERM to the
worker process does the same, so a long job gets the chance to save a checkpoint and stop.
Status writes go through jsonio.update_json, so the web server and the worker never overwrite
each other's changes; progress is written without fsync, final states with it.
"""
from __future__ import annotations

import json
import signal
import time
import traceback
from pathlib import Path
from typing import Callable

from . import jsonio


class Cancelled(Exception):
    """Raised inside a job when cancel() becomes true."""


class JobStatus:
    """Writes status.json (and copies of it, e.g. into a run folder) at most every 0.7 s per message kind."""

    def __init__(self, job_dir: Path, mirrors: list[Path] | None = None):
        self.dir = Path(job_dir)
        self.mirrors = [Path(m) for m in (mirrors or [])]
        self.last = 0.0
        self.last_msg = ""

    def write(self, durable: bool = True, **kw):
        def change(cur):
            cur = cur if isinstance(cur, dict) else {}
            cur.update(kw)
            cur["updated"] = time.time()
            return cur

        cur = jsonio.update_json(self.dir / "status.json", change, default={}, durable=durable)
        for m in self.mirrors:
            try:
                jsonio.write_json(m, cur, durable=durable)
            except OSError as e:
                print(f"[worker] could not copy the status to {m}: {e}", flush=True)

    def progress(self, frac: float, msg: str):
        now = time.time()
        if now - self.last < 0.7 and msg.split(":")[0] == self.last_msg.split(":")[0]:
            return
        self.last, self.last_msg = now, msg
        print(f"[{frac * 100:5.1f}%] {msg}", flush=True)
        try:
            self.write(durable=False, state="running", progress=round(float(frac), 4), message=msg)
        except (OSError, ValueError) as e:  # a progress note must never stop the job
            print(f"[worker] could not save progress: {e}", flush=True)


def run_job(job_dir: str | Path, handlers: dict[str, Callable], mirrors: Callable[[str, dict], list[Path]] | None = None,
            after: dict[str, Callable] | None = None, cancelled: tuple[type, ...] = ()) -> int:
    """Run the job in job_dir with handlers[type]; returns the process exit code.

    mirrors(type, spec) -> extra status.json paths; after[type](spec, result) runs once the job succeeded
    (problems there are printed, never fail the job). `cancelled` adds app exception types meaning "stopped".
    """
    d = Path(job_dir)
    job = json.loads((d / "job.json").read_text(encoding="utf-8"))
    spec = job.get("spec") or {}
    jtype = job["type"]
    st = JobStatus(d, mirrors(jtype, spec) if mirrors else [])
    cancel = lambda: (d / "cancel").exists()  # noqa: E731

    def on_term(_signum, _frame):  # the app is stopping: ask the job to save and stop
        try:
            if not (d / "cancel").exists():
                (d / "cancel").write_text("shutdown")
        except OSError:
            pass

    try:
        signal.signal(signal.SIGTERM, on_term)
    except ValueError:  # not the main thread (tests)
        pass
    print(f"Job {job['id']} ({jtype}) started {time.strftime('%Y-%m-%d %H:%M:%S')}", flush=True)
    st.write(state="running", progress=0, message="Starting")
    try:
        fn = handlers.get(jtype)
        if fn is None:
            raise ValueError(f"unknown job type {jtype}")
        result = fn(spec, st.progress, cancel)
        if after and jtype in after:
            try:
                after[jtype](spec, result)
            except Exception:  # noqa: BLE001
                traceback.print_exc()
        st.write(state="done", progress=1.0, message="Finished", result=result, finished=time.time())
        print("Done.", flush=True)
        return 0
    except (Cancelled, KeyboardInterrupt, *cancelled):
        st.write(state="cancelled", message="Cancelled", finished=time.time())
        print("Cancelled.", flush=True)
        return 0
    except Exception as e:  # noqa: BLE001
        tb = traceback.format_exc()
        print(tb, flush=True)
        st.write(state="failed", message=f"{type(e).__name__}: {e}", error=tb[-4000:], finished=time.time())
        return 1
