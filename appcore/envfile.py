"""Settings from environment variables, then a KEY=value env file that git never sees.

Used by the field site (FIELD_*), the sporophyte site (SPORO_*) and anything else that
runs as a service. Secrets go in as hashes (see auth.py), except random signing keys.
"""
from __future__ import annotations

import ipaddress
import os
import secrets
from pathlib import Path


def read_env(path: Path) -> dict[str, str]:
    """Parse KEY=value lines; blank lines and # comments are skipped, quotes stripped."""
    out: dict[str, str] = {}
    try:
        text = Path(path).read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        out[k.strip()] = v.strip().strip('"').strip("'")
    return out


class Settings:
    """Environment variables win, then the env file, then `defaults`."""

    defaults: dict[str, str] = {}
    header = ["# Settings. Never commit this file.", "# Secrets are stored hashed."]
    log_tag = "[settings]"

    def __init__(self, path: Path, defaults: dict[str, str] | None = None):
        self.path = Path(path)
        if defaults is not None:
            self.defaults = defaults
        self.reload()

    def reload(self):
        self.file = read_env(self.path)

    def get(self, key: str) -> str:
        v = os.environ.get(key)
        if v is None:
            v = self.file.get(key)
        if v is None:
            v = self.defaults.get(key, "")
        return v

    def int(self, key: str) -> int:
        try:
            return int(float(self.get(key)))
        except ValueError:
            return int(self.defaults[key])

    def float(self, key: str) -> float:
        try:
            return float(self.get(key))
        except ValueError:
            return float(self.defaults[key])

    def flag(self, key: str) -> bool:
        return self.get(key).strip().lower() in ("1", "true", "yes", "on")

    def list(self, key: str) -> list[str]:
        return [x.strip() for x in self.get(key).split(",") if x.strip()]

    def networks(self, key: str) -> list:
        nets = []
        for x in self.list(key):
            try:
                nets.append(ipaddress.ip_network(x, strict=False))
            except ValueError:
                print(f"{self.log_tag} ignoring bad address range in {key}: {x}")
        return nets

    def dir(self, key: str, default: Path) -> Path:
        """A folder setting (created if missing); empty means `default`."""
        d = self.get(key)
        p = Path(d) if d else Path(default)
        p.mkdir(parents=True, exist_ok=True)
        return p

    def set(self, key: str, value: str) -> None:
        """Write one key into the env file, keeping its other lines and comments."""
        lines = []
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = list(self.header)
        done = False
        for i, line in enumerate(lines):
            s = line.strip()
            if s and not s.startswith("#") and "=" in s and s.split("=", 1)[0].strip() == key:
                lines[i] = f"{key}={value}"
                done = True
        if not done:
            lines.append(f"{key}={value}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        old = self.path.stat() if self.path.exists() else None
        tmp = self.path.with_name(self.path.name + ".tmp")
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        try:  # keep the file private, and keep its owner (the service user) if we're root
            os.chmod(tmp, (old.st_mode & 0o777) if old else 0o600)
            if old and hasattr(os, "chown") and os.geteuid() == 0:
                os.chown(tmp, old.st_uid, old.st_gid)
        except (OSError, AttributeError):
            pass
        os.replace(tmp, self.path)
        self.reload()

    def secret(self, key: str) -> bytes:
        """A random signing key, made and saved on first use."""
        s = self.get(key)
        if not s:
            s = secrets.token_urlsafe(32)
            try:
                self.set(key, s)
            except OSError:
                print(f"{self.log_tag} could not save {key}; logins will not survive a restart")
                os.environ[key] = s
        return s.encode()
