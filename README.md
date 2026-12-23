# Prowlarr_Companion

Lightweight local web dashboard for monitoring and managing active qBittorrent torrents alongside Prowlarr, Jackett, and FlareSolverr health, automated stalled-download recovery, queue prioritisation, and integrated QBT Cleaner disk hygiene.

## Features

- **Unified Radarr-Style Dashboard:** Fixed 224 px dark sidebar shell with Prowlarr orange (`#f58220`) accents, sticky 58 px topbar with live global transfer speeds, interactive status ribbon (qBittorrent, Prowlarr, Jackett, FlareSolverr, SQLite, clickable Stalled Monitor pill), `.job-banner` Stalled Monitor strip with bounded scrollable results panel, 5-card KPI strip, underline state filter tabs, balanced Steel Blue / Green / Orange button hierarchy, symmetrical QBT Cleaner & 3-column Settings grids, and views for **Torrents**, **QBT Cleaner**, **Indexer Search**, **Indexers**, **Activity Log**, and **Settings**.
- **Active Torrent Management & Controls:** Monitor progress, DL/UL speeds, ETA, ratio, seed/peer counts, categories, and tags. Perform single or bulk Pause/Stop, Resume/Start, Force Recheck, Top/Bottom Queue Priority, and Remove (with optional disk file deletion confirmation). Supports both qBittorrent v5.x (`stop`/`start`) and v4.x (`pause`/`resume`) APIs.
- **Smart Queue Prioritisation:** Automatically or on-demand (**Prioritise Queue**) reorders queue-managed torrents in qBittorrent so active transfers rank above inactive ones and higher seed counts receive higher priority.
- **Stalled Download Monitor (Prowlarr + Jackett):** Periodically checks stalled downloads (default every 15 minutes), triggers Force Recheck with cooldown, searches Prowlarr and Jackett for resolution/size-matched replacements, and supports 1-click **Grab & Replace** or optional auto-grab with automatic removal of the stalled torrent and partial files.
- **Unified Indexer Search:** Search Prowlarr and Jackett together (or individually), deduplicated by normalised title and size bucket, with source badges and 1-click **Grab** directly into qBittorrent.
- **Integrated QBT Cleaner & Orphaned Disk Trimmer:**
  - Age-based torrent preview and safe 50-hash batch deletion (`Within the last X days` or `Older than X days`).
  - Scans qBittorrent per-category incomplete folders (`download_path` and `temp_path/<category>`) and category download folders for orphaned `.part`/`.parts` files, untracked old downloads, and empty subfolders while protecting active torrent hashes, active `content_path` entries, and category root folders.
  - Supports **Protected Categories** (excluded from previews, scans, and trims) and optional scheduled **Safe Auto-Trim** (strictly limited to orphaned `.part`/`.parts` files and empty subfolders).
- **Local-First & Portable Storage:** Binds to `127.0.0.1:8787` by default (with an optional LAN bind toggle for `0.0.0.0` in Settings). Stores settings, cached torrent/indexer snapshots, and sanitised action history in a local SQLite database (`data/prowlarr_companion.db`, excluded from Git), redacts secrets from UI responses and logs, and prunes daily log files after 2 days.
- **Windows System Tray, Single-Instance Lifecycle & Smart Tab Reuse:** Console log window auto-hides to the Windows Notification Area with an orange **`P`** tray icon (`Open Dashboard`, `Show/Hide Log Window`, `Exit Prowlarr Companion`). Re-launching checks in-flight activity, shuts down the previous session gracefully, focuses/reuses your open dashboard tab (`BroadcastChannel` + `visibilitychange`), and auto-reloads open tabs whenever static UI assets change via the live `ui_build` fingerprint and `Cache-Control: no-store` / `Pragma: no-cache` headers.
- **Automatic Dependency Setup & Standalone EXE:** Installs missing Python packages (`fastapi`, `uvicorn`, `httpx`) automatically on launch via `start.bat` or `prowlarr_companion.py`, or runs directly as a compiled `ProwlarrCompanion.exe`.

## User Manual

A full PDF user manual is included in this repository: **[Prowlarr_Companion_Manual.pdf](Prowlarr_Companion_Manual.pdf)**.

## Requirements

- Python 3.10+ (Windows 10/11 recommended for `start.bat`)
- qBittorrent with WebUI enabled (enable **Torrent Queueing** under `Options -> BitTorrent` for priority management)
- Optional: Prowlarr, Jackett, and FlareSolverr

## Setup & Usage

### Option 1: Standalone Windows Executable (Recommended)
1. Download `ProwlarrCompanion.exe` from the [Releases](https://github.com/jacosmitza/Prowlarr_Companion/releases) page.
2. Place it in a dedicated folder (e.g. `C:\Tools\ProwlarrCompanion\`) and run `ProwlarrCompanion.exe`.
3. Your browser opens `http://127.0.0.1:8787` automatically; the log console minimises to the Windows Notification Area (`P` icon).

### Option 2: Run from Source (Python 3.10+)
1. Double-click `start.bat` on Windows, or run directly:
   ```powershell
   python prowlarr_companion.py
   ```
   Missing dependencies from `requirements.txt` are installed automatically.
2. Open `http://127.0.0.1:8787` in your browser.
3. Navigate to **Settings** to configure and test your **qBittorrent WebUI**, **Prowlarr API**, **Jackett API**, and **FlareSolverr** connections, then click **Save Changes**.

### Option 3: Build Standalone Executable from Source
```powershell
pip install pyinstaller fastapi uvicorn httpx
pyinstaller --clean --noconfirm ProwlarrCompanion.spec
```
`ProwlarrCompanion.spec` disables UPX (`upx=False`) and embeds PE version metadata (`version_info.txt`).

## Configuration & Database

Settings are stored in the local SQLite database at `data/prowlarr_companion.db` (`settings`, `torrents_info`, `prowlarr_indexers`, and `action_history` tables). If a legacy `config.json` file is present on first launch, its values are imported automatically.

Optional environment variables:
- `PROWLARR_COMPANION_HOST` (default: `127.0.0.1`; overrides the Settings LAN toggle)
- `PROWLARR_COMPANION_PORT` (default: `8787`)
- `PROWLARR_COMPANION_NO_BROWSER=1` (disable automatic browser launch)

## Code signing policy

Free code signing provided by [SignPath.io](https://signpath.io/), certificate by [SignPath Foundation](https://signpath.org/).

### Team roles
- **Committers and reviewers:** Jaco Smit (`@jacosmitza`)
- **Approvers:** Jaco Smit (`@jacosmitza`)

### Privacy policy
This program will not transfer any information to other networked systems unless specifically requested by the user or the person installing or operating it. All processing is local-first; connections are made strictly to the user-configured qBittorrent, Prowlarr, Jackett, and FlareSolverr endpoints.

## License

Licensed under the [MIT License](LICENSE).
