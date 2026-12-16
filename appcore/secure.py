"""A password-protected website, safe to put on the internet behind Cloudflare. Standard library only.

Built from the field site's server, so the field site and the sporophyte site share it.
Every request goes through, in order:

  1. `pre_gate()`: an app hook that may answer first (the field site's country gate);
  2. `pre_login()`: an app hook for routes with their own auth (the field site's publish API);
  3. the login: without a valid session cookie you get the login page (or 401 for /api/);
  4. the ban list: an address with too many failed logins can't try again for a while.

The settings come from an appcore.envfile.Settings with keys named <PREFIX>_<NAME>:

  PASSWORD_HASH      scrypt hash of the one shared password (set it with the app's CLI)
  SESSION_SECRET     random key that signs session cookies (made on first use)
  SESSION_DAYS       how long a browser stays logged in (default 30)
  MAX_FAILS          failed logins before an address is banned (default 10)
  BAN_HOURS          how long a ban lasts; 0 = until unbanned (default 24)
  FAIL_WINDOW_HOURS  failures older than this are forgotten (default 24)
  TRUSTED_PROXIES    who may tell us the real client address (default 127.0.0.1,::1: cloudflared, Caddy)
  CLIENT_IP_HEADER   X-Forwarded-For, or CF-Connecting-IP behind a Cloudflare Tunnel
  COOKIE_SECURE      auto (Secure cookie when the proxy says the request came over HTTPS), 1 or 0
  ALLOWED_ORIGINS    other origins whose pages may send changes (comma separated, e.g. https://example.org)
  SITE_NAME          shown on the login page

Responses carry no-store / private caching (Cloudflare must never keep a page meant for a
logged-in browser), a Content-Security-Policy, nosniff, frame denial and HSTS over HTTPS.

Password and token checks: an address gets one at a time, and a check holds one of its remaining tries
while it runs, so logins sent all at once can't try more than MAX_FAILS passwords. At most
PASSWORD_CHECKS scrypt checks run at once (each needs 16 MB); a login that can't start one within a few
seconds is answered 429 without counting as a failure.

Requests that change something (POST, PUT, DELETE) from a browser must come from the site's own
pages: an Origin header naming another site is refused (403), as backup for the SameSite cookie.
Bodies are read through bodies.py (bounded, also when gzipped); /login takes at most 64 KB and no
gzip. GET /healthz answers {"ok": true} without a login, for container health checks. Data files
go out in pieces (send_file), with Range, ETag and Last-Modified.
"""
from __future__ import annotations

import email.utils
import gzip
import html
import ipaddress
import json
import mimetypes
import re
import threading
import time
import traceback
from http import cookies
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlsplit

from . import auth, bodies
from .envfile import Settings

MAX_BODY = 60 * 1024 * 1024
LOGIN_BODY = 64 * 1024
PASSWORD_CHECKS = 4       # scrypt checks at once (16 MB of memory each)
PASSWORD_CHECK_WAIT = 5   # seconds a login waits for one of them before it gets a "busy" answer
RETRY_SECONDS = 5         # Retry-After on a "busy" answer
HEALTH_PATH = "/healthz"
FILE_CHUNK = 1 << 20
_RANGE = re.compile(r"^bytes=(\d*)-(\d*)$")
DEFAULT_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
               "connect-src 'self'; font-src 'self'; manifest-src 'self'; worker-src 'self'; frame-ancestors 'none'; "
               "base-uri 'none'; form-action 'self'")

SECURE_DEFAULTS = {
    "HOST": "127.0.0.1",
    "SESSION_DAYS": "30",
    "MAX_FAILS": "10",
    "BAN_HOURS": "24",
    "FAIL_WINDOW_HOURS": "24",
    "TRUSTED_PROXIES": "127.0.0.1,::1",
    "CLIENT_IP_HEADER": "X-Forwarded-For",
    "COOKIE_SECURE": "auto",
    "ALLOWED_ORIGINS": "",
    "PASSWORD_HASH": "",
    "SESSION_SECRET": "",
}


def prefixed_defaults(prefix: str, extra: dict[str, str] | None = None) -> dict[str, str]:
    """SECURE_DEFAULTS with the app's prefix (e.g. SPORO_MAX_FAILS), plus the app's own keys."""
    return {f"{prefix}_{k}": v for k, v in SECURE_DEFAULTS.items()} | (extra or {})


class SecureSite:
    """What the handler needs: settings, sessions, bans. Reloads the password without a restart."""

    prefix = "FIELD"
    cookie = "ngf_session"
    default_name = "Site"

    def __init__(self, settings: Settings, web_dir: Path, state_dir: Path):
        self.s = settings
        self.web_dir = Path(web_dir)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.guard = auth.Guard(self.state_dir / "bans.json", self.s.int(self.k("MAX_FAILS")),
                                float(self.s.get(self.k("BAN_HOURS"))), float(self.s.get(self.k("FAIL_WINDOW_HOURS"))))
        self.trusted = self.s.networks(self.k("TRUSTED_PROXIES"))
        self.ip_header = self.s.get(self.k("CLIENT_IP_HEADER")) or "X-Forwarded-For"
        self.name = self.s.get(self.k("SITE_NAME")) or self.default_name
        self.cookie_secure = self.s.get(self.k("COOKIE_SECURE")).lower()
        self.allowed_origins = {o.strip().rstrip("/").lower() for o in self.s.list(self.k("ALLOWED_ORIGINS"))}
        self.password_checks = threading.BoundedSemaphore(PASSWORD_CHECKS)
        self._load_secrets()
        self._last_check = 0.0
        self._env_mtime = self._mtime()

    def k(self, name: str) -> str:
        return f"{self.prefix}_{name}"

    def _mtime(self):
        try:
            return self.s.path.stat().st_mtime
        except OSError:
            return None

    def _load_secrets(self):
        self.password_hash = self.s.get(self.k("PASSWORD_HASH"))
        self.sessions = auth.Sessions(self.s.secret(self.k("SESSION_SECRET")), self.password_hash,
                                      self.s.int(self.k("SESSION_DAYS")), cookie=self.cookie)

    def on_reload(self):
        """App hook: called every minute (e.g. to reload a country list)."""

    def maybe_reload(self):
        """Every minute: pick up a new password (no restart needed) and run the app's reload hook."""
        now = time.time()
        if now - self._last_check < 60:
            return
        self._last_check = now
        self.on_reload()
        mt = self._mtime()
        if mt != self._env_mtime:
            self._env_mtime = mt
            self.s.reload()
            self._load_secrets()
            print(f"[{self.prefix.lower()}] settings file changed: password reloaded", flush=True)


class SecureHandler(BaseHTTPRequestHandler):
    """Subclass and set `site`; implement `_api(method, path, query)`; optionally the hooks below."""

    server_version = "AppCore/1.0"
    sys_version = ""
    site: SecureSite = None  # set by make_server
    protocol_version = "HTTP/1.1"
    timeout = 60  # seconds a connection may sit idle (or trickle a body) before it is closed
    log_tag = "[site]"
    csp = DEFAULT_CSP
    permissions_policy = "geolocation=(), camera=(), microphone=()"
    # Files anyone may fetch without logging in (the login page's own style and icons).
    public_paths: set[str] = {"/login.css", "/favicon.ico", "/robots.txt"}
    # Extra folders served as static files after login, e.g. {"/core/": ROOT / "web" / "core"}.
    static_mounts: dict[str, Path] = {}
    login_blurb = "Log in to continue."
    login_icon = ""          # e.g. /icons/icon.svg (must be in public_paths)
    login_head = ""          # extra <head> markup (manifest, theme colour)
    login_foot = ""          # small print under the form

    # ----- logging
    def log_message(self, fmt, *args):
        if (self.path or "").startswith(HEALTH_PATH):
            return
        print(f"{self.log_tag} {getattr(self, 'client_ip', self.client_address[0])} {fmt % args}")

    def log_event(self, msg: str):
        print(f"{self.log_tag} {msg} ip={self.client_ip} path={urlparse(self.path).path}", flush=True)

    # ----- client address (honours a trusted reverse proxy)
    def _client_ip(self) -> str:
        peer = self.client_address[0]
        try:
            pa = ipaddress.ip_address(peer)
        except ValueError:
            return peer
        if not any(pa in n for n in self.site.trusted if n.version == pa.version):
            return peer
        raw = self.headers.get(self.site.ip_header)
        if not raw:
            return peer
        hops = [h.strip() for h in raw.split(",") if h.strip()]
        # X-Forwarded-For: the right-most address that isn't one of our own proxies.
        for h in reversed(hops):
            try:
                ha = ipaddress.ip_address(h)
            except ValueError:
                return peer
            if not any(ha in n for n in self.site.trusted if n.version == ha.version):
                return str(ha)
        return hops[0] if hops else peer

    def _https(self) -> bool:
        if self.site.cookie_secure in ("1", "true", "yes"):
            return True
        if self.site.cookie_secure in ("0", "false", "no"):
            return False
        try:
            pa = ipaddress.ip_address(self.client_address[0])
            trusted = any(pa in n for n in self.site.trusted if n.version == pa.version)
        except ValueError:
            trusted = False
        return trusted and (self.headers.get("X-Forwarded-Proto") or "").lower() == "https"

    def _is_local(self) -> bool:
        """The request came from this computer and not through a proxy (e.g. an admin on the server)."""
        try:
            local = ipaddress.ip_address(self.client_ip).is_loopback
        except ValueError:
            return False
        return local and not self.headers.get(self.site.ip_header)

    # ----- responses
    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None, gz: bytes | None = None):
        accept_gz = "gzip" in (self.headers.get("Accept-Encoding") or "")
        if gz is None and accept_gz and len(body) > 1400 and (ctype.startswith("text/") or "json" in ctype or "javascript" in ctype
                                                              or "svg" in ctype):
            gz = gzip.compress(body, 6)
        use_gz = accept_gz and gz is not None
        payload = gz if use_gz else body
        self._start(status, ctype, len(payload), extra, gzipped=use_gz)
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _start(self, status: int, ctype: str, length: int, extra: dict | None = None, gzipped: bool = False):
        """The status line and headers (security headers included); the caller writes the body."""
        # Never let a shared cache (Cloudflare) keep a response unless it says so: a cached redirect to /login,
        # or a page meant for a logged-in browser, must not be served to anyone else.
        extra = {"Cache-Control": "no-store", **(extra or {})}
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        if gzipped:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Vary", "Accept-Encoding, Cookie")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "same-origin")
        self.send_header("Permissions-Policy", self.permissions_policy)
        self.send_header("Content-Security-Policy", self.csp)
        self.send_header("X-Robots-Tag", "noindex, nofollow")
        if self._https():
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        for k, v in (extra or {}).items():
            if isinstance(v, list):
                for x in v:
                    self.send_header(k, x)
            else:
                self.send_header(k, v)
        self.end_headers()

    def _json(self, status: int, data, extra: dict | None = None):
        self._send(status, json.dumps(data, ensure_ascii=False).encode(), "application/json; charset=utf-8",
                   {"Cache-Control": "no-store", **(extra or {})})

    def _error(self, status: int, message: str):
        self._json(status, {"error": message})

    def _html(self, status: int, body: bytes, extra: dict | None = None):
        self._send(status, body, "text/html; charset=utf-8", {"Cache-Control": "no-store", **(extra or {})})

    def _redirect(self, location: str, extra: dict | None = None):
        self._send(303, b"", "text/plain", {"Location": location, "Cache-Control": "no-store", **(extra or {})})

    def _read_body(self, limit: int = MAX_BODY, allow_gzip: bool = True, inflated_limit: int | None = None) -> bytes:
        """The request body: at most `limit` bytes as sent and `inflated_limit` (default 4 x limit) after inflating
        gzip, which happens a piece at a time. Raises bodies.BodyError (a 400/411/413/415)."""
        raw = bodies.read_body(self.rfile, self.headers, limit, allow_gzip, inflated_limit or 4 * limit)
        self._body_read = True
        return raw

    def _body(self) -> dict:
        raw = self._read_body()
        try:
            return json.loads(raw.decode() or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            from .errors import ValidationError
            raise ValidationError("invalid JSON") from exc

    # ----- cross-site requests
    @staticmethod
    def _netloc(scheme: str, host: str) -> str:
        host = (host or "").strip().lower()
        for port in ((":80",) if scheme == "http" else (":443",) if scheme == "https" else ()):
            if host.endswith(port):
                host = host[: -len(port)]
        return host

    def _same_origin(self) -> bool:
        """False when a browser says this request comes from a page on another site."""
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return (self.headers.get("Sec-Fetch-Site") or "").lower() != "cross-site"
        if origin == "null":
            return False
        if origin.rstrip("/").lower() in getattr(self.site, "allowed_origins", ()):
            return True
        o = urlsplit(origin)
        theirs = self._netloc(o.scheme, o.netloc)
        hosts = [self.headers.get("Host") or ""]
        if self._from_trusted_proxy():
            hosts.append((self.headers.get("X-Forwarded-Host") or "").split(",")[0])
        return any(h and self._netloc(o.scheme, h) == theirs for h in hosts)

    def _from_trusted_proxy(self) -> bool:
        try:
            pa = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        return any(pa in n for n in self.site.trusted if n.version == pa.version)

    def _refuse_cross_site(self) -> bool:
        """Answer 403 (and return True) for a state-changing request from another site's page."""
        if self.command in ("GET", "HEAD", "OPTIONS") or self._same_origin():
            return False
        self.log_event(f"CROSS-SITE-REFUSED origin={self.headers.get('Origin')!r}")
        self._json(403, {"error": "This request came from another website, so it was refused."})
        return True

    # ----- session helpers
    def _session_ok(self) -> bool:
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except cookies.CookieError:
            return False
        c = jar.get(self.site.sessions.COOKIE)
        return bool(self.site.password_hash) and self.site.sessions.valid(c.value if c else None)

    def _cookie(self, value: str, max_age: int) -> str:
        secure = "; Secure" if self._https() else ""
        return f"{self.site.sessions.COOKIE}={value}; Path=/; Max-Age={max_age}; HttpOnly; SameSite=Lax{secure}"

    # ----- app hooks
    def pre_gate(self, method: str, path: str) -> bool:
        """Runs before anything else; return True when it has answered the request."""
        return False

    def pre_login(self, method: str, path: str) -> bool:
        """Routes with their own authentication (e.g. an API token); return True when answered."""
        return False

    def _api(self, method: str, path: str, query: dict):  # pragma: no cover - overridden
        return self._json(404, {"error": "unknown endpoint"})

    # ----- dispatch
    def _dispatch(self, method: str):
        self.client_ip = self.client_address[0]
        self._body_read = False
        try:
            self._route(method)
        finally:
            declared = self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding")
            if declared and declared.strip() != "0" and not self._body_read:
                self.close_connection = True  # an unread request body would garble the next request

    def _route(self, method: str):
        try:
            self.client_ip = self._client_ip()
            self.site.maybe_reload()
            url = urlparse(self.path)
            path = url.path
            if path == HEALTH_PATH and method in ("GET", "HEAD"):
                return self._json(200, {"ok": True})
            if self.pre_gate(method, path):
                return
            if path == "/login":
                if self._refuse_cross_site():
                    return
                return self._login(method, url)
            if self.pre_login(method, path):
                return
            if path in self.public_paths and method in ("GET", "HEAD"):
                return self._static(path, public=True)
            if not self._session_ok():
                if path.startswith("/api/"):
                    return self._json(401, {"error": "login required"})
                if method in ("GET", "HEAD"):
                    return self._redirect("/login")
                return self._json(401, {"error": "login required"})
            if self._refuse_cross_site():
                return
            if path == "/logout" and method == "POST":
                return self._redirect("/login", {"Set-Cookie": self._cookie("", 0)})
            if path.startswith("/api/"):
                return self._api_safe(method, path, parse_qs(url.query))
            if method in ("GET", "HEAD"):
                return self._static(path)
            return self._json(405, {"error": "method not allowed"})
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:  # noqa: BLE001
            traceback.print_exc()
            try:
                self._json(500, {"error": "internal error"})
            except OSError:
                pass

    def _api_safe(self, method: str, path: str, query: dict):
        """Map the usual exceptions to responses (like httpbase.BaseHandler does for the local apps)."""
        from .errors import ValidationError
        try:
            return self._api(method, path, query)
        except ValidationError as e:
            return self._json(getattr(e, "status", 400), {"error": str(e)})
        except KeyError as e:
            return self._json(404, {"error": f"not found: {e}"})
        except (BrokenPipeError, ConnectionResetError):
            raise
        except Exception as e:  # noqa: BLE001
            status = getattr(e, "status", None)
            if isinstance(status, int):
                # A service we depend on failed (a model server, Google). Not 502/504: Cloudflare in front of the
                # site replaces those with its own "Bad gateway" page, and the message would never reach the browser.
                return self._json(424 if status in (502, 504) else status, {"error": str(e)})
            raise

    def do_GET(self):
        self._dispatch("GET")

    def do_HEAD(self):
        self._dispatch("HEAD")

    def do_POST(self):
        self._dispatch("POST")

    def do_PUT(self):
        self._dispatch("PUT")

    def do_DELETE(self):
        self._dispatch("DELETE")

    # ----- login
    def page(self, title: str, body: str) -> bytes:
        """A small standalone page in the login style (login, errors)."""
        foot = f'<p class="foot">{self.login_foot}</p>' if self.login_foot else ""
        icon = f'<link rel="icon" href="{html.escape(self.login_icon)}">' if self.login_icon else ""
        return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex, nofollow">{self.login_head}
<title>{html.escape(title)}</title><link rel="stylesheet" href="/login.css">{icon}</head><body><main class="box">{body}{foot}</main></body></html>""".encode()

    def _login_page(self, status: int = 200, msg: str = "", kind: str = "", show_form: bool = True,
                    extra: dict | None = None):
        name = html.escape(self.site.name)
        form = """<form method="post" action="/login" autocomplete="on">
  <label for="pw">Password</label>
  <input id="pw" name="password" type="password" autocomplete="current-password" required autofocus
         autocapitalize="off" autocorrect="off" spellcheck="false">
  <button type="submit">Log in</button></form>""" if show_form else ""
        note = f'<p class="msg {kind}">{msg}</p>' if msg else ""
        logo = (f'<div class="logo" aria-hidden="true"><img src="{html.escape(self.login_icon)}" alt="" width="56" height="56"></div>'
                if self.login_icon else "")
        body = f"""{logo}
<h1>{name}</h1><p class="muted">{self.login_blurb}</p>{note}{form}"""
        return self._html(status, self.page(self.site.name, body), extra)

    def _banned_msg(self, b: dict) -> str:
        if b.get("until"):
            when = time.strftime("%d %b %Y, %H:%M", time.localtime(b["until"]))
            return f"Too many wrong passwords from this connection. Logging in is blocked until {when}."
        return "Too many wrong passwords from this connection. Logging in is blocked; ask the site owner to unblock it."

    def set_password_hint(self) -> str:
        return "On the server, run the app's <code>set-password</code> command."

    def _login_busy(self, why: str):
        self.log_event(f"LOGIN-BUSY {why}")
        return self._login_page(429, "Another login is being checked. Wait a few seconds, then try again.", "err",
                                extra={"Retry-After": str(RETRY_SECONDS)})

    def _check_password(self, pw: str) -> bool | None:
        """True or False; None when the server is already checking PASSWORD_CHECKS passwords (try again)."""
        if not pw:
            return False
        if not self.site.password_checks.acquire(timeout=PASSWORD_CHECK_WAIT):
            return None
        try:
            return auth.verify_password(pw, self.site.password_hash)
        finally:
            self.site.password_checks.release()

    def _login(self, method: str, url):
        if not self.site.password_hash:
            return self._login_page(503, "The site password hasn't been set yet. " + self.set_password_hint(), "err",
                                    show_form=False)
        if method in ("GET", "HEAD"):
            if self._session_ok():
                return self._redirect("/")
            b = self.site.guard.banned(self.client_ip)
            if b:
                return self._login_page(429, html.escape(self._banned_msg(b)), "err", show_form=False)
            return self._login_page()
        if method != "POST":
            return self._json(405, {"error": "method not allowed"})
        b = self.site.guard.banned(self.client_ip)
        if b:
            self.log_event("LOGIN-REFUSED banned")
            return self._login_page(429, html.escape(self._banned_msg(b)), "err", show_form=False)
        try:
            form = parse_qs(self._read_body(LOGIN_BODY, allow_gzip=False).decode("utf-8", "replace"))
        except ValueError as e:  # bodies.BodyError: too big (413), gzip (415), bad length (400)
            status = getattr(e, "status", 400)
            return self._login_page(status, "That request is too large." if status == 413 else "Bad request.", "err")
        pw = (form.get("password") or [""])[0]
        held = self.site.guard.reserve(self.client_ip)
        if held == "banned":
            b = self.site.guard.banned(self.client_ip) or {"until": None}
            self.log_event("LOGIN-REFUSED banned")
            return self._login_page(429, html.escape(self._banned_msg(b)), "err", show_form=False)
        if held != "ok":
            return self._login_busy("address")
        try:
            ok = self._check_password(pw)
            if ok is None:
                return self._login_busy("server")
            if ok:
                self.site.guard.success(self.client_ip)
                self.log_event("LOGIN-OK")
                return self._redirect("/", {"Set-Cookie": self._cookie(self.site.sessions.issue(), self.site.sessions.ttl)})
            r = self.site.guard.fail(self.client_ip, "login")
        finally:
            self.site.guard.release(self.client_ip)
        time.sleep(1.0)  # slows guessing
        if r["banned"]:
            self.log_event(f"BAN fails={r['fails']}")
            return self._login_page(429, html.escape(self._banned_msg(r)), "err", show_form=False)
        self.log_event(f"LOGIN-FAIL fails={r['fails']} left={r['left']}")
        left = r["left"]
        msg = "Wrong password." + (f" {left} more wrong {'try' if left == 1 else 'tries'} and this connection will be blocked."
                                   if left <= 5 else "")
        return self._login_page(401, msg, "err")

    # ----- bearer-token check for machine-to-machine routes (counts failures like logins)
    def check_bearer(self, token_hash: str, what: str = "token", missing_msg: str = "no token has been set",
                     wrong_msg: str = "wrong token") -> bool:
        """True if the Authorization: Bearer token matches `token_hash`; otherwise answers 401/429 and returns False."""
        b = self.site.guard.banned(self.client_ip)
        if b:
            self._json(429, {"error": self._banned_msg(b)})
            return False
        held = self.site.guard.reserve(self.client_ip)
        if held != "ok":
            b = self.site.guard.banned(self.client_ip) if held == "banned" else None
            msg = self._banned_msg(b) if b else "Another request from this address is being checked; try again."
            self._json(429, {"error": msg}, {"Retry-After": str(RETRY_SECONDS)} if not b else None)
            return False
        given = (self.headers.get("Authorization") or "").removeprefix("Bearer ").strip()
        try:
            if token_hash and auth.verify_token(given, token_hash):
                self.site.guard.success(self.client_ip)
                return True
            r = self.site.guard.fail(self.client_ip, what)
        finally:
            self.site.guard.release(self.client_ip)
        time.sleep(1.0)
        self.log_event(f"TOKEN-FAIL fails={r['fails']}" + (" BAN" if r["banned"] else ""))
        self._json(401, {"error": missing_msg if not token_hash else wrong_msg})
        return False

    # ----- static files
    def _resolve_static(self, path: str) -> Path | None:
        for prefix, folder in self.static_mounts.items():
            if path.startswith(prefix):
                root = Path(folder).resolve()
                target = (root / path[len(prefix):].lstrip("/")).resolve()
                return target if root in target.parents and target.is_file() else None
        if path in ("", "/"):
            path = "/index.html"
        root = self.site.web_dir.resolve()
        target = (root / path.lstrip("/")).resolve()
        if target.is_dir() and (target / "index.html").is_file():
            target = target / "index.html"
        return target if root in target.parents and target.is_file() else None

    def static_extra(self, target: Path, public: bool) -> dict:
        """App hook: extra headers for one static file."""
        return {}

    def _static(self, path: str, public: bool = False):
        target = self._resolve_static(path)
        if target is None:
            return self._send(404, b"not found", "text/plain; charset=utf-8")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix in (".js", ".mjs"):
            ctype = "text/javascript; charset=utf-8"
        elif target.suffix == ".webmanifest":
            ctype = "application/manifest+json"
        elif target.suffix in (".html", ".css", ".svg"):
            ctype += "; charset=utf-8"
        # Behind the login, files may be kept by the browser ("private") but not by Cloudflare or another shared cache.
        extra = {"Cache-Control": "no-cache" if public else "private, no-cache", **self.static_extra(target, public)}
        self._send(200, target.read_bytes(), ctype, extra)

    def send_file(self, target: Path, ctype: str | None = None, download_name: str | None = None, cache: str = "private, max-age=3600"):
        """Send a data file (an image, a CSV) to a logged-in browser: in pieces, never whole in memory.

        Answers a single `Range: bytes=a-b` with 206 (viewers and video use it), and `If-None-Match`
        with 304, so a browser that already has the file doesn't fetch it again."""
        target = Path(target)
        try:
            st = target.stat()
        except OSError:
            st = None
        if st is None or not target.is_file():
            return self._json(404, {"error": "not found"})
        ctype = ctype or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        etag = f'"{st.st_size:x}-{int(st.st_mtime_ns):x}"'
        extra = {"Cache-Control": cache, "ETag": etag, "Accept-Ranges": "bytes",
                 "Last-Modified": email.utils.formatdate(st.st_mtime, usegmt=True)}
        if download_name:
            safe = re.sub(r'["\\\r\n]', "", download_name)
            extra["Content-Disposition"] = f'attachment; filename="{safe}"'
        if etag in (self.headers.get("If-None-Match") or ""):
            return self._start(304, ctype, 0, extra)
        size, start, end, status = st.st_size, 0, st.st_size - 1, 200
        m = _RANGE.match((self.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = min(int(m.group(2)), size - 1) if m.group(2) else size - 1
            else:  # the last N bytes
                start = max(0, size - int(m.group(2)))
            if start > end or start >= size:
                return self._start(416, "text/plain", 0, {**extra, "Content-Range": f"bytes */{size}"})
            status = 206
            extra["Content-Range"] = f"bytes {start}-{end}/{size}"
        length = end - start + 1 if size else 0
        self._start(status, ctype, length, extra)
        if self.command == "HEAD" or not length:
            return
        with open(target, "rb") as f:
            f.seek(start)
            left = length
            while left > 0:
                chunk = f.read(min(FILE_CHUNK, left))
                if not chunk:
                    break
                self.wfile.write(chunk)
                left -= len(chunk)


def make_server(handler_cls: type[SecureHandler], site: SecureSite, host: str, port: int) -> ThreadingHTTPServer:
    handler = type(handler_cls.__name__ + "Bound", (handler_cls,), {"site": site})
    srv = ThreadingHTTPServer((host, port), handler)
    srv.daemon_threads = True
    return srv


def serve_forever(srv: ThreadingHTTPServer, tag: str = "[site]"):
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        while t.is_alive():
            t.join(1)
    except KeyboardInterrupt:
        print(f"{tag} stopping")
        srv.shutdown()
