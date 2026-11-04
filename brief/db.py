"""SQLite storage. One writer (the app process); WAL so the UI reads while the worker writes."""
import os
import sqlite3
import time
from contextlib import contextmanager

import numpy as np

DB_PATH = os.environ.get("BRIEF_DB", "brief.db")

SCHEMA = """
-- One row per Miniflux entry worth ranking (Miniflux owns feeds, fetching and full content).
CREATE TABLE IF NOT EXISTS articles (
  id INTEGER PRIMARY KEY,           -- Miniflux entry id
  url TEXT NOT NULL,
  title TEXT NOT NULL,
  feed_id INTEGER NOT NULL,
  feed_title TEXT,
  category TEXT,
  comments_url TEXT,
  published REAL NOT NULL,
  fetched_at REAL NOT NULL,
  points INTEGER,
  text TEXT, excerpt TEXT, image TEXT,
  emb BLOB,
  summary TEXT, why TEXT, tags TEXT, read_min INTEGER,
  score REAL, sim REAL, explore INTEGER NOT NULL DEFAULT 0,
  vote INTEGER NOT NULL DEFAULT 0,   -- 1 like, -1 dislike
  saved INTEGER NOT NULL DEFAULT 0,
  opened_at REAL, voted_at REAL, notified_at REAL,
  extract_tried INTEGER NOT NULL DEFAULT 0, summary_tried INTEGER NOT NULL DEFAULT 0
);
CREATE INDEX IF NOT EXISTS articles_published ON articles(published);
CREATE INDEX IF NOT EXISTS articles_score ON articles(score);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value BLOB);
"""


def connect() -> sqlite3.Connection:
    os.makedirs(os.path.dirname(DB_PATH) or ".", exist_ok=True)
    conn = sqlite3.connect(DB_PATH, timeout=30, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init() -> None:
    with tx() as c:
        c.executescript(SCHEMA)


@contextmanager
def tx():
    conn = connect()
    try:
        yield conn
    finally:
        conn.close()


def to_blob(vec) -> bytes:
    return np.asarray(vec, dtype=np.float32).tobytes()


def from_blob(blob: bytes) -> np.ndarray:
    return np.frombuffer(blob, dtype=np.float32)


def meta_get(c, key):
    row = c.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def meta_set(c, key, value) -> None:
    c.execute("INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
              (key, value))


def now() -> float:
    return time.time()
