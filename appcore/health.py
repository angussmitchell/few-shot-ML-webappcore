"""Container health check: `python -m appcore.health [URL]`. Standard library only.

Exits 0 when GET URL answers 200 with {"ok": true}, else 1. The default URL is
http://127.0.0.1:$PORT/healthz ($PORT defaults to 8000). The slim Debian images have no curl,
so Docker's HEALTHCHECK runs this instead:

    HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD ["python", "-m", "appcore.health"]
"""
from __future__ import annotations

import json
import os
import sys
import urllib.request


def check(url: str | None = None, timeout: float = 4.0) -> tuple[bool, str]:
    url = url or f"http://127.0.0.1:{os.environ.get('PORT', '8000')}/healthz"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # never through a proxy
    try:
        with opener.open(url, timeout=timeout) as r:
            body = r.read(4096)
            ok = r.status == 200 and bool(json.loads(body or b"{}").get("ok"))
            return ok, f"{r.status} {body[:200]!r}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    ok, note = check(argv[0] if argv else None)
    if not ok:
        print(f"unhealthy: {note}", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
