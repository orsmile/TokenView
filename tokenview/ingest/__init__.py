"""Ingestor registry, incremental refresh orchestrator, and source diagnostics."""

import os
import threading
import time
import traceback
from pathlib import Path

from ..db import meta_get, open_db
from . import (
    amp,
    antigravity,
    claude,
    cline_family,
    codex,
    copilot,
    cursor_cache,
    devin,
    droid,
    dsbot,
    gemini_cli,
    kimi,
    openclaw,
    opencode,
    pi,
    sqlite_agents,
    vibe,
)

REFRESH_SECONDS = 20
INGEST_LOCK = threading.Lock()
_LAST_INGEST = {}
ALLOW_INGEST = True

INGESTORS = (
    ("dsbot", dsbot.ingest),
    ("codex", codex.ingest),
    ("antigravity", antigravity.ingest),
    ("claude", claude.ingest),
    ("devin", devin.ingest),
    ("pi", pi.ingest),
    ("omp", pi.ingest_omp),
    ("opencode", opencode.ingest),
    ("kimi", kimi.ingest),
    ("amp", amp.ingest),
    ("droid", droid.ingest),
    ("openclaw", openclaw.ingest),
    ("copilot", copilot.ingest),
    ("gemini_cli", gemini_cli.ingest),
    ("cline_family", cline_family.ingest),
    ("vibe", vibe.ingest),
    ("sqlite_agents", sqlite_agents.ingest),
    ("cursor_cache", cursor_cache.ingest),
)

SOURCE_INFO = (
    dsbot.SOURCE_META
    + devin.SOURCE_META
    + antigravity.SOURCE_META
    + claude.SOURCE_META
    + codex.SOURCE_META
    + pi.SOURCE_META
    + opencode.SOURCE_META
    + kimi.SOURCE_META
    + amp.SOURCE_META
    + droid.SOURCE_META
    + openclaw.SOURCE_META
    + copilot.SOURCE_META
    + gemini_cli.SOURCE_META
    + cline_family.SOURCE_META
    + vibe.SOURCE_META
    + sqlite_agents.SOURCE_META
    + cursor_cache.SOURCE_META
)


def set_allow_ingest(enabled):
    global ALLOW_INGEST
    ALLOW_INGEST = bool(enabled)


def ensure_fresh(force=False, db_path=None, on_progress=None):
    if not ALLOW_INGEST and db_path is None:
        return
    key = "__default__" if db_path is None else str(Path(db_path).resolve())
    now = time.time()
    if not force and now - _LAST_INGEST.get(key, 0.0) < REFRESH_SECONDS:
        return
    with INGEST_LOCK:
        now = time.time()
        if not force and now - _LAST_INGEST.get(key, 0.0) < REFRESH_SECONDS:
            return
        conn = open_db(db_path=db_path)
        total = len(INGESTORS)
        try:
            for idx, (name, fn) in enumerate(INGESTORS, start=1):
                if callable(on_progress):
                    try:
                        on_progress(name, idx, total)
                    except Exception:
                        pass
                try:
                    fn(conn)
                    conn.commit()
                except Exception:
                    conn.rollback()
                    print("TokenView: %s ingest failed" % name, flush=True)
                    traceback.print_exc()
        finally:
            conn.close()
        _LAST_INGEST[key] = time.time()


def source_states(conn):
    counts = {
        row["source"]: (row["n"], row["s"])
        for row in conn.execute(
            "SELECT source, COUNT(*) n, COUNT(DISTINCT session) s FROM events GROUP BY source"
        )
    }
    states = []
    for info in SOURCE_INFO:
        sid = info["id"]
        excluded_key = info.get("meta_excluded_key")
        excluded = int(meta_get(conn, excluded_key, "0") or 0) if excluded_key else 0
        paths_fn = info.get("paths_fn")
        if callable(paths_fn):
            paths = list(paths_fn())
        else:
            paths = list(info.get("paths") or ([] if "path" not in info else [info["path"]]))
        env_var = info.get("env")
        if env_var and os.environ.get(env_var):
            paths.insert(0, Path(os.environ[env_var]).expanduser())
        any_exists = any(p.exists() for p in paths)

        if sid in counts:
            n, s = counts[sid]
            parts = ["累计 %s 次调用 · %s 个会话" % (format(n, ","), format(s, ","))]
            parts_en = ["%s calls · %s sessions" % (format(n, ","), format(s, ","))]
            if info.get("detail_suffix"):
                parts.append(info["detail_suffix"])
            if info.get("detail_suffix_en"):
                parts_en.append(info["detail_suffix_en"])
            if excluded > 0:
                unit = "个目录" if sid == "claude" else "个会话"
                unit_en = ("dir" if excluded == 1 else "dirs") if sid == "claude" else ("session" if excluded == 1 else "sessions")
                parts.append("已排除 DS Bot 相关 %d %s" % (excluded, unit))
                parts_en.append("Excluded %d DS Bot %s" % (excluded, unit_en))
            states.append({
                "id": sid,
                "label": info["label"],
                "state": "ok",
                "detail": " · ".join(parts),
                "detail_en": " · ".join(parts_en),
                "calls": n,
                "sessions": s,
                "excluded": excluded,
            })
        elif any_exists:
            detail = "已接入 · 暂无用量"
            detail_en = "Connected · No usage yet"
            if excluded > 0:
                detail += " · 已排除 DS Bot 相关 %d 项" % excluded
                detail_en += " · Excluded %d DS Bot %s" % (excluded, "item" if excluded == 1 else "items")
            states.append({
                "id": sid,
                "label": info["label"],
                "state": "empty",
                "detail": detail,
                "detail_en": detail_en,
                "calls": 0,
                "sessions": 0,
                "excluded": excluded,
            })
        else:
            states.append({
                "id": sid,
                "label": info["label"],
                "state": "none",
                "detail": info["missing"],
                "detail_en": info.get("missing_en", "No local logs found"),
                "calls": 0,
                "sessions": 0,
                "excluded": 0,
            })
    return states
