"""Checks for the shared core (standard library only).

    python -m unittest tests.test_appcore
"""
import http.client
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import ThreadingHTTPServer
from pathlib import Path

from appcore import auth, envfile, httpbase, jobs, jsonio, secure
from appcore.errors import ValidationError


class JsonIOTests(unittest.TestCase):
    def test_roundtrip_and_ids(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a" / "b.json"
            jsonio.write_json(p, {"x": 1, "p": Path("/tmp")})
            self.assertEqual(jsonio.read_json(p), {"x": 1, "p": "/tmp"})
            self.assertEqual(jsonio.read_json(Path(d) / "missing.json", 7), 7)
            jsonio.append_jsonl(Path(d) / "log.jsonl", {"e": 1})
            jsonio.append_jsonl(Path(d) / "log.jsonl", {"e": 2})
            self.assertEqual([r["e"] for r in jsonio.read_jsonl(Path(d) / "log.jsonl")], [1, 2])
        self.assertTrue(jsonio.new_id("train").startswith("train_"))
        with self.assertRaises(KeyError):
            jsonio.safe_id("../x")


class EnvFileTests(unittest.TestCase):
    def test_get_set_secret(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "x.env"
            p.write_text("# comment\nA=1\nB='two'\n")
            s = envfile.Settings(p, {"C": "3", "A": "0"})
            self.assertEqual((s.get("A"), s.get("B"), s.get("C"), s.int("C")), ("1", "two", "3", 3))
            s.set("B", "changed")
            self.assertIn("# comment", p.read_text())
            self.assertEqual(envfile.Settings(p).get("B"), "changed")
            k = s.secret("KEY")
            self.assertEqual(k, envfile.Settings(p).secret("KEY"))  # made once, then kept


class JobTests(unittest.TestCase):
    def test_job_runs_in_its_own_process(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            script = d / "w.py"
            root = Path(__file__).resolve().parent.parent
            script.write_text(f"""import sys
sys.path.insert(0, {str(root)!r})
from appcore.worker import run_job, Cancelled
def hello(spec, progress, cancel):
    progress(0.5, "half way")
    if spec.get("fail"):
        raise RuntimeError("boom")
    return {{"echo": spec["x"]}}
sys.exit(run_job(sys.argv[1], {{"hello": hello}}))
""")
            seen = []

            class M(jobs.JobManager):
                def on_status(self, jid, job, status):
                    seen.append(status.get("state"))

            m = M(d / "jobs", ("hello",), lambda jd: [sys.executable, str(script), str(jd)], cwd=d)
            ok = m.submit("hello", {"x": 41})
            bad = m.submit("hello", {"x": 1, "fail": True})
            with self.assertRaises(ValueError):
                m.submit("nope", {})
            deadline = time.time() + 30
            while time.time() < deadline:
                states = [m.get(j["id"])["status"].get("state") for j in (ok, bad)]
                if all(s in jobs.FINAL for s in states):
                    break
                time.sleep(0.2)
            self.assertEqual(m.get(ok["id"])["status"]["result"], {"echo": 41})
            st = m.get(bad["id"])["status"]
            self.assertEqual(st["state"], "failed")
            self.assertIn("boom", st["message"])
            self.assertIn("queued", seen)
            self.assertIn("running", seen)


class GuardTests(unittest.TestCase):
    def test_reserve_holds_a_try(self):
        with tempfile.TemporaryDirectory() as d:
            g = auth.Guard(Path(d) / "bans.json", max_fails=2)
            ip = "203.0.113.20"
            self.assertEqual(g.reserve(ip), "ok")
            self.assertEqual(g.reserve(ip), "busy")             # one check at a time per address
            self.assertEqual(g.reserve("203.0.113.21"), "ok")   # other addresses aren't held up
            g.fail(ip)
            g.release(ip)
            self.assertEqual(g.reserve(ip), "ok")
            g.fail(ip)
            g.release(ip)
            self.assertEqual(g.reserve(ip), "banned")
            self.assertEqual(g.pending, {"203.0.113.21": 1})
            g.release("203.0.113.21")
            self.assertEqual(g.pending, {})
            v6 = "2001:db8:1:2::5"
            self.assertEqual(g.reserve(v6), "ok")
            self.assertEqual(g.reserve("2001:db8:1:2::99"), "busy")  # same /64


class MiniSite(secure.SecureSite):
    prefix = "TEST"
    cookie = "t_session"


class MiniHandler(secure.SecureHandler):
    log_tag = "[test]"

    def log_message(self, fmt, *args):
        pass

    def _api(self, method, path, query):
        if path == "/api/echo" and method == "POST":
            return self._json(200, self._body())
        if path == "/api/bad":
            raise ValidationError("bad input")
        if path == "/api/missing":
            raise KeyError("thing")
        return self._json(404, {"error": "unknown endpoint"})


class SecureSiteTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        d = Path(cls.tmp.name)
        (d / "web").mkdir()
        (d / "web" / "index.html").write_text("<h1>app</h1>")
        (d / "web" / "login.css").write_text("body{}")
        (d / "core").mkdir()
        (d / "core" / "ui.js").write_text("export const x = 1;")
        (d / "secret.txt").write_text("nope")
        env = d / "t.env"
        env.write_text(f"TEST_PASSWORD_HASH={auth.hash_password('pass-word-1')}\nTEST_MAX_FAILS=2\n")
        s = envfile.Settings(env, secure.prefixed_defaults("TEST"))
        MiniHandler.static_mounts = {"/core/": d / "core"}
        cls.srv = secure.make_server(MiniHandler, MiniSite(s, d / "web", d / "state"), "127.0.0.1", 0)
        cls.port = cls.srv.server_address[1]
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        cls._sleep = secure.time.sleep
        secure.time.sleep = lambda s: None

    @classmethod
    def tearDownClass(cls):
        secure.time.sleep = cls._sleep
        cls.srv.shutdown()
        cls.tmp.cleanup()

    def req(self, method, path, body=None, headers=None, ip="198.51.100.4"):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, body=body, headers={"X-Forwarded-For": ip, **(headers or {})})
        r = c.getresponse()
        data = r.read()
        c.close()
        return r, data

    def login(self, pw, ip="198.51.100.4"):
        return self.req("POST", "/login", urllib.parse.urlencode({"password": pw}),
                        {"Content-Type": "application/x-www-form-urlencoded"}, ip)

    def test_login_flow_and_api(self):
        self.assertEqual(self.req("GET", "/")[0].status, 303)
        self.assertEqual(self.req("GET", "/api/echo")[0].status, 401)
        self.assertEqual(self.req("GET", "/login.css")[0].status, 200)
        r, _ = self.login("pass-word-1")
        self.assertEqual(r.status, 303)
        cookie = r.getheader("Set-Cookie")
        self.assertTrue(cookie.startswith("t_session="))
        sess = {"Cookie": cookie.split(";")[0]}
        r, data = self.req("GET", "/", headers=sess)
        self.assertEqual((r.status, data), (200, b"<h1>app</h1>"))
        self.assertIn("private", r.getheader("Cache-Control"))
        self.assertIn("default-src 'self'", r.getheader("Content-Security-Policy"))
        r, data = self.req("POST", "/api/echo", json.dumps({"a": 1}), {**sess, "Content-Type": "application/json"})
        self.assertEqual(json.loads(data), {"a": 1})
        self.assertEqual(self.req("GET", "/api/bad", headers=sess)[0].status, 400)
        self.assertEqual(self.req("GET", "/api/missing", headers=sess)[0].status, 404)
        self.assertEqual(self.req("GET", "/core/ui.js", headers=sess)[1], b"export const x = 1;")
        self.assertEqual(self.req("GET", "/core/../secret.txt", headers=sess)[0].status, 404)
        self.assertEqual(self.req("GET", "/%2e%2e/secret.txt", headers=sess)[0].status, 404)

    def test_ban(self):
        ip = "198.51.100.66"
        self.assertEqual(self.login("wrong", ip)[0].status, 401)
        self.assertEqual(self.login("wrong", ip)[0].status, 429)
        self.assertEqual(self.login("pass-word-1", ip)[0].status, 429)

    def test_parallel_logins_cant_pass_the_limit(self):
        # Logins sent all at once used to pass the ban check before any was counted: with a limit of 2,
        # nearly all of them got their password checked.
        checked, real = [], auth.verify_password

        def slow(pw, stored):
            checked.append(pw)
            threading.Event().wait(0.2)
            return real(pw, stored)

        auth.verify_password = slow
        statuses = []

        def one(i):
            try:
                statuses.append(self.login(f"guess-{i}", "198.51.100.77")[0].status)
            except OSError:
                pass  # the listen queue is short; a refused connection checked nothing

        try:
            threads = [threading.Thread(target=one, args=(i,)) for i in range(12)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
        finally:
            auth.verify_password = real
        self.assertLessEqual(len(checked), 2)
        self.assertTrue(statuses and set(statuses) <= {401, 429})
        self.assertEqual(self.login("pass-word-1", "198.51.100.78")[0].status, 303)

    def test_busy_server_answers_429_without_counting_a_failure(self):
        site = self.srv.RequestHandlerClass.site
        sem, wait = site.password_checks, secure.PASSWORD_CHECK_WAIT
        site.password_checks = threading.BoundedSemaphore(1)
        site.password_checks.acquire()
        secure.PASSWORD_CHECK_WAIT = 0.05
        try:
            r, data = self.login("pass-word-1", "198.51.100.79")
            self.assertEqual(r.status, 429)
            self.assertEqual(r.getheader("Retry-After"), str(secure.RETRY_SECONDS))
            self.assertIn(b"Wait a few seconds", data)
        finally:
            site.password_checks, secure.PASSWORD_CHECK_WAIT = sem, wait
        self.assertIsNone(site.guard.banned("198.51.100.79"))
        self.assertEqual(self.login("pass-word-1", "198.51.100.79")[0].status, 303)


class LocalHandlerTests(unittest.TestCase):
    def test_static_mount_and_errors(self):
        with tempfile.TemporaryDirectory() as d:
            d = Path(d)
            (d / "web").mkdir()
            (d / "web" / "index.html").write_text("home")
            (d / "core").mkdir()
            (d / "core" / "charts.js").write_text("charts")

            class H(httpbase.BaseHandler):
                web_dir = d / "web"
                static_mounts = {"/core/": d / "core"}

                def log_message(self, *a):
                    pass

                def _api(self, method, path, query):
                    raise ValidationError("nope")

            srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            try:
                def get(path):
                    c = http.client.HTTPConnection("127.0.0.1", srv.server_address[1], timeout=10)
                    c.request("GET", path)
                    r = c.getresponse()
                    return r.status, r.read()
                self.assertEqual(get("/"), (200, b"home"))
                self.assertEqual(get("/core/charts.js"), (200, b"charts"))
                self.assertEqual(get("/core/../web/index.html")[0], 404)
                self.assertEqual(get("/api/x")[0], 400)
            finally:
                srv.shutdown()


if __name__ == "__main__":
    unittest.main()
