#!/usr/bin/env python3
"""Copy appcore into an app repository, or check an app's copy.

    python tools/vendor.py into ../sporophyte-counter     # copy appcore/ and web/core/, write VENDORED.json
    python tools/vendor.py check ../sporophyte-counter    # what differs from the vendored version
    python tools/vendor.py diff ../sporophyte-counter     # what differs from this checkout (before vendoring)

`into` refuses to run when the app's copy has local edits (they would be lost) unless --force is
given: move those edits into this repo first. Files that this version no longer has are removed
from the app. The app then commits the result as one commit, e.g. "Vendor appcore 0.1.0".
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from appcore import __version__  # noqa: E402
from appcore._vendor import MANIFEST, check, tree_files, tree_hash  # noqa: E402


def commit() -> str:
    try:
        sha = subprocess.run(["git", "-C", str(HERE), "rev-parse", "HEAD"], capture_output=True, text=True,
                             check=True).stdout.strip()
        dirty = subprocess.run(["git", "-C", str(HERE), "status", "--porcelain", "--", "appcore", "web/core"],
                               capture_output=True, text=True, check=True).stdout.strip()
        return sha + ("-dirty" if dirty else "")
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def into(app: Path, force: bool = False) -> int:
    app = Path(app).resolve()
    if not (app / ".git").exists():
        print(f"{app} is not a git repository", file=sys.stderr)
        return 2
    if (app / "appcore" / MANIFEST).exists():
        problems = check(app)
        if problems and not force:
            print("The app's copy has changes that would be lost:", file=sys.stderr)
            for p in problems:
                print(f"  {p}", file=sys.stderr)
            print("Move them into the appcore repo, or run again with --force.", file=sys.stderr)
            return 1
    src = tree_files(HERE)
    old = tree_files(app)
    for rel in old:
        if rel not in src:
            (app / rel).unlink()
            print(f"removed {rel}")
    for rel in src:
        dest = app / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(HERE / rel, dest)
    sha = commit()
    m = {"name": "appcore", "version": __version__, "commit": sha, "source": "https://github.com/angussmitchell/few-shot-ML-webappcore",
         "tree": tree_hash(src), "files": src,
         "note": "Copied by appcore's tools/vendor.py. Don't edit these files here: change appcore and vendor again."}
    (app / "appcore" / MANIFEST).write_text(json.dumps(m, indent=1) + "\n", encoding="utf-8")
    changed = sum(1 for rel in src if old.get(rel) != src[rel])
    print(f"appcore {__version__} ({sha[:10]}) -> {app}: {changed} files changed, {len(src)} in all")
    if sha.endswith("-dirty") or sha == "unknown":
        print("warning: this appcore checkout has uncommitted changes; commit them first", file=sys.stderr)
    return 0


def diff(app: Path) -> int:
    src, have = tree_files(HERE), tree_files(Path(app))
    n = 0
    for rel in sorted(set(src) | set(have)):
        if src.get(rel) != have.get(rel):
            state = "only in the app" if rel not in src else "not in the app yet" if rel not in have else "differs"
            print(f"  {rel}: {state}")
            n += 1
    print(f"{n} files differ from this checkout")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("cmd", choices=("into", "check", "diff"))
    ap.add_argument("app", help="the app repository's folder")
    ap.add_argument("--force", action="store_true")
    a = ap.parse_args(argv)
    if a.cmd == "into":
        return into(Path(a.app), a.force)
    if a.cmd == "diff":
        return diff(Path(a.app))
    problems = check(Path(a.app))
    for p in problems:
        print(f"  {p}")
    print("matches what was vendored" if not problems else f"{len(problems)} differences")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
