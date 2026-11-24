"""Is this copy of appcore the one that was vendored? Standard library only.

Apps carry a copy of appcore (this folder) and of web/core/, made by appcore's tools/vendor.py,
which writes appcore/VENDORED.json: the appcore version and commit, and the sha256 of every file.
An app's test suite calls

    from appcore._vendor import check
    assert check() == []

so a local edit to the shared core is caught: make it in the appcore repo instead, then vendor
it into every app. `python -m appcore._vendor` prints the same.
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

MANIFEST = "VENDORED.json"
PACKAGE = Path(__file__).resolve().parent
# What gets vendored: (folder in the appcore repo, file patterns)
TREES = (("appcore", ("*.py", "*.yml", "*.sh", "*.Dockerfile", "*.md")), ("web/core", ("*.js", "*.css")))


def sha256(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def tree_files(root: Path) -> dict[str, str]:
    """{relative path: sha256} of the vendored files under a repo root."""
    root = Path(root)
    out = {}
    for folder, patterns in TREES:
        base = root / folder
        if not base.is_dir():
            continue
        for pat in patterns:
            for p in base.rglob(pat):
                if "__pycache__" in p.parts or not p.is_file():
                    continue
                out[p.relative_to(root).as_posix()] = sha256(p)
    return dict(sorted(out.items()))


def tree_hash(files: dict[str, str]) -> str:
    h = hashlib.sha256()
    for rel, digest in sorted(files.items()):
        h.update(f"{rel}\0{digest}\n".encode())
    return h.hexdigest()


def manifest(root: Path | None = None) -> dict:
    root = Path(root) if root else PACKAGE.parent
    try:
        return json.loads((root / "appcore" / MANIFEST).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def check(root: Path | None = None) -> list[str]:
    """Differences between the app's copy and what was vendored; empty when they match."""
    root = Path(root) if root else PACKAGE.parent
    m = manifest(root)
    if not m:
        return [f"appcore/{MANIFEST} is missing: vendor appcore with its tools/vendor.py"]
    want = m.get("files", {})
    have = tree_files(root)
    problems = []
    for rel in sorted(set(want) | set(have)):
        if rel not in have:
            problems.append(f"{rel}: missing")
        elif rel not in want:
            problems.append(f"{rel}: not part of appcore {m.get('version')}; app code belongs outside appcore/ and web/core/")
        elif have[rel] != want[rel]:
            problems.append(f"{rel}: edited since it was vendored; make the change in the appcore repo")
    return problems


def main() -> int:
    m = manifest()
    problems = check()
    print(f"appcore {m.get('version', '?')} ({str(m.get('commit', '?'))[:10]})")
    for p in problems:
        print(f"  {p}")
    print("matches what was vendored" if not problems else f"{len(problems)} differences")
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
