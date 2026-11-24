"""Files that survive crashes, concurrent writers and names from outside. Standard library only.

  safe_join(root, rel)       a path under root from an outside name (browser upload, Google Drive, zip)
                             or ValidationError: no "..", no hidden or control characters, never outside root
  atomic_write(path, data)   write through a temp file of this writer's own, fsync, then rename: a reader sees
                             the old file or the new one, never half of one, and a power cut can't leave it empty
  file_lock(path)            an exclusive lock (fcntl) that also holds across processes (web server and jobs)
  staged_dir(dest)           build a folder as dest.partial/, renamed to dest only when it is complete
  Trash(root)                deleting moves things to <root>/<date>_<name>/ for `days`, then purge() removes them
  sha256_file(path)          a file's checksum, read in pieces

Containers run on Linux, so locks use fcntl. Elsewhere file_lock only locks within the process.
"""
from __future__ import annotations

import contextlib
import hashlib
import json
import os
import secrets
import shutil
import threading
import time
import unicodedata
from pathlib import Path
from typing import Callable, Iterator

from .errors import ValidationError

try:
    import fcntl
except ImportError:  # pragma: no cover - not Linux
    fcntl = None

_thread_locks: dict[str, threading.RLock] = {}
_thread_locks_guard = threading.Lock()
_held = threading.local()  # lock files this thread holds already (so file_lock can be nested)


# ---------------------------------------------------------------------------- names from outside
def safe_name(part: str) -> str:
    """One path part from outside, or ValidationError."""
    p = unicodedata.normalize("NFC", str(part))
    if (not p or p in (".", "..") or p.startswith(".") or "/" in p or "\\" in p or "\x00" in p
            or any(ord(c) < 32 or ord(c) == 127 for c in p) or len(p.encode("utf-8")) > 255):
        raise ValidationError(f"bad file name: {part!r}")
    return p


def safe_join(root: Path, rel: str, max_parts: int = 8) -> Path:
    """root / rel for a relative path from outside (forward or back slashes), or ValidationError.

    Refuses "..", hidden names (".x"), control characters, absolute paths and more than `max_parts`
    levels, and checks the result really is inside root (symlinks included)."""
    rel = unicodedata.normalize("NFC", str(rel or "")).replace("\\", "/")
    if rel.startswith("/") or (len(rel) > 1 and rel[1] == ":"):
        raise ValidationError("bad file path: it must be relative")
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or len(parts) > max_parts:
        raise ValidationError("bad file path")
    parts = [safe_name(p) for p in parts]
    root = Path(root)
    out = root.joinpath(*parts)
    r = root.resolve()
    if r not in out.resolve().parents:
        raise ValidationError("bad file path")
    return out


# ---------------------------------------------------------------------------- locks
@contextlib.contextmanager
def file_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive lock named after `path` (a `<path>.lock` file next to it), across threads and processes.
    A thread may nest it (e.g. update_json inside a bigger change to the same file)."""
    path = Path(path)
    lock_path = path.with_name(path.name + ".lock")
    key = str(lock_path.resolve()) if lock_path.parent.exists() else str(lock_path)
    with _thread_locks_guard:
        tl = _thread_locks.setdefault(key, threading.RLock())
    with tl:
        held = getattr(_held, "keys", None)
        if held is None:
            held = _held.keys = set()
        if fcntl is None or key in held:  # nested in this thread: the outer call holds the file lock
            yield
            return
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            held.add(key)
            yield
        finally:
            held.discard(key)
            try:
                fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)


# ---------------------------------------------------------------------------- writing
def _fsync_dir(d: Path) -> None:
    try:
        fd = os.open(d, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def atomic_write(path: Path, data: bytes | str | Callable, mode: int | None = None, durable: bool = True) -> Path:
    """Replace `path` with new content in one step.

    `data` is bytes, text (UTF-8), or a function given the open binary temp file to write into
    (for big outputs: images, model weights, numpy archives). The temp file is this writer's own
    (`.<name>.<pid>.<random>.tmp`), so two writers never trip over each other. With durable=True the
    data and the folder entry are flushed to disk before returning. A failure leaves the old file."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp")
    try:
        with open(tmp, "wb") as f:
            if callable(data):
                data(f)
            else:
                f.write(data.encode("utf-8") if isinstance(data, str) else data)
            f.flush()
            if durable:
                os.fsync(f.fileno())
        if mode is not None:
            os.chmod(tmp, mode)
        elif path.exists():
            os.chmod(tmp, path.stat().st_mode & 0o777)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp.unlink()
        raise
    if durable:
        _fsync_dir(path.parent)
    return path


def copy_atomic(src: Path, dest: Path) -> Path:
    """Copy a file so that dest is either the old file or a complete copy."""
    def write(f):
        with open(src, "rb") as s:
            shutil.copyfileobj(s, f, 1 << 20)
    return atomic_write(dest, write)


def clean_stale_temps(folder: Path, older_than_s: float = 3600) -> int:
    """Remove temp files a killed writer left behind (`.*.tmp`), older than `older_than_s`. Returns how many."""
    n = 0
    now = time.time()
    for p in Path(folder).rglob(".*.tmp"):
        try:
            if now - p.stat().st_mtime > older_than_s:
                p.unlink()
                n += 1
        except OSError:
            continue
    return n


@contextlib.contextmanager
def staged_dir(dest: Path) -> Iterator[Path]:
    """Build a folder in one go: yields `<dest>.partial/` (emptied first); on success it becomes `dest`
    (an older dest is moved aside, then removed). On an error the partial folder stays for inspection
    and dest is untouched."""
    dest = Path(dest)
    part = dest.with_name(dest.name + ".partial")
    if part.exists():
        shutil.rmtree(part)
    part.mkdir(parents=True)
    yield part
    old = None
    if dest.exists():
        old = dest.with_name(f"{dest.name}.old-{secrets.token_hex(3)}")
        os.replace(dest, old)
    os.replace(part, dest)
    _fsync_dir(dest.parent)
    if old is not None:
        shutil.rmtree(old, ignore_errors=True)


def sha256_file(path: Path, chunk: int = 1 << 20) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            b = f.read(chunk)
            if not b:
                break
            h.update(b)
    return h.hexdigest()


# ---------------------------------------------------------------------------- trash
class Trash:
    """Deleting moves an item here instead. Each item is <root>/<YYYYmmdd-HHMMSS>_<name>/ with the
    item itself inside and `trash.json` saying where it came from and when. `purge()` removes items
    older than `days`; `restore()` puts one back."""

    META = "trash.json"

    def __init__(self, root: Path, days: float = 30):
        self.root = Path(root)
        self.days = days

    def put(self, item: Path, kind: str = "", note: str = "") -> Path:
        """Move a file or folder into the trash; returns the trash entry folder."""
        item = Path(item)
        if not item.exists():
            raise KeyError(str(item))
        self.root.mkdir(parents=True, exist_ok=True)
        entry = self.root / f"{time.strftime('%Y%m%d-%H%M%S')}_{safe_name(item.name)}_{secrets.token_hex(2)}"
        entry.mkdir()
        meta = {"from": str(item), "name": item.name, "kind": kind, "note": note,
                "deleted_at": time.time(), "deleted": time.strftime("%Y-%m-%d %H:%M:%S")}
        atomic_write(entry / self.META, json.dumps(meta, indent=1))
        try:
            os.replace(item, entry / item.name)
        except OSError:  # another file system: copy, then remove
            if item.is_dir():
                shutil.copytree(item, entry / item.name, symlinks=True)
                shutil.rmtree(item)
            else:
                shutil.copy2(item, entry / item.name)
                item.unlink()
        return entry

    def list(self) -> list[dict]:
        out = []
        if not self.root.exists():
            return out
        for e in sorted(self.root.iterdir(), reverse=True):
            try:
                meta = json.loads((e / self.META).read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            out.append({"entry": e.name, **meta})
        return out

    def restore(self, entry: str, to: Path | None = None) -> Path:
        e = self.root / safe_name(entry)
        meta = json.loads((e / self.META).read_text(encoding="utf-8"))
        dest = Path(to) if to else Path(meta["from"])
        if dest.exists():
            raise ValidationError(f"{dest} exists already; restore it somewhere else")
        dest.parent.mkdir(parents=True, exist_ok=True)
        os.replace(e / meta["name"], dest)
        shutil.rmtree(e)
        return dest

    def purge(self, days: float | None = None) -> int:
        """Remove trash entries older than `days` (default: the trash's own). Returns how many."""
        limit = time.time() - 86400 * (self.days if days is None else days)
        n = 0
        for item in self.list():
            if item.get("deleted_at", 0) < limit:
                shutil.rmtree(self.root / item["entry"], ignore_errors=True)
                n += 1
        return n
