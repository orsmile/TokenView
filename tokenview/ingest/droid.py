"""Factory Droid ingestor: ~/.factory/sessions/**/<uuid>.jsonl & <uuid>.settings.json."""

import json
from pathlib import Path

from ..config import HOME
from ..db import insert_events, make_event, meta_json, meta_set_json, upsert_sessions
from .utils import dedupe_paths, env_paths, file_signature, is_dsbot_temp_dir, iso_ms


def discover_roots(custom_roots=None):
    """Discover Factory Droid `sessions/` directories (~/.factory/sessions, FACTORY_HOME)."""
    if custom_roots is not None:
        raw = [custom_roots] if isinstance(custom_roots, (str, Path)) else list(custom_roots)
    else:
        raw = []
        for var in ("TOKENVIEW_DROID_DIRS", "FACTORY_HOME"):
            raw.extend(env_paths(var))
        raw.append(HOME / ".factory")
    out = []
    for item in dedupe_paths(raw):
        out.append(item if item.name == "sessions" else (item / "sessions"))
    return dedupe_paths(out)


SOURCE_META = [
    {
        "id": "droid",
        "label": "Factory Droid",
        "paths_fn": discover_roots,
        "missing": "无本地会话日志",
        "missing_en": "No local session logs found",
    }
]


def _extract_usage(obj):
    if not isinstance(obj, dict):
        return None
    inp = max(0, int(obj.get("inputTokens") or obj.get("input_tokens") or 0))
    out_base = max(0, int(obj.get("outputTokens") or obj.get("output_tokens") or 0))
    thinking = max(0, int(obj.get("thinking") or obj.get("thinkingTokens") or obj.get("reasoningTokens") or 0))
    cw = max(0, int(obj.get("cacheCreation") or obj.get("cacheCreationInputTokens") or obj.get("cache_creation_input_tokens") or 0))
    cr = max(0, int(obj.get("cacheRead") or obj.get("cacheReadInputTokens") or obj.get("cache_read_input_tokens") or 0))
    out = out_base + thinking
    if not (inp or out or cw or cr):
        return None
    return inp, cr, cw, out


def ingest(conn, roots=None):
    """Ingest Factory Droid sessions from per-turn `.jsonl` usage or `.settings.json` totals."""
    active_roots = [r for r in discover_roots(custom_roots=roots) if r.is_dir()]
    if not active_roots:
        return {"files": 0, "events": 0, "sessions": 0, "excluded": 0}

    # Group paired <uuid>.jsonl and <uuid>.settings.json by base path
    pairs = {}
    for root in active_roots:
        try:
            for p in sorted(root.rglob("*.settings.json")):
                if p.is_file():
                    stem = p.name[: -len(".settings.json")]
                    base = p.parent / stem
                    pairs.setdefault(str(base), {})["settings"] = p
            for p in sorted(root.rglob("*.jsonl")):
                if p.is_file():
                    base = p.with_suffix("")
                    pairs.setdefault(str(base), {})["jsonl"] = p
        except OSError:
            continue

    total_events = 0
    seen_sessions = set()
    for base_key, files in sorted(pairs.items()):
        settings_p = files.get("settings")
        jsonl_p = files.get("jsonl")
        sig = []
        try:
            if settings_p:
                sig.append(["s"] + file_signature(settings_p))
            if jsonl_p:
                sig.append(["j"] + file_signature(jsonl_p))
        except OSError:
            continue
        meta_key = "droid_sess_v1:" + base_key
        if meta_json(conn, meta_key) == sig:
            continue

        sid = Path(base_key).name
        title = ""
        cwd = ""
        model = ""
        created_ms = 0
        settings_usage = None

        if settings_p:
            try:
                sobj = json.loads(settings_p.read_text(encoding="utf-8", errors="ignore"))
                if isinstance(sobj, dict):
                    model = str(sobj.get("model") or "").strip()
                    settings_usage = _extract_usage(sobj.get("tokenUsage"))
            except (OSError, ValueError):
                pass

        turn_events = []
        if jsonl_p:
            try:
                fallback_ms = int(jsonl_p.stat().st_mtime * 1000)
                lines = jsonl_p.read_text(encoding="utf-8", errors="ignore").splitlines()
            except OSError:
                fallback_ms = 0
                lines = []
            for idx, line in enumerate(lines):
                if not line.strip():
                    continue
                if '"session_start"' not in line and '"usage"' not in line and '"model"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                typ = obj.get("type")
                if typ == "session_start":
                    if obj.get("id"):
                        sid = str(obj["id"])
                    if obj.get("title"):
                        title = str(obj["title"]).strip()
                    if obj.get("cwd"):
                        cwd = str(obj["cwd"]).strip()
                    created_ms = iso_ms(obj.get("created_at") or obj.get("timestamp")) or created_ms
                elif typ == "message":
                    msg = obj.get("message") if isinstance(obj.get("message"), dict) else {}
                    if msg.get("model"):
                        model = str(msg["model"]).strip() or model
                    if msg.get("role") == "assistant":
                        parsed = _extract_usage(msg.get("usage") or obj.get("usage"))
                        if parsed:
                            inp, cr, cw, out = parsed
                            ts_ms = iso_ms(obj.get("timestamp")) or created_ms or fallback_ms
                            ev_id = "droid:%s:%s" % (sid, str(obj.get("id") or idx))
                            turn_events.append(
                                make_event(
                                    ev_id, "droid", sid, "Factory Droid", "anthropic",
                                    model or "unknown", "turn", ts_ms, inp, cr, cw, out,
                                )
                            )

        if is_dsbot_temp_dir(cwd):
            meta_set_json(conn, meta_key, sig)
            continue

        events = turn_events
        if not events and settings_usage is not None:
            inp, cr, cw, out = settings_usage
            ref_path = settings_p or jsonl_p
            try:
                ref_ms = int(ref_path.stat().st_mtime * 1000) if ref_path else 0
            except OSError:
                ref_ms = 0
            events = [
                make_event(
                    "droid:%s:session" % sid,
                    "droid",
                    sid,
                    "Factory Droid",
                    "anthropic",
                    model or "unknown",
                    "session",
                    created_ms or ref_ms,
                    inp,
                    cr,
                    cw,
                    out,
                )
            ]

        if events:
            conn.execute("DELETE FROM events WHERE source='droid' AND session=?", (sid,))
            insert_events(conn, events)
            upsert_sessions(conn, [("droid", sid, title, cwd)])
            total_events += len(events)
            seen_sessions.add(sid)
        meta_set_json(conn, meta_key, sig)

    return {
        "files": len(pairs),
        "events": total_events,
        "sessions": len(seen_sessions),
        "excluded": 0,
    }
