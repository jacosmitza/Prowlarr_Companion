# Author: Jaco Smit & Google Gemini
# Date: 2026-12-22
# Description: Local SQLite storage layer for Prowlarr_Companion API settings,
#              synced torrent/indexer info, and sanitised action history.

from __future__ import annotations

from contextlib import contextmanager
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

DEFAULT_SETTINGS: dict[str, str] = {
    "qb_url": "http://127.0.0.1:8080",
    "qb_username": "",
    "qb_password": "",
    "qb_verify_ssl": "1",
    "prowlarr_url": "http://127.0.0.1:9696",
    "prowlarr_api_key": "",
    "prowlarr_verify_ssl": "1",
    "jackett_url": "http://127.0.0.1:9117",
    "jackett_api_key": "",
    "jackett_verify_ssl": "1",
    "flaresolverr_url": "",
    "flaresolverr_verify_ssl": "1",
    "refresh_interval_sec": "3",
    "cleaner_mode": "within_last",
    "cleaner_days": "7",
    "cleaner_delete_files": "1",
    "cleaner_extra_paths": "",
    "cleaner_protected_categories": "",
    "cleaner_auto_trim_enabled": "0",
    "cleaner_auto_trim_hours": "6",
    "allow_lan_access": "0",
    "stalled_check_enabled": "1",
    "stalled_check_interval_min": "15",
    "stalled_min_age_min": "15",
    "stalled_auto_recheck": "1",
    "stalled_auto_grab": "0",
    "stalled_auto_prioritize": "1",
    "stalled_auto_prioritize_interval_sec": "30",
    "stalled_min_seeders": "3",
}

HISTORY_RETENTION_DAYS = 30


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@contextmanager
def _connect(db_path: Path) -> Iterator[sqlite3.Connection]:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def init_db(db_path: Path, legacy_config_path: Path | None = None) -> None:
    with _connect(db_path) as conn:
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS torrents_info (
                hash TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                state TEXT NOT NULL,
                state_group TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 0,
                priority INTEGER NOT NULL DEFAULT 0,
                progress REAL NOT NULL DEFAULT 0.0,
                size INTEGER NOT NULL DEFAULT 0,
                completed INTEGER NOT NULL DEFAULT 0,
                dlspeed INTEGER NOT NULL DEFAULT 0,
                upspeed INTEGER NOT NULL DEFAULT 0,
                eta INTEGER NOT NULL DEFAULT 8640000,
                ratio REAL NOT NULL DEFAULT 0.0,
                num_seeds INTEGER NOT NULL DEFAULT 0,
                num_complete INTEGER NOT NULL DEFAULT 0,
                num_leechs INTEGER NOT NULL DEFAULT 0,
                num_incomplete INTEGER NOT NULL DEFAULT 0,
                category TEXT NOT NULL DEFAULT '',
                tags TEXT NOT NULL DEFAULT '',
                added_on INTEGER NOT NULL DEFAULT 0,
                tracker TEXT NOT NULL DEFAULT '',
                last_seen_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS prowlarr_indexers (
                indexer_id INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                protocol TEXT NOT NULL DEFAULT '',
                enabled INTEGER NOT NULL DEFAULT 1,
                failing INTEGER NOT NULL DEFAULT 0,
                disabled_till TEXT NOT NULL DEFAULT '',
                torznab_url TEXT NOT NULL DEFAULT '',
                indexer_impl TEXT NOT NULL DEFAULT '',
                last_synced_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS action_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                source TEXT NOT NULL,
                action TEXT NOT NULL,
                target TEXT NOT NULL,
                details TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_action_history_ts
                ON action_history(timestamp DESC);
            """
        )

        # Safe schema migration for existing SQLite databases
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(torrents_info)").fetchall()}
        if "priority" not in cols:
            conn.execute("ALTER TABLE torrents_info ADD COLUMN priority INTEGER NOT NULL DEFAULT 0")
        idx_cols = {r["name"] for r in conn.execute("PRAGMA table_info(prowlarr_indexers)").fetchall()}
        if "torznab_url" not in idx_cols:
            conn.execute("ALTER TABLE prowlarr_indexers ADD COLUMN torznab_url TEXT NOT NULL DEFAULT ''")
        if "indexer_impl" not in idx_cols:
            conn.execute("ALTER TABLE prowlarr_indexers ADD COLUMN indexer_impl TEXT NOT NULL DEFAULT ''")

        existing = {row["key"] for row in conn.execute("SELECT key FROM settings").fetchall()}
        now = _utc_now()
        for k, v in DEFAULT_SETTINGS.items():
            if k not in existing:
                conn.execute(
                    "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)",
                    (k, v, now),
                )

        # Optional one-time migration from legacy config.json if present and DB is still default
        if not existing and legacy_config_path and legacy_config_path.exists():
            _migrate_legacy_json(conn, legacy_config_path, now)

        prune_old_history(conn, HISTORY_RETENTION_DAYS)


def _migrate_legacy_json(conn: sqlite3.Connection, json_path: Path, now: str) -> None:
    try:
        data = json.loads(json_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return

    qb = data.get("qbittorrent") if isinstance(data.get("qbittorrent"), dict) else {}
    pr = data.get("prowlarr") if isinstance(data.get("prowlarr"), dict) else {}
    mapping = {
        "qb_url": str(qb.get("url", DEFAULT_SETTINGS["qb_url"])),
        "qb_username": str(qb.get("username", "")),
        "qb_password": str(qb.get("password", "")),
        "qb_verify_ssl": "1" if qb.get("verify_ssl", True) else "0",
        "prowlarr_url": str(pr.get("url", DEFAULT_SETTINGS["prowlarr_url"])),
        "prowlarr_api_key": str(pr.get("api_key", "")),
        "prowlarr_verify_ssl": "1" if pr.get("verify_ssl", True) else "0",
        "refresh_interval_sec": str(max(2, min(60, int(data.get("refresh_interval_sec", 3))))),
    }
    for k, v in mapping.items():
        conn.execute(
            "UPDATE settings SET value = ?, updated_at = ? WHERE key = ?",
            (v, now, k),
        )


def prune_old_history(conn: sqlite3.Connection, retention_days: int = HISTORY_RETENTION_DAYS) -> None:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn.execute("DELETE FROM action_history WHERE timestamp < ?", (cutoff,))


def get_config(db_path: Path) -> dict[str, Any]:
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT key, value FROM settings").fetchall()
    kv = {r["key"]: r["value"] for r in rows}

    def _get(k: str) -> str:
        return kv.get(k, DEFAULT_SETTINGS[k])

    try:
        refresh = max(2, min(60, int(_get("refresh_interval_sec"))))
    except ValueError:
        refresh = 3

    try:
        stalled_interval = max(1, min(1440, int(_get("stalled_check_interval_min"))))
    except ValueError:
        stalled_interval = 15
    try:
        stalled_min_age = max(0, min(10080, int(_get("stalled_min_age_min"))))
    except ValueError:
        stalled_min_age = 15
    try:
        stalled_min_seeders = max(1, min(1000, int(_get("stalled_min_seeders"))))
    except ValueError:
        stalled_min_seeders = 3
    try:
        auto_trim_hours = max(1, min(168, int(_get("cleaner_auto_trim_hours"))))
    except ValueError:
        auto_trim_hours = 6
    try:
        auto_prio_interval = max(10, min(300, int(_get("stalled_auto_prioritize_interval_sec"))))
    except ValueError:
        auto_prio_interval = 30

    return {
        "qbittorrent": {
            "url": _get("qb_url"),
            "username": _get("qb_username"),
            "password": _get("qb_password"),
            "verify_ssl": _get("qb_verify_ssl") == "1",
        },
        "prowlarr": {
            "url": _get("prowlarr_url"),
            "api_key": _get("prowlarr_api_key"),
            "verify_ssl": _get("prowlarr_verify_ssl") == "1",
        },
        "jackett": {
            "url": _get("jackett_url"),
            "api_key": _get("jackett_api_key"),
            "verify_ssl": _get("jackett_verify_ssl") == "1",
        },
        "flaresolverr": {
            "url": _get("flaresolverr_url"),
            "verify_ssl": _get("flaresolverr_verify_ssl") == "1",
        },
        "refresh_interval_sec": refresh,
        "allow_lan_access": _get("allow_lan_access") == "1",
        "cleaner": {
            "mode": _get("cleaner_mode") if _get("cleaner_mode") in ("within_last", "older_than") else "within_last",
            "days": _get("cleaner_days"),
            "delete_files": _get("cleaner_delete_files") == "1",
            "extra_paths": _get("cleaner_extra_paths"),
            "protected_categories": _get("cleaner_protected_categories"),
            "auto_trim_enabled": _get("cleaner_auto_trim_enabled") == "1",
            "auto_trim_hours": auto_trim_hours,
        },
        "stalled_monitor": {
            "enabled": _get("stalled_check_enabled") == "1",
            "interval_min": stalled_interval,
            "min_age_min": stalled_min_age,
            "auto_recheck": _get("stalled_auto_recheck") == "1",
            "auto_grab": _get("stalled_auto_grab") == "1",
            "auto_prioritize": _get("stalled_auto_prioritize") == "1",
            "auto_prioritize_interval_sec": auto_prio_interval,
            "min_seeders": stalled_min_seeders,
        },
    }


def save_config(db_path: Path, cfg: dict[str, Any]) -> None:
    now = _utc_now()
    pairs = {
        "qb_url": cfg["qbittorrent"].get("url", ""),
        "qb_username": cfg["qbittorrent"].get("username", ""),
        "qb_password": cfg["qbittorrent"].get("password", ""),
        "qb_verify_ssl": "1" if cfg["qbittorrent"].get("verify_ssl", True) else "0",
        "prowlarr_url": cfg["prowlarr"].get("url", ""),
        "prowlarr_api_key": cfg["prowlarr"].get("api_key", ""),
        "prowlarr_verify_ssl": "1" if cfg["prowlarr"].get("verify_ssl", True) else "0",
        "refresh_interval_sec": str(max(2, min(60, int(cfg.get("refresh_interval_sec", 3))))),
        "allow_lan_access": "1" if cfg.get("allow_lan_access", False) else "0",
    }
    if isinstance(cfg.get("jackett"), dict):
        j = cfg["jackett"]
        pairs["jackett_url"] = j.get("url", "")
        pairs["jackett_api_key"] = j.get("api_key", "")
        pairs["jackett_verify_ssl"] = "1" if j.get("verify_ssl", True) else "0"
    if isinstance(cfg.get("flaresolverr"), dict):
        fl = cfg["flaresolverr"]
        pairs["flaresolverr_url"] = fl.get("url", "")
        pairs["flaresolverr_verify_ssl"] = "1" if fl.get("verify_ssl", True) else "0"
    if isinstance(cfg.get("cleaner"), dict):
        c = cfg["cleaner"]
        pairs["cleaner_mode"] = c.get("mode", "within_last") if c.get("mode") in ("within_last", "older_than") else "within_last"
        pairs["cleaner_days"] = str(c.get("days", "7"))
        pairs["cleaner_delete_files"] = "1" if c.get("delete_files", True) else "0"
        if "extra_paths" in c:
            pairs["cleaner_extra_paths"] = str(c.get("extra_paths") or "")
        if "protected_categories" in c:
            pairs["cleaner_protected_categories"] = str(c.get("protected_categories") or "")
        if "auto_trim_enabled" in c:
            pairs["cleaner_auto_trim_enabled"] = "1" if c.get("auto_trim_enabled") else "0"
        if "auto_trim_hours" in c:
            pairs["cleaner_auto_trim_hours"] = str(max(1, min(168, int(c.get("auto_trim_hours", 6)))))
    if isinstance(cfg.get("stalled_monitor"), dict):
        sm = cfg["stalled_monitor"]
        pairs["stalled_check_enabled"] = "1" if sm.get("enabled", True) else "0"
        pairs["stalled_check_interval_min"] = str(max(1, min(1440, int(sm.get("interval_min", 15)))))
        pairs["stalled_min_age_min"] = str(max(0, min(10080, int(sm.get("min_age_min", 15)))))
        pairs["stalled_auto_recheck"] = "1" if sm.get("auto_recheck", True) else "0"
        pairs["stalled_auto_grab"] = "1" if sm.get("auto_grab", False) else "0"
        pairs["stalled_auto_prioritize"] = "1" if sm.get("auto_prioritize", True) else "0"
        if "auto_prioritize_interval_sec" in sm:
            pairs["stalled_auto_prioritize_interval_sec"] = str(
                max(10, min(300, int(sm.get("auto_prioritize_interval_sec", 30))))
            )
        pairs["stalled_min_seeders"] = str(max(1, min(1000, int(sm.get("min_seeders", 3)))))
    with _connect(db_path) as conn:
        for k, v in pairs.items():
            conn.execute(
                """
                INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
                """,
                (k, v, now),
            )


def sync_torrents(db_path: Path, torrents: list[dict[str, Any]]) -> None:
    now = _utc_now()
    current_hashes = [t["hash"] for t in torrents if t.get("hash")]
    with _connect(db_path) as conn:
        for t in torrents:
            if not t.get("hash"):
                continue
            conn.execute(
                """
                INSERT INTO torrents_info (
                    hash, name, state, state_group, is_active, priority, progress, size,
                    completed, dlspeed, upspeed, eta, ratio, num_seeds,
                    num_complete, num_leechs, num_incomplete, category, tags,
                    added_on, tracker, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(hash) DO UPDATE SET
                    name = excluded.name,
                    state = excluded.state,
                    state_group = excluded.state_group,
                    is_active = excluded.is_active,
                    priority = excluded.priority,
                    progress = excluded.progress,
                    size = excluded.size,
                    completed = excluded.completed,
                    dlspeed = excluded.dlspeed,
                    upspeed = excluded.upspeed,
                    eta = excluded.eta,
                    ratio = excluded.ratio,
                    num_seeds = excluded.num_seeds,
                    num_complete = excluded.num_complete,
                    num_leechs = excluded.num_leechs,
                    num_incomplete = excluded.num_incomplete,
                    category = excluded.category,
                    tags = excluded.tags,
                    added_on = excluded.added_on,
                    tracker = excluded.tracker,
                    last_seen_at = excluded.last_seen_at
                """,
                (
                    t["hash"],
                    t["name"],
                    t["state"],
                    t["state_group"],
                    1 if t["is_active"] else 0,
                    int(t.get("priority", 0) or 0),
                    float(t["progress"]),
                    int(t["size"]),
                    int(t["completed"]),
                    int(t["dlspeed"]),
                    int(t["upspeed"]),
                    int(t["eta"]),
                    float(t["ratio"]),
                    int(t["num_seeds"]),
                    int(t["num_complete"]),
                    int(t["num_leechs"]),
                    int(t["num_incomplete"]),
                    t["category"],
                    t["tags"],
                    int(t["added_on"]),
                    t["tracker"],
                    now,
                ),
            )
        if current_hashes:
            placeholders = ",".join("?" for _ in current_hashes)
            conn.execute(f"DELETE FROM torrents_info WHERE hash NOT IN ({placeholders})", current_hashes)
        else:
            conn.execute("DELETE FROM torrents_info")


def get_cached_torrents(db_path: Path) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute("SELECT * FROM torrents_info ORDER BY name COLLATE NOCASE").fetchall()
    result: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        item["is_active"] = bool(item["is_active"])
        result.append(item)
    return result


def _extract_torznab_url_from_indexer(idx: dict[str, Any]) -> str:
    """Extract a per-site Torznab/Jackett URL from a Prowlarr /api/v1/indexer entry (no API key stored)."""
    fields = idx.get("fields")
    if not isinstance(fields, list):
        return ""
    base_url = ""
    api_path = ""
    for f in fields:
        if not isinstance(f, dict):
            continue
        name = str(f.get("name") or "").lower()
        val = f.get("value")
        if not isinstance(val, str) or not val.strip():
            continue
        if name in ("baseurl", "base_url"):
            base_url = val.strip().rstrip("/")
        elif name in ("apipath", "api_path"):
            api_path = val.strip()
    if not base_url:
        return ""
    impl = str(idx.get("implementation") or idx.get("implementationName") or "").lower()
    if "/api/v2.0/indexers/" in base_url.lower() or "torznab" in base_url.lower() or "torznab" in impl:
        if api_path:
            if not api_path.startswith("/"):
                api_path = "/" + api_path
            return f"{base_url}{api_path}" if not base_url.lower().endswith(api_path.lower()) else base_url
        if "/api/v2.0/indexers/" in base_url.lower() and not base_url.lower().endswith("/api"):
            return f"{base_url}/api"
        return base_url
    return ""


def sync_indexers(
    db_path: Path,
    indexers: list[dict[str, Any]],
    failing_map: dict[int, str],
) -> None:
    now = _utc_now()
    ids: list[int] = []
    with _connect(db_path) as conn:
        for idx in indexers:
            idx_id = idx.get("id")
            if idx_id is None:
                continue
            idx_id = int(idx_id)
            ids.append(idx_id)
            disabled_till = failing_map.get(idx_id, "")
            torznab_url = _extract_torznab_url_from_indexer(idx)
            impl = str(idx.get("implementation") or idx.get("implementationName") or "")
            conn.execute(
                """
                INSERT INTO prowlarr_indexers (
                    indexer_id, name, protocol, enabled, failing, disabled_till,
                    torznab_url, indexer_impl, last_synced_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(indexer_id) DO UPDATE SET
                    name = excluded.name,
                    protocol = excluded.protocol,
                    enabled = excluded.enabled,
                    failing = excluded.failing,
                    disabled_till = excluded.disabled_till,
                    torznab_url = excluded.torznab_url,
                    indexer_impl = excluded.indexer_impl,
                    last_synced_at = excluded.last_synced_at
                """,
                (
                    idx_id,
                    str(idx.get("name", "Unknown")),
                    str(idx.get("protocol", "")),
                    1 if idx.get("enable") else 0,
                    1 if disabled_till else 0,
                    disabled_till,
                    torznab_url,
                    impl,
                    now,
                ),
            )
        if ids:
            placeholders = ",".join("?" for _ in ids)
            conn.execute(f"DELETE FROM prowlarr_indexers WHERE indexer_id NOT IN ({placeholders})", ids)
        else:
            conn.execute("DELETE FROM prowlarr_indexers")


def get_jackett_links_from_prowlarr(db_path: Path) -> list[dict[str, Any]]:
    """Return enabled, non-failing per-site Jackett/Torznab URLs discovered from Prowlarr."""
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT indexer_id, name, torznab_url, indexer_impl
            FROM prowlarr_indexers
            WHERE enabled = 1 AND failing = 0 AND torznab_url != ''
            ORDER BY name COLLATE NOCASE
            """
        ).fetchall()
    return [dict(r) for r in rows]


def get_cached_indexers(db_path: Path) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM prowlarr_indexers ORDER BY enabled DESC, failing DESC, name COLLATE NOCASE"
        ).fetchall()
    return [
        {
            "indexer_id": r["indexer_id"],
            "name": r["name"],
            "protocol": r["protocol"],
            "enabled": bool(r["enabled"]),
            "failing": bool(r["failing"]),
            "disabled_till": r["disabled_till"],
            "torznab_url": r["torznab_url"] if "torznab_url" in r.keys() else "",
            "indexer_impl": r["indexer_impl"] if "indexer_impl" in r.keys() else "",
            "last_synced_at": r["last_synced_at"],
        }
        for r in rows
    ]


def record_action(
    db_path: Path,
    source: str,
    action: str,
    target: str,
    details: str = "",
    status: str = "ok",
) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO action_history (timestamp, source, action, target, details, status)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (_utc_now(), source, action, target[:200], details[:300], status),
        )


def get_recent_actions(db_path: Path, limit: int = 30) -> list[dict[str, Any]]:
    safe_limit = max(1, min(100, int(limit)))
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT id, timestamp, source, action, target, details, status FROM action_history ORDER BY id DESC LIMIT ?",
            (safe_limit,),
        ).fetchall()
    return [dict(r) for r in rows]


def get_db_stats(db_path: Path) -> dict[str, Any]:
    with _connect(db_path) as conn:
        torrents_count = conn.execute("SELECT COUNT(*) FROM torrents_info").fetchone()[0]
        indexers_count = conn.execute("SELECT COUNT(*) FROM prowlarr_indexers").fetchone()[0]
        history_count = conn.execute("SELECT COUNT(*) FROM action_history").fetchone()[0]
    return {
        "db_file": db_path.name,
        "torrents_cached": torrents_count,
        "indexers_cached": indexers_count,
        "history_entries": history_count,
    }
