"""SQLite storage layer for TokenView."""

import json
import os
import sqlite3
from pathlib import Path

from . import config as _cfg
from .config import canonical_model, infer_provider, zone_offset

SCHEMA_VERSION = 9

EVENT_COLUMNS = (
    "id, source, session, agent, provider, model, raw_model, fingerprint, kind, time, "
    "input, cache_read, cache_write, cache_write_1h, output, reported_cost, "
    "duration_ms, ttft_ms"
)
INSERT_SQL = "INSERT OR REPLACE INTO events (%s) VALUES (%s)" % (
    EVENT_COLUMNS,
    ",".join("?" * 18),
)

MAX_EVENT_DURATION_MS = 86_400_000  # 24h upper bound to guard against corrupt timestamps

SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    id TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    session TEXT NOT NULL,
    agent TEXT NOT NULL,
    provider TEXT NOT NULL,
    model TEXT NOT NULL,
    raw_model TEXT NOT NULL DEFAULT '',
    fingerprint TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL,
    time INTEGER NOT NULL,
    input INTEGER NOT NULL,
    cache_read INTEGER NOT NULL,
    cache_write INTEGER NOT NULL,
    cache_write_1h INTEGER NOT NULL DEFAULT 0,
    output INTEGER NOT NULL,
    reported_cost REAL,
    duration_ms INTEGER,
    ttft_ms INTEGER
);
CREATE INDEX IF NOT EXISTS idx_events_time ON events(time);
CREATE INDEX IF NOT EXISTS idx_events_session ON events(source, session);
CREATE INDEX IF NOT EXISTS idx_events_source_model ON events(source, model);
CREATE INDEX IF NOT EXISTS idx_events_fingerprint ON events(fingerprint);
CREATE TABLE IF NOT EXISTS sessions (
    source TEXT NOT NULL,
    id TEXT NOT NULL,
    title TEXT NOT NULL DEFAULT '',
    project TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (source, id)
);
CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT);
"""


def tvshift(ms):
    """Epoch ms -> epoch seconds shifted into the configured timezone."""
    offset = zone_offset(ms)
    return ms / 1000.0 + (offset or 0)


def init_db(db_path=None):
    """Create or migrate the local cache database. Schema bump cleanly rebuilds it."""
    target = Path(db_path) if db_path else _cfg.DB_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(target), timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    current_ver = conn.execute("PRAGMA user_version").fetchone()[0]
    if current_ver != SCHEMA_VERSION:
        for table in ("events", "sessions", "meta"):
            conn.execute("DROP TABLE IF EXISTS " + table)
        conn.executescript(SCHEMA)
        conn.execute("PRAGMA user_version = %d" % SCHEMA_VERSION)
    else:
        conn.executescript(SCHEMA)
        # Re-normalize models and repair providers on startup if canonical rules evolved
        rows = conn.execute("SELECT DISTINCT model, raw_model, provider FROM events").fetchall()
        for cur_model, raw_model, raw_provider in rows:
            src_name = raw_model or cur_model
            norm = canonical_model(src_name)
            true_prov = infer_provider(norm, fallback=raw_provider)
            if norm != cur_model or true_prov != raw_provider:
                conn.execute(
                    "UPDATE events SET model=?, provider=? WHERE model=? AND raw_model=? AND provider=?",
                    (norm, true_prov, cur_model, raw_model, raw_provider),
                )
    conn.commit()
    conn.close()


def open_db(db_path=None):
    target = Path(db_path) if db_path else _cfg.DB_PATH
    conn = sqlite3.connect(str(target), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.create_function("tvshift", 1, tvshift, deterministic=True)
    return conn


def meta_get(conn, key, default=None):
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    return row["v"] if row else default


def meta_set(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (key, str(value)))


def meta_json(conn, key):
    raw = meta_get(conn, key)
    if raw is None:
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def meta_set_json(conn, key, obj):
    meta_set(conn, key, json.dumps(obj, ensure_ascii=False))


def insert_events(conn, rows):
    rows = list(rows)
    if rows:
        conn.executemany(INSERT_SQL, rows)


def clip(text, limit=80):
    return " ".join(str(text or "").split())[:limit]


def upsert_sessions(conn, rows):
    """rows: (source, id, title, project). An empty field never wipes a known one."""
    cleaned = [(s, i, clip(t), p or "") for s, i, t, p in rows if i]
    if cleaned:
        conn.executemany(
            "INSERT INTO sessions (source, id, title, project) VALUES (?,?,?,?) "
            "ON CONFLICT(source, id) DO UPDATE SET "
            "title = CASE WHEN excluded.title <> '' THEN excluded.title ELSE title END, "
            "project = CASE WHEN excluded.project <> '' THEN excluded.project ELSE project END",
            cleaned,
        )


def _sanitize_ms(value):
    if value is None:
        return None
    try:
        ms = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    if ms <= 0 or ms > MAX_EVENT_DURATION_MS:
        return None
    return ms


def make_event(
    event_id,
    source,
    session,
    agent,
    provider,
    model,
    kind,
    ms,
    input_tokens,
    cache_read,
    cache_write,
    output,
    cache_write_1h=0,
    reported_cost=None,
    raw_model=None,
    fingerprint=None,
    duration_ms=None,
    ttft_ms=None,
):
    """Construct one row tuple for `events` in exact column order."""
    inp = max(0, int(input_tokens or 0))
    cr = max(0, int(cache_read or 0))
    cw = max(0, int(cache_write or 0))
    out = max(0, int(output or 0))
    cw1 = min(max(0, int(cache_write_1h or 0)), cw)
    raw = str(model if raw_model is None else raw_model).strip()
    fp = str(raw if fingerprint is None else fingerprint).strip() or raw
    canon = canonical_model(model or fp or raw)
    true_provider = infer_provider(canon, fallback=provider)
    rc = None if reported_cost is None else max(0.0, float(reported_cost))
    dur = _sanitize_ms(duration_ms)
    ttft = _sanitize_ms(ttft_ms)
    if dur is not None and ttft is not None and ttft > dur:
        ttft = None
    return (
        event_id,
        source,
        session,
        agent,
        true_provider,
        canon,
        raw,
        fp,
        kind,
        int(ms or 0),
        inp,
        cr,
        cw,
        cw1,
        out,
        rc,
        dur,
        ttft,
    )


def _sqlite_ro_uri(path):
    return Path(os.path.abspath(str(path))).as_uri() + "?mode=ro"


def readonly_sqlite(path, timeout=5):
    conn = sqlite3.connect(_sqlite_ro_uri(path), uri=True, timeout=timeout)
    conn.row_factory = sqlite3.Row
    return conn


def copy_sqlite_safe(src_path, dst_path, timeout=5):
    """Create a WAL-consistent snapshot of a live SQLite DB using SQLite's backup() API."""
    src_path = Path(src_path)
    dst_path = Path(dst_path)
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dst_path.with_name(dst_path.name + ".tmp")
    src = sqlite3.connect(_sqlite_ro_uri(src_path), uri=True, timeout=timeout)
    dst = None
    try:
        dst = sqlite3.connect(str(tmp_path), timeout=timeout)
        src.backup(dst)
    finally:
        if dst is not None:
            dst.close()
        src.close()
    os.replace(tmp_path, dst_path)
    return dst_path
