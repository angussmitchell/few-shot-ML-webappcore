"""Checks for appcore 0.1's safety parts (standard library only).

    python -m unittest discover -s tests
"""
import gzip
import http.client
import json
import multiprocessing
import os
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from appcore import (_vendor, auth, backup, bodies, docstore, envfile, health, httpbase, jobs, jsonio,  # noqa: E402
                     secure, storage)
from appcore.errors import ValidationError  # noqa: E402


# ---------------------------------------------------------------------------- bodies
class FakeFile:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def read(self, n):
        out = self.data[self.pos:self.pos + n]
        self.pos += len(out)
        return out


class BodyTests(unittest.TestCase):
    def read(self, data, headers, limit=1000, **kw):
        return bodies.read_body(FakeFile(data), headers, limit, **kw)

    def status(self, *a, **kw):
        with self.assertRaises(bodies.BodyError) as e:
            self.read(*a, **kw)
        return e.exception.status

    def test_lengths(self):
        self.assertEqual(self.read(b"abc", {"Content-Length": "3"}), b"abc")
        self.assertEqual(self.read(b"", {}), b"")
        self.assertEqual(self.status(b"abc", {"Content-Length": "-3"}), 400)
        self.assertEqual(self.status(b"abc", {"Content-Length": "3x"}), 400)
        self.assertEqual(self.status(b"a" * 2000, {"Content-Length": "2000"}), 413)
        self.assertEqual(self.status(b"abc", {"Transfer-Encoding": "chunked"}), 411)
        self.assertEqual(self.status(b"ab", {"Content-Length": "3"}), 400)  # cut short
        self.assertEqual(self.status(b"abc", {"Content-Length": "3", "Content-Encoding": "br"}), 415)

    def test_gzip_bomb_stops_at_the_limit(self):
        bomb = gzip.compress(b"\0" * (50 * 1024 * 1024))  # 50 MB of zeros in about 50 KB
        self.assertLess(len(bomb), 100_000)
        h = {"Content-Length": str(len(bomb)), "Content-Encoding": "gzip"}
        self.assertEqual(self.status(bomb, h, limit=200_000, inflated_limit=1_000_000), 413)
        self.assertEqual(self.status(bomb, h, limit=200_000, allow_gzip=False), 415)
        small = gzip.compress(b'{"a": 1}')
        self.assertEqual(self.read(small, {"Content-Length": str(len(small)), "Content-Encoding": "gzip"}), b'{"a": 1}')
        self.assertEqual(self.status(b"not gzip", {"Content-Length": "8", "Content-Encoding": "gzip"}), 400)


# ---------------------------------------------------------------------------- storage
def _bump(path, n):
    sys.path.insert(0, str(ROOT))
    from appcore import jsonio as j
    for _ in range(n):
        j.update_json(path, lambda d: d.update(n=d.get("n", 0) + 1), default={})


class StorageTests(unittest.TestCase):
    def test_safe_join(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            self.assertEqual(storage.safe_join(root, "a/b.jpg"), root / "a" / "b.jpg")
            self.assertEqual(storage.safe_join(root, "a\\b.jpg"), root / "a" / "b.jpg")
            for bad in ("../x", "a/../../x", "/etc/passwd", "C:/x", ".env", "a/.git/config", "a\x00b", "", "a/\nb",
                        "/".join("a" * 9)):
                with self.assertRaises(ValidationError, msg=bad):
                    storage.safe_join(root, bad)
            (root / "link").symlink_to("/etc")
            with self.assertRaises(ValidationError):
                storage.safe_join(root, "link/passwd")

    def test_atomic_write_keeps_mode_and_leaves_no_temp(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.json"
            storage.atomic_write(p, "one", mode=0o640)
            storage.atomic_write(p, b"two")
            self.assertEqual(p.read_text(), "two")
            self.assertEqual(p.stat().st_mode & 0o777, 0o640)

            def broken(f):
                f.write(b"half")
                raise RuntimeError("disk gone")

            with self.assertRaises(RuntimeError):
                storage.atomic_write(p, broken)
            self.assertEqual(p.read_text(), "two")
            self.assertEqual([x.name for x in Path(d).iterdir() if x.name.endswith(".tmp")], [])

    def test_update_json_across_processes_loses_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "count.json"
            ctx = multiprocessing.get_context("spawn")
            procs = [ctx.Process(target=_bump, args=(p, 40)) for _ in range(4)]
            for pr in procs:
                pr.start()
            threads = [threading.Thread(target=_bump, args=(p, 40)) for _ in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            for pr in procs:
                pr.join(60)
            self.assertEqual(jsonio.read_json(p)["n"], 8 * 40)

    def test_file_lock_can_be_nested(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.json"
            done = []

            def nested():
                with storage.file_lock(p):
                    jsonio.update_json(p, lambda v: {"n": 1}, default={})  # takes the same lock again
                    done.append(1)

            t = threading.Thread(target=nested)
            t.start()
            t.join(5)
            self.assertEqual(done, [1])

    def test_damaged_file_is_kept_and_backup_used(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "s.json"
            jsonio.write_json(p, {"v": 1})
            jsonio.write_json(p, {"v": 2}, backup=True)  # .bak has v1
            p.write_text('{"v": 2, "cut')
            self.assertEqual(jsonio.load_json(p, {}), {"v": 1})
            self.assertTrue(list(Path(d).glob("s.json.corrupt-*")))
            q = Path(d) / "t.json"
            q.write_text("{broken")
            with self.assertRaises(jsonio.DamagedFile):
                jsonio.update_json(q, lambda x: x, default={})
            self.assertTrue(list(Path(d).glob("t.json.corrupt-*")))  # never replaced by an empty one

    def test_tail_reads_only_the_end(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "log.txt"
            p.write_text("".join(f"line {i}\n" for i in range(100_000)))
            self.assertEqual(jsonio.tail(p, 2), "line 99998\nline 99999\n")

    def test_staged_dir(self):
        with tempfile.TemporaryDirectory() as d:
            dest = Path(d) / "out"
            with storage.staged_dir(dest) as part:
                (part / "a").write_text("1")
                self.assertFalse(dest.exists())
            self.assertEqual((dest / "a").read_text(), "1")
            with self.assertRaises(RuntimeError):
                with storage.staged_dir(dest) as part:
                    (part / "b").write_text("2")
                    raise RuntimeError
            self.assertEqual(sorted(x.name for x in dest.iterdir()), ["a"])  # the old one untouched

    def test_trash(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "data" / "ds1").mkdir(parents=True)
            (d / "data" / "ds1" / "img.jpg").write_bytes(b"jpg")
            t = storage.Trash(d / "trash", days=30)
            t.put(d / "data" / "ds1", kind="dataset")
            self.assertFalse((d / "data" / "ds1").exists())
            items = t.list()
            self.assertEqual(items[0]["kind"], "dataset")
            self.assertEqual(t.purge(), 0)
            t.restore(items[0]["entry"])
            self.assertEqual((d / "data" / "ds1" / "img.jpg").read_bytes(), b"jpg")
            t.put(d / "data" / "ds1")
            self.assertEqual(t.purge(days=-1), 1)
            self.assertEqual(t.list(), [])


# ---------------------------------------------------------------------------- docstore
def _doc_writer(path, n):
    sys.path.insert(0, str(ROOT))
    from appcore import docstore as ds
    s = ds.DocStore(path)
    for _ in range(n):
        s.update("c", "x", lambda d: d.update(n=d.get("n", 0) + 1), default={})


class DocStoreTests(unittest.TestCase):
    def test_revisions_history_and_conflicts(self):
        with tempfile.TemporaryDirectory() as d:
            s = docstore.DocStore(Path(d) / "state.db")
            a = s.put("labels", "img1", {"boxes": [1]})
            self.assertEqual(a["_rev"], 1)
            b = s.put("labels", "img1", {"boxes": [1, 2]}, rev=1)
            self.assertEqual(b["_rev"], 2)
            with self.assertRaises(docstore.Conflict) as e:
                s.put("labels", "img1", {"boxes": []}, rev=1)  # a stale tab
            self.assertEqual((e.exception.status, e.exception.current_rev), (409, 2))
            with self.assertRaises(docstore.Conflict):
                s.put("labels", "img1", {"boxes": []}, rev=0)  # "new" but it exists
            self.assertEqual(s.put("labels", "img1", {"boxes": [1, 2]})["_rev"], 2)  # unchanged: no new revision
            s.delete("labels", "img1")
            self.assertIsNone(s.get("labels", "img1"))
            hist = s.history("labels", "img1")
            self.assertGreaterEqual(len(hist), 2)
            s.revert("labels", "img1", 2)
            self.assertEqual(s.get("labels", "img1")["boxes"], [1, 2])
            with s.transaction():
                s.put("x", "1", {"a": 1})
                s.put("x", "2", {"a": 2})
            try:
                with s.transaction():
                    s.put("x", "3", {"a": 3})
                    raise RuntimeError
            except RuntimeError:
                pass
            self.assertEqual(sorted(s.ids("x")), ["1", "2"])
            s.backup_to(Path(d) / "copy.db")
            self.assertEqual(docstore.DocStore(Path(d) / "copy.db").get("x", "2")["a"], 2)

    def test_two_processes_lose_no_update(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "state.db"
            docstore.DocStore(p)
            ctx = multiprocessing.get_context("spawn")
            procs = [ctx.Process(target=_doc_writer, args=(p, 50)) for _ in range(3)]
            for pr in procs:
                pr.start()
            for pr in procs:
                pr.join(60)
            self.assertEqual(docstore.DocStore(p).get("c", "x")["n"], 150)


# ---------------------------------------------------------------------------- backup
class BackupTests(unittest.TestCase):
    def test_snapshot_verify_restore_prune(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            data = d / "data"
            (data / "photos").mkdir(parents=True)
            (data / "photos" / "a.jpg").write_bytes(os.urandom(5000))
            (data / "cache").mkdir()
            (data / "cache" / "big.bin").write_bytes(b"x" * 100)
            (data / "x.json.lock").write_text("")
            (data / ".x.json.123.abcd.tmp").write_text("half")
            store = docstore.DocStore(d / "state" / "state.db")
            store.put("k", "1", {"v": 1})
            quiet = lambda *a: None  # noqa: E731
            s1 = backup.snapshot({"data": data, "state": d / "state"}, d / "bk", exclude=("cache/*",),
                                 stamp="20261101-030000", log=quiet)
            m = json.loads((s1 / "manifest.json").read_text())
            self.assertIn("data/photos/a.jpg", m["files"])
            self.assertIn("state/state.db", m["files"])
            self.assertNotIn("data/cache/big.bin", m["files"])
            self.assertFalse(any(k.endswith((".lock", ".tmp")) for k in m["files"]))
            self.assertFalse(any(k.endswith(("-wal", "-shm")) for k in m["files"]))
            self.assertEqual(backup.verify(s1), [])
            con = sqlite3.connect(s1 / "state" / "state.db")  # a consistent copy of a live database
            self.assertEqual(con.execute("select count(*) from docs").fetchone()[0], 1)
            con.close()
            s2 = backup.snapshot({"data": data, "state": d / "state"}, d / "bk", exclude=("cache/*",),
                                 stamp="20261102-030000", log=quiet)
            self.assertEqual((s1 / "data/photos/a.jpg").stat().st_ino, (s2 / "data/photos/a.jpg").stat().st_ino)
            os.chmod(s2 / "data/photos/a.jpg", 0o644)
            (s2 / "data/photos/a.jpg").write_bytes(b"tampered")
            self.assertTrue(backup.verify(s2))
            out = backup.restore(s1, "state", d / "restored")
            self.assertEqual(docstore.DocStore(out / "state.db").get("k", "1")["v"], 1)
            with self.assertRaises(FileExistsError):
                backup.restore(s1, "state", d / "restored")
            for day in range(3, 20):
                backup.snapshot({"data": data}, d / "bk", stamp=f"202611{day:02d}-030000", log=quiet)
            removed = backup.prune(d / "bk", daily=3, weekly=2, monthly=1, log=quiet)
            kept = [x.name for x in backup.snapshots(d / "bk")]
            self.assertIn("20261119-030000", kept)
            self.assertLessEqual(len(kept), 6)
            self.assertTrue(removed)


# ---------------------------------------------------------------------------- jobs
WORKER = """import sys, time
sys.path.insert(0, {root!r})
from appcore.worker import run_job, Cancelled
from appcore import jsonio
def slow(spec, progress, cancel):
    for i in range(int(spec.get("n", 100))):
        if cancel():
            jsonio.write_json(spec["ckpt"], {{"saved_at": i}})
            raise Cancelled()
        time.sleep(0.1)
        progress(i / 100, f"step {{i}}")
    return {{"ok": True}}
sys.exit(run_job(sys.argv[1], {{"slow": slow}}))
"""


class JobStopTests(unittest.TestCase):
    def manager(self, d):
        script = d / "w.py"
        script.write_text(WORKER.format(root=str(ROOT)))
        return jobs.JobManager(d / "jobs", ("slow",), lambda jd: [sys.executable, str(script), str(jd)], cwd=d)

    def wait_state(self, m, jid, states, timeout=20):
        end = time.time() + timeout
        while time.time() < end:
            st = m.get(jid)["status"].get("state")
            if st in states:
                return st
            time.sleep(0.1)
        self.fail(f"{jid} never reached {states}")

    def test_stop_asks_the_job_to_save(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            m = self.manager(d)
            j = m.submit("slow", {"n": 1000, "ckpt": str(d / "ckpt.json")})
            queued = m.submit("slow", {"n": 5, "ckpt": str(d / "c2.json")})
            self.wait_state(m, j["id"], ("running",))
            time.sleep(0.5)
            t = time.time()
            self.assertTrue(m.stop(grace=10))
            self.assertLess(time.time() - t, 5)
            st = m.get(j["id"])["status"]
            self.assertEqual(st["state"], "cancelled")
            self.assertTrue(st.get("interrupted"))
            self.assertIn("restarted", st["message"])
            self.assertIn("saved_at", jsonio.read_json(d / "ckpt.json"))
            self.assertEqual(m.get(queued["id"])["status"]["state"], "queued")  # left for the next start
            with self.assertRaises(jobs.NotAccepting) as e:
                m.submit("slow", {})
            self.assertEqual(e.exception.status, 503)
            m.stop(grace=5)

    def test_drain_waits_and_outside_drain_blocks_new_jobs(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            m = self.manager(d)
            j = m.submit("slow", {"n": 8, "ckpt": str(d / "c.json")})
            self.wait_state(m, j["id"], ("running",))
            self.assertTrue(m.drain(timeout=20))
            self.assertEqual(m.get(j["id"])["status"]["state"], "done")
            m.resume()
            (d / "jobs" / jobs.DRAIN_FILE).write_text("x")  # what `python -m appcore.jobs drain` does
            with self.assertRaises(jobs.NotAccepting):
                m.submit("slow", {})
            self.assertEqual(jobs._states(d / "jobs")["draining"], True)
            self.assertEqual(jobs.main(["resume", str(d / "jobs")]), 0)
            self.assertTrue(m.submit("slow", {"n": 1, "ckpt": str(d / "c3.json")})["id"])
            self.assertTrue(m.drain(timeout=20))
            m.stop(grace=5)

    def test_interrupted_job_is_reported_on_start(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            jd = d / "jobs" / "slow_x"
            jd.mkdir(parents=True)
            jsonio.write_json(jd / "job.json", {"id": "slow_x", "type": "slow", "spec": {}})
            jsonio.write_json(jd / "status.json", {"state": "running"})
            seen = []

            class M(jobs.JobManager):
                def on_interrupted(self, jid, job):
                    seen.append(jid)

            (d / "w.py").write_text(WORKER.format(root=str(ROOT)))
            m = M(d / "jobs", ("slow",), lambda x: [sys.executable, str(d / "w.py"), str(x)], cwd=d, start=False)
            self.assertEqual(m.get("slow_x")["status"]["state"], "failed")
            self.assertEqual(seen, ["slow_x"])


# ---------------------------------------------------------------------------- HTTP
class Site(secure.SecureSite):
    prefix = "TEST"
    cookie = "t_session"


class FileHandler(secure.SecureHandler):
    log_tag = "[test]"
    data_file: Path = None

    def log_message(self, fmt, *args):
        pass

    def _api(self, method, path, query):
        if path == "/api/file":
            return self.send_file(self.data_file, download_name='a"b\r\n.bin')
        if path == "/api/echo" and method == "POST":
            return self._json(200, self._body())
        return self._json(404, {"error": "unknown endpoint"})


class SecureHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        (d / "web").mkdir()
        (d / "web" / "index.html").write_text("app")
        FileHandler.data_file = d / "data.bin"
        FileHandler.data_file.write_bytes(bytes(range(256)) * 10)
        env = d / "t.env"
        env.write_text(f"TEST_PASSWORD_HASH={auth.hash_password('pass-word-1')}\n")
        s = envfile.Settings(env, secure.prefixed_defaults("TEST"))
        cls.srv = secure.make_server(FileHandler, Site(s, d / "web", d / "state"), "127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls._sleep = secure.time.sleep
        secure.time.sleep = lambda s: None
        r, _ = cls.req(None, "POST", "/login", urllib.parse.urlencode({"password": "pass-word-1"}),
                       {"Content-Type": "application/x-www-form-urlencoded"})
        cls.sess = {"Cookie": r.getheader("Set-Cookie").split(";")[0]}

    @classmethod
    def tearDownClass(cls):
        secure.time.sleep = cls._sleep
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None):
        port = (self or SecureHttpTests).port
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request(method, path, body=body, headers={"X-Forwarded-For": "198.51.100.9", **(headers or {})})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def test_healthz_needs_no_login(self):
        r, data = self.req("GET", "/healthz")
        self.assertEqual((r.status, json.loads(data)), (200, {"ok": True}))
        ok, _ = health.check(f"http://127.0.0.1:{self.port}/healthz")
        self.assertTrue(ok)
        self.assertFalse(health.check(f"http://127.0.0.1:{self.port}/nothing")[0])

    def test_login_body_limits(self):
        form = {"Content-Type": "application/x-www-form-urlencoded"}
        big = "password=" + "x" * (secure.LOGIN_BODY + 10)
        self.assertEqual(self.req("POST", "/login", big, form)[0].status, 413)
        gz = gzip.compress(b"password=" + b"x" * 10_000_000)
        r, _ = self.req("POST", "/login", gz, {**form, "Content-Encoding": "gzip"})
        self.assertEqual(r.status, 415)
        self.assertEqual(self.req("POST", "/login", "x", {**form, "Content-Length": "-1"})[0].status, 400)

    def test_cross_site_refused(self):
        h = {**self.sess, "Content-Type": "application/json"}
        r, _ = self.req("POST", "/api/echo", "{}", {**h, "Origin": "https://evil.example"})
        self.assertEqual(r.status, 403)
        r, _ = self.req("POST", "/api/echo", "{}", {**h, "Origin": "null"})
        self.assertEqual(r.status, 403)
        r, _ = self.req("POST", "/api/echo", "{}", {**h, "Sec-Fetch-Site": "cross-site"})
        self.assertEqual(r.status, 403)
        r, _ = self.req("POST", "/login", "password=x", {"Origin": "https://evil.example",
                                                         "Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(r.status, 403)
        r, data = self.req("POST", "/api/echo", '{"a": 2}', {**h, "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual((r.status, json.loads(data)), (200, {"a": 2}))
        r, _ = self.req("POST", "/api/echo", '{"a": 2}', h)  # no Origin (curl, older clients)
        self.assertEqual(r.status, 200)

    def test_send_file_streams_ranges_and_etags(self):
        r, data = self.req("GET", "/api/file", headers=self.sess)
        self.assertEqual((r.status, len(data)), (200, 2560))
        self.assertEqual(r.getheader("Accept-Ranges"), "bytes")
        cd = r.getheader("Content-Disposition")
        self.assertNotIn("\r", cd)
        self.assertNotIn('a"b', cd)
        etag = r.getheader("ETag")
        r, data = self.req("GET", "/api/file", headers={**self.sess, "Range": "bytes=10-19"})
        self.assertEqual((r.status, data), (206, bytes(range(10, 20))))
        self.assertEqual(r.getheader("Content-Range"), "bytes 10-19/2560")
        r, data = self.req("GET", "/api/file", headers={**self.sess, "Range": "bytes=-5"})
        self.assertEqual((r.status, data), (206, bytes(range(251, 256))))
        r, _ = self.req("GET", "/api/file", headers={**self.sess, "Range": "bytes=9999-"})
        self.assertEqual(r.status, 416)
        r, data = self.req("GET", "/api/file", headers={**self.sess, "If-None-Match": etag})
        self.assertEqual((r.status, data), (304, b""))


class LocalHttpTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        (d / "index.html").write_text("home")

        class H(httpbase.BaseHandler):
            web_dir = d

            def log_message(self, *a):
                pass

            def _api(self, method, path, query):
                return self._json(200, {"method": method, "body": self._body() if method == "POST" else None})

        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, host=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest(method, path, skip_host=True)
        c.putheader("Host", host or f"127.0.0.1:{self.port}")
        for k, v in (headers or {}).items():
            c.putheader(k, v)
        data = (body or "").encode()
        c.putheader("Content-Length", str(len(data)))
        c.endheaders(data)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r.status, out

    def test_host_check_stops_dns_rebinding(self):
        self.assertEqual(self.req("GET", "/")[0], 200)
        self.assertEqual(self.req("GET", "/", host=f"localhost:{self.port}")[0], 200)
        self.assertEqual(self.req("GET", "/", host=f"app.localhost:{self.port}")[0], 200)
        self.assertEqual(self.req("GET", "/", host=f"evil.example:{self.port}")[0], 421)
        self.assertEqual(self.req("GET", "/healthz", host="evil.example")[0], 421)
        os.environ["APPCORE_ALLOWED_HOSTS"] = "labeler.lan"
        try:
            self.assertEqual(self.req("GET", "/", host="labeler.lan:8765")[0], 200)
        finally:
            del os.environ["APPCORE_ALLOWED_HOSTS"]

    def test_cross_site_post_refused(self):
        h = {"Content-Type": "application/json"}
        self.assertEqual(self.req("POST", "/api/x", "{}", {**h, "Origin": "https://evil.example"})[0], 403)
        st, body = self.req("POST", "/api/x", '{"a": 1}', {**h, "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual((st, json.loads(body)["body"]), (200, {"a": 1}))
        self.assertEqual(self.req("GET", "/healthz")[0], 200)


# ---------------------------------------------------------------------------- vendoring
@unittest.skipUnless(__import__("shutil").which("git"), "needs git")
class VendorTests(unittest.TestCase):
    def test_vendor_into_an_app_and_catch_local_edits(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            app = Path(d) / "app"
            app.mkdir()
            subprocess.run(["git", "init", "-q", str(app)], check=True)
            (app / "appcore").mkdir()
            (app / "appcore" / "old_module.py").write_text("# gone in this version\n")
            out = subprocess.run([sys.executable, str(ROOT / "tools" / "vendor.py"), "into", str(app), "--force"],
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertFalse((app / "appcore" / "old_module.py").exists())
            self.assertTrue((app / "appcore" / "docker" / "compose.base.yml").exists())
            self.assertTrue(os.access(app / "appcore" / "docker" / "deploy.sh", os.X_OK))
            self.assertEqual(_vendor.check(app), [])
            (app / "web" / "core" / "ui.js").write_text("// local edit\n")
            (app / "appcore" / "mine.py").write_text("")
            problems = _vendor.check(app)
            self.assertEqual(len(problems), 2)
            out = subprocess.run([sys.executable, str(ROOT / "tools" / "vendor.py"), "into", str(app)],
                                 capture_output=True, text=True)
            self.assertEqual(out.returncode, 1)  # refuses to throw the edit away


if __name__ == "__main__":
    unittest.main()
