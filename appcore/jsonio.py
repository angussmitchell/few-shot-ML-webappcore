"""JSON files shared by the apps' run, job and result stores. Standard library only.

  write_json(p, data)         atomic (storage.atomic_write): a reader never sees half a file, two writers
                              never share a temp file; backup=True keeps the previous version as <p>.bak
  read_json(p, default)       for reading only: a missing or unreadable file gives `default`
  load_json(p, default)       for read-modify-write: a missing file gives `default`, but a damaged one is
                              moved aside (<p>.corrupt-<time>) and <p>.bak used instead, or DamagedFile is
                              raised, so a damaged file is never silently replaced by an empty one
  update_json(p, fn, default) read, change and write under a lock that holds across processes
  append_jsonl / read_jsonl   JSON-lines logs;  tail(p, n): last lines of a text file
  new_id / safe_id            sortable ids, and ids that can't leave their folder
"""
from __future__ import annotations

import copy
import json
import os
import random
import string
import time
from datetime import datetime
from pathlib import Path
from typing import Callable

from . import storage


class DamagedFile(ValueError):
    """A JSON file that can't be read and has no good backup; nothing was overwritten."""

    status = 500


def new_id(prefix: str = "run") -> str:
    """A sortable, readable id: prefix_YYYYmmdd_HHMMSS_abcd."""
    tag = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
    return f"{prefix}_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{tag}"


def safe_id(value: str) -> str:
    """Refuse ids that could leave their folder (used as KeyError -> 404 by the handlers)."""
    if not value or any(c in value for c in "/\\.:\x00") or len(value) > 120:
        raise KeyError(value)
    return value


def _default(o):
    try:
        import numpy as np
        if isinstance(o, np.generic):
            return o.item()
        if isinstance(o, np.ndarray):
            return o.tolist()
    except ImportError:
        pass
    if isinstance(o, Path):
        return str(o)
    return str(o)


def dumps(data, indent: int | None = None) -> str:
    return json.dumps(data, ensure_ascii=False, default=_default, indent=indent)


def write_json(p: Path, data, indent: int | None = None, backup: bool = False, durable: bool = True) -> None:
    """Write atomically. backup=True first keeps the current file as <p>.bak (for load_json to fall back on)."""
    p = Path(p)
    text = dumps(data, indent)
    if backup and p.exists():
        try:
            storage.copy_atomic(p, p.with_name(p.name + ".bak"))
        except OSError:
            pass
    storage.atomic_write(p, text, durable=durable)


def read_json(p: Path, default=None):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def load_json(p: Path, default=None):
    """Read for a read-modify-write: see the module notes. Returns a copy of `default` for a missing file."""
    p = Path(p)
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return copy.deepcopy(default)
    except (ValueError, UnicodeDecodeError):
        pass
    aside = p.with_name(f"{p.name}.corrupt-{time.strftime('%Y%m%d-%H%M%S')}")
    try:
        os.replace(p, aside)
    except OSError:
        aside = p
    bak = p.with_name(p.name + ".bak")
    try:
        with open(bak, encoding="utf-8") as f:
            good = json.load(f)
    except (OSError, ValueError):
        raise DamagedFile(f"{p.name} is damaged and has no usable backup; it was kept as {aside.name}") from None
    print(f"[appcore] {p} was damaged (kept as {aside.name}); using {bak.name}", flush=True)
    return good


def update_json(p: Path, fn: Callable, default=None, indent: int | None = None, backup: bool = False,
                durable: bool = True):
    """Read p, apply fn, write the result; all under a lock that also holds across processes.

    fn gets the current value (a copy of `default` when the file doesn't exist) and either returns the
    new value or changes it in place and returns None. Returns what was written."""
    p = Path(p)
    with storage.file_lock(p):
        cur = load_json(p, default)
        new = fn(cur)
        if new is None:
            new = cur
        write_json(p, new, indent=indent, backup=backup, durable=durable)
        return new


def append_jsonl(p: Path, rec: dict) -> None:
    """Append one record; a single write() of one line, so concurrent appenders don't interleave."""
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    line = (json.dumps(rec, default=_default) + "\n").encode("utf-8")
    fd = os.open(p, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
    try:
        os.write(fd, line)
    finally:
        os.close(fd)


def read_jsonl(p: Path) -> list[dict]:
    out = []
    try:
        with open(p, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
    except OSError:
        pass
    return out


def tail(p: Path, n: int = 40) -> str:
    """The last n lines of a text file ('' if it doesn't exist); reads only the end of a big file."""
    try:
        with open(p, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - max(4096, n * 400))
            f.seek(start)
            data = f.read().decode("utf-8", errors="replace")
    except OSError:
        return ""
    lines = data.splitlines(keepends=True)
    if start and lines:
        lines = lines[1:]  # the first one is probably cut
    return "".join(lines[-n:])
