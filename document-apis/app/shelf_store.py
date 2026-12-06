"""Storage for saved book lists ("the shelf").

Production uses Postgres (DATABASE_URL, e.g. a Supabase connection string).
Local runs and tests can use SQLite (SHELF_SQLITE_PATH, or ":memory:").
The SQL is written once and works on both.
"""
import json
import logging
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS bookshelf_lists (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        name TEXT NOT NULL,
        created_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (user_id, name)
    )""",
    """CREATE TABLE IF NOT EXISTS bookshelf_items (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        list_id TEXT NOT NULL,
        book_id TEXT NOT NULL,
        title TEXT NOT NULL,
        authors TEXT NOT NULL,
        source TEXT,
        kind TEXT,
        cover TEXT,
        read_online TEXT,
        status TEXT NOT NULL,
        notes TEXT,
        page INTEGER,
        added_at TEXT NOT NULL,
        updated_at TEXT NOT NULL,
        UNIQUE (list_id, book_id)
    )""",
    # Gutenberg's public-domain answer for each book, so a Gutenberg outage or a restart
    # doesn't mean asking again. public_domain is 1 or 0.
    """CREATE TABLE IF NOT EXISTS book_rights (
        gid INTEGER PRIMARY KEY,
        public_domain INTEGER NOT NULL,
        checked_at TEXT NOT NULL
    )""",
    "CREATE INDEX IF NOT EXISTS bookshelf_lists_user ON bookshelf_lists (user_id)",
    "CREATE INDEX IF NOT EXISTS bookshelf_items_user ON bookshelf_items (user_id)",
    "CREATE INDEX IF NOT EXISTS bookshelf_items_list ON bookshelf_items (list_id)",
]

log = logging.getLogger("bookfinder.shelf")

ITEM_COLS = "id, list_id, book_id, title, authors, source, kind, cover, read_online, status, notes, page, added_at, updated_at"


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def new_id() -> str:
    return uuid.uuid4().hex[:12]


class Store:
    """A tiny database helper. SQL uses %s placeholders; SQLite gets them swapped for ?."""

    def __init__(self, kind: str, target: str):
        self.kind = kind
        self._lock = threading.Lock()
        if kind == "sqlite":
            self._conn = sqlite3.connect(target, check_same_thread=False)
        else:
            import psycopg
            from psycopg_pool import ConnectionPool
            # One quick test login first, so a wrong password fails once instead of the pool
            # retrying in the background (Supabase blocks logins after repeated failures).
            psycopg.connect(target, connect_timeout=8).close()
            # prepare_threshold=None keeps it working behind Supabase's connection pooler
            self._pool = ConnectionPool(target, min_size=1, max_size=4, open=False, timeout=15,
                                        kwargs={"prepare_threshold": None})
            self._pool.open(wait=True, timeout=15)
        self.run_many(SCHEMA)

    def _sql(self, sql: str) -> str:
        return sql.replace("%s", "?") if self.kind == "sqlite" else sql

    def run_many(self, statements: list[str]) -> None:
        for s in statements:
            self.execute(s)

    def execute(self, sql: str, params: tuple = (), fetch: str | None = None):
        """fetch: None (write), 'one' or 'all'. Returns rows as dicts."""
        if self.kind == "sqlite":
            with self._lock:
                cur = self._conn.execute(self._sql(sql), params)
                rows = self._rows(cur, fetch)
                self._conn.commit()
                return rows
        with self._pool.connection() as conn:
            cur = conn.execute(sql, params)
            return self._rows(cur, fetch)

    @staticmethod
    def _rows(cur, fetch):
        if fetch is None:
            return None
        names = [d[0] for d in cur.description]
        if fetch == "one":
            r = cur.fetchone()
            return dict(zip(names, r)) if r else None
        return [dict(zip(names, r)) for r in cur.fetchall()]


def item_out(row: dict) -> dict:
    out = dict(row)
    out["authors"] = json.loads(out["authors"] or "[]")
    return out


_store: Store | None = None
_failed_at = 0.0
RETRY_AFTER = 300  # after a failed login, wait 5 minutes before trying the database again


class StoreUnavailable(Exception):
    """The database is set up but can't be reached or logged into right now."""


def get_store() -> Store | None:
    """The shelf's database, opened on first use. None when no database is set up.
    Raises StoreUnavailable when one is set up but the login fails."""
    global _store, _failed_at
    if _store is None:
        url = os.getenv("DATABASE_URL", "").strip()
        path = os.getenv("SHELF_SQLITE_PATH", "").strip()
        if url:
            if time.time() - _failed_at < RETRY_AFTER:
                raise StoreUnavailable("recent login failure")
            try:
                _store = Store("postgres", url)
            except Exception as e:
                _failed_at = time.time()
                # log the reason only: never the connection string, which holds the password
                log.error("Shelf database unavailable: %s", str(e).splitlines()[0][:300])
                raise StoreUnavailable(str(e)) from None
        elif path:
            _store = Store("sqlite", path)
    return _store


def _rights_store() -> Store | None:
    try:
        return get_store()
    except StoreUnavailable:
        return None


def load_rights(gid: int) -> tuple[bool, str] | None:
    """(public_domain, checked_at) saved for a Gutenberg book, or None. Never raises."""
    s = _rights_store()
    if s is None:
        return None
    try:
        row = s.execute("SELECT public_domain, checked_at FROM book_rights WHERE gid = %s", (gid,), "one")
    except Exception as e:
        log.warning("rights lookup failed: %s", str(e).splitlines()[0][:200])
        return None
    return (bool(row["public_domain"]), row["checked_at"]) if row else None


def save_rights(gid: int, public_domain: bool) -> None:
    """Remember Gutenberg's answer for a book. Never raises."""
    s = _rights_store()
    if s is None:
        return
    try:
        s.execute(
            "INSERT INTO book_rights (gid, public_domain, checked_at) VALUES (%s, %s, %s) "
            "ON CONFLICT (gid) DO UPDATE SET public_domain = excluded.public_domain, checked_at = excluded.checked_at",
            (gid, 1 if public_domain else 0, now()))
    except Exception as e:
        log.warning("rights save failed: %s", str(e).splitlines()[0][:200])


def set_store(store: Store | None) -> None:
    """Used by tests to swap in a fresh database."""
    global _store
    _store = store
