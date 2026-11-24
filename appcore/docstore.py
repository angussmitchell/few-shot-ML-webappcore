"""JSON documents in SQLite: transactions, revision numbers and history. Standard library only.

For what people make and edit (labels, datasets, saved graphs, settings documents). Compared with a
folder of JSON files it gives, without changing the "one JSON document per id" way the apps work:

- one writer at a time across threads *and* processes (the web server and its job processes), so
  no update is lost;
- a crash or power cut leaves the last committed state (SQLite's write-ahead log);
- a revision number per document: put(..., rev=n) only succeeds if nobody saved since revision n,
  otherwise Conflict (HTTP 409), so a background job or a second browser tab can't silently undo an edit;
- every replaced or deleted version kept in `history`, so mistakes can be undone;
- quick summaries without reading every document (extract()).

    store = DocStore(state_dir / "state.db")
    doc = store.get("labels:ds_1", "img_9")          # dict with "_rev", or None
    store.put("labels:ds_1", "img_9", {...}, rev=doc["_rev"] if doc else 0)
    store.update("datasets", "ds_1", lambda d: d.update(state="ready"))

The database must be on a local Linux file system (a Docker volume), not a network or Windows share.
"""
from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Callable, Iterator

from .errors import ValidationError

SCHEMA = 1
_SCHEMA_SQL = (
    """CREATE TABLE IF NOT EXISTS docs (kind TEXT NOT NULL, id TEXT NOT NULL, rev INTEGER NOT NULL,
       data TEXT NOT NULL, updated REAL NOT NULL, PRIMARY KEY (kind, id))""",
    """CREATE TABLE IF NOT EXISTS history (kind TEXT NOT NULL, id TEXT NOT NULL, rev INTEGER NOT NULL,
       data TEXT NOT NULL, op TEXT NOT NULL, saved_at REAL NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS history_doc ON history (kind, id, rev)",
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT)",
)


class Conflict(ValidationError):
    """Someone saved this document since the revision you had (answered with 409)."""

    def __init__(self, message: str, current_rev: int):
        super().__init__(message)
        self.status = 409
        self.current_rev = current_rev


def _check(kind: str, doc_id: str) -> None:
    if not kind or not doc_id or len(kind) > 200 or len(doc_id) > 200 or "\x00" in kind + doc_id:
        raise KeyError(doc_id or kind)


class DocStore:
    def __init__(self, path: Path, timeout: float = 30.0):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self._local = threading.local()
        with self._tx() as c:  # (not executescript: it would commit the transaction first)
            for sql in _SCHEMA_SQL:
                c.execute(sql)
            c.execute("INSERT OR IGNORE INTO meta VALUES ('schema', ?)", (str(SCHEMA),))

    # ------------------------------------------------------------------ connections
    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.path, timeout=self.timeout, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute("PRAGMA synchronous=FULL")
            c.execute(f"PRAGMA busy_timeout={int(self.timeout * 1000)}")
            self._local.conn = c
        return c

    @contextlib.contextmanager
    def _tx(self) -> Iterator[sqlite3.Connection]:
        c = self._conn()
        if c.in_transaction:  # nested: part of the caller's transaction
            yield c
            return
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
        except BaseException:
            c.execute("ROLLBACK")
            raise
        c.execute("COMMIT")

    def transaction(self):
        """Group several changes: all of them happen, or none."""
        return self._tx()

    def close(self) -> None:
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None

    # ------------------------------------------------------------------ reading
    @staticmethod
    def _doc(data: str, rev: int) -> dict:
        d = json.loads(data)
        if isinstance(d, dict):
            d["_rev"] = rev
        return d

    def get(self, kind: str, doc_id: str) -> dict | None:
        _check(kind, doc_id)
        row = self._conn().execute("SELECT data, rev FROM docs WHERE kind=? AND id=?", (kind, doc_id)).fetchone()
        return self._doc(*row) if row else None

    def rev(self, kind: str, doc_id: str) -> int:
        row = self._conn().execute("SELECT rev FROM docs WHERE kind=? AND id=?", (kind, doc_id)).fetchone()
        return row[0] if row else 0

    def ids(self, kind: str) -> list[str]:
        return [r[0] for r in self._conn().execute("SELECT id FROM docs WHERE kind=? ORDER BY id", (kind,))]

    def list(self, kind: str) -> list[dict]:
        """Every document of a kind, each with "_id" and "_rev", in id order."""
        out = []
        for doc_id, data, rev in self._conn().execute("SELECT id, data, rev FROM docs WHERE kind=? ORDER BY id", (kind,)):
            d = self._doc(data, rev)
            if isinstance(d, dict):
                d["_id"] = doc_id
            out.append(d)
        return out

    def count(self, kind: str) -> int:
        return self._conn().execute("SELECT COUNT(*) FROM docs WHERE kind=?", (kind,)).fetchone()[0]

    def kinds(self, prefix: str = "") -> list[str]:
        return [r[0] for r in self._conn().execute(
            "SELECT DISTINCT kind FROM docs WHERE kind LIKE ? ESCAPE '\\' ORDER BY kind",
            (prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",))]

    def extract(self, kind: str, fields: dict[str, str]) -> list[dict]:
        """A few values from every document of a kind without loading them in Python, e.g.
        extract("labels:ds_1", {"verified": "$.verified", "boxes": "$.boxes"}) -> [{"_id", "verified", ...}].
        Paths are SQLite JSON paths ($.a.b, $.list[0]); arrays come back as JSON text."""
        names = list(fields)
        for n in names:
            if not n.isidentifier():
                raise ValueError(f"bad field name {n!r}")
        cols = ", ".join("json_extract(data, ?)" for _ in names)
        rows = self._conn().execute(f"SELECT id{', ' if cols else ''}{cols} FROM docs WHERE kind=? ORDER BY id",
                                    (*fields.values(), kind))
        return [{"_id": r[0], **dict(zip(names, r[1:]))} for r in rows]

    # ------------------------------------------------------------------ writing
    @staticmethod
    def _clean(doc) -> str:
        if isinstance(doc, dict):
            doc = {k: v for k, v in doc.items() if k not in ("_rev", "_id")}
        return json.dumps(doc, ensure_ascii=False, separators=(",", ":"), default=str)

    def put(self, kind: str, doc_id: str, doc, rev: int | None = None) -> dict:
        """Save a document. With rev (0 = "it must not exist yet") the save only happens if the stored
        revision is still that one; otherwise Conflict. Returns the saved document with its new "_rev"."""
        _check(kind, doc_id)
        data = self._clean(doc)
        now = time.time()
        with self._tx() as c:
            row = c.execute("SELECT data, rev FROM docs WHERE kind=? AND id=?", (kind, doc_id)).fetchone()
            cur = row[1] if row else 0
            if rev is not None and int(rev) != cur:
                raise Conflict(f"{doc_id} was changed by someone else (revision {cur}, you had {rev}); reload it", cur)
            if row:
                if row[0] == data:
                    return self._doc(data, cur)  # no change: no new revision
                c.execute("INSERT INTO history VALUES (?,?,?,?,?,?)", (kind, doc_id, cur, row[0], "put", now))
                c.execute("UPDATE docs SET data=?, rev=?, updated=? WHERE kind=? AND id=?", (data, cur + 1, now, kind, doc_id))
            else:
                c.execute("INSERT INTO docs VALUES (?,?,?,?,?)", (kind, doc_id, 1, data, now))
        return self._doc(data, cur + 1)

    def update(self, kind: str, doc_id: str, fn: Callable, default=None) -> dict:
        """Read, change and save in one transaction. fn gets the document (without "_rev"; a copy of
        `default` if it doesn't exist; KeyError if neither) and returns the new one or changes it in place."""
        _check(kind, doc_id)
        with self._tx():
            cur = self.get(kind, doc_id)
            if cur is None:
                if default is None:
                    raise KeyError(doc_id)
                cur = json.loads(json.dumps(default))
                rev = 0
            else:
                rev = cur.pop("_rev", 0)
            new = fn(cur)
            return self.put(kind, doc_id, cur if new is None else new, rev=rev)

    def delete(self, kind: str, doc_id: str, rev: int | None = None) -> bool:
        """Remove a document (its last version stays in history). False if it didn't exist."""
        _check(kind, doc_id)
        with self._tx() as c:
            row = c.execute("SELECT data, rev FROM docs WHERE kind=? AND id=?", (kind, doc_id)).fetchone()
            if not row:
                return False
            if rev is not None and int(rev) != row[1]:
                raise Conflict(f"{doc_id} was changed by someone else; reload it", row[1])
            c.execute("INSERT INTO history VALUES (?,?,?,?,?,?)", (kind, doc_id, row[1], row[0], "delete", time.time()))
            c.execute("DELETE FROM docs WHERE kind=? AND id=?", (kind, doc_id))
            return True

    def delete_kind(self, kind: str) -> int:
        """Remove every document of a kind (e.g. all labels of a deleted dataset); history keeps them."""
        n = 0
        with self._tx():
            for doc_id in self.ids(kind):
                n += self.delete(kind, doc_id)
        return n

    # ------------------------------------------------------------------ history
    def history(self, kind: str, doc_id: str, limit: int = 50) -> list[dict]:
        """Earlier versions, newest first: {rev, op, saved_at, doc}."""
        rows = self._conn().execute(
            "SELECT rev, op, saved_at, data FROM history WHERE kind=? AND id=? ORDER BY saved_at DESC, rev DESC LIMIT ?",
            (kind, doc_id, int(limit)))
        return [{"rev": r, "op": op, "saved_at": t, "doc": json.loads(d)} for r, op, t, d in rows]

    def revert(self, kind: str, doc_id: str, to_rev: int) -> dict:
        """Save an earlier version again (as a new revision)."""
        row = self._conn().execute("SELECT data FROM history WHERE kind=? AND id=? AND rev=? ORDER BY saved_at DESC LIMIT 1",
                                   (kind, doc_id, int(to_rev))).fetchone()
        if not row:
            raise KeyError(f"{doc_id} revision {to_rev}")
        return self.put(kind, doc_id, json.loads(row[0]))

    def prune_history(self, older_than_days: float = 365, keep_last: int = 20) -> int:
        """Drop old versions: those older than the limit, except each document's last `keep_last`."""
        limit = time.time() - older_than_days * 86400
        with self._tx() as c:
            cur = c.execute("""DELETE FROM history WHERE saved_at < ? AND rowid NOT IN (
                                 SELECT rowid FROM (SELECT rowid, ROW_NUMBER() OVER (PARTITION BY kind, id
                                   ORDER BY saved_at DESC) AS n FROM history) WHERE n <= ?)""", (limit, int(keep_last)))
            return cur.rowcount

    # ------------------------------------------------------------------ copies
    def backup_to(self, dest: Path) -> Path:
        """A consistent copy of the whole database (safe while the apps are writing)."""
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.with_name(dest.name + ".part")
        tmp.unlink(missing_ok=True)
        out = sqlite3.connect(tmp)
        try:
            self._conn().backup(out)
        finally:
            out.close()
        tmp.replace(dest)
        return dest

    def export(self, folder: Path, kinds: list[str] | None = None) -> int:
        """Write every document as <folder>/<kind>/<id>.json (plain files for other tools). Returns how many."""
        from . import storage
        folder = Path(folder)
        n = 0
        for kind in kinds or self.kinds():
            for d in self.list(kind):
                doc_id = d.pop("_id")
                d.pop("_rev", None)
                name = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in doc_id)
                sub = "".join(ch if ch.isalnum() or ch in "-_." else "_" for ch in kind)
                storage.atomic_write(folder / sub / f"{name}.json", json.dumps(d, ensure_ascii=False, indent=1),
                                     durable=False)
                n += 1
        return n
