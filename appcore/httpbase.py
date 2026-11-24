"""Reusable HTTP 'bones' for the local web apps (labeler, ML workbench, ...). Standard library only.

A request handler with JSON helpers, static file serving (plus extra mounted
folders such as /core/), an optional access token for other devices (phones on
the LAN) and error mapping. Each app subclasses BaseHandler, sets `web_dir` and
implements `_api(method, path, query)`. For a site on the internet, use
secure.SecureHandler (password login) instead.

Web pages you visit can't use these apps behind your back:

- Host check: only `localhost`, an IP address, or a name in `allowed_hosts` /
  $APPCORE_ALLOWED_HOSTS is served, so another site can't reach the app through
  DNS rebinding (a name of theirs that points at 127.0.0.1).
- Origin check: a POST, PUT or DELETE whose Origin header names another site is
  refused (403), so a page elsewhere can't send changes ("simple" requests skip
  CORS).

"Local" (`_is_local()`, e.g. who may change an API key) means the request came from
an address in $APPCORE_LOCAL_PEERS (default: loopback). In Docker, with the port
published on 127.0.0.1 only, set it to the compose network's subnet.
"""
from __future__ import annotations

import hmac
import ipaddress
import json
import mimetypes
import os
import traceback
from http import cookies
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse, urlsplit

from . import bodies
from .errors import ValidationError

MAX_BODY = 50 * 1024 * 1024
COOKIE = "ngl_token"
HEALTH_PATH = "/healthz"


def _env_list(name: str) -> list[str]:
    return [x.strip() for x in os.environ.get(name, "").split(",") if x.strip()]


def host_name(host_header: str) -> str:
    """The name part of a Host header (no port, no IPv6 brackets), lower case."""
    h = (host_header or "").strip().lower()
    if h.startswith("["):
        return h[1:].split("]", 1)[0]
    if h.count(":") == 1:
        h = h.split(":", 1)[0]
    return h.rstrip(".")


def _is_ip(name: str) -> bool:
    try:
        ipaddress.ip_address(name)
        return True
    except ValueError:
        return False


class BaseHandler(BaseHTTPRequestHandler):
    server_version = "AppCore/0.1"
    web_dir: Path = None  # set by the app
    index_path = "/index.html"  # what "/" serves
    require_token = False
    quiet_paths: tuple[str, ...] = ()  # not logged (e.g. map tiles)
    # Extra folders served as static files, e.g. {"/core/": <repo>/web/core}.
    static_mounts: dict[str, Path] = {}
    # Host names served besides localhost and IP addresses (e.g. a Tailscale name).
    allowed_hosts: set[str] = set()
    timeout = 300  # seconds a connection may sit idle; long, for big uploads on slow links

    def _access_token(self) -> str:  # pragma: no cover - overridden when require_token is used
        raise NotImplementedError("set require_token only with an _access_token()")

    # ----- helpers -----
    def log_message(self, fmt, *args):
        p = self.path or ""
        if p.startswith(HEALTH_PATH) or any(q in p for q in self.quiet_paths):
            return
        super().log_message(fmt, *args)

    def _send(self, status: int, body: bytes, ctype: str, extra: dict | None = None):
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, data, extra: dict | None = None):
        body = json.dumps(data, ensure_ascii=False).encode()
        self._send(status, body, "application/json; charset=utf-8", {"Cache-Control": "no-store", **(extra or {})})

    def _error(self, status: int, message: str):
        self._json(status, {"error": message})

    def _redirect(self, location: str):
        self.send_response(302)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _read_body(self, limit: int = MAX_BODY, allow_gzip: bool = True) -> bytes:
        raw = bodies.read_body(self.rfile, self.headers, limit, allow_gzip)
        self._body_read = True
        return raw

    def _body(self):
        raw = self._read_body() or b"{}"
        try:
            return json.loads(raw.decode() or "{}")
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            raise ValidationError("invalid JSON") from exc

    # ----- who is asking -----
    def _host_ok(self) -> bool:
        name = host_name(self.headers.get("Host") or "")
        if not name:
            return False
        allowed = {"localhost", *(h.lower() for h in self.allowed_hosts), *(h.lower() for h in _env_list("APPCORE_ALLOWED_HOSTS"))}
        return name in allowed or name.endswith(".localhost") or _is_ip(name)

    def _same_origin(self) -> bool:
        origin = (self.headers.get("Origin") or "").strip()
        if not origin:
            return (self.headers.get("Sec-Fetch-Site") or "").lower() != "cross-site"
        if origin == "null":
            return False
        return urlsplit(origin).netloc.lower() == (self.headers.get("Host") or "").strip().lower()

    def _is_local(self) -> bool:
        """The request came from this computer (or, in Docker, through the port published on it)."""
        try:
            peer = ipaddress.ip_address(self.client_address[0])
        except ValueError:
            return False
        if peer.is_loopback:
            return True
        for net in _env_list("APPCORE_LOCAL_PEERS"):
            try:
                if peer in ipaddress.ip_network(net, strict=False):
                    return True
            except ValueError:
                continue
        return False

    def _authorised(self, query: dict) -> tuple[bool, dict]:
        """Other devices (phones on the LAN / Tailscale) need the access token."""
        if not self.require_token or self._is_local():
            return True, {}
        token = self._access_token()
        given = (query.get("token") or [""])[0]
        if given and hmac.compare_digest(given.encode(), token.encode()):
            c = f"{COOKIE}={token}; Path=/; Max-Age=31536000; SameSite=Strict; HttpOnly"
            return True, {"Set-Cookie": c}
        jar = cookies.SimpleCookie()
        try:
            jar.load(self.headers.get("Cookie") or "")
        except cookies.CookieError:
            return False, {}
        if COOKIE in jar and hmac.compare_digest(jar[COOKIE].value.encode(), token.encode()):
            return True, {}
        return False, {}

    # ----- dispatch -----
    def _dispatch(self, method: str):
        self._body_read = False
        try:
            self._route(method)
        finally:
            declared = self.headers.get("Content-Length") or self.headers.get("Transfer-Encoding")
            if declared and declared.strip() != "0" and not self._body_read:
                self.close_connection = True  # an unread request body would garble the next request

    def _route(self, method: str):
        url = urlparse(self.path)
        if not self._host_ok():
            return self._send(421, b"This app only answers on localhost or an IP address.", "text/plain; charset=utf-8")
        if url.path == HEALTH_PATH and method in ("GET", "HEAD"):
            return self._json(200, {"ok": True})
        if method not in ("GET", "HEAD", "OPTIONS") and not self._same_origin():
            return self._error(403, "This request came from another website, so it was refused.")
        query = parse_qs(url.query)
        ok, auth_headers = self._authorised(query)
        if not ok:
            return self._send(401, b"Access token required. Open the link printed when the server started.",
                              "text/plain; charset=utf-8")
        try:
            if url.path.startswith("/api/"):
                return self._api(method, url.path, query)
            if method in ("GET", "HEAD"):
                return self._static(url.path, auth_headers)
            return self._error(405, "method not allowed")
        except ValidationError as e:
            return self._error(getattr(e, "status", 400), str(e))
        except KeyError as e:
            return self._error(404, f"not found: {e}")
        except (BrokenPipeError, ConnectionResetError):
            return None
        except Exception as e:  # noqa: BLE001
            status = getattr(e, "status", None)  # PlanetError, GoogleError, ...
            if isinstance(status, int):
                return self._error(status, str(e))
            traceback.print_exc()
            return self._error(500, "internal error")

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

    # ----- static -----
    def _static(self, path: str, extra: dict):
        for prefix, folder in self.static_mounts.items():
            if path.startswith(prefix):
                root = Path(folder).resolve()
                target = (root / path[len(prefix):].lstrip("/")).resolve()
                break
        else:
            if path in ("", "/"):
                path = self.index_path
            target = (self.web_dir / path.lstrip("/")).resolve()
            root = self.web_dir.resolve()
        if target.is_dir() and (target / "index.html").is_file():
            if not path.endswith("/"):
                return self._redirect(path + "/")
            target = target / "index.html"
        if root not in target.parents or not target.is_file():
            return self._send(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        if target.suffix in (".js", ".mjs"):
            ctype = "text/javascript"
        self._send(200, target.read_bytes(), ctype, {"Cache-Control": "no-cache", **extra})

    def _api(self, method: str, path: str, query: dict):  # pragma: no cover - overridden
        return self._error(404, "unknown endpoint")
