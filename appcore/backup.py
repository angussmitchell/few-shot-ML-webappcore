"""Local snapshots of an app's data, with checksums. Standard library only.

    python -m appcore.backup snapshot --src state=/state --src data=/data --to /backup [--exclude 'cache/*']
    python -m appcore.backup list    --to /backup
    python -m appcore.backup verify  --to /backup [--snapshot 20261124-0300]
    python -m appcore.backup restore --to /backup --snapshot 20261124-0300 --name state --into /restore/state
    python -m appcore.backup prune   --to /backup [--daily 7 --weekly 4 --monthly 6]

Each snapshot is a folder <to>/<YYYYmmdd-HHMMSS>/<name>/... plus manifest.json (size, mtime and
sha256 of every file). It is built as <stamp>.partial and renamed when complete, so a half-made
snapshot never looks like a good one.

- A file that hasn't changed since the previous snapshot (same size and mtime) is a hard link to
  the copy already there: a nightly snapshot of a large photo folder costs only what changed.
  Snapshot files are made read-only; never edit them in place.
- SQLite databases are copied with SQLite's own backup API, so a database being written is still
  copied consistently (its -wal and -shm files are left out; the copy has everything).
- restore() never writes over anything: it restores into a folder that doesn't exist yet.

This is the local half of the backup plan. The snapshot folder should live on a different disk
(or volume) from the data, and be copied off the machine (restic or rclone) for the other half.
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import os
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

from . import storage

MANIFEST = "manifest.json"
SQLITE_MAGIC = b"SQLite format 3\x00"
ALWAYS_SKIP = ("*.lock", ".*.tmp", "*-wal", "*-shm", "*-journal", "*.partial", "__pycache__")
STAMP = "%Y%m%d-%H%M%S"


def _is_sqlite(p: Path) -> bool:
    try:
        with open(p, "rb") as f:
            return f.read(16) == SQLITE_MAGIC
    except OSError:
        return False


def _skipped(rel: str, patterns: tuple[str, ...], is_dir: bool = False) -> bool:
    """A pattern with a "/" matches the path from the source's top ("cache/*"); one without matches
    any file or folder name ("*.lock")."""
    name = rel.rsplit("/", 1)[-1]
    probe = rel + "/x" if is_dir else rel
    return any(fnmatch.fnmatchcase(probe, pat) if "/" in pat else fnmatch.fnmatchcase(name, pat)
               for pat in patterns)


def _walk(src: Path, patterns: tuple[str, ...]):
    """(relative posix path, Path) of every regular file under src, skipping symlinks and excluded paths."""
    src = Path(src)
    if src.is_file():
        yield src.name, src
        return
    for dirpath, dirnames, filenames in os.walk(src):
        here = Path(dirpath)
        reldir = here.relative_to(src).as_posix()
        reldir = "" if reldir == "." else reldir + "/"
        dirnames[:] = sorted(d for d in dirnames
                             if not (here / d).is_symlink() and not _skipped(reldir + d, patterns, is_dir=True))
        for f in sorted(filenames):
            p = here / f
            rel = reldir + f
            if p.is_symlink() or not p.is_file() or _skipped(rel, patterns):
                continue
            yield rel, p


def snapshots(to: Path) -> list[Path]:
    """Complete snapshots, oldest first."""
    to = Path(to)
    if not to.exists():
        return []
    out = []
    for d in to.iterdir():
        if d.is_dir() and not d.name.endswith(".partial") and (d / MANIFEST).exists():
            try:
                datetime.strptime(d.name, STAMP)
            except ValueError:
                continue
            out.append(d)
    return sorted(out, key=lambda d: d.name)


def _copy_sqlite(src: Path, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    s = sqlite3.connect(f"file:{src}?mode=ro", uri=True, timeout=60)
    d = sqlite3.connect(dest)
    try:
        s.backup(d)
    finally:
        d.close()
        s.close()


def snapshot(sources: dict[str, Path], to: Path, exclude: tuple[str, ...] = (), stamp: str | None = None,
             log=print) -> Path:
    """Make one snapshot of `sources` (name -> folder or file) under `to`; returns its folder."""
    to = Path(to)
    to.mkdir(parents=True, exist_ok=True)
    patterns = ALWAYS_SKIP + tuple(exclude)
    for name in sources:
        storage.safe_name(name)
    prev = snapshots(to)
    prev = prev[-1] if prev else None
    prev_files = {}
    if prev is not None:
        try:
            prev_files = json.loads((prev / MANIFEST).read_text(encoding="utf-8")).get("files", {})
        except (OSError, ValueError):
            prev_files = {}
    stamp = stamp or time.strftime(STAMP)
    dest = to / stamp
    if dest.exists():
        raise FileExistsError(dest)
    files: dict[str, dict] = {}
    linked = copied = 0
    started = time.time()
    with storage.staged_dir(dest) as part:
        for name, src in sources.items():
            src = Path(src)
            if not src.exists():
                log(f"[backup] {name}: {src} is missing; skipped")
                continue
            for rel, p in _walk(src, patterns):
                key = f"{name}/{rel}"
                out = part / name / rel
                out.parent.mkdir(parents=True, exist_ok=True)
                try:
                    st = p.stat()
                    old = prev_files.get(key)
                    if _is_sqlite(p):
                        _copy_sqlite(p, out)
                        copied += 1
                    elif (old and prev is not None and old.get("size") == st.st_size
                          and old.get("mtime_ns") == st.st_mtime_ns and (prev / key).exists()):
                        os.link(prev / key, out)
                        linked += 1
                        files[key] = old
                        continue
                    else:
                        shutil.copy2(p, out)
                        copied += 1
                    os.chmod(out, 0o444)
                    files[key] = {"size": out.stat().st_size, "mtime_ns": st.st_mtime_ns,
                                  "sha256": storage.sha256_file(out)}
                except FileNotFoundError:  # removed while we were copying
                    continue
                except OSError as e:
                    log(f"[backup] {key}: {e}")
                    files[key] = {"error": str(e)}
        manifest = {"stamp": stamp, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "sources": {k: str(v) for k, v in sources.items()}, "exclude": list(exclude),
                    "previous": prev.name if prev else None, "files": files,
                    "copied": copied, "linked": linked, "seconds": round(time.time() - started, 1)}
        storage.atomic_write(part / MANIFEST, json.dumps(manifest, indent=1))
    log(f"[backup] {dest.name}: {len(files)} files ({copied} copied, {linked} unchanged) "
        f"in {time.time() - started:.0f} s")
    return dest


def verify(snap: Path) -> list[str]:
    """Problems with a snapshot (missing, changed or unreadable files); empty when it is good."""
    snap = Path(snap)
    try:
        manifest = json.loads((snap / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        return [f"{snap.name}: no readable manifest ({e})"]
    problems = []
    for key, meta in manifest.get("files", {}).items():
        p = snap / key
        if "error" in meta:
            problems.append(f"{key}: not copied ({meta['error']})")
            continue
        try:
            if p.stat().st_size != meta["size"] or storage.sha256_file(p) != meta["sha256"]:
                problems.append(f"{key}: changed since the snapshot")
        except OSError as e:
            problems.append(f"{key}: {e}")
    return problems


def restore(snap: Path, name: str, into: Path) -> Path:
    """Copy source `name` of a snapshot into the new folder `into` (which must not exist yet)."""
    snap = Path(snap)
    src = snap / storage.safe_name(name)
    into = Path(into)
    if not src.exists():
        raise KeyError(name)
    if into.exists():
        raise FileExistsError(f"{into} exists; restore into a new folder and move things across")
    with storage.staged_dir(into) as part:
        shutil.copytree(src, part, dirs_exist_ok=True)
        for dirpath, _dirs, filenames in os.walk(part):
            for f in filenames:
                os.chmod(Path(dirpath) / f, 0o644)
    return into


def prune(to: Path, daily: int = 7, weekly: int = 4, monthly: int = 6, log=print) -> list[str]:
    """Keep the newest snapshot of each of the last `daily` days, `weekly` ISO weeks and `monthly`
    months (the newest one always); remove the rest. Returns the names removed."""
    snaps = snapshots(to)
    keep = set()
    if snaps:
        keep.add(snaps[-1].name)
    seen: dict[str, set] = {"d": set(), "w": set(), "m": set()}
    limits = {"d": daily, "w": weekly, "m": monthly}
    for d in reversed(snaps):
        t = datetime.strptime(d.name, STAMP)
        keys = {"d": t.strftime("%Y-%m-%d"), "w": "%d-W%02d" % t.isocalendar()[:2], "m": t.strftime("%Y-%m")}
        for kind, k in keys.items():
            if k not in seen[kind] and len(seen[kind]) < limits[kind]:
                seen[kind].add(k)
                keep.add(d.name)
    removed = []
    for d in snaps:
        if d.name not in keep:
            shutil.rmtree(d, ignore_errors=True)
            removed.append(d.name)
    for d in Path(to).glob("*.partial"):  # left by a snapshot that was cut off
        if time.time() - d.stat().st_mtime > 86400:
            shutil.rmtree(d, ignore_errors=True)
    if removed:
        log(f"[backup] removed {len(removed)} old snapshots: {', '.join(removed)}")
    return removed


def _find(to: Path, stamp: str | None) -> Path:
    snaps = snapshots(to)
    if not snaps:
        raise SystemExit(f"no snapshots in {to}")
    if not stamp:
        return snaps[-1]
    for d in snaps:
        if d.name == stamp:
            return d
    raise SystemExit(f"no snapshot {stamp} in {to}")


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m appcore.backup", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("snapshot")
    s.add_argument("--src", action="append", required=True, help="name=path (repeat)")
    s.add_argument("--exclude", action="append", default=[], help="glob, relative to a source (repeat)")
    s.add_argument("--prune", action="store_true", help="prune with the default policy afterwards")
    for n in ("list", "verify", "restore", "prune"):
        sub.add_parser(n)
    for p in sub.choices.values():
        p.add_argument("--to", required=True, help="the snapshot folder")
    sub.choices["verify"].add_argument("--snapshot")
    sub.choices["verify"].add_argument("--all", action="store_true")
    r = sub.choices["restore"]
    r.add_argument("--snapshot")
    r.add_argument("--name", required=True)
    r.add_argument("--into", required=True)
    pr = sub.choices["prune"]
    pr.add_argument("--daily", type=int, default=7)
    pr.add_argument("--weekly", type=int, default=4)
    pr.add_argument("--monthly", type=int, default=6)
    a = ap.parse_args(argv)
    to = Path(a.to)
    if a.cmd == "snapshot":
        sources = {}
        for item in a.src:
            name, _, path = item.partition("=")
            if not path:
                raise SystemExit(f"--src {item}: use name=path")
            sources[name] = Path(path)
        snap = snapshot(sources, to, tuple(a.exclude))
        problems = verify(snap)
        for p in problems:
            print(f"[backup] PROBLEM {p}", file=sys.stderr)
        if a.prune:
            prune(to)
        return 1 if problems else 0
    if a.cmd == "list":
        for d in snapshots(to):
            m = json.loads((d / MANIFEST).read_text(encoding="utf-8"))
            print(f"{d.name}  {len(m.get('files', {})):7d} files  {m.get('copied', 0):6d} copied  "
                  f"{', '.join(m.get('sources', {}))}")
        return 0
    if a.cmd == "verify":
        bad = 0
        for d in (snapshots(to) if a.all else [_find(to, a.snapshot)]):
            problems = verify(d)
            print(f"{d.name}: {'good' if not problems else f'{len(problems)} problems'}")
            for p in problems:
                print(f"  {p}")
            bad += bool(problems)
        return 1 if bad else 0
    if a.cmd == "restore":
        out = restore(_find(to, a.snapshot), a.name, Path(a.into))
        print(f"restored {a.name} into {out}")
        return 0
    if a.cmd == "prune":
        prune(to, a.daily, a.weekly, a.monthly)
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
