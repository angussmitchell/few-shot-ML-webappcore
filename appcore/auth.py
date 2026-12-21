"""Password, sessions, API tokens and the failed-login ban list. Standard library only.

- The password is stored only as an scrypt hash (PBKDF2-SHA256 where scrypt isn't available).
- A login gives the browser a signed, expiring session cookie. Changing the password logs
  everyone out, because the cookie signature covers the password hash.
- Every failed login counts against the client's address (IPv6: its /64). After
  max_fails failures that address can't try again for ban_hours (0 = until it is
  unbanned). Bans survive restarts (bans.json). Browsers that are already logged in
  keep working, so someone guessing from the same network can't lock the owner out.
- A check holds one of the address's remaining tries while it runs (Guard.reserve), and an
  address gets one check at a time: many logins sent at once can't check more than
  max_fails passwords between them.

Used by the field site and the sporophyte site through secure.py.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import os
import secrets
import threading
import time
from pathlib import Path

SCRYPT = {"n": 2 ** 14, "r": 8, "p": 1}
PBKDF2_ROUNDS = 600_000


def _b64(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode().rstrip("=")


def _unb64(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    pw = password.encode()
    if hasattr(hashlib, "scrypt"):
        try:
            d = hashlib.scrypt(pw, salt=salt, dklen=32, maxmem=64 * 1024 * 1024, **SCRYPT)
            return f"scrypt${SCRYPT['n']}${SCRYPT['r']}${SCRYPT['p']}${_b64(salt)}${_b64(d)}"
        except (ValueError, MemoryError):
            pass
    d = hashlib.pbkdf2_hmac("sha256", pw, salt, PBKDF2_ROUNDS)
    return f"pbkdf2_sha256${PBKDF2_ROUNDS}${_b64(salt)}${_b64(d)}"


def verify_password(password: str, stored: str) -> bool:
    try:
        parts = stored.split("$")
        if parts[0] == "scrypt":
            n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
            salt, want = _unb64(parts[4]), _unb64(parts[5])
            got = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, dklen=len(want), maxmem=128 * 1024 * 1024)
        elif parts[0] == "pbkdf2_sha256":
            rounds, salt, want = int(parts[1]), _unb64(parts[2]), _unb64(parts[3])
            got = hashlib.pbkdf2_hmac("sha256", password.encode(), salt, rounds)
        else:
            return False
    except (IndexError, ValueError, TypeError):
        return False
    return hmac.compare_digest(got, want)


def hash_token(token: str) -> str:
    return "sha256$" + hashlib.sha256(token.encode()).hexdigest()


def verify_token(token: str, stored: str) -> bool:
    if not token or not stored.startswith("sha256$"):
        return False
    return hmac.compare_digest(hash_token(token), stored)


def new_token(prefix: str = "ngf_") -> str:
    return prefix + secrets.token_urlsafe(32)


# --------------------------------------------------------------------------- sessions
class Sessions:
    COOKIE = "ngf_session"

    def __init__(self, secret: bytes, password_hash: str, days: int, cookie: str | None = None):
        # The key depends on the password hash: a new password invalidates every cookie.
        self.key = hashlib.sha256(secret + b"|" + password_hash.encode()).digest()
        self.ttl = max(1, days) * 86400
        if cookie:
            self.COOKIE = cookie

    def issue(self) -> str:
        body = _b64(json.dumps({"exp": int(time.time()) + self.ttl, "n": secrets.token_hex(4)}, separators=(",", ":")).encode())
        sig = _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        return f"{body}.{sig}"

    def valid(self, value: str | None) -> bool:
        if not value or "." not in value:
            return False
        body, sig = value.rsplit(".", 1)
        want = _b64(hmac.new(self.key, body.encode(), hashlib.sha256).digest())
        if not hmac.compare_digest(sig, want):
            return False
        try:
            return int(json.loads(_unb64(body))["exp"]) > time.time()
        except (ValueError, KeyError, TypeError):
            return False


# --------------------------------------------------------------------------- failed logins and bans
def ban_key(ip: str) -> str:
    """The address a failure counts against: the IP itself, or its /64 for IPv6."""
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ip
    if a.version == 6:
        if a.ipv4_mapped:
            return str(a.ipv4_mapped)
        return str(ipaddress.ip_network(f"{a}/64", strict=False))
    return str(a)


class Guard:
    def __init__(self, path: Path, max_fails: int = 10, ban_hours: float = 24, window_hours: float = 24):
        self.path = Path(path)
        self.max_fails = max(1, int(max_fails))
        self.ban_s = max(0.0, float(ban_hours)) * 3600
        self.window_s = max(0.1, float(window_hours)) * 3600
        self.lock = threading.Lock()
        self.data: dict[str, dict] = {}
        self.pending: dict[str, int] = {}  # checks running now, per address (not saved)
        self._mtime = None
        self._load()

    def _load(self):
        try:
            self._mtime = self.path.stat().st_mtime
            self.data = json.loads(self.path.read_text(encoding="utf-8")) or {}
        except (OSError, ValueError):
            self.data = {}

    def _sync(self):
        """Pick up changes made by an `unban` command while the site runs."""
        try:
            mt = self.path.stat().st_mtime
        except OSError:
            mt = None
        if mt != self._mtime:
            self._load()

    def _save(self):
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text(json.dumps(self.data, indent=1), encoding="utf-8")
        os.replace(tmp, self.path)
        self._mtime = self.path.stat().st_mtime

    def _prune(self, now: float):
        drop = [k for k, r in self.data.items()
                if not self._banned_rec(r, now) and now - r.get("last", 0) > self.window_s]
        for k in drop:
            del self.data[k]

    @staticmethod
    def _banned_rec(r: dict, now: float) -> bool:
        if not r.get("banned"):
            return False
        until = r.get("until")
        return until is None or until > now

    def banned(self, ip: str) -> dict | None:
        with self.lock:
            self._sync()
            r = self.data.get(ban_key(ip))
            now = time.time()
            if r and self._banned_rec(r, now):
                return {"until": r.get("until"), "fails": r.get("fails", 0)}
            return None

    def _fails_now(self, r: dict | None, now: float) -> int:
        """The failures that still count against an address, as fail() would see them."""
        if not r:
            return 0
        if r.get("banned"):
            return self.max_fails if self._banned_rec(r, now) else 0
        if now - r.get("last", 0) > self.window_s:
            return 0
        return int(r.get("fails", 0))

    def reserve(self, ip: str) -> str:
        """Before checking a password or token: hold one of this address's remaining tries.

        Returns "ok" (call release() once the result is recorded with fail() or success()), "banned", or
        "busy" when another check from this address is still running or its running checks would use up
        its last tries. Without this, requests sent at the same moment all pass the ban check before any
        of them is counted, and far more than max_fails passwords get tried."""
        k = ban_key(ip)
        now = time.time()
        with self.lock:
            self._sync()
            r = self.data.get(k)
            if r and self._banned_rec(r, now):
                return "banned"
            pending = self.pending.get(k, 0)
            if pending >= 1 or self._fails_now(r, now) + pending >= self.max_fails:
                return "busy"
            self.pending[k] = pending + 1
            return "ok"

    def release(self, ip: str):
        """The check that reserve() allowed is over."""
        k = ban_key(ip)
        with self.lock:
            n = self.pending.get(k, 0) - 1
            if n > 0:
                self.pending[k] = n
            else:
                self.pending.pop(k, None)

    def fail(self, ip: str, what: str = "login") -> dict:
        """Count a failure; returns {fails, left, banned, until}."""
        k = ban_key(ip)
        now = time.time()
        with self.lock:
            self._sync()
            self._prune(now)
            r = self.data.get(k) or {"fails": 0, "first": now}
            if r.get("banned") and not self._banned_rec(r, now):  # an expired ban starts afresh
                r = {"fails": 0, "first": now}
            r["fails"] = int(r.get("fails", 0)) + 1
            r["last"] = now
            r["what"] = what
            if r["fails"] >= self.max_fails and not r.get("banned"):
                r["banned"] = True
                r["banned_at"] = now
                r["until"] = now + self.ban_s if self.ban_s else None
            self.data[k] = r
            self._save()
            return {"fails": r["fails"], "left": max(0, self.max_fails - r["fails"]), "banned": bool(r.get("banned")),
                    "until": r.get("until")}

    def success(self, ip: str):
        k = ban_key(ip)
        with self.lock:
            self._sync()
            if k in self.data and not self.data[k].get("banned"):
                del self.data[k]
                self._save()

    def unban(self, ip_or_key: str) -> bool:
        with self.lock:
            self._sync()
            k = ip_or_key if ip_or_key in self.data else ban_key(ip_or_key)
            if k in self.data:
                del self.data[k]
                self._save()
                return True
            return False

    def listing(self) -> list[dict]:
        now = time.time()
        with self.lock:
            return [{"address": k, "fails": r.get("fails", 0), "banned": self._banned_rec(r, now),
                     "until": r.get("until"), "last": r.get("last")} for k, r in sorted(self.data.items())]
