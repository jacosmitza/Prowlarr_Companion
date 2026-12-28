# Author: Jaco Smit & Google Gemini
# Date: 2026-12-22
# Description: Prowlarr_Companion - Lightweight local web dashboard for managing
#              active qBittorrent torrents alongside Prowlarr indexer health & search,
#              backed by a local SQLite database.
# Version: 1.0.1

from __future__ import annotations

import asyncio
import atexit
from contextlib import asynccontextmanager
import ctypes
import ctypes.wintypes
import importlib.util
import json
import logging
import os
import re
import secrets
import shutil
import signal
import subprocess
import sys
import threading
import time
import webbrowser
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

IS_FROZEN = bool(getattr(sys, "frozen", False))
BASE_DIR = Path(sys.executable).resolve().parent if IS_FROZEN else Path(__file__).resolve().parent
RESOURCE_DIR = Path(getattr(sys, "_MEIPASS", BASE_DIR)) if IS_FROZEN else BASE_DIR
REQUIREMENTS_PATH = BASE_DIR / "requirements.txt"
REQUIRED_MODULES = ("fastapi", "uvicorn", "httpx")


def ensure_dependencies() -> None:
    if IS_FROZEN:
        return
    missing = [mod for mod in REQUIRED_MODULES if importlib.util.find_spec(mod) is None]
    if not missing:
        return
    print(f"[Prowlarr_Companion] Installing missing module(s): {', '.join(missing)} ...")
    cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check"]
    if REQUIREMENTS_PATH.exists():
        cmd.extend(["-r", str(REQUIREMENTS_PATH)])
    else:
        cmd.extend(missing)
    subprocess.check_call(cmd)


ensure_dependencies()

import httpx
import uvicorn
from fastapi import FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

import db

APP_VERSION = "1.0.1"
LEGACY_CONFIG_PATH = BASE_DIR / "config.json"
DB_PATH = BASE_DIR / "data" / "prowlarr_companion.db"
INSTANCE_FILE = BASE_DIR / "data" / "instance.json"
STATIC_DIR = (BASE_DIR / "static") if (BASE_DIR / "static").is_dir() else (RESOURCE_DIR / "static")
LOGS_DIR = BASE_DIR / "logs"
LOG_RETENTION_DAYS = 2
TAB_ACTIVE_WINDOW_SEC = 15.0

HASH_PATTERN = re.compile(r"^[a-fA-F0-9]{32,64}$")
CLEANER_DELETE_BATCH_SIZE = 50
CLEANER_MODE_WITHIN = "within_last"
CLEANER_MODE_OLDER = "older_than"
PART_EXTENSIONS = {".part", ".parts"}

# ---------------------------------------------------------------------------
# Logging (Local-first, timestamped, 2-day retention, no secrets)
# ---------------------------------------------------------------------------

def setup_logging() -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    prune_old_logs(LOGS_DIR, LOG_RETENTION_DAYS)

    log_file = LOGS_DIR / f"prowlarr_companion_{datetime.now().strftime('%Y-%m-%d')}.log"
    logger = logging.getLogger("prowlarr_companion")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", "%Y-%m-%d %H:%M:%S")
    fh = logging.FileHandler(log_file, encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)

    logger.addHandler(fh)
    logger.addHandler(sh)
    return logger


def prune_old_logs(logs_dir: Path, retention_days: int) -> None:
    cutoff = datetime.now() - timedelta(days=retention_days)
    for entry in logs_dir.glob("prowlarr_companion_*.log"):
        try:
            mtime = datetime.fromtimestamp(entry.stat().st_mtime)
            if mtime < cutoff:
                entry.unlink(missing_ok=True)
        except OSError:
            pass


logger = setup_logging()
db.init_db(DB_PATH, LEGACY_CONFIG_PATH)

# ---------------------------------------------------------------------------
# Configuration helpers (SQLite-backed)
# ---------------------------------------------------------------------------

def _validate_http_url(raw_url: str, label: str) -> str:
    url = raw_url.strip().rstrip("/")
    if not url:
        return ""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"{label} URL must start with http:// or https:// and include a host.")
    return url


def load_config() -> dict[str, Any]:
    return db.get_config(DB_PATH)


def save_config(cfg: dict[str, Any]) -> None:
    db.save_config(DB_PATH, cfg)


def redact_config_for_ui(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "qbittorrent": {
            "url": cfg["qbittorrent"].get("url", ""),
            "username": cfg["qbittorrent"].get("username", ""),
            "has_password": bool(cfg["qbittorrent"].get("password")),
            "verify_ssl": bool(cfg["qbittorrent"].get("verify_ssl", True)),
        },
        "prowlarr": {
            "url": cfg["prowlarr"].get("url", ""),
            "has_api_key": bool(cfg["prowlarr"].get("api_key")),
            "verify_ssl": bool(cfg["prowlarr"].get("verify_ssl", True)),
        },
        "jackett": {
            "url": cfg.get("jackett", {}).get("url", ""),
            "has_api_key": bool(cfg.get("jackett", {}).get("api_key")),
            "verify_ssl": bool(cfg.get("jackett", {}).get("verify_ssl", True)),
        },
        "flaresolverr": {
            "url": cfg.get("flaresolverr", {}).get("url", ""),
            "verify_ssl": bool(cfg.get("flaresolverr", {}).get("verify_ssl", True)),
        },
        "refresh_interval_sec": cfg.get("refresh_interval_sec", 3),
        "allow_lan_access": bool(cfg.get("allow_lan_access", False)),
        "cleaner": cfg.get(
            "cleaner",
            {
                "mode": CLEANER_MODE_WITHIN,
                "days": "7",
                "delete_files": True,
                "extra_paths": "",
                "protected_categories": "",
                "auto_trim_enabled": False,
                "auto_trim_hours": 6,
            },
        ),
        "stalled_monitor": cfg.get(
            "stalled_monitor",
            {
                "enabled": True,
                "interval_min": 15,
                "min_age_min": 15,
                "auto_recheck": True,
                "auto_grab": False,
                "auto_prioritize": True,
                "auto_prioritize_interval_sec": 30,
                "min_seeders": 3,
            },
        ),
    }

# ---------------------------------------------------------------------------
# Torrent state classification & validation
# ---------------------------------------------------------------------------

def classify_state(raw_state: str) -> str:
    s = (raw_state or "").lower()
    if s in ("error", "missingfiles"):
        return "error"
    if s in ("stalleddl", "metadl", "forcedmetadl"):
        return "stalled"
    if s in ("downloading", "forceddl", "queueddl", "allocating"):
        return "downloading"
    if s in ("uploading", "stalledup", "forcedup", "queuedup"):
        return "seeding"
    if s in ("pauseddl", "pausedup", "stoppeddl", "stoppedup"):
        return "paused"
    if s in ("checkingdl", "checkingup", "checkingresumedata", "moving"):
        return "checking"
    return "other"


def torrent_priority_sort_key(t: dict[str, Any]) -> tuple[int, int, int, int, float]:
    """Rank torrents so active transfers sit above inactive ones and higher seeds get higher priority."""
    is_active = bool(t.get("is_active"))
    grp = t.get("state_group", "other")
    activity_tier = (
        3 if is_active
        else 2 if grp in ("downloading", "checking", "seeding")
        else 1 if grp == "stalled"
        else 0
    )
    num_seeds = int(t.get("num_seeds") or 0)
    num_complete = int(t.get("num_complete") or 0)
    effective_seeds = max(num_seeds, num_complete)
    dlspeed = int(t.get("dlspeed") or 0)
    progress = float(t.get("progress") or 0.0)
    return (activity_tier, effective_seeds, num_seeds, dlspeed, progress)


def compute_desired_queue_order(torrents: list[dict[str, Any]]) -> tuple[list[str], bool]:
    """Return (ordered_hashes_highest_first, needs_reorder) for qBittorrent queue-managed torrents."""
    queueable = [
        t for t in torrents
        if int(t.get("priority") or 0) > 0 and float(t.get("progress") or 0.0) < 100.0
    ]
    if not queueable:
        queueable = [t for t in torrents if int(t.get("priority") or 0) > 0]
    if len(queueable) <= 1:
        return ([t["hash"] for t in queueable if t.get("hash")], False)

    current_order = [t["hash"] for t in sorted(queueable, key=lambda x: int(x.get("priority") or 0))]
    desired = sorted(queueable, key=torrent_priority_sort_key, reverse=True)
    desired_order = [t["hash"] for t in desired]
    return (desired_order, desired_order != current_order)


def validate_hashes(hashes: list[str]) -> str:
    if not hashes:
        raise HTTPException(status_code=400, detail="At least one torrent hash is required.")
    cleaned: list[str] = []
    for h in hashes:
        val = h.strip()
        if val == "all":
            return "all"
        if not HASH_PATTERN.match(val):
            raise HTTPException(status_code=400, detail=f"Invalid torrent hash format: {val[:16]}")
        cleaned.append(val)
    return "|".join(cleaned)


def filter_torrents_by_age(
    torrents: list[dict[str, Any]],
    days: float,
    mode: str,
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Filter torrents by added_on timestamp using 'within_last' or 'older_than' (QBT_Cleaner logic)."""
    if days < 0:
        raise ValueError("Days must be zero or greater.")
    if mode not in (CLEANER_MODE_WITHIN, CLEANER_MODE_OLDER):
        raise ValueError(f"Unsupported cleaner mode: {mode}")

    ref = time.time() if now_ts is None else now_ts
    cutoff_ts = ref - (days * 86_400.0)
    matched: list[dict[str, Any]] = []

    for item in torrents:
        added_on = int(item.get("added_on") or 0)
        if added_on <= 0:
            continue
        if (mode == CLEANER_MODE_WITHIN and added_on >= cutoff_ts) or (
            mode == CLEANER_MODE_OLDER and added_on < cutoff_ts
        ):
            age_days = round(max(0.0, (ref - added_on) / 86_400.0), 1)
            added_str = datetime.fromtimestamp(added_on).strftime("%Y-%m-%d %H:%M")
            enriched = dict(item)
            enriched["age_days"] = age_days
            enriched["added_date"] = added_str
            matched.append(enriched)

    matched.sort(key=lambda t: int(t.get("added_on") or 0), reverse=True)
    return matched


def _parse_extra_paths(raw: str) -> list[Path]:
    paths: list[Path] = []
    for line in re.split(r"[\r\n;]+", raw or ""):
        cleaned = line.strip().strip('"')
        if cleaned:
            paths.append(Path(cleaned))
    return paths


def parse_protected_categories(raw: str) -> set[str]:
    return {
        part.strip().lower()
        for part in re.split(r"[,;\r\n]+", raw or "")
        if part.strip()
    }


def _is_category_protected(label: str, protected: set[str]) -> bool:
    if not protected or not label:
        return False
    base = re.sub(r"\s*\(incomplete\)\s*$", "", label, flags=re.IGNORECASE).strip().lower()
    return base in protected


RES_PATTERN = re.compile(r"\b(2160p|4k|uhd|1080p|720p|576p|480p)\b", re.IGNORECASE)


def extract_resolution(title: str) -> str:
    m = RES_PATTERN.search(title or "")
    if not m:
        return ""
    val = m.group(1).lower()
    return "2160p" if val in ("4k", "uhd") else val


def is_compatible_replacement(
    stalled_name: str,
    stalled_size: int,
    cand_title: str,
    cand_size: int,
) -> bool:
    """Require matching resolution (when present in stalled torrent) and reasonable size similarity."""
    stalled_res = extract_resolution(stalled_name)
    cand_res = extract_resolution(cand_title)
    if stalled_res and cand_res != stalled_res:
        return False
    if stalled_size > 0 and cand_size > 0:
        ratio = cand_size / stalled_size
        if ratio < 0.4 or ratio > 2.0:
            return False
    return True


def deduplicate_search_results(items: list[dict[str, Any]], limit: int = 50) -> list[dict[str, Any]]:
    """Deduplicate unified Prowlarr + Jackett results by normalised title & approximate size, keeping highest seeders."""
    ordered = sorted(items, key=lambda r: (int(r.get("seeders", 0)), -int(r.get("size", 0))), reverse=True)
    seen: set[tuple[str, int]] = set()
    unique: list[dict[str, Any]] = []
    for item in ordered:
        norm_title = re.sub(r"[^a-z0-9]+", "", (item.get("title") or "").lower())
        size_bucket = int(item.get("size") or 0) // (50 * 1024 * 1024)  # 50 MiB bucket
        key = (norm_title, size_bucket)
        if norm_title and key in seen:
            continue
        seen.add(key)
        unique.append(item)
        if len(unique) >= limit:
            break
    return unique


def _is_strict_child_of_any(target: Path, roots: list[Path]) -> bool:
    try:
        resolved = target.resolve()
    except OSError:
        return False
    for root in roots:
        try:
            root_resolved = root.resolve()
            if resolved != root_resolved and root_resolved in resolved.parents:
                return True
        except OSError:
            continue
    return False


def _paths_overlap(a: Path, b: Path) -> bool:
    try:
        ra, rb = a.resolve(), b.resolve()
    except OSError:
        return False
    return ra == rb or rb in ra.parents or ra in rb.parents


def _dir_size_bytes(path: Path) -> int:
    total = 0
    try:
        if path.is_file():
            return int(path.stat().st_size)
        for r, _dirs, files in os.walk(path):
            rp = Path(r)
            for fn in files:
                fp = rp / fn
                if not fp.is_symlink():
                    try:
                        total += int(fp.stat().st_size)
                    except OSError:
                        pass
    except OSError:
        pass
    return total


def _is_dir_empty_recursive(path: Path) -> bool:
    """Return True if path is a directory containing zero files or symlinks recursively."""
    if not path.is_dir() or path.is_symlink():
        return False
    try:
        for _root, dirs, files in os.walk(path):
            if files:
                return False
            for d in dirs:
                if (Path(_root) / d).is_symlink():
                    return False
        return True
    except OSError:
        return False


def scan_orphaned_disk_items(
    folders: list[tuple[str, Path, bool]],
    active_hashes: set[str],
    active_content_paths: list[Path],
    *,
    include_old_downloads: bool = True,
    include_empty_folders: bool = True,
    old_days: float = 7.0,
    now_ts: float | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Scan per-category incomplete & download folders for:
    1) Orphaned .part/.parts files (any age),
    2) Orphaned old download files/folders older than old_days in incomplete folders, and
    3) Orphaned empty subfolders in category incomplete & download folders.
    Active torrent hashes, active content_paths, and category roots are always skipped."""
    ref = time.time() if now_ts is None else now_ts
    old_cutoff = ref - (max(0.0, old_days) * 86_400.0)
    lower_hashes = {h.lower() for h in active_hashes if h}
    seen_items: set[str] = set()
    scanned_dirs: list[dict[str, str]] = []
    seen_dirs: set[str] = set()
    found: list[dict[str, Any]] = []

    resolved_roots: set[str] = set()
    for _, folder, _ in folders:
        try:
            if folder.exists() and folder.is_dir():
                resolved_roots.add(str(folder.resolve()).lower())
        except OSError:
            pass

    def _is_protected(candidate: Path, name_lower: str) -> bool:
        if str(candidate).lower() in resolved_roots:
            return True
        if any(h in name_lower for h in lower_hashes):
            return True
        for ap in active_content_paths:
            if _paths_overlap(candidate, ap):
                return True
        return False

    for label, folder, is_incomplete_dir in folders:
        try:
            if not folder.exists() or not folder.is_dir():
                continue
            resolved_dir = folder.resolve()
        except OSError:
            continue

        dir_key = str(resolved_dir).lower()
        if dir_key in seen_dirs:
            continue
        seen_dirs.add(dir_key)
        scanned_dirs.append({"label": label, "path": str(resolved_dir)})

        # 1. Check top-level orphaned old downloads inside per-category incomplete folders
        if include_old_downloads and is_incomplete_dir:
            try:
                entries = list(resolved_dir.iterdir())
            except OSError:
                entries = []
            for entry in entries:
                if entry.is_symlink():
                    continue
                if entry.is_file() and entry.suffix.lower() in PART_EXTENSIONS:
                    continue  # Handled in .part/.parts pass below
                try:
                    resolved_entry = entry.resolve()
                    stat = resolved_entry.stat()
                except OSError:
                    continue
                if stat.st_mtime >= old_cutoff:
                    continue
                if _is_protected(resolved_entry, entry.name.lower()):
                    continue

                ekey = str(resolved_entry).lower()
                if ekey in seen_items:
                    continue
                seen_items.add(ekey)

                kind = "empty_folder" if (resolved_entry.is_dir() and _is_dir_empty_recursive(resolved_entry)) else (
                    "old_folder" if resolved_entry.is_dir() else "old_file"
                )
                size = 0 if kind == "empty_folder" else _dir_size_bytes(resolved_entry)
                found.append(
                    {
                        "path": str(resolved_entry),
                        "name": entry.name,
                        "kind": kind,
                        "category": label,
                        "folder": str(resolved_entry.parent),
                        "size": size,
                        "age_days": round(max(0.0, (ref - stat.st_mtime) / 86_400.0), 1),
                        "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "mtime": stat.st_mtime,
                    }
                )

        # 2. Walk folder top-down for orphaned empty subfolders (highest empty folder wins)
        if include_empty_folders:
            for root, dirs, _files in os.walk(resolved_dir):
                root_path = Path(root)
                pruned_dirs: list[str] = []
                for dname in dirs:
                    dpath = root_path / dname
                    if dpath.is_symlink():
                        continue
                    try:
                        resolved_sub = dpath.resolve()
                    except OSError:
                        continue
                    sub_key = str(resolved_sub).lower()
                    if sub_key in seen_items or sub_key in resolved_roots:
                        pruned_dirs.append(dname)
                        continue
                    if _is_dir_empty_recursive(resolved_sub):
                        if not _is_protected(resolved_sub, dname.lower()):
                            try:
                                stat = resolved_sub.stat()
                                seen_items.add(sub_key)
                                found.append(
                                    {
                                        "path": str(resolved_sub),
                                        "name": dname,
                                        "kind": "empty_folder",
                                        "category": label,
                                        "folder": str(resolved_sub.parent),
                                        "size": 0,
                                        "age_days": round(max(0.0, (ref - stat.st_mtime) / 86_400.0), 1),
                                        "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                                        "mtime": stat.st_mtime,
                                    }
                                )
                            except OSError:
                                pass
                        # Do not descend into an already-matched empty folder
                        continue
                    pruned_dirs.append(dname)
                dirs[:] = pruned_dirs

        # 3. Walk folder for leftover .part and .parts files
        for root, _dirs, files in os.walk(resolved_dir):
            root_path = Path(root)
            for fname in files:
                fpath = root_path / fname
                if fpath.suffix.lower() not in PART_EXTENSIONS or fpath.is_symlink():
                    continue
                try:
                    resolved_file = fpath.resolve()
                    stat = resolved_file.stat()
                except OSError:
                    continue

                fkey = str(resolved_file).lower()
                if fkey in seen_items:
                    continue
                # Skip if already covered by a matched parent old_folder
                if any(_paths_overlap(resolved_file, Path(item["path"])) for item in found if item["kind"] == "old_folder"):
                    continue
                if _is_protected(resolved_file, fname.lower()):
                    continue

                seen_items.add(fkey)
                found.append(
                    {
                        "path": str(resolved_file),
                        "name": fname,
                        "kind": "part_file",
                        "category": label,
                        "folder": str(resolved_file.parent),
                        "size": int(stat.st_size),
                        "age_days": round(max(0.0, (ref - stat.st_mtime) / 86_400.0), 1),
                        "modified": datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M"),
                        "mtime": stat.st_mtime,
                    }
                )

    found.sort(key=lambda item: item["mtime"], reverse=True)
    return found, scanned_dirs


def trim_orphaned_disk_items(
    requested_paths: list[str],
    allowed_roots: list[Path],
    incomplete_roots: list[Path],
    active_hashes: set[str],
    active_content_paths: list[Path],
) -> tuple[int, int, list[str]]:
    """Safely delete verified .part/.parts files (in any allowed root),
    orphaned empty subfolders (strictly inside any allowed root), and
    orphaned old download files/folders (strictly inside incomplete roots)."""
    lower_hashes = {h.lower() for h in active_hashes if h}
    resolved_root_keys: set[str] = set()
    for r in allowed_roots:
        try:
            resolved_root_keys.add(str(r.resolve()).lower())
        except OSError:
            pass

    deleted_count = 0
    freed_bytes = 0
    errors: list[str] = []

    for raw in requested_paths:
        p = Path(raw)
        if p.is_symlink() or not p.exists():
            continue
        try:
            resolved_p = p.resolve()
        except OSError:
            continue
        if str(resolved_p).lower() in resolved_root_keys:
            errors.append(f"Rejected category root folder: {p.name}")
            continue

        is_part = p.is_file() and p.suffix.lower() in PART_EXTENSIONS
        is_empty_dir = p.is_dir() and _is_dir_empty_recursive(p)

        if is_part or is_empty_dir:
            if not _is_strict_child_of_any(p, allowed_roots):
                errors.append(f"Rejected path outside allowed download folders: {p.name}")
                continue
        else:
            # Non-empty files/folders may ONLY be deleted inside incomplete/custom roots
            if not _is_strict_child_of_any(p, incomplete_roots):
                errors.append(f"Rejected non-empty item outside incomplete download folders: {p.name}")
                continue

        lname = p.name.lower()
        if any(h in lname for h in lower_hashes) or any(_paths_overlap(p, ap) for ap in active_content_paths):
            errors.append(f"Skipped active torrent item: {p.name}")
            continue

        try:
            size = 0 if is_empty_dir else _dir_size_bytes(p)
            if p.is_dir():
                shutil.rmtree(p)
            else:
                p.unlink()
            deleted_count += 1
            freed_bytes += size
        except OSError as exc:
            errors.append(f"Could not delete {p.name}: {exc.strerror or exc}")

    return deleted_count, freed_bytes, errors


def _summarise_torrents(torrents: list[dict[str, Any]]) -> tuple[dict[str, int], list[str]]:
    counts = {
        "total": 0,
        "active": 0,
        "downloading": 0,
        "stalled": 0,
        "seeding": 0,
        "paused": 0,
        "checking": 0,
        "error": 0,
    }
    categories: set[str] = set()
    for t in torrents:
        counts["total"] += 1
        if t.get("is_active"):
            counts["active"] += 1
        grp = t.get("state_group", "other")
        if grp in counts:
            counts[grp] += 1
        cat = (t.get("category") or "").strip()
        if cat:
            categories.add(cat)
    return counts, sorted(categories)

# ---------------------------------------------------------------------------
# qBittorrent WebUI API v2 Client
# ---------------------------------------------------------------------------

class QBittorrentClient:
    def __init__(self) -> None:
        self._sid: str | None = None
        self._sid_url: str | None = None

    def _base_headers(self, base_url: str) -> dict[str, str]:
        return {"Referer": base_url, "Origin": base_url}

    async def login(self, client: httpx.AsyncClient, cfg: dict[str, Any]) -> None:
        url = cfg.get("url", "").rstrip("/")
        if not url:
            raise HTTPException(status_code=400, detail="qBittorrent URL is not configured.")
        username = cfg.get("username", "")
        password = cfg.get("password", "")
        if not username and not password:
            self._sid = None
            self._sid_url = url
            return

        resp = await client.post(
            f"{url}/api/v2/auth/login",
            data={"username": username, "password": password},
            headers=self._base_headers(url),
        )
        if resp.status_code != 200 or resp.text.strip() != "Ok.":
            raise HTTPException(
                status_code=401,
                detail="qBittorrent authentication failed. Check username/password.",
            )
        self._sid = resp.cookies.get("SID")
        self._sid_url = url
        if self._sid:
            client.cookies.set("SID", self._sid)
        else:
            client.cookies.clear()

    async def _request(
        self,
        method: str,
        path: str,
        cfg: dict[str, Any],
        *,
        params: dict[str, Any] | None = None,
        data: dict[str, Any] | None = None,
    ) -> httpx.Response:
        url = cfg.get("url", "").rstrip("/")
        if not url:
            raise HTTPException(status_code=400, detail="qBittorrent URL is not configured.")
        verify_ssl = bool(cfg.get("verify_ssl", True))
        init_cookies = {"SID": self._sid} if self._sid else None

        async with httpx.AsyncClient(timeout=10.0, verify=verify_ssl, cookies=init_cookies) as client:
            if self._sid_url != url or (self._sid is None and cfg.get("username")):
                await self.login(client, cfg)

            resp = await client.request(
                method,
                f"{url}{path}",
                params=params,
                data=data,
                headers=self._base_headers(url),
            )
            if resp.status_code == 403:
                await self.login(client, cfg)
                resp = await client.request(
                    method,
                    f"{url}{path}",
                    params=params,
                    data=data,
                    headers=self._base_headers(url),
                )
            return resp

    async def get_dashboard_data(self, cfg: dict[str, Any]) -> dict[str, Any]:
        torrents_resp = await self._request("GET", "/api/v2/torrents/info", cfg)
        if torrents_resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"qBittorrent returned HTTP {torrents_resp.status_code}.",
            )
        transfer_resp = await self._request("GET", "/api/v2/transfer/info", cfg)
        transfer = transfer_resp.json() if transfer_resp.status_code == 200 else {}
        raw_torrents = torrents_resp.json()

        torrents: list[dict[str, Any]] = []
        for t in raw_torrents:
            group = classify_state(t.get("state", ""))
            dlspeed = int(t.get("dlspeed", 0) or 0)
            upspeed = int(t.get("upspeed", 0) or 0)
            torrents.append(
                {
                    "hash": t.get("hash", ""),
                    "name": t.get("name", ""),
                    "state": t.get("state", ""),
                    "state_group": group,
                    "is_active": dlspeed > 0 or upspeed > 0,
                    "priority": int(t.get("priority", 0) or 0),
                    "progress": round(float(t.get("progress", 0.0) or 0.0) * 100, 1),
                    "size": int(t.get("size", 0) or 0),
                    "completed": int(t.get("completed", 0) or 0),
                    "dlspeed": dlspeed,
                    "upspeed": upspeed,
                    "eta": int(t.get("eta", 8640000) or 8640000),
                    "ratio": round(float(t.get("ratio", 0.0) or 0.0), 2),
                    "num_seeds": int(t.get("num_seeds", 0) or 0),
                    "num_complete": int(t.get("num_complete", 0) or 0),
                    "num_leechs": int(t.get("num_leechs", 0) or 0),
                    "num_incomplete": int(t.get("num_incomplete", 0) or 0),
                    "category": (t.get("category") or "").strip(),
                    "tags": t.get("tags", ""),
                    "added_on": int(t.get("added_on", 0) or 0),
                    "tracker": t.get("tracker", ""),
                }
            )

        db.sync_torrents(DB_PATH, torrents)
        counts, categories = _summarise_torrents(torrents)

        return {
            "connected": True,
            "cached": False,
            "transfer": {
                "dl_info_speed": int(transfer.get("dl_info_speed", 0) or 0),
                "up_info_speed": int(transfer.get("up_info_speed", 0) or 0),
                "dl_info_data": int(transfer.get("dl_info_data", 0) or 0),
                "up_info_data": int(transfer.get("up_info_data", 0) or 0),
                "connection_status": transfer.get("connection_status", "unknown"),
            },
            "counts": counts,
            "categories": categories,
            "torrents": torrents,
        }

    async def get_download_folders_and_active(
        self, cfg: dict[str, Any]
    ) -> tuple[list[tuple[str, Path, bool]], set[str], list[Path]]:
        """Discover qBittorrent per-category incomplete & download folders plus active hashes & content paths.
        Each folder entry is (label, path, is_incomplete_dir)."""
        folders: list[tuple[str, Path, bool]] = []
        active_hashes: set[str] = set()
        active_content_paths: list[Path] = []

        # Default save_path & global incomplete temp_path from preferences
        prefs_resp = await self._request("GET", "/api/v2/app/preferences", cfg)
        default_save = ""
        temp_base: Path | None = None
        root_paths: set[str] = set()
        if prefs_resp.status_code == 200:
            prefs = prefs_resp.json()
            default_save = str(prefs.get("save_path") or "").strip()
            raw_temp = str(prefs.get("temp_path") or "").strip()
            if raw_temp:
                temp_base = Path(raw_temp)
                if not temp_base.is_absolute() and default_save:
                    temp_base = Path(default_save) / temp_base
                root_paths.add(str(temp_base).rstrip("\\/").lower())
            if default_save:
                root_paths.add(default_save.rstrip("\\/").lower())

        # Per-category incomplete folders first (category download_path and temp_path/<category>),
        # followed by category savePath folders
        cats_resp = await self._request("GET", "/api/v2/torrents/categories", cfg)
        cat_save_folders: list[tuple[str, Path, bool]] = []
        if cats_resp.status_code == 200:
            cats = cats_resp.json()
            if isinstance(cats, dict):
                for cat_name, cat_obj in cats.items():
                    if not isinstance(cat_obj, dict):
                        continue
                    # 1. Explicit per-category incomplete download_path (qBittorrent v4.4+/v5.x)
                    dp = str(cat_obj.get("download_path") or "").strip()
                    if dp:
                        dp_p = Path(dp)
                        if not dp_p.is_absolute() and temp_base:
                            dp_p = temp_base / dp_p
                        elif not dp_p.is_absolute() and default_save:
                            dp_p = Path(default_save) / dp_p
                        folders.append((f"{cat_name} (Incomplete)", dp_p, True))
                        root_paths.add(str(dp_p).rstrip("\\/").lower())
                    # 2. Global temp_path/<category> subfolder
                    if temp_base is not None:
                        cat_temp = temp_base / cat_name
                        folders.append((f"{cat_name} (Incomplete)", cat_temp, True))
                        root_paths.add(str(cat_temp).rstrip("\\/").lower())
                    # 3. Category completed savePath
                    sp = str(cat_obj.get("savePath") or "").strip()
                    if sp:
                        sp_p = Path(sp)
                        if not sp_p.is_absolute() and default_save:
                            sp_p = Path(default_save) / sp_p
                        cat_save_folders.append((cat_name, sp_p, False))
                        root_paths.add(str(sp_p).rstrip("\\/").lower())
                    elif default_save:
                        sp_p = Path(default_save) / cat_name
                        cat_save_folders.append((cat_name, sp_p, False))
                        root_paths.add(str(sp_p).rstrip("\\/").lower())

        # Include global Incomplete root, then category save folders, then Default save folder
        if temp_base is not None:
            folders.append(("Incomplete", temp_base, True))
        folders.extend(cat_save_folders)
        if default_save:
            folders.append(("Default", Path(default_save), False))

        # Active torrents: collect hashes, download_path/save_path, and ALL active content_paths
        torrents_resp = await self._request("GET", "/api/v2/torrents/info", cfg)
        if torrents_resp.status_code == 200:
            for t in torrents_resp.json():
                h = str(t.get("hash") or "").strip()
                if h:
                    active_hashes.add(h)
                cat_label = str(t.get("category") or "Torrent")
                tdp = str(t.get("download_path") or "").strip()
                if tdp:
                    folders.append((f"{cat_label} (Incomplete)", Path(tdp), True))
                    root_paths.add(tdp.rstrip("\\/").lower())
                sp = str(t.get("save_path") or "").strip()
                if sp:
                    folders.append((cat_label, Path(sp), False))
                cp = str(t.get("content_path") or "").strip()
                if cp:
                    cp_norm = cp.rstrip("\\/").lower()
                    # Protect specific torrent files/subfolders without masking an entire root folder
                    if cp_norm not in root_paths:
                        active_content_paths.append(Path(cp))

        return folders, active_hashes, active_content_paths

    async def torrent_action(
        self,
        cfg: dict[str, Any],
        action: str,
        hashes_param: str,
        delete_files: bool = False,
    ) -> None:
        # Support qBittorrent v5.0+ (stop/start) with fallback to v4.x (pause/resume)
        if action == "pause":
            resp = await self._request("POST", "/api/v2/torrents/stop", cfg, data={"hashes": hashes_param})
            if resp.status_code == 404:
                resp = await self._request("POST", "/api/v2/torrents/pause", cfg, data={"hashes": hashes_param})
        elif action == "resume":
            resp = await self._request("POST", "/api/v2/torrents/start", cfg, data={"hashes": hashes_param})
            if resp.status_code == 404:
                resp = await self._request("POST", "/api/v2/torrents/resume", cfg, data={"hashes": hashes_param})
        elif action == "recheck":
            resp = await self._request("POST", "/api/v2/torrents/recheck", cfg, data={"hashes": hashes_param})
        elif action == "top_prio":
            resp = await self._request("POST", "/api/v2/torrents/topPrio", cfg, data={"hashes": hashes_param})
        elif action == "bottom_prio":
            resp = await self._request("POST", "/api/v2/torrents/bottomPrio", cfg, data={"hashes": hashes_param})
        elif action == "increase_prio":
            resp = await self._request("POST", "/api/v2/torrents/increasePrio", cfg, data={"hashes": hashes_param})
        elif action == "decrease_prio":
            resp = await self._request("POST", "/api/v2/torrents/decreasePrio", cfg, data={"hashes": hashes_param})
        elif action == "delete":
            # Delete in safe batches of 50 hashes (QBT_Cleaner pattern)
            hash_list = [hashes_param] if hashes_param == "all" else hashes_param.split("|")
            for start in range(0, len(hash_list), CLEANER_DELETE_BATCH_SIZE):
                batch = "|".join(hash_list[start : start + CLEANER_DELETE_BATCH_SIZE])
                resp = await self._request(
                    "POST",
                    "/api/v2/torrents/delete",
                    cfg,
                    data={"hashes": batch, "deleteFiles": "true" if delete_files else "false"},
                )
                if resp.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"qBittorrent action 'delete' failed with HTTP {resp.status_code}.",
                    )
            return
        else:
            raise HTTPException(status_code=400, detail=f"Unsupported action: {action}")

        if resp.status_code == 409 and action in ("top_prio", "bottom_prio", "increase_prio", "decrease_prio"):
            raise HTTPException(
                status_code=409,
                detail="Torrent Queueing is disabled in qBittorrent (enable Options -> BitTorrent -> Torrent Queueing).",
            )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"qBittorrent action '{action}' failed with HTTP {resp.status_code}.",
            )

    async def apply_queue_order(self, cfg: dict[str, Any], ordered_hashes: list[str]) -> dict[str, Any]:
        """Apply exact queue order (ordered_hashes[0] -> #1) via a single keep-alive httpx session."""
        if not ordered_hashes:
            return {"applied": True, "queueing_disabled": False, "reordered": 0}
        url = cfg.get("url", "").rstrip("/")
        if not url:
            raise HTTPException(status_code=400, detail="qBittorrent URL is not configured.")
        verify_ssl = bool(cfg.get("verify_ssl", True))
        init_cookies = {"SID": self._sid} if self._sid else None

        async with httpx.AsyncClient(timeout=15.0, verify=verify_ssl, cookies=init_cookies) as client:
            if self._sid_url != url or (self._sid is None and cfg.get("username")):
                await self.login(client, cfg)

            headers = self._base_headers(url)
            for h in reversed(ordered_hashes):
                resp = await client.post(f"{url}/api/v2/torrents/topPrio", data={"hashes": h}, headers=headers)
                if resp.status_code == 403:
                    await self.login(client, cfg)
                    resp = await client.post(f"{url}/api/v2/torrents/topPrio", data={"hashes": h}, headers=headers)
                if resp.status_code == 409:
                    return {"applied": False, "queueing_disabled": True, "reordered": 0}
                if resp.status_code != 200:
                    raise HTTPException(
                        status_code=502,
                        detail=f"qBittorrent topPrio failed with HTTP {resp.status_code}.",
                    )

        return {"applied": True, "queueing_disabled": False, "reordered": len(ordered_hashes)}

    async def add_torrent_url(self, cfg: dict[str, Any], torrent_url: str, category: str = "") -> None:
        form: dict[str, Any] = {"urls": torrent_url}
        if category:
            form["category"] = category
        resp = await self._request("POST", "/api/v2/torrents/add", cfg, data=form)
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"qBittorrent add torrent failed with HTTP {resp.status_code}.",
            )


# ---------------------------------------------------------------------------
# Prowlarr API v1 Client
# ---------------------------------------------------------------------------

def _format_exc(exc: BaseException) -> str:
    """Return a non-empty, human-readable exception message (handles blank httpx.ReadTimeout)."""
    if isinstance(exc, HTTPException):
        return str(exc.detail)
    text = str(exc).strip()
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


class ProwlarrClient:
    async def _request(
        self,
        method: str,
        path: str,
        cfg: dict[str, Any],
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout: float = 15.0,
    ) -> httpx.Response:
        url = cfg.get("url", "").rstrip("/")
        api_key = cfg.get("api_key", "").strip()
        if not url or not api_key:
            raise HTTPException(status_code=400, detail="Prowlarr URL or API key is not configured.")
        verify_ssl = bool(cfg.get("verify_ssl", True))
        headers = {"X-Api-Key": api_key, "Accept": "application/json"}

        async with httpx.AsyncClient(timeout=timeout, verify=verify_ssl) as client:
            return await client.request(
                method,
                f"{url}{path}",
                params=params,
                json=json_body,
                headers=headers,
            )

    async def get_status_summary(self, cfg: dict[str, Any]) -> dict[str, Any]:
        if not cfg.get("url") or not cfg.get("api_key"):
            return {"configured": False, "connected": False}

        status_resp = await self._request("GET", "/api/v1/system/status", cfg, timeout=8.0)
        if status_resp.status_code != 200:
            return {
                "configured": True,
                "connected": False,
                "error": f"HTTP {status_resp.status_code}",
            }

        status_data = status_resp.json()
        idx_resp = await self._request("GET", "/api/v1/indexer", cfg, timeout=8.0)
        idx_status_resp = await self._request("GET", "/api/v1/indexerstatus", cfg, timeout=8.0)

        indexers = idx_resp.json() if idx_resp.status_code == 200 else []
        statuses = idx_status_resp.json() if idx_status_resp.status_code == 200 else []

        failing_map = {
            int(s["indexerId"]): str(s.get("disabledTill") or "")
            for s in statuses
            if s.get("indexerId") is not None and s.get("disabledTill")
        }
        db.sync_indexers(DB_PATH, indexers, failing_map)

        enabled_count = sum(1 for i in indexers if i.get("enable"))
        return {
            "configured": True,
            "connected": True,
            "version": status_data.get("version", ""),
            "indexers_total": len(indexers),
            "indexers_enabled": enabled_count,
            "indexers_failing": len(failing_map),
        }

    async def search(self, cfg: dict[str, Any], query: str, limit: int = 40) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"query": query, "type": "search"}
        # Restrict searches to enabled, non-failing torrent indexers so failing trackers do not cause timeouts
        try:
            cached_idx = db.get_cached_indexers(DB_PATH)
            healthy_ids = [
                int(i["indexer_id"])
                for i in cached_idx
                if i.get("enabled") and not i.get("failing") and str(i.get("protocol") or "").lower() == "torrent"
            ]
            if healthy_ids:
                params["indexerIds"] = healthy_ids
        except Exception:
            pass

        resp = await self._request(
            "GET",
            "/api/v1/search",
            cfg,
            params=params,
            timeout=35.0,
        )
        if resp.status_code != 200:
            raise HTTPException(
                status_code=502,
                detail=f"Prowlarr search failed with HTTP {resp.status_code}.",
            )
        raw = resp.json()
        results: list[dict[str, Any]] = []
        for item in raw:
            if item.get("protocol", "").lower() != "torrent":
                continue
            results.append(
                {
                    "guid": item.get("guid", ""),
                    "indexerId": item.get("indexerId"),
                    "indexer": item.get("indexer", "Unknown"),
                    "title": item.get("title", ""),
                    "size": int(item.get("size", 0) or 0),
                    "seeders": int(item.get("seeders", 0) or 0),
                    "leechers": int(item.get("leechers", 0) or 0),
                    "age": int(item.get("age", 0) or 0),
                    "publishDate": item.get("publishDate", ""),
                    "infoHash": str(item.get("infoHash") or "").strip().lower(),
                }
            )
        results.sort(key=lambda r: (r["seeders"], -r["size"]), reverse=True)
        return results[:limit]

    async def grab(self, cfg: dict[str, Any], guid: str, indexer_id: int) -> None:
        resp = await self._request(
            "POST",
            "/api/v1/search",
            cfg,
            json_body={"guid": guid, "indexerId": indexer_id},
            timeout=20.0,
        )
        if resp.status_code == 409:
            detail_msg = (resp.text or "").strip().replace("\n", " ")[:160]
            raise HTTPException(
                status_code=409,
                detail=f"Prowlarr grab conflict (HTTP 409): {detail_msg or 'release already exists or rejected by download client'}.",
            )
        if resp.status_code not in (200, 201, 202):
            detail_msg = (resp.text or "").strip().replace("\n", " ")[:160]
            raise HTTPException(
                status_code=502,
                detail=f"Prowlarr grab failed with HTTP {resp.status_code}: {detail_msg}" if detail_msg else f"Prowlarr grab failed with HTTP {resp.status_code}.",
            )


# ---------------------------------------------------------------------------
# Jackett & FlareSolverr Clients
# ---------------------------------------------------------------------------

def clean_release_query(title: str) -> str:
    cleaned = re.sub(r"\.[a-z0-9]{2,4}$", "", (title or "").strip(), flags=re.IGNORECASE)
    cleaned = re.sub(r"[._]+", " ", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:120]


def parse_jackett_torznab_xml(xml_text: str, limit: int = 30) -> list[dict[str, Any]]:
    """Parse Jackett Torznab RSS XML search response into normalised torrent candidates."""
    root = ET.fromstring(xml_text)
    if root.tag.lower() == "error":
        desc = root.attrib.get("description") or "Jackett Torznab error."
        raise ValueError(desc)

    results: list[dict[str, Any]] = []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        link = (item.findtext("link") or "").strip()
        guid = (item.findtext("guid") or link).strip()
        size_text = (item.findtext("size") or "0").strip()
        try:
            size = int(size_text)
        except ValueError:
            size = 0

        indexer = "Jackett"
        seeders = 0
        leechers = 0
        info_hash = ""
        for child in item:
            tag_local = child.tag.split("}")[-1].lower()
            if tag_local == "jackettindexer" and (child.text or "").strip():
                indexer = child.text.strip()
            elif tag_local == "enclosure" and not link:
                link = (child.attrib.get("url") or "").strip()
                if size <= 0 and child.attrib.get("length"):
                    try:
                        size = int(child.attrib["length"])
                    except ValueError:
                        pass
            elif tag_local == "attr":
                name = (child.attrib.get("name") or "").lower()
                val = (child.attrib.get("value") or "").strip()
                if name == "seeders":
                    try:
                        seeders = int(val)
                    except ValueError:
                        pass
                elif name == "peers":
                    try:
                        leechers = max(0, int(val) - seeders)
                    except ValueError:
                        pass
                elif name == "leechers":
                    try:
                        leechers = int(val)
                    except ValueError:
                        pass
                elif name == "infohash" and val:
                    info_hash = val.lower()

        if title and link:
            results.append(
                {
                    "source": "jackett",
                    "guid": guid,
                    "link": link,
                    "indexer": indexer,
                    "title": title,
                    "size": size,
                    "seeders": seeders,
                    "leechers": leechers,
                    "infoHash": info_hash,
                }
            )

    results.sort(key=lambda r: (r["seeders"], -r["size"]), reverse=True)
    return results[:limit]


class JackettClient:
    def __init__(self) -> None:
        self._cached_sites: list[str] = []
        self._cached_sites_ts: float = 0.0
        self._cached_base_url: str = ""

    async def get_status_summary(self, cfg: dict[str, Any]) -> dict[str, Any]:
        url = (cfg.get("url") or "").rstrip("/")
        api_key = (cfg.get("api_key") or "").strip()
        if not url or not api_key:
            return {"configured": False, "connected": False}

        verify_ssl = bool(cfg.get("verify_ssl", True))
        async with httpx.AsyncClient(timeout=8.0, verify=verify_ssl) as client:
            resp = await client.get(
                f"{url}/api/v2.0/indexers/all/results/torznab/api",
                params={"apikey": api_key, "t": "indexers", "configured": "true"},
            )
        if resp.status_code != 200:
            return {"configured": True, "connected": False, "error": f"HTTP {resp.status_code}"}

        try:
            root = ET.fromstring(resp.text)
            if root.tag.lower() == "error":
                desc = root.attrib.get("description") or "Invalid API key or Jackett error."
                return {"configured": True, "connected": False, "error": desc}
            site_ids = [
                el.attrib.get("id", "").strip()
                for el in root.findall(".//indexer")
                if el.attrib.get("id", "").strip()
            ]
            # Cache individual per-site Torznab URLs discovered from Jackett
            if site_ids:
                self._cached_sites = [
                    f"{url}/api/v2.0/indexers/{sid}/results/torznab/api"
                    for sid in site_ids
                ]
                self._cached_sites_ts = time.time()
                self._cached_base_url = url
            count = len(site_ids) if site_ids else len(root.findall(".//indexer"))
        except ET.ParseError:
            return {"configured": True, "connected": False, "error": "Unexpected non-XML response from Jackett."}

        return {"configured": True, "connected": True, "indexers_configured": count}

    async def discover_per_site_urls(self, cfg: dict[str, Any]) -> list[str]:
        """Discover one Torznab URL per torrent site:
        1) First read any Jackett/Torznab links configured in Prowlarr's /api/v1/indexer config (via SQLite).
        2) Otherwise use Jackett's own configured indexer list (cached 10 minutes)."""
        # Source 1: per-site Jackett/Torznab links extracted from Prowlarr
        try:
            prowlarr_links = db.get_jackett_links_from_prowlarr(DB_PATH)
            urls_from_prowlarr = [
                str(r["torznab_url"]).strip()
                for r in prowlarr_links
                if str(r.get("torznab_url") or "").strip()
                and "/api/v2.0/indexers/all/" not in str(r["torznab_url"]).lower()
            ]
            if urls_from_prowlarr:
                return urls_from_prowlarr
        except Exception:
            pass

        # Source 2: per-site URLs from Jackett's own configured indexers
        url = (cfg.get("url") or "").rstrip("/")
        if (
            self._cached_sites
            and self._cached_base_url == url
            and (time.time() - self._cached_sites_ts) < 600.0
        ):
            return list(self._cached_sites)

        try:
            summary = await self.get_status_summary(cfg)
            if summary.get("connected") and self._cached_sites:
                return list(self._cached_sites)
        except httpx.RequestError:
            pass
        return []

    async def _search_single_site(
        self,
        client: httpx.AsyncClient,
        site_url: str,
        api_key: str,
        query: str,
        sem: asyncio.Semaphore,
        limit: int,
    ) -> list[dict[str, Any]]:
        async with sem:
            try:
                resp = await client.get(
                    site_url,
                    params={"apikey": api_key, "t": "search", "q": query},
                )
                if resp.status_code != 200:
                    return []
                return parse_jackett_torznab_xml(resp.text, limit=limit)
            except (httpx.RequestError, ET.ParseError, ValueError):
                return []

    async def search(self, cfg: dict[str, Any], query: str, limit: int = 25) -> list[dict[str, Any]]:
        url = (cfg.get("url") or "").rstrip("/")
        api_key = (cfg.get("api_key") or "").strip()
        if not url or not api_key:
            return []
        verify_ssl = bool(cfg.get("verify_ssl", True))

        site_urls = await self.discover_per_site_urls(cfg)
        if site_urls:
            # Query per-site Jackett links concurrently with bounded semaphore & per-site 10s timeout
            sem = asyncio.Semaphore(4)
            async with httpx.AsyncClient(timeout=10.0, verify=verify_ssl) as client:
                batches = await asyncio.gather(
                    *(self._search_single_site(client, su, api_key, query, sem, limit) for su in site_urls)
                )
            combined = [item for batch in batches for item in batch]
            return deduplicate_search_results(combined, limit=limit)

        # Fallback to aggregate /all/ endpoint only when no per-site links are available
        async with httpx.AsyncClient(timeout=25.0, verify=verify_ssl) as client:
            resp = await client.get(
                f"{url}/api/v2.0/indexers/all/results/torznab/api",
                params={"apikey": api_key, "t": "search", "q": query},
            )
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Jackett search failed with HTTP {resp.status_code}.")
        try:
            return parse_jackett_torznab_xml(resp.text, limit=limit)
        except (ET.ParseError, ValueError) as exc:
            raise HTTPException(status_code=502, detail=f"Jackett search error: {exc}") from exc


class FlareSolverrClient:
    async def get_status_summary(self, cfg: dict[str, Any]) -> dict[str, Any]:
        url = (cfg.get("url") or "").rstrip("/")
        if not url:
            return {"configured": False, "connected": False}

        verify_ssl = bool(cfg.get("verify_ssl", True))
        async with httpx.AsyncClient(timeout=6.0, verify=verify_ssl) as client:
            resp = await client.get(f"{url}/")
            if resp.status_code == 200:
                try:
                    data = resp.json()
                    if isinstance(data, dict) and ("version" in data or "msg" in data):
                        return {
                            "configured": True,
                            "connected": True,
                            "version": str(data.get("version") or "ready"),
                        }
                except ValueError:
                    pass
            health = await client.get(f"{url}/health")
            if health.status_code == 200:
                return {"configured": True, "connected": True, "version": "ok"}
            return {"configured": True, "connected": False, "error": f"HTTP {health.status_code}"}


# ---------------------------------------------------------------------------
# Stalled Download Monitor (Prowlarr + Jackett periodic check & recheck)
# ---------------------------------------------------------------------------

class StalledMonitor:
    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._last_recheck_ts: dict[str, float] = {}
        self._auto_grabbed: set[str] = set()
        self.running: bool = False
        self.last_run_at: str | None = None
        self.next_run_ts: float | None = None
        self.last_summary: dict[str, Any] = {
            "checked": 0,
            "rechecked": 0,
            "alternatives_found": 0,
            "auto_grabbed": 0,
            "prioritized": 0,
            "items": [],
            "error": "",
        }

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = load_config().get("stalled_monitor", {})
            interval_sec = max(60, int(cfg.get("interval_min", 15)) * 60)
            self.next_run_ts = time.time() + interval_sec if cfg.get("enabled", True) else None
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
                break
            except asyncio.TimeoutError:
                pass
            cfg_now = load_config().get("stalled_monitor", {})
            if cfg_now.get("enabled", True):
                await self.run_once(trigger="scheduled")

    async def run_once(self, trigger: str = "manual") -> dict[str, Any]:
        if self._lock.locked():
            return self.get_status()
        async with self._lock:
            self.running = True
            cfg = load_config()
            sm = cfg.get("stalled_monitor", {})
            min_age_sec = int(sm.get("min_age_min", 15)) * 60
            min_seeders = int(sm.get("min_seeders", 3))
            auto_recheck = bool(sm.get("auto_recheck", True))
            auto_grab = bool(sm.get("auto_grab", False))
            auto_prioritize = bool(sm.get("auto_prioritize", True))
            recheck_cooldown = max(900, int(sm.get("interval_min", 15)) * 60)

            now = time.time()
            self.last_run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            rechecked_count = 0
            alt_count = 0
            grabbed_count = 0
            prioritized_count = 0
            items_out: list[dict[str, Any]] = []

            try:
                dash = await qb_client.get_dashboard_data(cfg["qbittorrent"])
            except (HTTPException, httpx.RequestError) as exc:
                err = exc.detail if isinstance(exc, HTTPException) else f"qBittorrent unreachable ({type(exc).__name__})"
                self.last_summary = {
                    "checked": 0,
                    "rechecked": 0,
                    "alternatives_found": 0,
                    "auto_grabbed": 0,
                    "prioritized": 0,
                    "items": [],
                    "error": err,
                }
                self.running = False
                return self.get_status()

            stalled_torrents = [
                t for t in dash["torrents"]
                if t.get("state_group") == "stalled"
                and (now - int(t.get("added_on") or 0)) >= min_age_sec
            ]

            prowlarr_ready = bool(cfg["prowlarr"].get("url") and cfg["prowlarr"].get("api_key"))
            jackett_ready = bool(cfg.get("jackett", {}).get("url") and cfg.get("jackett", {}).get("api_key"))

            for t in stalled_torrents:
                thash = t["hash"]
                tname = t["name"]
                tcat = t.get("category", "")
                did_recheck = False
                did_grab = False

                if auto_recheck and (now - self._last_recheck_ts.get(thash, 0.0)) >= recheck_cooldown:
                    try:
                        await qb_client.torrent_action(cfg["qbittorrent"], "recheck", thash)
                        self._last_recheck_ts[thash] = now
                        did_recheck = True
                        rechecked_count += 1
                    except (HTTPException, httpx.RequestError) as exc:
                        logger.warning("Stalled monitor recheck failed for %s: %s", tname[:60], exc)

                query = clean_release_query(tname)
                tsize = int(t.get("size") or 0)
                candidates: list[dict[str, Any]] = []
                if len(query) >= 2:
                    if prowlarr_ready:
                        try:
                            pr_res = await prowlarr_client.search(cfg["prowlarr"], query, limit=15)
                            for r in pr_res:
                                cand_hash = str(r.get("infoHash") or "").lower()
                                if cand_hash and cand_hash == thash.lower():
                                    continue  # Never treat the stalled torrent itself as a replacement
                                if int(r.get("seeders", 0)) >= min_seeders and is_compatible_replacement(
                                    tname, tsize, r.get("title", ""), int(r.get("size") or 0)
                                ):
                                    c = dict(r)
                                    c["source"] = "prowlarr"
                                    candidates.append(c)
                        except (HTTPException, httpx.RequestError) as exc:
                            logger.warning("Stalled monitor Prowlarr search error: %s", _format_exc(exc))
                    if jackett_ready:
                        try:
                            jk_res = await jackett_client.search(cfg["jackett"], query, limit=15)
                            for r in jk_res:
                                cand_hash = str(r.get("infoHash") or "").lower()
                                if cand_hash and cand_hash == thash.lower():
                                    continue  # Never treat the stalled torrent itself as a replacement
                                if int(r.get("seeders", 0)) >= min_seeders and is_compatible_replacement(
                                    tname, tsize, r.get("title", ""), int(r.get("size") or 0)
                                ):
                                    candidates.append(r)
                        except (HTTPException, httpx.RequestError) as exc:
                            logger.warning("Stalled monitor Jackett search error: %s", _format_exc(exc))

                candidates = deduplicate_search_results(candidates, limit=10)
                best = candidates[0] if candidates else None
                if best:
                    alt_count += 1
                    if auto_grab and thash not in self._auto_grabbed:
                        try:
                            if best["source"] == "prowlarr" and best.get("guid") and best.get("indexerId"):
                                await prowlarr_client.grab(cfg["prowlarr"], best["guid"], int(best["indexerId"]))
                                did_grab = True
                            elif best["source"] == "jackett" and best.get("link"):
                                await qb_client.add_torrent_url(cfg["qbittorrent"], best["link"], category=tcat)
                                did_grab = True
                            if did_grab:
                                self._auto_grabbed.add(thash)
                                grabbed_count += 1
                                # Automatically remove original stalled torrent + partial files after successful grab
                                try:
                                    await qb_client.torrent_action(
                                        cfg["qbittorrent"], "delete", thash, delete_files=True
                                    )
                                    db.record_action(
                                        DB_PATH,
                                        "stalled_monitor",
                                        "replace",
                                        tname[:120],
                                        f"replaced via {best['source']} & deleted stalled files",
                                        "ok",
                                    )
                                except (HTTPException, httpx.RequestError) as del_exc:
                                    logger.warning("Replacement grabbed, but could not delete stalled torrent %s: %s", tname[:60], _format_exc(del_exc))
                        except HTTPException as exc:
                            if exc.status_code == 409:
                                # Already in download client / duplicate conflict — remember so we don't spam every 15 min
                                self._auto_grabbed.add(thash)
                                logger.info("Skipped duplicate auto-grab for %s: %s", tname[:60], exc.detail)
                            else:
                                logger.warning("Stalled monitor auto-grab failed for %s: %s", tname[:60], _format_exc(exc))
                        except httpx.RequestError as exc:
                            logger.warning("Stalled monitor auto-grab failed for %s: %s", tname[:60], _format_exc(exc))

                items_out.append(
                    {
                        "hash": thash,
                        "name": tname,
                        "category": tcat,
                        "progress": t.get("progress", 0.0),
                        "rechecked": did_recheck,
                        "auto_grabbed": did_grab,
                        "alternatives_count": len(candidates),
                        "best_alternative": best,
                    }
                )

            if auto_prioritize:
                try:
                    prio_res = await rebalance_queue_priorities(
                        cfg["qbittorrent"],
                        torrents=None if grabbed_count > 0 else dash["torrents"],
                        source="stalled_monitor",
                    )
                    prioritized_count = int(prio_res.get("reordered", 0))
                    if prio_res.get("queueing_disabled"):
                        logger.warning("Auto-prioritise skipped: Torrent Queueing is disabled in qBittorrent.")
                except (HTTPException, httpx.RequestError) as exc:
                    logger.warning("Stalled monitor queue prioritisation error: %s", exc)

            self.last_summary = {
                "checked": len(stalled_torrents),
                "rechecked": rechecked_count,
                "alternatives_found": alt_count,
                "auto_grabbed": grabbed_count,
                "prioritized": prioritized_count,
                "items": items_out,
                "error": "",
            }
            detail = (
                f"trigger={trigger}; stalled={len(stalled_torrents)}; "
                f"rechecked={rechecked_count}; alts={alt_count}; grabbed={grabbed_count}; prio={prioritized_count}"
            )
            db.record_action(DB_PATH, "stalled_monitor", "check", f"{len(stalled_torrents)} stalled", detail, "ok")
            logger.info("Stalled monitor completed (%s).", detail)
            self.running = False
            return self.get_status()

    def get_status(self) -> dict[str, Any]:
        cfg = load_config().get("stalled_monitor", {})
        return {
            "enabled": bool(cfg.get("enabled", True)),
            "interval_min": int(cfg.get("interval_min", 15)),
            "running": self.running,
            "last_run_at": self.last_run_at,
            "next_run_in_sec": max(0, int(self.next_run_ts - time.time())) if self.next_run_ts else None,
            "summary": self.last_summary,
        }


# ---------------------------------------------------------------------------
# Scheduled Safe Auto-Trim Monitor (.part/.parts & empty subfolders ONLY)
# ---------------------------------------------------------------------------

class SafeAutoTrimMonitor:
    def __init__(self) -> None:
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self.last_run_at: str | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            c = load_config().get("cleaner", {})
            hours = max(1, min(168, int(c.get("auto_trim_hours", 6))))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=hours * 3600)
                break
            except asyncio.TimeoutError:
                pass
            if load_config().get("cleaner", {}).get("auto_trim_enabled"):
                await self.run_once()

    async def run_once(self) -> dict[str, Any]:
        cfg = load_config()
        c = cfg.get("cleaner", {})
        protected = parse_protected_categories(c.get("protected_categories", ""))
        folders: list[tuple[str, Path, bool]] = []
        active_hashes: set[str] = set()
        active_content_paths: list[Path] = []
        try:
            folders, active_hashes, active_content_paths = await qb_client.get_download_folders_and_active(
                cfg["qbittorrent"]
            )
        except (HTTPException, httpx.RequestError) as exc:
            logger.warning("Safe auto-trim skipped: qBittorrent unreachable (%s).", exc)
            return {"deleted": 0, "freed_bytes": 0}

        for extra in _parse_extra_paths(c.get("extra_paths", "")):
            folders.append(("Custom (Incomplete)", extra, True))

        filtered_folders = [f for f in folders if not _is_category_protected(f[0], protected)]
        # Strictly safe: ONLY .part/.parts files and empty subfolders (never non-empty downloads)
        items, _ = scan_orphaned_disk_items(
            filtered_folders,
            active_hashes,
            active_content_paths,
            include_old_downloads=False,
            include_empty_folders=True,
        )
        safe_paths = [i["path"] for i in items if i["kind"] in ("part_file", "empty_folder")]
        self.last_run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        if not safe_paths:
            return {"deleted": 0, "freed_bytes": 0}

        allowed_roots = [p for _, p, _ in filtered_folders]
        deleted, freed, errors = trim_orphaned_disk_items(
            safe_paths, allowed_roots, [], active_hashes, active_content_paths
        )
        detail = f"auto_trim; freed={freed}B" + (f"; skipped={len(errors)}" if errors else "")
        db.record_action(DB_PATH, "qbt_cleaner", "auto_trim", f"{deleted} item(s)", detail, "ok")
        logger.info("Scheduled safe auto-trim removed %d .part/.parts & empty folder(s) (%d bytes).", deleted, freed)
        return {"deleted": deleted, "freed_bytes": freed}


# ---------------------------------------------------------------------------
# Automatic Queue Priority Monitor (independent background loop)
# ---------------------------------------------------------------------------

class AutoPriorityMonitor:
    """Continuously keeps active torrents above inactive ones and higher seeds first."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self.last_run_at: str | None = None
        self.last_reordered: int = 0
        self.last_queued_count: int = 0
        self.queueing_disabled: bool = False
        self.last_error: str = ""
        self._warned_queueing_disabled: bool = False

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def _loop(self) -> None:
        # Run shortly after startup so priorities are applied immediately without waiting for StalledMonitor
        try:
            await asyncio.wait_for(self._stop_event.wait(), timeout=3.0)
            return
        except asyncio.TimeoutError:
            pass

        while not self._stop_event.is_set():
            sm = load_config().get("stalled_monitor", {})
            if sm.get("auto_prioritize", True):
                await self.run_once(source="auto_priority")
            interval_sec = max(10, min(300, int(sm.get("auto_prioritize_interval_sec", 30))))
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval_sec)
                break
            except asyncio.TimeoutError:
                pass

    async def run_once(self, source: str = "auto_priority") -> dict[str, Any]:
        if self._lock.locked():
            return self.get_status()
        async with self._lock:
            cfg = load_config()
            try:
                res = await rebalance_queue_priorities(cfg["qbittorrent"], source=source)
                self.last_run_at = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
                self.last_queued_count = int(res.get("queued_count", 0))
                self.last_reordered = int(res.get("reordered", 0))
                self.queueing_disabled = bool(res.get("queueing_disabled", False))
                self.last_error = ""
                if self.queueing_disabled and not self._warned_queueing_disabled:
                    logger.warning(
                        "Auto-prioritise paused: Torrent Queueing is disabled in qBittorrent "
                        "(enable Options -> BitTorrent -> Torrent Queueing)."
                    )
                    self._warned_queueing_disabled = True
                elif not self.queueing_disabled:
                    self._warned_queueing_disabled = False
            except (HTTPException, httpx.RequestError) as exc:
                self.last_error = exc.detail if isinstance(exc, HTTPException) else f"qBittorrent unreachable ({type(exc).__name__})"
            return self.get_status()

    def get_status(self) -> dict[str, Any]:
        sm = load_config().get("stalled_monitor", {})
        return {
            "enabled": bool(sm.get("auto_prioritize", True)),
            "interval_sec": max(10, min(300, int(sm.get("auto_prioritize_interval_sec", 30)))),
            "last_run_at": self.last_run_at,
            "last_queued_count": self.last_queued_count,
            "last_reordered": self.last_reordered,
            "queueing_disabled": self.queueing_disabled,
            "last_error": self.last_error,
        }


# ---------------------------------------------------------------------------
# FastAPI App & Schemas
# ---------------------------------------------------------------------------

stalled_monitor = StalledMonitor()
safe_auto_trim = SafeAutoTrimMonitor()
auto_priority_monitor = AutoPriorityMonitor()


@asynccontextmanager
async def app_lifespan(_app: FastAPI):
    stalled_monitor.start()
    safe_auto_trim.start()
    auto_priority_monitor.start()
    try:
        yield
    finally:
        await auto_priority_monitor.stop()
        await safe_auto_trim.stop()
        await stalled_monitor.stop()


app = FastAPI(title="Prowlarr_Companion", version=APP_VERSION, lifespan=app_lifespan)
qb_client = QBittorrentClient()
prowlarr_client = ProwlarrClient()
jackett_client = JackettClient()
flaresolverr_client = FlareSolverrClient()

# ---------------------------------------------------------------------------
# Single-instance lifecycle & activity tracking
# ---------------------------------------------------------------------------

INSTANCE_ID = secrets.token_hex(8)
SHUTDOWN_TOKEN = secrets.token_hex(24)
STARTED_AT = time.time()
_uvicorn_server: uvicorn.Server | None = None
_active_requests = 0
_last_client_poll = 0.0
_CLIENT_CONNECTED_EVENT = threading.Event()


@app.middleware("http")
async def track_activity_middleware(request: Request, call_next: Any) -> Any:
    global _active_requests, _last_client_poll
    path = request.url.path
    is_lifecycle = path.startswith("/api/lifecycle/")
    is_probe = request.headers.get("x-internal-probe") == "1"
    ua = (request.headers.get("user-agent") or "").lower()
    is_browser_poll = (not is_probe) and ("python-httpx" not in ua) and ("python-urllib" not in ua)
    if is_browser_poll and path in ("/", "/api/dashboard", "/api/health", "/api/config", "/api/db/overview"):
        _last_client_poll = time.time()
        _CLIENT_CONNECTED_EVENT.set()
    if not is_lifecycle:
        _active_requests += 1
    try:
        response = await call_next(request)
        if path == "/" or path.startswith("/static/") or path.startswith("/api/"):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            response.headers["Expires"] = "0"
            response.headers["X-Content-Type-Options"] = "nosniff"
            response.headers["Referrer-Policy"] = "no-referrer"
            response.headers["X-Frame-Options"] = "DENY"
        return response
    finally:
        if not is_lifecycle:
            _active_requests = max(0, _active_requests - 1)


def _has_active_browser_tab() -> bool:
    return (time.time() - _last_client_poll) <= TAB_ACTIVE_WINDOW_SEC


def _write_instance_file(host: str, port: int) -> None:
    INSTANCE_FILE.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "pid": os.getpid(),
        "instance_id": INSTANCE_ID,
        "host": host,
        "port": port,
        "token": SHUTDOWN_TOKEN,
        "started_at": STARTED_AT,
    }
    tmp = INSTANCE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8")
    tmp.replace(INSTANCE_FILE)


def _cleanup_instance_file() -> None:
    try:
        if INSTANCE_FILE.exists():
            data = json.loads(INSTANCE_FILE.read_text(encoding="utf-8"))
            if data.get("instance_id") == INSTANCE_ID:
                INSTANCE_FILE.unlink(missing_ok=True)
    except (OSError, json.JSONDecodeError):
        pass


def _handle_existing_instance(host: str, port: int) -> bool:
    """If an existing instance is running on host:port, wait for in-flight
    activity, request graceful shutdown, and return whether a browser tab was active."""
    base_url = f"http://{host}:{port}"
    try:
        with httpx.Client(timeout=1.5) as client:
            resp = client.get(f"{base_url}/api/lifecycle/status")
            if resp.status_code != 200:
                return False
            info = resp.json()
    except httpx.RequestError:
        return False

    old_pid = info.get("pid")
    had_active_tab = bool(info.get("has_active_tab"))
    in_flight = int(info.get("active_requests", 0) or 0)
    logger.info(
        "Detected running Prowlarr_Companion instance (pid=%s, active_requests=%d, active_tab=%s).",
        old_pid,
        in_flight,
        had_active_tab,
    )

    # Wait briefly for any in-flight activity to finish before closing old session
    deadline = time.time() + 6.0
    while in_flight > 0 and time.time() < deadline:
        time.sleep(0.4)
        try:
            with httpx.Client(timeout=1.0) as client:
                r = client.get(f"{base_url}/api/lifecycle/status")
                if r.status_code != 200:
                    break
                cur = r.json()
                in_flight = int(cur.get("active_requests", 0) or 0)
                had_active_tab = had_active_tab or bool(cur.get("has_active_tab"))
        except httpx.RequestError:
            break

    # Request graceful shutdown using local instance token
    token = ""
    if INSTANCE_FILE.exists():
        try:
            saved = json.loads(INSTANCE_FILE.read_text(encoding="utf-8"))
            if saved.get("port") == port:
                token = str(saved.get("token", ""))
        except (OSError, json.JSONDecodeError):
            pass

    if token:
        try:
            with httpx.Client(timeout=2.0) as client:
                client.post(
                    f"{base_url}/api/lifecycle/shutdown",
                    headers={"X-Shutdown-Token": token},
                )
        except httpx.RequestError:
            pass

    # Wait for old instance to release port
    stop_deadline = time.time() + 6.0
    while time.time() < stop_deadline:
        try:
            with httpx.Client(timeout=0.5) as client:
                client.get(f"{base_url}/api/health")
            time.sleep(0.3)
        except httpx.RequestError:
            logger.info("Previous instance stopped cleanly.")
            return had_active_tab

    # Fallback: terminate matched PID if graceful shutdown timed out
    if isinstance(old_pid, int) and old_pid > 0 and old_pid != os.getpid():
        try:
            os.kill(old_pid, signal.SIGTERM)
            time.sleep(0.8)
            logger.info("Sent SIGTERM to previous instance (pid=%d).", old_pid)
        except OSError:
            pass
    return had_active_tab


def _focus_existing_browser_window(title_keywords: tuple[str, ...] = ("Prowlarr Companion", "Prowlarr_Companion")) -> bool:
    """Attempts to bring an existing browser window matching title_keywords to the foreground on Windows."""
    if os.name != "nt":
        return False
    found_hwnds: list[int] = []
    try:
        wintypes = ctypes.wintypes
        user32 = ctypes.windll.user32
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        needles = [k.lower() for k in title_keywords]

        def _enum_cb(hwnd: Any, _lparam: Any) -> bool:
            if user32.IsWindowVisible(hwnd):
                length = user32.GetWindowTextLengthW(hwnd)
                if length > 0:
                    buf = ctypes.create_unicode_buffer(length + 1)
                    user32.GetWindowTextW(hwnd, buf, length + 1)
                    low = buf.value.lower()
                    if any(n in low for n in needles) and "log console" not in low:
                        found_hwnds.append(hwnd)
                        return False
            return True

        user32.EnumWindows(WNDENUMPROC(_enum_cb), 0)
        if found_hwnds:
            hwnd = found_hwnds[0]
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            user32.SetForegroundWindow(hwnd)
            return True
    except Exception:
        return False
    return False


def _open_dashboard_browser(url: str) -> None:
    try:
        if _focus_existing_browser_window():
            logger.info("Focused existing browser window for Prowlarr Companion.")
            return
        webbrowser.open(url, new=2)
    except Exception as exc:
        logger.warning("Could not open browser automatically: %s", exc)


def _open_browser_when_ready(url: str, had_active_tab: bool = False, wait_seconds: float = 3.8) -> None:
    def _worker() -> None:
        deadline = time.time() + 10.0
        ready = False
        while time.time() < deadline:
            try:
                with httpx.Client(timeout=0.5) as client:
                    if client.get(f"{url}/api/health", headers={"X-Internal-Probe": "1"}).status_code == 200:
                        ready = True
                        break
            except httpx.RequestError:
                time.sleep(0.2)
        if not ready:
            return
        _focus_existing_browser_window()
        if had_active_tab or _CLIENT_CONNECTED_EVENT.wait(timeout=wait_seconds):
            logger.info("Reused and refreshed existing browser tab for Prowlarr Companion (skipped opening duplicate tab).")
            _focus_existing_browser_window()
            return
        webbrowser.open(url, new=2)

    threading.Thread(target=_worker, name="pc_browser_handoff", daemon=True).start()


# ---------------------------------------------------------------------------
# Windows Notification Area (System Tray) & Log Console Controller
# ---------------------------------------------------------------------------

_TRAY_GLYPH_P = [
    "1111100",
    "1100110",
    "1100011",
    "1100110",
    "1111100",
    "1100000",
    "1100000",
    "1100000",
    "1100000",
]


def _create_brand_hicon(bg_rgb: tuple[int, int, int], fg_rgb: tuple[int, int, int]) -> Any:
    """Creates a 32x32 32-bit ARGB Win32 HICON with a rounded Prowlarr orange badge and bold P."""
    if os.name != "nt":
        return None
    try:
        wintypes = ctypes.wintypes
        user32 = ctypes.windll.user32
        gdi32 = ctypes.windll.gdi32

        class BITMAPINFOHEADER(ctypes.Structure):
            _fields_ = [
                ("biSize", wintypes.DWORD),
                ("biWidth", wintypes.LONG),
                ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD),
                ("biBitCount", wintypes.WORD),
                ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD),
                ("biXPelsPerMeter", wintypes.LONG),
                ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD),
                ("biClrImportant", wintypes.DWORD),
            ]

        class ICONINFO(ctypes.Structure):
            _fields_ = [
                ("fIcon", wintypes.BOOL),
                ("xHotspot", wintypes.DWORD),
                ("yHotspot", wintypes.DWORD),
                ("hbmMask", wintypes.HBITMAP),
                ("hbmColor", wintypes.HBITMAP),
            ]

        gdi32.CreateDIBSection.argtypes = [
            wintypes.HDC, ctypes.c_void_p, wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD,
        ]
        gdi32.CreateDIBSection.restype = wintypes.HBITMAP
        gdi32.CreateBitmap.argtypes = [ctypes.c_int, ctypes.c_int, wintypes.UINT, wintypes.UINT, ctypes.c_void_p]
        gdi32.CreateBitmap.restype = wintypes.HBITMAP
        gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        gdi32.DeleteObject.restype = wintypes.BOOL
        user32.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
        user32.CreateIconIndirect.restype = wintypes.HICON

        size = 32
        bmi = BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.biWidth = size
        bmi.biHeight = -size
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0

        bits_ptr = ctypes.c_void_p()
        hbm_color = gdi32.CreateDIBSection(None, ctypes.byref(bmi), 0, ctypes.byref(bits_ptr), None, 0)
        if not hbm_color or not bits_ptr.value:
            return None

        br, bg, bb = bg_rgb
        fr, fg, fb = fg_rgb
        buf = bytearray(size * size * 4)
        radius = 6
        for y in range(size):
            for x in range(size):
                dx = max(radius - x, x - (size - 1 - radius), 0)
                dy = max(radius - y, y - (size - 1 - radius), 0)
                if dx * dx + dy * dy <= radius * radius:
                    idx = (y * size + x) * 4
                    buf[idx] = bb
                    buf[idx + 1] = bg
                    buf[idx + 2] = br
                    buf[idx + 3] = 255

        ox, oy = 9, 7
        for gy, row in enumerate(_TRAY_GLYPH_P):
            for gx, ch in enumerate(row):
                if ch == "1":
                    for sy in range(2):
                        for sx in range(2):
                            px, py = ox + gx * 2 + sx, oy + gy * 2 + sy
                            if 0 <= px < size and 0 <= py < size:
                                idx = (py * size + px) * 4
                                buf[idx] = fb
                                buf[idx + 1] = fg
                                buf[idx + 2] = fr
                                buf[idx + 3] = 255

        ctypes.memmove(bits_ptr.value, (ctypes.c_ubyte * len(buf)).from_buffer(buf), len(buf))
        mask_buf = (ctypes.c_ubyte * (size * 4))()
        hbm_mask = gdi32.CreateBitmap(size, size, 1, 1, ctypes.byref(mask_buf))

        ii = ICONINFO(True, 0, 0, hbm_mask, hbm_color)
        hicon = user32.CreateIconIndirect(ctypes.byref(ii))
        gdi32.DeleteObject(hbm_color)
        if hbm_mask:
            gdi32.DeleteObject(hbm_mask)
        return hicon or None
    except Exception:
        return None


class _WindowsTrayController:
    """Pure Win32 Notification Area (System Tray) icon and console log window controller."""

    def __init__(self, app_name: str, tooltip: str, bg_rgb: tuple[int, int, int], on_open_dashboard: Any, on_exit: Any) -> None:
        self.app_name = app_name
        self.console_title = f"{app_name} — Log Console"
        self.tooltip = str(tooltip)[:127]
        self.bg_rgb = bg_rgb
        self.on_open_dashboard = on_open_dashboard
        self.on_exit = on_exit
        self._hwnd = None
        self._hicon = None
        self._nid = None
        self._tray_added = False
        self._console_hwnd = None
        self._console_hidden = False
        self._wndproc_ref = None
        self._thread: threading.Thread | None = None
        self._stopped = threading.Event()

    def _resolve_console_hwnd(self) -> Any:
        if os.name != "nt":
            return None
        try:
            wintypes = ctypes.wintypes
            kernel32 = ctypes.windll.kernel32
            user32 = ctypes.windll.user32
            kernel32.GetConsoleWindow.restype = wintypes.HWND
            user32.IsWindowVisible.argtypes = [wintypes.HWND]
            user32.IsWindowVisible.restype = wintypes.BOOL
            user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
            user32.GetClassNameW.restype = ctypes.c_int

            chwnd = kernel32.GetConsoleWindow()
            if chwnd and user32.IsWindowVisible(chwnd):
                return chwnd

            found: list[Any] = []
            needle = self.console_title.lower()
            WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def _cb(hwnd: Any, _lp: Any) -> bool:
                if user32.IsWindowVisible(hwnd):
                    cls_buf = ctypes.create_unicode_buffer(128)
                    user32.GetClassNameW(hwnd, cls_buf, 128)
                    if cls_buf.value in ("ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"):
                        tlen = user32.GetWindowTextLengthW(hwnd)
                        if tlen > 0:
                            tbuf = ctypes.create_unicode_buffer(tlen + 1)
                            user32.GetWindowTextW(hwnd, tbuf, tlen + 1)
                            if needle in tbuf.value.lower():
                                found.append(hwnd)
                                return False
                return True

            user32.EnumWindows(WNDENUMPROC(_cb), 0)
            if found:
                return found[0]
            return chwnd or None
        except Exception:
            return None

    def hide_console(self) -> None:
        if not self._tray_added:
            return
        chwnd = self._console_hwnd or self._resolve_console_hwnd()
        if chwnd:
            self._console_hwnd = chwnd
            try:
                user32 = ctypes.windll.user32
                user32.ShowWindow(chwnd, 6)
                time.sleep(0.06)
                user32.ShowWindow(chwnd, 0)
                self._console_hidden = True
            except Exception:
                pass

    def show_console(self) -> None:
        chwnd = self._console_hwnd or self._resolve_console_hwnd()
        if chwnd:
            self._console_hwnd = chwnd
            try:
                user32 = ctypes.windll.user32
                user32.ShowWindow(chwnd, 9)
                user32.SetForegroundWindow(chwnd)
                self._console_hidden = False
            except Exception:
                pass

    def start(self) -> None:
        if os.name != "nt" or "--no-tray" in sys.argv:
            return
        try:
            ctypes.windll.kernel32.SetConsoleTitleW(self.console_title)
        except Exception:
            pass
        self._console_hwnd = self._resolve_console_hwnd()
        self._thread = threading.Thread(target=self._run_loop, name="pc_tray_loop", daemon=True)
        self._thread.start()
        atexit.register(self.stop)

    def stop(self) -> None:
        if self._stopped.is_set():
            return
        self._stopped.set()
        if os.name != "nt":
            return
        try:
            if self._tray_added and self._nid is not None:
                ctypes.windll.shell32.Shell_NotifyIconW(2, ctypes.byref(self._nid))
                self._tray_added = False
            if self._hwnd:
                ctypes.windll.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)
        except Exception:
            pass

    def _run_loop(self) -> None:
        try:
            wintypes = ctypes.wintypes
            user32 = ctypes.windll.user32
            shell32 = ctypes.windll.shell32
            kernel32 = ctypes.windll.kernel32

            WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            class WNDCLASSEXW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("style", wintypes.UINT),
                    ("lpfnWndProc", WNDPROC),
                    ("cbClsExtra", ctypes.c_int),
                    ("cbWndExtra", ctypes.c_int),
                    ("hInstance", wintypes.HINSTANCE),
                    ("hIcon", wintypes.HICON),
                    ("hCursor", wintypes.HANDLE),
                    ("hbrBackground", wintypes.HBRUSH),
                    ("lpszMenuName", wintypes.LPCWSTR),
                    ("lpszClassName", wintypes.LPCWSTR),
                    ("hIconSm", wintypes.HICON),
                ]

            class GUID(ctypes.Structure):
                _fields_ = [
                    ("Data1", wintypes.DWORD),
                    ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD),
                    ("Data4", ctypes.c_ubyte * 8),
                ]

            class NOTIFYICONDATAW(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.DWORD),
                    ("hWnd", wintypes.HWND),
                    ("uID", wintypes.UINT),
                    ("uFlags", wintypes.UINT),
                    ("uCallbackMessage", wintypes.UINT),
                    ("hIcon", wintypes.HICON),
                    ("szTip", wintypes.WCHAR * 128),
                    ("dwState", wintypes.DWORD),
                    ("dwStateMask", wintypes.DWORD),
                    ("szInfo", wintypes.WCHAR * 256),
                    ("uTimeoutOrVersion", wintypes.UINT),
                    ("szInfoTitle", wintypes.WCHAR * 64),
                    ("dwInfoFlags", wintypes.DWORD),
                    ("guidItem", GUID),
                    ("hBalloonIcon", wintypes.HICON),
                ]

            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
            user32.RegisterClassExW.restype = wintypes.ATOM
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p,
            ]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.SetTimer.argtypes = [wintypes.HWND, ctypes.c_size_t, wintypes.UINT, ctypes.c_void_p]
            user32.SetTimer.restype = ctypes.c_size_t
            user32.KillTimer.argtypes = [wintypes.HWND, ctypes.c_size_t]
            user32.KillTimer.restype = wintypes.BOOL
            user32.CreatePopupMenu.restype = wintypes.HMENU
            user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
            user32.AppendMenuW.restype = wintypes.BOOL
            user32.SetMenuDefaultItem.argtypes = [wintypes.HMENU, wintypes.UINT, wintypes.UINT]
            user32.SetMenuDefaultItem.restype = wintypes.BOOL
            user32.TrackPopupMenu.argtypes = [
                wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                ctypes.c_int, wintypes.HWND, ctypes.c_void_p,
            ]
            user32.TrackPopupMenu.restype = wintypes.BOOL
            user32.DestroyMenu.argtypes = [wintypes.HMENU]
            user32.DestroyMenu.restype = wintypes.BOOL
            user32.DestroyWindow.argtypes = [wintypes.HWND]
            user32.DestroyWindow.restype = wintypes.BOOL
            user32.DestroyIcon.argtypes = [wintypes.HICON]
            user32.DestroyIcon.restype = wintypes.BOOL
            user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
            user32.LoadIconW.restype = wintypes.HICON
            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.GetCursorPos.restype = wintypes.BOOL
            user32.SetForegroundWindow.argtypes = [wintypes.HWND]
            user32.SetForegroundWindow.restype = wintypes.BOOL
            user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            user32.ShowWindow.restype = wintypes.BOOL
            user32.IsIconic.argtypes = [wintypes.HWND]
            user32.IsIconic.restype = wintypes.BOOL
            user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostMessageW.restype = wintypes.BOOL
            user32.PostQuitMessage.argtypes = [ctypes.c_int]
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL

            WM_TRAY = 0x8000 + 20
            WM_TIMER = 0x0113
            WM_CLOSE = 0x0010
            WM_DESTROY = 0x0002
            WM_LBUTTONUP = 0x0202
            WM_LBUTTONDBLCLK = 0x0203
            WM_RBUTTONUP = 0x0205
            ID_OPEN = 1001
            ID_TOGGLE = 1002
            ID_EXIT = 1003

            def _show_menu(hwnd: Any) -> None:
                menu = user32.CreatePopupMenu()
                if not menu:
                    return
                try:
                    user32.AppendMenuW(menu, 0x0000, ID_OPEN, "Open Dashboard")
                    user32.SetMenuDefaultItem(menu, ID_OPEN, 0)
                    toggle_lbl = "Show Log Window" if self._console_hidden else "Hide Log Window"
                    user32.AppendMenuW(menu, 0x0000, ID_TOGGLE, toggle_lbl)
                    user32.AppendMenuW(menu, 0x0800, 0, None)
                    user32.AppendMenuW(menu, 0x0000, ID_EXIT, f"Exit {self.app_name}")
                    pt = wintypes.POINT()
                    user32.GetCursorPos(ctypes.byref(pt))
                    user32.SetForegroundWindow(hwnd)
                    cmd = user32.TrackPopupMenu(menu, 0x0100 | 0x0080 | 0x0002, pt.x, pt.y, 0, hwnd, None)
                    user32.PostMessageW(hwnd, 0, 0, 0)
                    if cmd == ID_OPEN:
                        threading.Thread(target=self.on_open_dashboard, daemon=True).start()
                    elif cmd == ID_TOGGLE:
                        if self._console_hidden:
                            self.show_console()
                        else:
                            self.hide_console()
                    elif cmd == ID_EXIT:
                        self.stop()
                        threading.Thread(target=self.on_exit, daemon=True).start()
                finally:
                    user32.DestroyMenu(menu)

            def _wndproc(hwnd: Any, msg: int, wparam: int, lparam: int) -> int:
                if msg == WM_TRAY:
                    ev = int(lparam) & 0xFFFF
                    if ev == WM_LBUTTONDBLCLK:
                        threading.Thread(target=self.on_open_dashboard, daemon=True).start()
                    elif ev in (WM_RBUTTONUP, WM_LBUTTONUP):
                        _show_menu(hwnd)
                    return 0
                if msg == WM_TIMER:
                    if not self._console_hidden and self._console_hwnd:
                        try:
                            if user32.IsIconic(self._console_hwnd):
                                user32.ShowWindow(self._console_hwnd, 0)
                                self._console_hidden = True
                        except Exception:
                            pass
                    return 0
                if msg == WM_CLOSE:
                    user32.DestroyWindow(hwnd)
                    return 0
                if msg == WM_DESTROY:
                    user32.KillTimer(hwnd, 1)
                    if self._tray_added and self._nid is not None:
                        shell32.Shell_NotifyIconW(2, ctypes.byref(self._nid))
                        self._tray_added = False
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc_ref = WNDPROC(_wndproc)
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = f"ArrCompanionTray_{os.getpid()}_{int(time.time() * 1000)}"
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                return

            hwnd = user32.CreateWindowExW(0, cls_name, self.app_name, 0, 0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return
            self._hwnd = hwnd

            hicon = _create_brand_hicon(self.bg_rgb, (0x18, 0x18, 0x18))
            custom_icon = bool(hicon)
            if not hicon:
                hicon = user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR))
            self._hicon = hicon

            nid = NOTIFYICONDATAW()
            nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            nid.hWnd = hwnd
            nid.uID = 1
            nid.uFlags = 0x01 | 0x02 | 0x04
            nid.uCallbackMessage = WM_TRAY
            nid.hIcon = hicon
            nid.szTip = self.tooltip
            self._nid = nid

            if shell32.Shell_NotifyIconW(0, ctypes.byref(nid)):
                self._tray_added = True
                self.hide_console()
                user32.SetTimer(hwnd, 1, 350, None)
                msg = wintypes.MSG()
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                    user32.TranslateMessage(ctypes.byref(msg))
                    user32.DispatchMessageW(ctypes.byref(msg))
            if custom_icon and hicon:
                user32.DestroyIcon(hicon)
        except Exception as exc:
            logger.warning("Notification area tray unavailable (%s); keeping console window visible.", exc)


class ConfigUpdate(BaseModel):
    qb_url: str = Field(default="")
    qb_username: str = Field(default="")
    qb_password: str | None = Field(default=None)
    qb_verify_ssl: bool = Field(default=True)
    prowlarr_url: str = Field(default="")
    prowlarr_api_key: str | None = Field(default=None)
    prowlarr_verify_ssl: bool = Field(default=True)
    jackett_url: str = Field(default="")
    jackett_api_key: str | None = Field(default=None)
    jackett_verify_ssl: bool = Field(default=True)
    flaresolverr_url: str = Field(default="")
    flaresolverr_verify_ssl: bool = Field(default=True)
    refresh_interval_sec: int = Field(default=3, ge=2, le=60)
    allow_lan_access: bool = Field(default=False)
    cleaner_protected_categories: str | None = Field(default=None)
    cleaner_auto_trim_enabled: bool | None = Field(default=None)
    cleaner_auto_trim_hours: int | None = Field(default=None, ge=1, le=168)
    stalled_enabled: bool = Field(default=True)
    stalled_interval_min: int = Field(default=15, ge=1, le=1440)
    stalled_min_age_min: int = Field(default=15, ge=0, le=10080)
    stalled_auto_recheck: bool = Field(default=True)
    stalled_auto_grab: bool = Field(default=False)
    stalled_auto_prioritize: bool = Field(default=True)
    stalled_auto_prioritize_interval_sec: int = Field(default=30, ge=10, le=300)
    stalled_min_seeders: int = Field(default=3, ge=1, le=1000)


class TorrentActionRequest(BaseModel):
    action: str = Field(..., pattern="^(pause|resume|recheck|delete|top_prio|bottom_prio|increase_prio|decrease_prio)$")
    hashes: list[str]
    delete_files: bool = False


class ProwlarrGrabRequest(BaseModel):
    guid: str = Field(..., min_length=1)
    indexerId: int = Field(..., ge=1)
    title: str = Field(default="")


class JackettGrabRequest(BaseModel):
    link: str = Field(..., min_length=1)
    title: str = Field(default="")
    category: str = Field(default="")


class StalledReplaceRequest(BaseModel):
    stalled_hash: str = Field(..., min_length=32)
    stalled_name: str = Field(default="")
    category: str = Field(default="")
    source: str = Field(..., pattern="^(prowlarr|jackett)$")
    guid: str = Field(default="")
    indexerId: int | None = Field(default=None)
    link: str = Field(default="")
    title: str = Field(default="")


class QbTestRequest(BaseModel):
    url: str = Field(default="")
    username: str = Field(default="")
    password: str | None = Field(default=None)
    verify_ssl: bool = Field(default=True)


class ProwlarrTestRequest(BaseModel):
    url: str = Field(default="")
    api_key: str | None = Field(default=None)
    verify_ssl: bool = Field(default=True)


class JackettTestRequest(BaseModel):
    url: str = Field(default="")
    api_key: str | None = Field(default=None)
    verify_ssl: bool = Field(default=True)


class FlareSolverrTestRequest(BaseModel):
    url: str = Field(default="")
    verify_ssl: bool = Field(default=True)


class CleanerPreviewRequest(BaseModel):
    mode: str = Field(default=CLEANER_MODE_WITHIN, pattern="^(within_last|older_than)$")
    days: float = Field(default=7.0, ge=0.0, le=3650.0)
    delete_files: bool = Field(default=True)
    protected_categories: str | None = Field(default=None)


class CleanerDeleteRequest(BaseModel):
    hashes: list[str]
    delete_files: bool = Field(default=True)


class PartScanRequest(BaseModel):
    extra_paths: str = Field(default="")
    include_old_downloads: bool = Field(default=True)
    include_empty_folders: bool = Field(default=True)
    old_days: float = Field(default=7.0, ge=0.0, le=3650.0)


class PartTrimRequest(BaseModel):
    paths: list[str]
    extra_paths: str = Field(default="")


def _get_ui_build_stamp() -> str:
    """Return a live mtime fingerprint across static UI files so open tabs auto-reload when static files change."""
    latest = 0
    for name in ("index.html", "styles.css", "app.js"):
        try:
            st = (STATIC_DIR / name).stat()
            if st.st_mtime_ns > latest:
                latest = st.st_mtime_ns
        except OSError:
            pass
    return f"{APP_VERSION}-{latest}"


@app.get("/api/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "version": APP_VERSION,
        "instance_id": INSTANCE_ID,
        "ui_build": _get_ui_build_stamp(),
        "timestamp": int(time.time()),
        "database": db.get_db_stats(DB_PATH),
    }


@app.get("/api/lifecycle/status")
async def lifecycle_status() -> dict[str, Any]:
    return {
        "pid": os.getpid(),
        "instance_id": INSTANCE_ID,
        "version": APP_VERSION,
        "uptime_sec": round(time.time() - STARTED_AT, 1),
        "active_requests": _active_requests,
        "has_active_tab": _has_active_browser_tab(),
    }


@app.post("/api/lifecycle/shutdown")
async def lifecycle_shutdown(
    request: Request,
    x_shutdown_token: str = Header(default=""),
) -> dict[str, Any]:
    client_host = request.client.host if request.client else ""
    if client_host not in ("127.0.0.1", "::1", "localhost"):
        raise HTTPException(status_code=403, detail="Shutdown is restricted to localhost.")
    if not x_shutdown_token or not secrets.compare_digest(x_shutdown_token, SHUTDOWN_TOKEN):
        raise HTTPException(status_code=403, detail="Invalid shutdown token.")

    logger.info("Graceful shutdown requested by new Prowlarr_Companion launch.")

    async def _delayed_exit() -> None:
        deadline = time.time() + 4.0
        while _active_requests > 0 and time.time() < deadline:
            await asyncio.sleep(0.2)
        if _uvicorn_server is not None:
            _uvicorn_server.should_exit = True

    asyncio.create_task(_delayed_exit())
    return {"shutting_down": True, "pid": os.getpid()}


@app.get("/api/config")
async def get_config() -> dict[str, Any]:
    return redact_config_for_ui(load_config())


@app.post("/api/config")
async def update_config(payload: ConfigUpdate) -> dict[str, Any]:
    current = load_config()
    try:
        current["qbittorrent"]["url"] = _validate_http_url(payload.qb_url, "qBittorrent")
        current["prowlarr"]["url"] = _validate_http_url(payload.prowlarr_url, "Prowlarr")
        current.setdefault("jackett", {})["url"] = _validate_http_url(payload.jackett_url, "Jackett")
        current.setdefault("flaresolverr", {})["url"] = _validate_http_url(payload.flaresolverr_url, "FlareSolverr")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    current["qbittorrent"]["username"] = payload.qb_username.strip()
    if payload.qb_password is not None and payload.qb_password != "":
        current["qbittorrent"]["password"] = payload.qb_password
    current["qbittorrent"]["verify_ssl"] = payload.qb_verify_ssl

    if payload.prowlarr_api_key is not None and payload.prowlarr_api_key != "":
        current["prowlarr"]["api_key"] = payload.prowlarr_api_key.strip()
    current["prowlarr"]["verify_ssl"] = payload.prowlarr_verify_ssl

    if payload.jackett_api_key is not None and payload.jackett_api_key != "":
        current["jackett"]["api_key"] = payload.jackett_api_key.strip()
    current["jackett"]["verify_ssl"] = payload.jackett_verify_ssl

    current["flaresolverr"]["verify_ssl"] = payload.flaresolverr_verify_ssl
    current["refresh_interval_sec"] = payload.refresh_interval_sec
    current["allow_lan_access"] = payload.allow_lan_access
    if payload.cleaner_protected_categories is not None:
        current.setdefault("cleaner", {})["protected_categories"] = payload.cleaner_protected_categories.strip()
    if payload.cleaner_auto_trim_enabled is not None:
        current.setdefault("cleaner", {})["auto_trim_enabled"] = payload.cleaner_auto_trim_enabled
    if payload.cleaner_auto_trim_hours is not None:
        current.setdefault("cleaner", {})["auto_trim_hours"] = payload.cleaner_auto_trim_hours
    current["stalled_monitor"] = {
        "enabled": payload.stalled_enabled,
        "interval_min": payload.stalled_interval_min,
        "min_age_min": payload.stalled_min_age_min,
        "auto_recheck": payload.stalled_auto_recheck,
        "auto_grab": payload.stalled_auto_grab,
        "auto_prioritize": payload.stalled_auto_prioritize,
        "auto_prioritize_interval_sec": payload.stalled_auto_prioritize_interval_sec,
        "min_seeders": payload.stalled_min_seeders,
    }

    save_config(current)
    qb_client._sid = None  # Force fresh session on next request
    db.record_action(DB_PATH, "system", "config_update", "settings", "API settings updated in SQLite", "ok")
    logger.info("Configuration updated in SQLite database.")
    return {"saved": True, "config": redact_config_for_ui(current)}


@app.post("/api/test/qbittorrent")
async def test_qbittorrent(payload: QbTestRequest) -> dict[str, Any]:
    saved = load_config()["qbittorrent"]
    try:
        url = _validate_http_url(payload.url or saved.get("url", ""), "qBittorrent")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not url:
        raise HTTPException(status_code=400, detail="qBittorrent URL is required.")

    test_cfg = {
        "url": url,
        "username": payload.username.strip() if payload.username != "" else saved.get("username", ""),
        "password": payload.password if (payload.password is not None and payload.password != "") else saved.get("password", ""),
        "verify_ssl": payload.verify_ssl,
    }
    tester = QBittorrentClient()
    try:
        resp = await tester._request("GET", "/api/v2/app/version", test_cfg)
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"qBittorrent returned HTTP {resp.status_code}.")
        return {"ok": True, "version": resp.text.strip()}
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Cannot reach qBittorrent ({type(exc).__name__}).") from exc


@app.post("/api/test/prowlarr")
async def test_prowlarr(payload: ProwlarrTestRequest) -> dict[str, Any]:
    saved = load_config()["prowlarr"]
    try:
        url = _validate_http_url(payload.url or saved.get("url", ""), "Prowlarr")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    api_key = (payload.api_key or "").strip() or saved.get("api_key", "")
    if not url or not api_key:
        raise HTTPException(status_code=400, detail="Prowlarr URL and API key are required.")

    test_cfg = {"url": url, "api_key": api_key, "verify_ssl": payload.verify_ssl}
    try:
        resp = await prowlarr_client._request("GET", "/api/v1/system/status", test_cfg, timeout=8.0)
        if resp.status_code != 200:
            raise HTTPException(status_code=502, detail=f"Prowlarr returned HTTP {resp.status_code}.")
        data = resp.json()
        return {"ok": True, "version": data.get("version", "unknown")}
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Cannot reach Prowlarr ({type(exc).__name__}).") from exc


@app.post("/api/test/jackett")
async def test_jackett(payload: JackettTestRequest) -> dict[str, Any]:
    saved = load_config().get("jackett", {})
    try:
        url = _validate_http_url(payload.url or saved.get("url", ""), "Jackett")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    api_key = (payload.api_key or "").strip() or saved.get("api_key", "")
    if not url or not api_key:
        raise HTTPException(status_code=400, detail="Jackett URL and API key are required.")

    try:
        res = await jackett_client.get_status_summary(
            {"url": url, "api_key": api_key, "verify_ssl": payload.verify_ssl}
        )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Cannot reach Jackett ({type(exc).__name__}).") from exc
    if not res.get("connected"):
        raise HTTPException(status_code=502, detail=res.get("error", "Jackett test failed."))
    return {"ok": True, "indexers_configured": res.get("indexers_configured", 0)}


@app.post("/api/test/flaresolverr")
async def test_flaresolverr(payload: FlareSolverrTestRequest) -> dict[str, Any]:
    saved = load_config().get("flaresolverr", {})
    try:
        url = _validate_http_url(payload.url or saved.get("url", ""), "FlareSolverr")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not url:
        raise HTTPException(status_code=400, detail="FlareSolverr address is required.")

    try:
        res = await flaresolverr_client.get_status_summary({"url": url, "verify_ssl": payload.verify_ssl})
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Cannot reach FlareSolverr ({type(exc).__name__}).") from exc
    if not res.get("connected"):
        raise HTTPException(status_code=502, detail=res.get("error", "FlareSolverr test failed."))
    return {"ok": True, "version": res.get("version", "ready")}


@app.get("/api/dashboard")
async def get_dashboard() -> dict[str, Any]:
    cfg = load_config()
    qb_result: dict[str, Any]
    try:
        qb_result = await qb_client.get_dashboard_data(cfg["qbittorrent"])
    except (HTTPException, httpx.RequestError) as exc:
        err_msg = exc.detail if isinstance(exc, HTTPException) else f"Cannot reach qBittorrent ({type(exc).__name__})."
        if isinstance(exc, httpx.RequestError):
            logger.warning("qBittorrent connection error: %s", exc)
        cached = db.get_cached_torrents(DB_PATH)
        counts, categories = _summarise_torrents(cached)
        qb_result = {
            "connected": False,
            "cached": bool(cached),
            "error": err_msg,
            "torrents": cached,
            "counts": counts,
            "categories": categories,
            "transfer": {},
        }

    try:
        prowlarr_result = await prowlarr_client.get_status_summary(cfg["prowlarr"])
    except (HTTPException, httpx.RequestError) as exc:
        logger.warning("Prowlarr connection error: %s", exc)
        prowlarr_result = {"configured": True, "connected": False, "error": "Cannot reach Prowlarr."}

    try:
        jackett_result = await jackett_client.get_status_summary(cfg.get("jackett", {}))
    except (HTTPException, httpx.RequestError) as exc:
        logger.warning("Jackett connection error: %s", exc)
        jackett_result = {"configured": True, "connected": False, "error": "Cannot reach Jackett."}

    try:
        flaresolverr_result = await flaresolverr_client.get_status_summary(cfg.get("flaresolverr", {}))
    except (HTTPException, httpx.RequestError) as exc:
        logger.warning("FlareSolverr connection error: %s", exc)
        flaresolverr_result = {"configured": True, "connected": False, "error": "Cannot reach FlareSolverr."}

    return {
        "version": APP_VERSION,
        "instance_id": INSTANCE_ID,
        "ui_build": _get_ui_build_stamp(),
        "refresh_interval_sec": cfg.get("refresh_interval_sec", 3),
        "qbittorrent": qb_result,
        "prowlarr": prowlarr_result,
        "jackett": jackett_result,
        "flaresolverr": flaresolverr_result,
        "stalled_monitor": stalled_monitor.get_status(),
        "auto_priority": auto_priority_monitor.get_status(),
        "database": db.get_db_stats(DB_PATH),
    }


@app.get("/api/db/overview")
async def get_db_overview(limit: int = Query(default=30, ge=1, le=100)) -> dict[str, Any]:
    return {
        "stats": db.get_db_stats(DB_PATH),
        "indexers": db.get_cached_indexers(DB_PATH),
        "history": db.get_recent_actions(DB_PATH, limit=limit),
    }


@app.post("/api/torrents/action")
async def run_torrent_action(req: TorrentActionRequest) -> dict[str, Any]:
    cfg = load_config()
    hashes_param = validate_hashes(req.hashes)
    try:
        await qb_client.torrent_action(
            cfg["qbittorrent"],
            req.action,
            hashes_param,
            delete_files=req.delete_files,
        )
    except httpx.RequestError as exc:
        logger.error("Torrent action '%s' failed due to network error: %s", req.action, exc)
        db.record_action(DB_PATH, "qbittorrent", req.action, f"{len(req.hashes)} torrent(s)", "Network error", "error")
        raise HTTPException(status_code=502, detail="Could not communicate with qBittorrent.") from exc

    detail = f"delete_files={req.delete_files}" if req.action == "delete" else ""
    db.record_action(DB_PATH, "qbittorrent", req.action, f"{len(req.hashes)} torrent(s)", detail, "ok")
    logger.info("Executed torrent action '%s' on %d item(s) (delete_files=%s).", req.action, len(req.hashes), req.delete_files)
    return {"ok": True, "action": req.action, "count": len(req.hashes)}


async def rebalance_queue_priorities(
    cfg_qb: dict[str, Any],
    torrents: list[dict[str, Any]] | None = None,
    source: str = "manual",
) -> dict[str, Any]:
    """Reorder qBittorrent queue so active torrents rank above inactive and higher seeds rank higher."""
    if torrents is None:
        dash = await qb_client.get_dashboard_data(cfg_qb)
        torrents = dash["torrents"]

    desired_order, needs_reorder = compute_desired_queue_order(torrents)
    if not desired_order or not needs_reorder:
        return {
            "ok": True,
            "queued_count": len(desired_order),
            "reordered": 0,
            "already_optimal": True,
            "queueing_disabled": False,
        }

    res = await qb_client.apply_queue_order(cfg_qb, desired_order)
    if res.get("queueing_disabled"):
        return {
            "ok": False,
            "queued_count": len(desired_order),
            "reordered": 0,
            "already_optimal": False,
            "queueing_disabled": True,
        }

    db.record_action(
        DB_PATH,
        source,
        "prioritize_queue",
        f"{len(desired_order)} queued torrent(s)",
        "active > inactive; higher seeds first",
        "ok",
    )
    logger.info("Rebalanced qBittorrent queue priorities for %d torrent(s) (%s).", len(desired_order), source)
    return {
        "ok": True,
        "queued_count": len(desired_order),
        "reordered": len(desired_order),
        "already_optimal": False,
        "queueing_disabled": False,
    }


@app.get("/api/torrents/priority/status")
async def get_priority_status() -> dict[str, Any]:
    return auto_priority_monitor.get_status()


@app.post("/api/torrents/prioritize")
async def prioritize_torrents() -> dict[str, Any]:
    cfg = load_config()
    try:
        res = await rebalance_queue_priorities(cfg["qbittorrent"], source="manual")
    except httpx.RequestError as exc:
        logger.error("Queue prioritisation failed due to network error: %s", exc)
        raise HTTPException(status_code=502, detail="Could not communicate with qBittorrent.") from exc
    if res.get("queueing_disabled"):
        raise HTTPException(
            status_code=409,
            detail="Torrent Queueing is disabled in qBittorrent (enable Options -> BitTorrent -> Torrent Queueing).",
        )
    return res


@app.get("/api/search")
async def unified_search(
    q: str = Query(..., min_length=2, max_length=200),
    source: str = Query(default="all", pattern="^(all|prowlarr|jackett)$"),
) -> dict[str, Any]:
    cfg = load_config()
    query = q.strip()
    tasks: list[tuple[str, Any]] = []
    if source in ("all", "prowlarr") and cfg["prowlarr"].get("url") and cfg["prowlarr"].get("api_key"):
        tasks.append(("prowlarr", prowlarr_client.search(cfg["prowlarr"], query, limit=40)))
    if source in ("all", "jackett") and cfg.get("jackett", {}).get("url") and cfg.get("jackett", {}).get("api_key"):
        tasks.append(("jackett", jackett_client.search(cfg["jackett"], query, limit=40)))

    if not tasks:
        raise HTTPException(
            status_code=400,
            detail="Neither Prowlarr nor Jackett is configured for the selected search source.",
        )

    raw_outputs = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)
    combined: list[dict[str, Any]] = []
    warnings: list[str] = []
    for (src_name, _), out in zip(tasks, raw_outputs):
        if isinstance(out, Exception):
            msg = out.detail if isinstance(out, HTTPException) else f"{src_name} search error"
            warnings.append(f"{src_name}: {msg}")
            continue
        for item in out:
            entry = dict(item)
            entry.setdefault("source", src_name)
            combined.append(entry)

    deduped = deduplicate_search_results(combined, limit=60)
    return {
        "query": query,
        "source": source,
        "count": len(deduped),
        "warnings": warnings,
        "results": deduped,
    }


@app.get("/api/prowlarr/search")
async def prowlarr_search(q: str = Query(..., min_length=2, max_length=200)) -> dict[str, Any]:
    cfg = load_config()
    try:
        results = await prowlarr_client.search(cfg["prowlarr"], q.strip())
    except httpx.RequestError as exc:
        logger.error("Prowlarr search network error: %s", exc)
        raise HTTPException(status_code=502, detail="Could not communicate with Prowlarr.") from exc
    return {"query": q.strip(), "count": len(results), "results": results}


@app.post("/api/prowlarr/grab")
async def prowlarr_grab(req: ProwlarrGrabRequest) -> dict[str, Any]:
    cfg = load_config()
    try:
        await prowlarr_client.grab(cfg["prowlarr"], req.guid, req.indexerId)
    except httpx.RequestError as exc:
        logger.error("Prowlarr grab network error: %s", exc)
        db.record_action(DB_PATH, "prowlarr", "grab", req.title or f"indexer:{req.indexerId}", "Network error", "error")
        raise HTTPException(status_code=502, detail="Could not send grab request to Prowlarr.") from exc
    db.record_action(DB_PATH, "prowlarr", "grab", req.title or f"indexer:{req.indexerId}", f"indexerId={req.indexerId}", "ok")
    logger.info("Sent release grab to Prowlarr (indexerId=%d).", req.indexerId)
    return {"ok": True}


@app.post("/api/jackett/grab")
async def jackett_grab(req: JackettGrabRequest) -> dict[str, Any]:
    cfg = load_config()
    link = req.link.strip()
    parsed = urlparse(link)
    if parsed.scheme not in ("http", "https", "magnet"):
        raise HTTPException(status_code=400, detail="Release link must be http://, https://, or magnet:.")
    try:
        await qb_client.add_torrent_url(cfg["qbittorrent"], link, category=req.category.strip())
    except httpx.RequestError as exc:
        logger.error("Jackett grab to qBittorrent failed: %s", exc)
        db.record_action(DB_PATH, "jackett", "grab", req.title or "release", "Network error", "error")
        raise HTTPException(status_code=502, detail="Could not send Jackett release to qBittorrent.") from exc
    db.record_action(DB_PATH, "jackett", "grab", req.title or "release", f"category={req.category}", "ok")
    logger.info("Sent Jackett release to qBittorrent (%s).", (req.title or "")[:80])
    return {"ok": True}


@app.get("/api/stalled/status")
async def get_stalled_status() -> dict[str, Any]:
    return stalled_monitor.get_status()


@app.post("/api/stalled/run")
async def run_stalled_check() -> dict[str, Any]:
    return await stalled_monitor.run_once(trigger="manual")


@app.post("/api/stalled/replace")
async def replace_stalled_torrent(req: StalledReplaceRequest) -> dict[str, Any]:
    """Grab a replacement release via Prowlarr or Jackett and delete the stalled torrent + partial files."""
    cfg = load_config()
    stalled_hash = validate_hashes([req.stalled_hash])
    try:
        if req.source == "prowlarr":
            if not req.guid or not req.indexerId:
                raise HTTPException(status_code=400, detail="Prowlarr guid and indexerId are required.")
            await prowlarr_client.grab(cfg["prowlarr"], req.guid, int(req.indexerId))
        else:
            link = req.link.strip()
            if urlparse(link).scheme not in ("http", "https", "magnet"):
                raise HTTPException(status_code=400, detail="Release link must be http://, https://, or magnet:.")
            await qb_client.add_torrent_url(cfg["qbittorrent"], link, category=req.category.strip())
    except httpx.RequestError as exc:
        raise HTTPException(status_code=502, detail=f"Could not grab replacement via {req.source}.") from exc

    # Replacement grabbed successfully -> remove original stalled torrent + partial files
    deleted_old = False
    try:
        await qb_client.torrent_action(cfg["qbittorrent"], "delete", stalled_hash, delete_files=True)
        deleted_old = True
    except (HTTPException, httpx.RequestError) as exc:
        logger.warning("Grabbed replacement but failed to delete stalled torrent: %s", exc)

    db.record_action(
        DB_PATH,
        "stalled_monitor",
        "replace",
        (req.stalled_name or req.title or stalled_hash)[:120],
        f"source={req.source}; deleted_stalled={deleted_old}",
        "ok" if deleted_old else "partial",
    )
    return {"ok": True, "deleted_stalled": deleted_old}


@app.post("/api/cleaner/preview")
async def cleaner_preview(req: CleanerPreviewRequest) -> dict[str, Any]:
    cfg = load_config()
    cleaner_cfg = cfg.setdefault("cleaner", {})
    cleaner_cfg["mode"] = req.mode
    cleaner_cfg["days"] = str(req.days)
    cleaner_cfg["delete_files"] = req.delete_files
    if req.protected_categories is not None:
        cleaner_cfg["protected_categories"] = req.protected_categories.strip()
    save_config(cfg)

    protected = parse_protected_categories(cleaner_cfg.get("protected_categories", ""))
    try:
        dash = await qb_client.get_dashboard_data(cfg["qbittorrent"])
    except httpx.RequestError as exc:
        logger.warning("QBT Cleaner preview failed to reach qBittorrent: %s", exc)
        raise HTTPException(status_code=502, detail="Could not communicate with qBittorrent.") from exc

    all_torrents = dash["torrents"]
    eligible = [t for t in all_torrents if (t.get("category") or "").strip().lower() not in protected]
    excluded_protected = len(all_torrents) - len(eligible)
    matched = filter_torrents_by_age(eligible, days=req.days, mode=req.mode)
    total_size = sum(int(t.get("size") or 0) for t in matched)
    return {
        "total_loaded": len(all_torrents),
        "excluded_protected": excluded_protected,
        "matched_count": len(matched),
        "total_size": total_size,
        "mode": req.mode,
        "days": req.days,
        "torrents": matched,
    }


@app.post("/api/cleaner/delete")
async def cleaner_delete(req: CleanerDeleteRequest) -> dict[str, Any]:
    cfg = load_config()
    hashes_param = validate_hashes(req.hashes)
    try:
        await qb_client.torrent_action(
            cfg["qbittorrent"],
            "delete",
            hashes_param,
            delete_files=req.delete_files,
        )
    except httpx.RequestError as exc:
        logger.error("QBT Cleaner delete failed due to network error: %s", exc)
        db.record_action(DB_PATH, "qbt_cleaner", "delete", f"{len(req.hashes)} torrent(s)", "Network error", "error")
        raise HTTPException(status_code=502, detail="Could not communicate with qBittorrent.") from exc

    detail = f"delete_files={req.delete_files}"
    db.record_action(DB_PATH, "qbt_cleaner", "delete", f"{len(req.hashes)} torrent(s)", detail, "ok")
    logger.info("QBT Cleaner deleted %d torrent(s) (delete_files=%s).", len(req.hashes), req.delete_files)
    return {"ok": True, "deleted": len(req.hashes), "delete_files": req.delete_files}


@app.post("/api/cleaner/parts/scan")
async def cleaner_scan_parts(req: PartScanRequest) -> dict[str, Any]:
    cfg = load_config()
    cfg.setdefault("cleaner", {})["extra_paths"] = req.extra_paths.strip()
    save_config(cfg)

    folders: list[tuple[str, Path, bool]] = []
    active_hashes: set[str] = set()
    active_content_paths: list[Path] = []
    qb_warning = ""

    try:
        folders, active_hashes, active_content_paths = await qb_client.get_download_folders_and_active(cfg["qbittorrent"])
    except (HTTPException, httpx.RequestError) as exc:
        qb_warning = exc.detail if isinstance(exc, HTTPException) else "Could not reach qBittorrent; scanning extra folders only."
        logger.warning("Orphaned disk scan could not query qBittorrent: %s", qb_warning)

    for extra in _parse_extra_paths(req.extra_paths):
        folders.append(("Custom (Incomplete)", extra, True))

    protected = parse_protected_categories(cfg.get("cleaner", {}).get("protected_categories", ""))
    filtered_folders = [f for f in folders if not _is_category_protected(f[0], protected)]

    items, scanned_dirs = scan_orphaned_disk_items(
        filtered_folders,
        active_hashes,
        active_content_paths,
        include_old_downloads=req.include_old_downloads,
        include_empty_folders=req.include_empty_folders,
        old_days=req.old_days,
    )
    total_size = sum(int(f["size"]) for f in items)
    return {
        "scanned_dirs": scanned_dirs,
        "count": len(items),
        "total_size": total_size,
        "warning": qb_warning,
        "files": items,
    }


@app.post("/api/cleaner/parts/delete")
async def cleaner_trim_parts(req: PartTrimRequest) -> dict[str, Any]:
    if not req.paths:
        raise HTTPException(status_code=400, detail="At least one orphaned file or folder path is required.")
    cfg = load_config()
    folders: list[tuple[str, Path, bool]] = []
    active_hashes: set[str] = set()
    active_content_paths: list[Path] = []
    try:
        folders, active_hashes, active_content_paths = await qb_client.get_download_folders_and_active(cfg["qbittorrent"])
    except (HTTPException, httpx.RequestError):
        pass

    extra_raw = req.extra_paths.strip() or cfg.get("cleaner", {}).get("extra_paths", "")
    for extra in _parse_extra_paths(extra_raw):
        folders.append(("Custom (Incomplete)", extra, True))

    protected = parse_protected_categories(cfg.get("cleaner", {}).get("protected_categories", ""))
    filtered_folders = [f for f in folders if not _is_category_protected(f[0], protected)]

    allowed_roots = [p for _, p, _ in filtered_folders]
    incomplete_roots = [p for _, p, is_inc in filtered_folders if is_inc]
    if not allowed_roots:
        raise HTTPException(status_code=400, detail="No valid download folders configured or discovered.")

    deleted_count, freed_bytes, errors = trim_orphaned_disk_items(
        req.paths,
        allowed_roots,
        incomplete_roots,
        active_hashes,
        active_content_paths,
    )
    detail = f"freed={freed_bytes}B" + (f"; skipped/errors={len(errors)}" if errors else "")
    db.record_action(DB_PATH, "qbt_cleaner", "trim_orphans", f"{deleted_count} item(s)", detail, "ok" if not errors else "partial")
    logger.info("QBT Cleaner trimmed %d orphaned item(s) (%d bytes freed).", deleted_count, freed_bytes)
    return {"ok": True, "deleted": deleted_count, "freed_bytes": freed_bytes, "errors": errors}


app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def index() -> FileResponse:
    return FileResponse(STATIC_DIR / "index.html")


def _enable_windows_ansi() -> bool:
    """Enable Virtual Terminal Processing on Windows consoles; return True if ANSI colours are supported."""
    if os.name != "nt":
        return sys.stdout.isatty()
    if not sys.stdout.isatty():
        return False
    try:
        kernel32 = ctypes.windll.kernel32
        stdout_ok = False
        for handle_id in (-11, -12):  # STD_OUTPUT_HANDLE, STD_ERROR_HANDLE
            handle = kernel32.GetStdHandle(handle_id)
            mode = ctypes.c_uint32()
            if kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
                if kernel32.SetConsoleMode(handle, mode.value | 0x0004):
                    if handle_id == -11:
                        stdout_ok = True
        return stdout_ok
    except Exception:
        return False


if __name__ == "__main__":
    cfg_boot = load_config()
    default_host = "0.0.0.0" if cfg_boot.get("allow_lan_access") else "127.0.0.1"
    host = os.environ.get("PROWLARR_COMPANION_HOST", default_host)
    port = int(os.environ.get("PROWLARR_COMPANION_PORT", "8787"))
    no_browser = os.environ.get("PROWLARR_COMPANION_NO_BROWSER", "").strip() == "1"
    probe_host = "127.0.0.1" if host in ("0.0.0.0", "::") else host

    had_active_tab = _handle_existing_instance(probe_host, port)
    _write_instance_file(host, port)
    dashboard_url = f"http://{probe_host}:{port}"

    if not no_browser:
        _open_browser_when_ready(dashboard_url, had_active_tab=had_active_tab)

    def _request_tray_exit() -> None:
        if _uvicorn_server is not None:
            _uvicorn_server.should_exit = True

    tray_controller = _WindowsTrayController(
        app_name="Prowlarr Companion",
        tooltip=f"Prowlarr Companion v{APP_VERSION} ({probe_host}:{port})",
        bg_rgb=(0xF5, 0x82, 0x20),
        on_open_dashboard=lambda: _open_dashboard_browser(dashboard_url),
        on_exit=_request_tray_exit,
    )
    tray_controller.start()

    use_colors = _enable_windows_ansi()
    logger.info("Starting Prowlarr_Companion v%s (instance=%s) on http://%s:%d", APP_VERSION, INSTANCE_ID, host, port)
    try:
        config = uvicorn.Config(app, host=host, port=port, log_level="info", use_colors=use_colors)
        _uvicorn_server = uvicorn.Server(config)
        _uvicorn_server.run()
    except Exception:
        logger.exception("Prowlarr_Companion failed to start or crashed.")
        raise
    finally:
        tray_controller.stop()
        _cleanup_instance_file()
