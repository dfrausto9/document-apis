"""Storage for saved book lists ("the shelf").

Production uses Postgres (DATABASE_URL, e.g. a Supabase connection string).
Local runs and tests can use SQLite (SHELF_SQLITE_PATH, or ":memory:").
The SQL is written once and works on both.
"""
import json
import os
import sqlite3
import threading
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
    "CREATE INDEX IF NOT EXISTS bookshelf_lists_user ON bookshelf_lists (user_id)",
    "CREATE INDEX IF NOT EXISTS bookshelf_items_user ON bookshelf_items (user_id)",
    "CREATE INDEX IF NOT EXISTS bookshelf_items_list ON bookshelf_items (list_id)",
]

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
            from psycopg_pool import ConnectionPool
            # prepare_threshold=None keeps it working behind Supabase's connection pooler
            self._pool = ConnectionPool(target, min_size=1, max_size=4, open=True,
                                        kwargs={"prepare_threshold": None})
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


def get_store() -> Store | None:
    """The shelf's database, opened on first use. None when no database is set up."""
    global _store
    if _store is None:
        url = os.getenv("DATABASE_URL", "").strip()
        path = os.getenv("SHELF_SQLITE_PATH", "").strip()
        if url:
            _store = Store("postgres", url)
        elif path:
            _store = Store("sqlite", path)
    return _store


def set_store(store: Store | None) -> None:
    """Used by tests to swap in a fresh database."""
    global _store
    _store = store
