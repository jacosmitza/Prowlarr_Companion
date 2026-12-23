/*
 * Author: Jaco Smit & Google Gemini
 * Date: 2026-12-22
 * Description: Client-side controller for Prowlarr_Companion Radarr-style web dashboard.
 */

(() => {
  "use strict";

  const VIEW_TITLES = {
    torrents: "Torrents",
    cleaner: "QBT Cleaner",
    search: "Indexer Search (Prowlarr + Jackett)",
    indexers: "Indexers",
    activity: "Activity Log",
    settings: "Settings",
  };

  const VIEW_SEARCH_PLACEHOLDERS = {
    torrents: "Filter torrents by name, category, or tag…",
    cleaner: "Filter matched cleaner items by name or folder…",
    search: "Search releases across Prowlarr & Jackett (press Enter)…",
    indexers: "Filter synced indexers…",
    activity: "Filter activity log entries…",
    settings: "Filter settings…",
  };

  const state = {
    view: "torrents",
    instanceId: null,
    uiBuild: null,
    reconnecting: false,
    torrents: [],
    filter: "active_or_dl",
    category: "",
    search: "",
    sort: "state",
    selected: new Set(),
    refreshSec: 3,
    timerId: null,
    pendingDeleteHashes: [],
    pendingDeleteSource: "torrents",
    settingsLoaded: false,
    cleanerTotalLoaded: 0,
    cleanerMatches: [],
    cleanerSelected: new Set(),
    cleanerPrefsLoaded: false,
    partsMatches: [],
    partsSelected: new Set(),
  };

  const STATE_ORDER = {
    downloading: 1,
    stalled: 2,
    error: 3,
    checking: 4,
    seeding: 5,
    paused: 6,
    other: 7,
  };

  const $ = (id) => document.getElementById(id);

  // -------------------------------------------------------------------------
  // Formatting & HTTP helpers
  // -------------------------------------------------------------------------

  function formatBytes(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let val = bytes;
    let idx = 0;
    while (val >= 1024 && idx < units.length - 1) {
      val /= 1024;
      idx += 1;
    }
    return `${val.toFixed(idx === 0 ? 0 : 1)} ${units[idx]}`;
  }

  function formatMetricSize(bytes) {
    if (!bytes || bytes <= 0) return "0 B";
    const units = ["B", "kB", "MB", "GB", "TB", "PB"];
    let val = bytes;
    let idx = 0;
    while (val >= 1000 && idx < units.length - 1) {
      val /= 1000;
      idx += 1;
    }
    return idx === 0 ? `${Math.round(val)} B` : `${val.toFixed(2)} ${units[idx]}`;
  }

  function formatSpeed(bps) {
    return `${formatBytes(bps)}/s`;
  }

  function formatEta(seconds) {
    if (!Number.isFinite(seconds) || seconds < 0 || seconds >= 8640000) return "∞";
    if (seconds === 0) return "Done";
    const d = Math.floor(seconds / 86400);
    const h = Math.floor((seconds % 86400) / 3600);
    const m = Math.floor((seconds % 3600) / 60);
    const s = seconds % 60;
    if (d > 0) return `${d}d ${h}h`;
    if (h > 0) return `${h}h ${m}m`;
    if (m > 0) return `${m}m ${s}s`;
    return `${s}s`;
  }

  function showToast(msg) {
    const el = $("toast");
    el.textContent = msg;
    el.classList.remove("hidden");
    clearTimeout(showToast._t);
    showToast._t = setTimeout(() => el.classList.add("hidden"), 3200);
  }

  function showAlert(msg) {
    const el = $("alertBanner");
    if (!msg) {
      el.classList.add("hidden");
      el.textContent = "";
      return;
    }
    el.textContent = msg;
    el.classList.remove("hidden");
  }

  async function apiJson(url, options = {}) {
    const resp = await fetch(url, {
      headers: { "Content-Type": "application/json" },
      ...options,
    });
    const data = await resp.json().catch(() => ({}));
    if (!resp.ok) {
      throw new Error(data.detail || `Request failed (HTTP ${resp.status})`);
    }
    return data;
  }

  // -------------------------------------------------------------------------
  // Navigation (Radarr-style views)
  // -------------------------------------------------------------------------

  function switchView(viewName) {
    if (!VIEW_TITLES[viewName]) return;
    state.view = viewName;
    $("pageTitle").textContent = VIEW_TITLES[viewName];
    if ($("torrentsHeadingActions")) {
      $("torrentsHeadingActions").classList.toggle("hidden", viewName !== "torrents");
    }
    if ($("globalSearchInput") && VIEW_SEARCH_PLACEHOLDERS[viewName]) {
      $("globalSearchInput").placeholder = VIEW_SEARCH_PLACEHOLDERS[viewName];
    }

    document.querySelectorAll(".nav-item").forEach((btn) => {
      const isAct = btn.dataset.view === viewName;
      btn.classList.toggle("active", isAct);
      if (isAct) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    document.querySelectorAll(".view-section").forEach((sec) => {
      sec.classList.toggle("hidden", sec.id !== `view-${viewName}`);
    });

    if (viewName === "settings") loadSettingsForm();
    if (viewName === "cleaner" && !state.cleanerPrefsLoaded) loadCleanerPrefs();
    if (viewName === "activity" || viewName === "indexers") loadDbOverview();
  }

  function applyGlobalTableFilter(query) {
    const q = (query || "").trim().toLowerCase();
    const tbodyIds =
      state.view === "cleaner" ? ["cleanerTableBody", "partsTableBody"] :
      state.view === "indexers" ? ["dbIndexersBody"] :
      state.view === "activity" ? ["dbHistoryBody"] : [];
    tbodyIds.forEach((id) => {
      const tb = $(id);
      if (!tb) return;
      tb.querySelectorAll("tr").forEach((tr) => {
        if (tr.querySelector(".empty-cell")) return;
        tr.style.display = !q || tr.textContent.toLowerCase().includes(q) ? "" : "none";
      });
    });
  }

  async function checkServerInstanceHeartbeat() {
    try {
      const h = await apiJson("/api/health");
      if (
        (state.instanceId && h.instance_id && h.instance_id !== state.instanceId) ||
        (state.uiBuild && h.ui_build && h.ui_build !== state.uiBuild)
      ) {
        window.location.reload();
        return;
      }
      if (h.instance_id) state.instanceId = h.instance_id;
      if (h.ui_build) state.uiBuild = h.ui_build;
    } catch (_) {}
  }

  // -------------------------------------------------------------------------
  // Dashboard polling & rendering
  // -------------------------------------------------------------------------

  async function fetchDashboard() {
    try {
      const data = await apiJson("/api/dashboard");
      if (
        (state.instanceId && data.instance_id && data.instance_id !== state.instanceId) ||
        (state.uiBuild && data.ui_build && data.ui_build !== state.uiBuild)
      ) {
        window.location.reload();
        return;
      } else if (state.reconnecting) {
        showToast("Reconnected to Prowlarr Companion.");
      }
      state.instanceId = data.instance_id || state.instanceId;
      state.uiBuild = data.ui_build || state.uiBuild;
      state.reconnecting = false;
      state.refreshSec = data.refresh_interval_sec || 3;
      if (data.version && $("versionBadge")) {
        $("versionBadge").textContent = `v${String(data.version).replace(/^v/i, "")}`;
      }
      renderSidebarStatus(data.qbittorrent, data.prowlarr, data.jackett, data.flaresolverr, data.database);
      renderKpis(data.qbittorrent);
      if (data.stalled_monitor) renderStalledMonitor(data.stalled_monitor);
      if (data.auto_priority) renderAutoPriorityStatus(data.auto_priority);
      state.torrents = data.qbittorrent.torrents || [];
      updateCategories(data.qbittorrent.categories || []);
      renderTable();
      scheduleNextPoll();
    } catch (err) {
      state.reconnecting = true;
      showAlert("Reconnecting to Prowlarr Companion session…");
      clearTimeout(state.timerId);
      state.timerId = setTimeout(fetchDashboard, 1500);
    }
  }

  function renderSidebarStatus(qb, prowlarr, jackett, flaresolverr, dbStats) {
    const txtQb = $("sideQbStatus");
    if (qb.connected) {
      txtQb.className = "badge badge-online";
      txtQb.textContent = "qBittorrent: Online";
      showAlert("");
    } else if (qb.cached) {
      txtQb.className = "badge badge-warn";
      txtQb.textContent = "qBittorrent: Offline (Cache)";
      showAlert(qb.error || "qBittorrent is offline; showing SQLite cache.");
    } else {
      txtQb.className = "badge badge-offline";
      txtQb.textContent = "qBittorrent: Disconnected";
      showAlert(qb.error || "qBittorrent is not connected. Open Settings to configure.");
    }

    const txtPr = $("sideProwlarrStatus");
    if (!prowlarr || !prowlarr.configured) {
      txtPr.className = "badge badge-drive";
      txtPr.textContent = "Prowlarr: Not Configured";
      $("navBadgeIndexers").textContent = "0";
    } else if (prowlarr.connected) {
      const fail = prowlarr.indexers_failing || 0;
      txtPr.className = fail > 0 ? "badge badge-warn" : "badge badge-online";
      txtPr.textContent = fail > 0
        ? `Prowlarr: ${prowlarr.indexers_enabled} (${fail} Fail)`
        : `Prowlarr: ${prowlarr.indexers_enabled} OK`;
      $("navBadgeIndexers").textContent = String(prowlarr.indexers_enabled ?? 0);
    } else {
      txtPr.className = "badge badge-offline";
      txtPr.textContent = "Prowlarr: Disconnected";
    }

    const txtJk = $("sideJackettStatus");
    if (!jackett || !jackett.configured) {
      txtJk.className = "badge badge-drive";
      txtJk.textContent = "Jackett: Not Configured";
    } else if (jackett.connected) {
      txtJk.className = "badge badge-online";
      txtJk.textContent = `Jackett: ${jackett.indexers_configured ?? 0} Idx OK`;
    } else {
      txtJk.className = "badge badge-offline";
      txtJk.textContent = "Jackett: Disconnected";
    }

    const txtFl = $("sideFlareStatus");
    if (!flaresolverr || !flaresolverr.configured) {
      txtFl.className = "badge badge-drive";
      txtFl.textContent = "FlareSolverr: Not Configured";
    } else if (flaresolverr.connected) {
      txtFl.className = "badge badge-online";
      txtFl.textContent = "FlareSolverr: Online";
    } else {
      txtFl.className = "badge badge-offline";
      txtFl.textContent = "FlareSolverr: Disconnected";
    }

    if (dbStats) {
      $("sideDbStatus").className = "badge badge-drive";
      $("sideDbStatus").textContent = `SQLite: ${dbStats.torrents_cached ?? 0} Cached`;
    }
  }

  function renderKpis(qb) {
    const c = qb.counts || {};
    const t = qb.transfer || {};
    const dlSpd = formatSpeed(t.dl_info_speed || 0);
    const ulSpd = formatSpeed(t.up_info_speed || 0);

    $("navBadgeActive").textContent = String(c.active ?? 0);
    $("topDlSpeed").textContent = `↓ ${dlSpd}`;
    $("topUlSpeed").textContent = `↑ ${ulSpd}`;

    $("kpiActive").textContent = c.active ?? 0;
    $("kpiTotal").textContent = `${c.total ?? 0} total`;
    $("kpiDownloading").textContent = c.downloading ?? 0;
    $("kpiStalled").textContent = `${c.stalled ?? 0} stalled`;
    $("kpiSeeding").textContent = c.seeding ?? 0;
    $("kpiPaused").textContent = `${c.paused ?? 0} paused`;
    $("kpiDlData").textContent = formatBytes(t.dl_info_data || 0);
    $("kpiDlSpeed").textContent = dlSpd;
    $("kpiUlData").textContent = formatBytes(t.up_info_data || 0);
    $("kpiUlSpeed").textContent = ulSpd;
  }

  function updateCategories(categories) {
    const sel = $("categorySelect");
    const prev = state.category;
    const key = categories.join("|");
    if (sel.dataset.key === key) return;
    sel.dataset.key = key;

    sel.textContent = "";
    const allOpt = document.createElement("option");
    allOpt.value = "";
    allOpt.textContent = "All categories";
    sel.appendChild(allOpt);

    categories.forEach((cat) => {
      const opt = document.createElement("option");
      opt.value = cat;
      opt.textContent = cat;
      sel.appendChild(opt);
    });
    sel.value = categories.includes(prev) ? prev : "";
    state.category = sel.value;
  }

  function getFilteredTorrents() {
    const q = state.search.trim().toLowerCase();
    const list = state.torrents.filter((t) => {
      if (state.filter === "active_or_dl") {
        if (!t.is_active && !["downloading", "stalled", "error", "checking"].includes(t.state_group)) {
          return false;
        }
      } else if (state.filter !== "all" && t.state_group !== state.filter) {
        return false;
      }
      if (state.category && t.category !== state.category) return false;
      if (q) {
        const hay = `${t.name} ${t.category} ${t.tags}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    list.sort((a, b) => {
      const seedsA = Math.max(a.num_seeds || 0, a.num_complete || 0);
      const seedsB = Math.max(b.num_seeds || 0, b.num_complete || 0);
      switch (state.sort) {
        case "priority": {
          const pa = a.priority > 0 ? a.priority : Number.MAX_SAFE_INTEGER;
          const pb = b.priority > 0 ? b.priority : Number.MAX_SAFE_INTEGER;
          if (pa !== pb) return pa - pb;
          return seedsB - seedsA || a.name.localeCompare(b.name);
        }
        case "seeds":
          return seedsB - seedsA || (b.num_seeds || 0) - (a.num_seeds || 0) || b.dlspeed - a.dlspeed;
        case "dlspeed": return b.dlspeed - a.dlspeed;
        case "upspeed": return b.upspeed - a.upspeed;
        case "progress": return b.progress - a.progress;
        case "ratio": return b.ratio - a.ratio;
        case "eta": return a.eta - b.eta;
        case "size": return b.size - a.size;
        case "name": return a.name.localeCompare(b.name);
        default: {
          const actDiff = (b.is_active ? 1 : 0) - (a.is_active ? 1 : 0);
          if (actDiff !== 0) return actDiff;
          const oa = STATE_ORDER[a.state_group] || 99;
          const ob = STATE_ORDER[b.state_group] || 99;
          if (oa !== ob) return oa - ob;
          if (seedsB !== seedsA) return seedsB - seedsA;
          return b.dlspeed - a.dlspeed || a.name.localeCompare(b.name);
        }
      }
    });
    return list;
  }

  function renderTable() {
    const tbody = $("torrentTableBody");
    const items = getFilteredTorrents();

    const validHashes = new Set(state.torrents.map((t) => t.hash));
    for (const h of state.selected) {
      if (!validHashes.has(h)) state.selected.delete(h);
    }
    updateBulkBar();

    tbody.textContent = "";
    if (items.length === 0) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 9;
      td.className = "empty-cell";
      td.textContent = state.torrents.length === 0
        ? "No torrents found. Configure qBittorrent in Settings if not yet connected."
        : "No torrents match the current filter.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      $("selectAllCheckbox").checked = false;
      return;
    }

    const frag = document.createDocumentFragment();
    items.forEach((t) => {
      const tr = document.createElement("tr");

      const tdCheck = document.createElement("td");
      tdCheck.className = "col-check";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = state.selected.has(t.hash);
      cb.setAttribute("aria-label", `Select ${t.name}`);
      cb.addEventListener("change", () => {
        if (cb.checked) state.selected.add(t.hash);
        else state.selected.delete(t.hash);
        updateBulkBar();
      });
      tdCheck.appendChild(cb);
      tr.appendChild(tdCheck);

      const tdPrio = document.createElement("td");
      tdPrio.className = "col-prio sub-val";
      tdPrio.textContent = t.priority > 0 ? String(t.priority) : "*";
      tdPrio.title = t.priority > 0 ? `Queue priority #${t.priority}` : "Not queued (completed or queueing disabled)";
      tr.appendChild(tdPrio);

      const tdName = document.createElement("td");
      tdName.className = "col-torrent";
      const nameDiv = document.createElement("div");
      nameDiv.className = "torrent-name";
      nameDiv.textContent = t.name;
      tdName.appendChild(nameDiv);

      const metaDiv = document.createElement("div");
      metaDiv.className = "torrent-meta";
      if (t.category) {
        const chip = document.createElement("span");
        chip.className = "tag-chip";
        chip.textContent = t.category;
        metaDiv.appendChild(chip);
      }
      if (t.tags) {
        const tagSpan = document.createElement("span");
        tagSpan.textContent = t.tags;
        metaDiv.appendChild(tagSpan);
      }
      if (metaDiv.childElementCount > 0) tdName.appendChild(metaDiv);
      tr.appendChild(tdName);

      const tdState = document.createElement("td");
      tdState.className = "col-state";
      const badge = document.createElement("span");
      badge.className = `state-badge state-${t.state_group}`;
      badge.textContent = t.state_group;
      badge.title = `qBittorrent state: ${t.state}`;
      tdState.appendChild(badge);
      tr.appendChild(tdState);

      const tdProg = document.createElement("td");
      tdProg.className = "progress-cell";
      const bar = document.createElement("div");
      bar.className = "progress-bar";
      const fill = document.createElement("div");
      fill.className = "progress-fill";
      if (t.progress >= 100) fill.classList.add("done");
      else if (t.state_group === "stalled") fill.classList.add("stalled");
      else if (t.state_group === "error") fill.classList.add("error");
      fill.style.width = `${Math.min(100, Math.max(0, t.progress))}%`;
      bar.appendChild(fill);
      tdProg.appendChild(bar);

      const progTxt = document.createElement("div");
      progTxt.className = "sub-val";
      progTxt.textContent = `${t.progress.toFixed(1)}% · ${formatBytes(t.completed)} / ${formatBytes(t.size)}`;
      tdProg.appendChild(progTxt);
      tr.appendChild(tdProg);

      const tdSpeed = document.createElement("td");
      tdSpeed.className = "col-num";
      const dlDiv = document.createElement("div");
      dlDiv.className = t.dlspeed > 0 ? "accent-cyan" : "";
      dlDiv.textContent = `↓ ${formatSpeed(t.dlspeed)}`;
      const ulDiv = document.createElement("div");
      ulDiv.className = t.upspeed > 0 ? "accent-green sub-val" : "sub-val";
      ulDiv.textContent = `↑ ${formatSpeed(t.upspeed)}`;
      tdSpeed.append(dlDiv, ulDiv);
      tr.appendChild(tdSpeed);

      const tdEta = document.createElement("td");
      tdEta.className = "col-num";
      const etaDiv = document.createElement("div");
      etaDiv.textContent = formatEta(t.eta);
      const ratioDiv = document.createElement("div");
      ratioDiv.className = "sub-val";
      ratioDiv.textContent = `Ratio ${t.ratio.toFixed(2)}`;
      tdEta.append(etaDiv, ratioDiv);
      tr.appendChild(tdEta);

      const tdPeers = document.createElement("td");
      tdPeers.className = "col-num";
      tdPeers.textContent = `${t.num_seeds} (${t.num_complete})`;
      const leechDiv = document.createElement("div");
      leechDiv.className = "sub-val";
      leechDiv.textContent = `Peers ${t.num_leechs} (${t.num_incomplete})`;
      tdPeers.appendChild(leechDiv);
      tr.appendChild(tdPeers);

      const tdAct = document.createElement("td");
      tdAct.className = "col-actions";
      const actWrap = document.createElement("div");
      actWrap.className = "row-actions";

      const isPaused = t.state_group === "paused";
      const topBtn = makeBtn("Top", "btn btn-sm btn-ghost", () => runAction("top_prio", [t.hash]));
      topBtn.title = "Move to top of qBittorrent queue";
      actWrap.append(
        topBtn,
        makeBtn(isPaused ? "Resume" : "Pause", "btn btn-sm btn-secondary", () =>
          runAction(isPaused ? "resume" : "pause", [t.hash])
        ),
        makeBtn("Recheck", "btn btn-sm btn-secondary", () => runAction("recheck", [t.hash])),
        makeBtn("Find", "btn btn-sm btn-secondary", () => openSearchWithQuery(t.name)),
        makeBtn("Remove", "btn btn-sm btn-danger", () => openDeleteModal([t.hash], t.name))
      );
      tdAct.appendChild(actWrap);
      tr.appendChild(tdAct);

      frag.appendChild(tr);
    });

    tbody.appendChild(frag);
    $("selectAllCheckbox").checked = items.length > 0 && items.every((t) => state.selected.has(t.hash));
  }

  function makeBtn(label, cls, onClick) {
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = cls;
    btn.textContent = label;
    btn.addEventListener("click", onClick);
    return btn;
  }

  function updateBulkBar() {
    const bar = $("bulkBar");
    const count = state.selected.size;
    if (count === 0) bar.classList.add("hidden");
    else {
      $("bulkCount").textContent = `${count} selected`;
      bar.classList.remove("hidden");
    }
  }

  // -------------------------------------------------------------------------
  // Torrent actions
  // -------------------------------------------------------------------------

  async function runAction(action, hashes, deleteFiles = false) {
    try {
      await apiJson("/api/torrents/action", {
        method: "POST",
        body: JSON.stringify({ action, hashes, delete_files: deleteFiles }),
      });
      showToast(`Action '${action}' applied to ${hashes.length} torrent(s).`);
      if (action === "delete") hashes.forEach((h) => state.selected.delete(h));
      await fetchDashboard();
    } catch (err) {
      showToast(`Error: ${err.message}`);
    }
  }

  function openDeleteModal(hashes, label, source = "torrents", defaultDeleteFiles = false) {
    state.pendingDeleteHashes = hashes;
    state.pendingDeleteSource = source;
    $("deleteSummaryText").textContent = hashes.length === 1 && label
      ? `Remove "${label}" from qBittorrent?`
      : label || `Remove ${hashes.length} selected torrents from qBittorrent?`;
    $("deleteFilesCheckbox").checked = defaultDeleteFiles;
    $("deleteFilesRow").classList.toggle("hidden", source === "parts");
    $("btnConfirmDelete").textContent = source === "parts" ? "Trim Files" : "Remove";
    $("deleteModal").showModal();
  }

  // -------------------------------------------------------------------------
  // QBT Cleaner view (integrated from QBT_Cleaner)
  // -------------------------------------------------------------------------

  async function loadCleanerPrefs() {
    try {
      const cfg = await apiJson("/api/config");
      const c = cfg.cleaner || {};
      $("cleanerModeSelect").value = c.mode === "older_than" ? "older_than" : "within_last";
      $("cleanerDaysInput").value = c.days ?? "7";
      $("cleanerDeleteFiles").checked = c.delete_files !== false;
      $("cleanerProtectedCats").value = c.protected_categories || "";
      $("partsExtraPaths").value = c.extra_paths || "";
      state.cleanerPrefsLoaded = true;
    } catch (_err) {
      // Keep UI defaults if config cannot be fetched
    }
  }

  async function fetchCleanerPreview(evt) {
    if (evt) evt.preventDefault();
    const mode = $("cleanerModeSelect").value;
    const days = Number($("cleanerDaysInput").value);
    const deleteFiles = $("cleanerDeleteFiles").checked;
    if (!Number.isFinite(days) || days < 0) {
      showToast("Days (X) must be zero or greater.");
      return;
    }

    const btn = $("btnCleanerFetch");
    btn.disabled = true;
    btn.textContent = "Fetching…";
    try {
      const data = await apiJson("/api/cleaner/preview", {
        method: "POST",
        body: JSON.stringify({
          mode,
          days,
          delete_files: deleteFiles,
          protected_categories: $("cleanerProtectedCats").value.trim(),
        }),
      });
      state.cleanerTotalLoaded = data.total_loaded || 0;
      state.cleanerMatches = data.torrents || [];
      state.cleanerSelected = new Set(state.cleanerMatches.map((t) => t.hash));
      renderCleanerTable();
      const protNote = data.excluded_protected ? ` (${data.excluded_protected} protected skipped)` : "";
      showToast(`Matched ${state.cleanerMatches.length} of ${state.cleanerTotalLoaded} torrent(s)${protNote}.`);
    } catch (err) {
      showToast(`Preview failed: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Fetch & Preview";
    }
  }

  function renderCleanerTable() {
    const tbody = $("cleanerTableBody");
    tbody.textContent = "";
    $("navBadgeCleaner").textContent = String(state.cleanerMatches.length);

    if (!state.cleanerMatches.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "empty-cell";
      td.textContent = state.cleanerTotalLoaded > 0
        ? "No torrents match the selected age filter."
        : "Click \"Fetch & Preview\" to inspect torrents by added date.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      $("cleanerSelectAllCb").checked = false;
      updateCleanerSummary();
      return;
    }

    const frag = document.createDocumentFragment();
    state.cleanerMatches.forEach((t) => {
      const tr = document.createElement("tr");

      const tdCheck = document.createElement("td");
      tdCheck.className = "col-check";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = state.cleanerSelected.has(t.hash);
      cb.setAttribute("aria-label", `Select ${t.name}`);
      cb.addEventListener("change", () => {
        if (cb.checked) state.cleanerSelected.add(t.hash);
        else state.cleanerSelected.delete(t.hash);
        updateCleanerSummary();
      });
      tdCheck.appendChild(cb);

      const tdName = document.createElement("td");
      tdName.className = "torrent-name";
      tdName.textContent = t.name;

      const tdAdded = document.createElement("td");
      tdAdded.textContent = t.added_date || "—";

      const tdAge = document.createElement("td");
      tdAge.textContent = typeof t.age_days === "number" ? t.age_days.toFixed(1) : "—";

      const tdSize = document.createElement("td");
      tdSize.textContent = formatMetricSize(t.size);

      const tdState = document.createElement("td");
      tdState.className = "col-state";
      const badge = document.createElement("span");
      badge.className = `state-badge state-${t.state_group || "other"}`;
      badge.textContent = t.state || t.state_group || "unknown";
      tdState.appendChild(badge);

      const tdCat = document.createElement("td");
      tdCat.textContent = t.category || "—";

      tr.append(tdCheck, tdName, tdAdded, tdAge, tdSize, tdState, tdCat);
      frag.appendChild(tr);
    });

    tbody.appendChild(frag);
    updateCleanerSummary();
  }

  function updateCleanerSummary() {
    const matchedCount = state.cleanerMatches.length;
    const selectedCount = state.cleanerSelected.size;
    const selectedBytes = state.cleanerMatches
      .filter((t) => state.cleanerSelected.has(t.hash))
      .reduce((acc, t) => acc + (t.size || 0), 0);

    $("cleanerSummary").textContent =
      `Loaded: ${state.cleanerTotalLoaded} | Matched: ${matchedCount} | ` +
      `Selected: ${selectedCount} (${formatMetricSize(selectedBytes)})`;
    $("cleanerSelectAllCb").checked = matchedCount > 0 && selectedCount === matchedCount;
  }

  async function runCleanerDelete(hashes, deleteFiles) {
    try {
      const res = await apiJson("/api/cleaner/delete", {
        method: "POST",
        body: JSON.stringify({ hashes, delete_files: deleteFiles }),
      });
      const suffix = res.delete_files ? " and their disk files" : " (files kept)";
      showToast(`Cleared ${res.deleted} torrent(s)${suffix}.`);
      await fetchCleanerPreview();
      await fetchDashboard();
    } catch (err) {
      showToast(`Cleaner delete failed: ${err.message}`);
    }
  }

  // -------------------------------------------------------------------------
  // Orphaned .part / .parts File Trimmer
  // -------------------------------------------------------------------------

  async function scanPartFiles(evt) {
    if (evt) evt.preventDefault();
    const btn = $("btnPartsScan");
    const daysVal = Number($("cleanerDaysInput").value);
    const oldDays = Number.isFinite(daysVal) && daysVal >= 0 ? daysVal : 7;
    btn.disabled = true;
    btn.textContent = "Scanning…";
    try {
      const data = await apiJson("/api/cleaner/parts/scan", {
        method: "POST",
        body: JSON.stringify({
          extra_paths: $("partsExtraPaths").value.trim(),
          include_old_downloads: $("partsIncludeOld").checked,
          include_empty_folders: $("partsIncludeEmpty").checked,
          old_days: oldDays,
        }),
      });
      state.partsMatches = data.files || [];
      state.partsSelected = new Set(state.partsMatches.map((f) => f.path));

      const dirs = data.scanned_dirs || [];
      const dirList = dirs.map((d) => `${d.label}: ${d.path}`).join(" | ");
      $("partsDirsSummary").textContent = dirs.length
        ? `Scanned ${dirs.length} folder(s): ${dirList}`
        : data.warning || "No accessible local download folders found. Add a local path above or check qBittorrent settings.";

      renderPartsTable();
      showToast(`Found ${state.partsMatches.length} orphaned item(s).`);
    } catch (err) {
      showToast(`Folder scan failed: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Scan Incomplete Folders";
    }
  }

  function renderPartsTable() {
    const tbody = $("partsTableBody");
    tbody.textContent = "";

    if (!state.partsMatches.length) {
      const tr = document.createElement("tr");
      const td = document.createElement("td");
      td.colSpan = 7;
      td.className = "empty-cell";
      td.textContent = "No orphaned .part/.parts files or old untracked downloads found.";
      tr.appendChild(td);
      tbody.appendChild(tr);
      $("partsSelectAllCb").checked = false;
      updatePartsSummary();
      return;
    }

    const frag = document.createDocumentFragment();
    state.partsMatches.forEach((f) => {
      const tr = document.createElement("tr");

      const tdCheck = document.createElement("td");
      tdCheck.className = "col-check";
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = state.partsSelected.has(f.path);
      cb.setAttribute("aria-label", `Select ${f.name}`);
      cb.addEventListener("change", () => {
        if (cb.checked) state.partsSelected.add(f.path);
        else state.partsSelected.delete(f.path);
        updatePartsSummary();
      });
      tdCheck.appendChild(cb);

      const tdName = document.createElement("td");
      const nameDiv = document.createElement("div");
      nameDiv.className = "torrent-name";
      nameDiv.textContent = f.name;
      const folderDiv = document.createElement("div");
      folderDiv.className = "sub-val";
      folderDiv.textContent = f.folder;
      tdName.append(nameDiv, folderDiv);

      const tdType = document.createElement("td");
      const typeBadge = document.createElement("span");
      if (f.kind === "part_file") {
        typeBadge.className = "state-badge state-stalled";
        typeBadge.textContent = ".part / .parts";
      } else if (f.kind === "empty_folder") {
        typeBadge.className = "state-badge state-paused";
        typeBadge.textContent = "Empty Folder";
      } else if (f.kind === "old_folder") {
        typeBadge.className = "state-badge state-error";
        typeBadge.textContent = "Old Folder";
      } else {
        typeBadge.className = "state-badge state-downloading";
        typeBadge.textContent = "Old File";
      }
      tdType.appendChild(typeBadge);

      const tdCat = document.createElement("td");
      tdCat.textContent = f.category || "—";

      const tdAge = document.createElement("td");
      tdAge.textContent = typeof f.age_days === "number" ? f.age_days.toFixed(1) : "—";

      const tdMod = document.createElement("td");
      tdMod.textContent = f.modified || "—";

      const tdSize = document.createElement("td");
      tdSize.textContent = formatMetricSize(f.size);

      tr.append(tdCheck, tdName, tdType, tdCat, tdAge, tdMod, tdSize);
      frag.appendChild(tr);
    });

    tbody.appendChild(frag);
    updatePartsSummary();
  }

  function updatePartsSummary() {
    const total = state.partsMatches.length;
    const selectedCount = state.partsSelected.size;
    const selectedBytes = state.partsMatches
      .filter((f) => state.partsSelected.has(f.path))
      .reduce((acc, f) => acc + (f.size || 0), 0);
    $("partsSummary").textContent =
      `Matched: ${total} | Selected: ${selectedCount} (${formatMetricSize(selectedBytes)})`;
    $("partsSelectAllCb").checked = total > 0 && selectedCount === total;
  }

  async function runPartsTrim(paths) {
    try {
      const res = await apiJson("/api/cleaner/parts/delete", {
        method: "POST",
        body: JSON.stringify({
          paths,
          extra_paths: $("partsExtraPaths").value.trim(),
        }),
      });
      showToast(`Trimmed ${res.deleted} file(s), freed ${formatMetricSize(res.freed_bytes)}.`);
      await scanPartFiles();
    } catch (err) {
      showToast(`Trim failed: ${err.message}`);
    }
  }

  // -------------------------------------------------------------------------
  // Settings view (SQLite-backed + live Test buttons)
  // -------------------------------------------------------------------------

  async function loadSettingsForm() {
    try {
      const cfg = await apiJson("/api/config");
      $("cfgQbUrl").value = cfg.qbittorrent.url || "";
      $("cfgQbUser").value = cfg.qbittorrent.username || "";
      $("cfgQbPass").value = "";
      $("cfgQbPass").placeholder = cfg.qbittorrent.has_password
        ? "Saved in SQLite (leave blank to keep)"
        : "Optional if localhost auth bypassed";
      $("cfgQbVerifySsl").checked = cfg.qbittorrent.verify_ssl !== false;

      $("cfgProwlarrUrl").value = cfg.prowlarr.url || "";
      $("cfgProwlarrKey").value = "";
      $("cfgProwlarrKey").placeholder = cfg.prowlarr.has_api_key
        ? "Saved in SQLite (leave blank to keep)"
        : "Enter Prowlarr API key";
      $("cfgProwlarrVerifySsl").checked = cfg.prowlarr.verify_ssl !== false;

      const jk = cfg.jackett || {};
      $("cfgJackettUrl").value = jk.url || "";
      $("cfgJackettKey").value = "";
      $("cfgJackettKey").placeholder = jk.has_api_key
        ? "Saved in SQLite (leave blank to keep)"
        : "Enter Jackett API key";
      $("cfgJackettVerifySsl").checked = jk.verify_ssl !== false;

      const fl = cfg.flaresolverr || {};
      $("cfgFlareUrl").value = fl.url || "";
      $("cfgFlareVerifySsl").checked = fl.verify_ssl !== false;

      const sm = cfg.stalled_monitor || {};
      $("cfgStalledEnabled").checked = sm.enabled !== false;
      $("cfgStalledInterval").value = sm.interval_min ?? 15;
      $("cfgStalledMinAge").value = sm.min_age_min ?? 15;
      $("cfgStalledMinSeeders").value = sm.min_seeders ?? 3;
      $("cfgStalledAutoRecheck").checked = sm.auto_recheck !== false;
      $("cfgStalledAutoGrab").checked = sm.auto_grab === true;
      $("cfgStalledAutoPrioritize").checked = sm.auto_prioritize !== false;
      $("cfgAutoPrioritizeInterval").value = sm.auto_prioritize_interval_sec ?? 30;

      const cl = cfg.cleaner || {};
      $("cfgCleanerProtected").value = cl.protected_categories || "";
      $("cfgAutoTrimEnabled").checked = cl.auto_trim_enabled === true;
      $("cfgAutoTrimHours").value = cl.auto_trim_hours ?? 6;

      $("cfgRefreshSec").value = cfg.refresh_interval_sec || 3;
      $("cfgAllowLan").checked = cfg.allow_lan_access === true;
      state.settingsLoaded = true;
    } catch (err) {
      showToast(`Could not load settings: ${err.message}`);
    }
  }

  async function saveSettings(evt) {
    evt.preventDefault();
    const payload = {
      qb_url: $("cfgQbUrl").value.trim(),
      qb_username: $("cfgQbUser").value.trim(),
      qb_password: $("cfgQbPass").value || null,
      qb_verify_ssl: $("cfgQbVerifySsl").checked,
      prowlarr_url: $("cfgProwlarrUrl").value.trim(),
      prowlarr_api_key: $("cfgProwlarrKey").value.trim() || null,
      prowlarr_verify_ssl: $("cfgProwlarrVerifySsl").checked,
      jackett_url: $("cfgJackettUrl").value.trim(),
      jackett_api_key: $("cfgJackettKey").value.trim() || null,
      jackett_verify_ssl: $("cfgJackettVerifySsl").checked,
      flaresolverr_url: $("cfgFlareUrl").value.trim(),
      flaresolverr_verify_ssl: $("cfgFlareVerifySsl").checked,
      refresh_interval_sec: Number($("cfgRefreshSec").value) || 3,
      allow_lan_access: $("cfgAllowLan").checked,
      cleaner_protected_categories: $("cfgCleanerProtected").value.trim(),
      cleaner_auto_trim_enabled: $("cfgAutoTrimEnabled").checked,
      cleaner_auto_trim_hours: Number($("cfgAutoTrimHours").value) || 6,
      stalled_enabled: $("cfgStalledEnabled").checked,
      stalled_interval_min: Number($("cfgStalledInterval").value) || 15,
      stalled_min_age_min: Number($("cfgStalledMinAge").value) || 15,
      stalled_min_seeders: Number($("cfgStalledMinSeeders").value) || 3,
      stalled_auto_recheck: $("cfgStalledAutoRecheck").checked,
      stalled_auto_grab: $("cfgStalledAutoGrab").checked,
      stalled_auto_prioritize: $("cfgStalledAutoPrioritize").checked,
      stalled_auto_prioritize_interval_sec: Number($("cfgAutoPrioritizeInterval").value) || 30,
    };
    try {
      await apiJson("/api/config", { method: "POST", body: JSON.stringify(payload) });
      showToast("Settings saved to SQLite database.");
      await loadSettingsForm();
      await fetchDashboard();
    } catch (err) {
      showToast(`Save failed: ${err.message}`);
    }
  }

  async function testQbConnection() {
    const badge = $("qbTestBadge");
    badge.textContent = "Testing…";
    badge.className = "badge-note";
    try {
      const res = await apiJson("/api/test/qbittorrent", {
        method: "POST",
        body: JSON.stringify({
          url: $("cfgQbUrl").value.trim(),
          username: $("cfgQbUser").value.trim(),
          password: $("cfgQbPass").value || null,
          verify_ssl: $("cfgQbVerifySsl").checked,
        }),
      });
      badge.textContent = `Connected (${res.version})`;
      badge.className = "badge-note badge-ok";
    } catch (err) {
      badge.textContent = err.message;
      badge.className = "badge-note badge-err";
    }
  }

  async function testProwlarrConnection() {
    const badge = $("prowlarrTestBadge");
    badge.textContent = "Testing…";
    badge.className = "badge-note";
    try {
      const res = await apiJson("/api/test/prowlarr", {
        method: "POST",
        body: JSON.stringify({
          url: $("cfgProwlarrUrl").value.trim(),
          api_key: $("cfgProwlarrKey").value.trim() || null,
          verify_ssl: $("cfgProwlarrVerifySsl").checked,
        }),
      });
      badge.textContent = `Connected (v${res.version})`;
      badge.className = "badge-note badge-ok";
    } catch (err) {
      badge.textContent = err.message;
      badge.className = "badge-note badge-err";
    }
  }

  async function testJackettConnection() {
    const badge = $("jackettTestBadge");
    badge.textContent = "Testing…";
    badge.className = "badge-note";
    try {
      const res = await apiJson("/api/test/jackett", {
        method: "POST",
        body: JSON.stringify({
          url: $("cfgJackettUrl").value.trim(),
          api_key: $("cfgJackettKey").value.trim() || null,
          verify_ssl: $("cfgJackettVerifySsl").checked,
        }),
      });
      badge.textContent = `Connected (${res.indexers_configured} indexers)`;
      badge.className = "badge-note badge-ok";
    } catch (err) {
      badge.textContent = err.message;
      badge.className = "badge-note badge-err";
    }
  }

  async function testFlareConnection() {
    const badge = $("flareTestBadge");
    badge.textContent = "Testing…";
    badge.className = "badge-note";
    try {
      const res = await apiJson("/api/test/flaresolverr", {
        method: "POST",
        body: JSON.stringify({
          url: $("cfgFlareUrl").value.trim(),
          verify_ssl: $("cfgFlareVerifySsl").checked,
        }),
      });
      badge.textContent = `Connected (${res.version})`;
      badge.className = "badge-note badge-ok";
    } catch (err) {
      badge.textContent = err.message;
      badge.className = "badge-note badge-err";
    }
  }

  // -------------------------------------------------------------------------
  // Prowlarr Search & Grab view
  // -------------------------------------------------------------------------

  function cleanTitleForSearch(title) {
    return title.replace(/\.[a-z0-9]{2,4}$/i, "").replace(/[._]+/g, " ").trim().slice(0, 120);
  }

  function openSearchWithQuery(rawTitle) {
    switchView("search");
    const cleaned = rawTitle ? cleanTitleForSearch(rawTitle) : "";
    $("prowlarrQueryInput").value = cleaned;
    $("prowlarrQueryInput").focus();
    if (cleaned.length >= 2) runProwlarrSearch(cleaned);
  }

  async function runProwlarrSearch(query) {
    const status = $("prowlarrSearchStatus");
    const tbody = $("prowlarrResultsBody");
    const source = $("searchSourceSelect").value || "all";
    status.textContent = `Searching (${source}) for "${query}"…`;
    tbody.textContent = "";
    const tr0 = document.createElement("tr");
    const td0 = document.createElement("td");
    td0.colSpan = 6;
    td0.className = "empty-cell";
    td0.textContent = "Querying indexers…";
    tr0.appendChild(td0);
    tbody.appendChild(tr0);

    try {
      const data = await apiJson(
        `/api/search?q=${encodeURIComponent(query)}&source=${encodeURIComponent(source)}`
      );
      const warnText = data.warnings && data.warnings.length ? ` (Warnings: ${data.warnings.join("; ")})` : "";
      status.textContent = `Found ${data.count} deduplicated torrent result(s) sorted by seeders.${warnText}`;
      tbody.textContent = "";
      if (!data.results.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 6;
        td.className = "empty-cell";
        td.textContent = "No torrent releases found.";
        tr.appendChild(td);
        tbody.appendChild(tr);
        return;
      }

      const frag = document.createDocumentFragment();
      data.results.forEach((item) => {
        const tr = document.createElement("tr");
        const tdTitle = document.createElement("td");
        tdTitle.className = "torrent-name";
        tdTitle.textContent = item.title;

        const tdSrc = document.createElement("td");
        const srcBadge = document.createElement("span");
        srcBadge.className = item.source === "jackett" ? "state-badge state-checking" : "state-badge state-downloading";
        srcBadge.textContent = (item.source || "prowlarr").toUpperCase();
        tdSrc.appendChild(srcBadge);

        const tdIdx = document.createElement("td");
        tdIdx.textContent = item.indexer;

        const tdSize = document.createElement("td");
        tdSize.textContent = formatMetricSize(item.size);

        const tdPeers = document.createElement("td");
        tdPeers.textContent = `${item.seeders} / ${item.leechers}`;

        const tdGrab = document.createElement("td");
        tdGrab.className = "col-actions";
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm btn-green";
        btn.textContent = "Grab";
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          btn.textContent = "Sending…";
          try {
            if (item.source === "jackett") {
              await apiJson("/api/jackett/grab", {
                method: "POST",
                body: JSON.stringify({ link: item.link, title: item.title, category: "" }),
              });
            } else {
              await apiJson("/api/prowlarr/grab", {
                method: "POST",
                body: JSON.stringify({ guid: item.guid, indexerId: item.indexerId, title: item.title }),
              });
            }
            btn.textContent = "Sent";
            showToast(`Grabbed "${item.title.slice(0, 48)}" via ${item.source || "prowlarr"}.`);
            setTimeout(fetchDashboard, 1200);
          } catch (err) {
            btn.disabled = false;
            btn.textContent = "Grab";
            showToast(`Grab failed: ${err.message}`);
          }
        });
        tdGrab.appendChild(btn);

        tr.append(tdTitle, tdSrc, tdIdx, tdSize, tdPeers, tdGrab);
        frag.appendChild(tr);
      });
      tbody.appendChild(frag);
    } catch (err) {
      status.textContent = `Search failed: ${err.message}`;
      tbody.textContent = "";
    }
  }

  // -------------------------------------------------------------------------
  // Activity & Indexers views (SQLite)
  // -------------------------------------------------------------------------

  async function loadDbOverview() {
    try {
      const data = await apiJson("/api/db/overview?limit=50");
      const s = data.stats || {};
      $("dbStatsSummary").textContent =
        `Database: ${s.db_file || "prowlarr_companion.db"} · ` +
        `Cached torrents: ${s.torrents_cached ?? 0} · ` +
        `Synced indexers: ${s.indexers_cached ?? 0} · ` +
        `History entries: ${s.history_entries ?? 0}`;

      const hBody = $("dbHistoryBody");
      hBody.textContent = "";
      if (!data.history || !data.history.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 6;
        td.className = "empty-cell";
        td.textContent = "No activity recorded yet.";
        tr.appendChild(td);
        hBody.appendChild(tr);
      } else {
        const frag = document.createDocumentFragment();
        data.history.forEach((row) => {
          const tr = document.createElement("tr");
          [row.timestamp, row.source, row.action, row.target, row.details || "—", row.status].forEach((val) => {
            const td = document.createElement("td");
            td.textContent = String(val);
            tr.appendChild(td);
          });
          frag.appendChild(tr);
        });
        hBody.appendChild(frag);
      }

      const iBody = $("dbIndexersBody");
      iBody.textContent = "";
      if (!data.indexers || !data.indexers.length) {
        const tr = document.createElement("tr");
        const td = document.createElement("td");
        td.colSpan = 4;
        td.className = "empty-cell";
        td.textContent = "No Prowlarr indexers synced yet. Configure Prowlarr in Settings.";
        tr.appendChild(td);
        iBody.appendChild(tr);
      } else {
        const frag = document.createDocumentFragment();
        data.indexers.forEach((idx) => {
          const tr = document.createElement("tr");
          const tdName = document.createElement("td");
          tdName.className = "torrent-name";
          tdName.textContent = idx.name;
          const tdProto = document.createElement("td");
          tdProto.textContent = idx.protocol || "—";
          const tdStatus = document.createElement("td");
          const badge = document.createElement("span");
          badge.className = !idx.enabled
            ? "state-badge state-paused"
            : idx.failing
              ? "state-badge state-error"
              : "state-badge state-seeding";
          badge.textContent = !idx.enabled ? "Disabled" : idx.failing ? "Failing" : "Healthy";
          tdStatus.appendChild(badge);
          const tdSync = document.createElement("td");
          tdSync.className = "sub-val";
          tdSync.textContent = idx.last_synced_at || "—";
          tr.append(tdName, tdProto, tdStatus, tdSync);
          frag.appendChild(tr);
        });
        iBody.appendChild(frag);
      }
    } catch (err) {
      $("dbStatsSummary").textContent = `Could not load SQLite overview: ${err.message}`;
    }
  }

  // -------------------------------------------------------------------------
  // Stalled Download Monitor (Prowlarr + Jackett)
  // -------------------------------------------------------------------------

  function renderStalledMonitor(sm) {
    const statusEl = $("stalledStatusText");
    const toggleBtn = $("btnToggleStalledPanel");
    const panel = $("stalledResultsPanel");
    const tbody = $("stalledResultsBody");
    const summary = sm.summary || {};
    const items = summary.items || [];

    const schedText = sm.enabled ? `Every ${sm.interval_min || 15} min` : "Disabled";
    const lastText = sm.last_run_at ? `Last check: ${sm.last_run_at}` : "Not run yet";
    const statsText = sm.last_run_at
      ? ` · Stalled: ${summary.checked ?? 0}, Rechecked: ${summary.rechecked ?? 0}, Alternatives: ${summary.alternatives_found ?? 0}, Prioritised: ${summary.prioritized ?? 0}`
      : "";
    statusEl.textContent = sm.running
      ? "Checking stalled downloads via Prowlarr & Jackett…"
      : `(${schedText}) · ${lastText}${statsText}`;

    const bannerEl = $("stalledStatusStrip");
    if (bannerEl) {
      bannerEl.classList.toggle("is-active", Boolean(sm.running));
    }

    const sideStalled = $("sideStalledStatus");
    if (sideStalled) {
      if (sm.running) {
        sideStalled.className = "badge-btn badge-warn";
        sideStalled.textContent = "Stalled Monitor: Checking…";
      } else if (sm.enabled) {
        sideStalled.className = "badge-btn badge-online";
        sideStalled.textContent = `Stalled Monitor: Every ${sm.interval_min || 15}m`;
      } else {
        sideStalled.className = "badge-btn badge-drive";
        sideStalled.textContent = "Stalled Monitor: Off";
      }
    }

    if (!items.length) {
      toggleBtn.classList.add("hidden");
      panel.classList.add("hidden");
      tbody.textContent = "";
      return;
    }

    toggleBtn.classList.remove("hidden");
    tbody.textContent = "";
    const frag = document.createDocumentFragment();
    items.forEach((it) => {
      const tr = document.createElement("tr");

      const tdName = document.createElement("td");
      tdName.className = "torrent-name";
      tdName.textContent = it.name;

      const tdRecheck = document.createElement("td");
      tdRecheck.textContent = it.rechecked ? "Yes" : "No";

      const alt = it.best_alternative;
      const tdAlt = document.createElement("td");
      if (alt) {
        const titleDiv = document.createElement("div");
        titleDiv.className = "torrent-name";
        titleDiv.textContent = alt.title;
        const metaDiv = document.createElement("div");
        metaDiv.className = "sub-val";
        metaDiv.textContent = `${(alt.source || "").toUpperCase()} · ${alt.indexer || "Indexer"} · ${formatMetricSize(alt.size)}`;
        tdAlt.append(titleDiv, metaDiv);
      } else {
        tdAlt.className = "sub-val";
        tdAlt.textContent = "No healthier alternative found";
      }

      const tdSeeds = document.createElement("td");
      tdSeeds.textContent = alt ? String(alt.seeders ?? 0) : "—";

      const tdAct = document.createElement("td");
      tdAct.className = "col-actions";
      if (it.auto_grabbed) {
        const span = document.createElement("span");
        span.className = "state-badge state-seeding";
        span.textContent = "Auto-Grabbed";
        tdAct.appendChild(span);
      } else if (alt) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "btn btn-sm btn-accent";
        btn.textContent = "Grab & Replace";
        btn.title = "Grab this replacement and remove the stalled torrent + partial files";
        btn.addEventListener("click", async () => {
          btn.disabled = true;
          btn.textContent = "Replacing…";
          try {
            await apiJson("/api/stalled/replace", {
              method: "POST",
              body: JSON.stringify({
                stalled_hash: it.hash,
                stalled_name: it.name,
                category: it.category || "",
                source: alt.source || "prowlarr",
                guid: alt.guid || "",
                indexerId: alt.indexerId || null,
                link: alt.link || "",
                title: alt.title || "",
              }),
            });
            btn.textContent = "Replaced";
            showToast(`Replaced "${it.name.slice(0, 40)}" via ${alt.source}.`);
            setTimeout(fetchDashboard, 1200);
          } catch (err) {
            btn.disabled = false;
            btn.textContent = "Grab & Replace";
            showToast(`Replace failed: ${err.message}`);
          }
        });
        tdAct.appendChild(btn);
      } else {
        tdAct.textContent = "—";
      }

      tr.append(tdName, tdRecheck, tdAlt, tdSeeds, tdAct);
      frag.appendChild(tr);
    });
    tbody.appendChild(frag);
  }

  function renderAutoPriorityStatus(ap) {
    const btn = $("btnAutoPrioritize");
    if (!btn) return;
    if (ap.queueing_disabled) {
      btn.title = "Auto-prioritise paused: enable Torrent Queueing in qBittorrent (Options -> BitTorrent)";
    } else if (ap.enabled) {
      const last = ap.last_run_at ? `Last check: ${ap.last_run_at}` : "Starting soon";
      btn.title = `Auto-prioritise ON (every ${ap.interval_sec || 30}s) · ${last} · Click to run now`;
    } else {
      btn.title = "Auto-prioritise OFF · Click to move active torrents above inactive and rank higher seeds first";
    }
  }

  async function runAutoPrioritize() {
    const btn = $("btnAutoPrioritize");
    btn.disabled = true;
    btn.textContent = "Prioritising…";
    try {
      const res = await apiJson("/api/torrents/prioritize", { method: "POST" });
      if (res.queued_count === 0) {
        showToast("No queued torrents found to prioritise.");
      } else if (res.already_optimal) {
        showToast(`Queue (${res.queued_count} torrent(s)) is already in optimal priority order.`);
      } else {
        showToast(`Prioritised ${res.reordered} queued torrent(s) (active first, highest seeds first).`);
      }
      await fetchDashboard();
    } catch (err) {
      showToast(`Prioritise failed: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Prioritise Queue";
    }
  }

  async function runStalledCheckNow() {
    const btn = $("btnCheckStalled");
    btn.disabled = true;
    btn.textContent = "Checking…";
    try {
      const res = await apiJson("/api/stalled/run", { method: "POST" });
      renderStalledMonitor(res);
      if (res.summary && res.summary.items && res.summary.items.length) {
        $("stalledResultsPanel").classList.remove("hidden");
        $("btnToggleStalledPanel").textContent = "Hide Results";
      }
      const s = res.summary || {};
      showToast(
        s.error
          ? `Stalled check error: ${s.error}`
          : `Checked ${s.checked ?? 0} stalled torrent(s); ${s.alternatives_found ?? 0} alternative(s) found.`
      );
    } catch (err) {
      showToast(`Stalled check failed: ${err.message}`);
    } finally {
      btn.disabled = false;
      btn.textContent = "Check Stalled Now";
    }
  }

  // -------------------------------------------------------------------------
  // Polling & Event wiring
  // -------------------------------------------------------------------------

  function scheduleNextPoll() {
    clearTimeout(state.timerId);
    if (!$("autoRefreshToggle").checked) return;
    state.timerId = setTimeout(fetchDashboard, Math.max(2, state.refreshSec) * 1000);
  }

  function wireEvents() {
    document.querySelectorAll(".nav-item").forEach((btn) => {
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    });

    document.querySelectorAll(".filter-btn").forEach((btn) => {
      btn.addEventListener("click", () => {
        document.querySelectorAll(".filter-btn").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        state.filter = btn.dataset.filter;
        renderTable();
      });
    });

    $("searchInput").addEventListener("input", (e) => {
      state.search = e.target.value;
      if ($("globalSearchInput") && $("globalSearchInput").value !== e.target.value) {
        $("globalSearchInput").value = e.target.value;
      }
      renderTable();
    });
    if ($("globalSearchInput")) {
      $("globalSearchInput").addEventListener("input", (e) => {
        const val = e.target.value;
        if (state.view === "torrents") {
          state.search = val;
          if ($("searchInput")) $("searchInput").value = val;
          renderTable();
        } else if (state.view === "search") {
          if ($("prowlarrQueryInput")) $("prowlarrQueryInput").value = val;
        } else {
          applyGlobalTableFilter(val);
        }
      });
      $("globalSearchInput").addEventListener("keydown", (e) => {
        if (e.key === "Enter" && state.view === "search") {
          e.preventDefault();
          const q = e.target.value.trim();
          if (q.length >= 2) runProwlarrSearch(q);
        }
      });
    }
    if ($("openAboutBtn")) {
      $("openAboutBtn").addEventListener("click", () => $("aboutModal").showModal());
    }
    $("categorySelect").addEventListener("change", (e) => {
      state.category = e.target.value;
      renderTable();
    });
    $("sortSelect").addEventListener("change", (e) => {
      state.sort = e.target.value;
      renderTable();
    });
    $("autoRefreshToggle").addEventListener("change", () => {
      if ($("autoRefreshToggle").checked) fetchDashboard();
      else clearTimeout(state.timerId);
    });

    $("btnRefresh").addEventListener("click", () => {
      fetchDashboard();
      if (state.view === "activity" || state.view === "indexers") loadDbOverview();
    });

    $("btnAutoPrioritize").addEventListener("click", runAutoPrioritize);
    $("btnCheckStalled").addEventListener("click", runStalledCheckNow);
    if ($("sideStalledStatus")) {
      $("sideStalledStatus").addEventListener("click", runStalledCheckNow);
    }
    $("btnToggleStalledPanel").addEventListener("click", () => {
      const panel = $("stalledResultsPanel");
      const hidden = panel.classList.toggle("hidden");
      $("btnToggleStalledPanel").textContent = hidden ? "Show Results" : "Hide Results";
    });

    $("settingsForm").addEventListener("submit", saveSettings);
    $("btnTestQb").addEventListener("click", testQbConnection);
    $("btnTestProwlarr").addEventListener("click", testProwlarrConnection);
    $("btnTestJackett").addEventListener("click", testJackettConnection);
    $("btnTestFlare").addEventListener("click", testFlareConnection);

    $("cleanerForm").addEventListener("submit", fetchCleanerPreview);
    $("btnCleanerSelectAll").addEventListener("click", () => {
      state.cleanerSelected = new Set(state.cleanerMatches.map((t) => t.hash));
      renderCleanerTable();
    });
    $("btnCleanerDeselectAll").addEventListener("click", () => {
      state.cleanerSelected.clear();
      renderCleanerTable();
    });
    $("cleanerSelectAllCb").addEventListener("change", (e) => {
      if (e.target.checked) state.cleanerSelected = new Set(state.cleanerMatches.map((t) => t.hash));
      else state.cleanerSelected.clear();
      renderCleanerTable();
    });
    $("btnCleanerDelete").addEventListener("click", () => {
      const hashes = Array.from(state.cleanerSelected);
      if (!hashes.length) {
        showToast("No torrents are selected for deletion.");
        return;
      }
      const totalBytes = state.cleanerMatches
        .filter((t) => state.cleanerSelected.has(t.hash))
        .reduce((acc, t) => acc + (t.size || 0), 0);
      const delFiles = $("cleanerDeleteFiles").checked;
      const summary = `Clear ${hashes.length} matched torrent(s) (${formatMetricSize(totalBytes)}) via QBT Cleaner?`;
      openDeleteModal(hashes, summary, "cleaner", delFiles);
    });

    $("partsScanForm").addEventListener("submit", scanPartFiles);
    $("btnPartsSelectAll").addEventListener("click", () => {
      state.partsSelected = new Set(state.partsMatches.map((f) => f.path));
      renderPartsTable();
    });
    $("btnPartsDeselectAll").addEventListener("click", () => {
      state.partsSelected.clear();
      renderPartsTable();
    });
    $("partsSelectAllCb").addEventListener("change", (e) => {
      if (e.target.checked) state.partsSelected = new Set(state.partsMatches.map((f) => f.path));
      else state.partsSelected.clear();
      renderPartsTable();
    });
    $("btnPartsTrim").addEventListener("click", () => {
      const paths = Array.from(state.partsSelected);
      if (!paths.length) {
        showToast("No .part/.parts files are selected.");
        return;
      }
      const totalBytes = state.partsMatches
        .filter((f) => state.partsSelected.has(f.path))
        .reduce((acc, f) => acc + (f.size || 0), 0);
      const summary = `Permanently delete ${paths.length} orphaned item(s) (${formatMetricSize(totalBytes)}) from disk?`;
      openDeleteModal(paths, summary, "parts", false);
    });

    $("prowlarrSearchForm").addEventListener("submit", (e) => {
      e.preventDefault();
      const q = $("prowlarrQueryInput").value.trim();
      if (q.length >= 2) runProwlarrSearch(q);
    });

    $("selectAllCheckbox").addEventListener("change", (e) => {
      const visible = getFilteredTorrents();
      if (e.target.checked) visible.forEach((t) => state.selected.add(t.hash));
      else visible.forEach((t) => state.selected.delete(t.hash));
      renderTable();
    });

    $("btnClearSelection").addEventListener("click", () => {
      state.selected.clear();
      renderTable();
    });

    document.querySelectorAll("[data-bulk]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const hashes = Array.from(state.selected);
        if (!hashes.length) return;
        const action = btn.dataset.bulk;
        if (action === "delete") openDeleteModal(hashes, "");
        else runAction(action, hashes);
      });
    });

    $("btnConfirmDelete").addEventListener("click", async () => {
      const hashes = state.pendingDeleteHashes;
      const source = state.pendingDeleteSource;
      const deleteFiles = $("deleteFilesCheckbox").checked;
      $("deleteModal").close();
      if (!hashes.length) return;
      if (source === "parts") await runPartsTrim(hashes);
      else if (source === "cleaner") await runCleanerDelete(hashes, deleteFiles);
      else await runAction("delete", hashes, deleteFiles);
    });

    document.querySelectorAll("[data-close]").forEach((btn) => {
      btn.addEventListener("click", () => $(btn.dataset.close).close());
    });
    document.querySelectorAll("dialog.app-dialog").forEach((dlg) => {
      dlg.addEventListener("click", (e) => {
        const cb = dlg.getAttribute("closedby");
        if (cb === "closerequest" || cb === "none") return;
        if (e.target === dlg) dlg.close();
      });
    });

    // Browser tab reuse & wake-up coordination
    window.name = "prowlarr_companion_ui";
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) checkServerInstanceHeartbeat();
    });
    window.addEventListener("focus", () => {
      checkServerInstanceHeartbeat();
    });
    if (typeof BroadcastChannel === "function") {
      try {
        const ch = new BroadcastChannel("arr_companion_prowlarr");
        ch.addEventListener("message", (ev) => {
          if (ev.data && ev.data.type === "tab_opened") {
            checkServerInstanceHeartbeat();
          }
        });
        ch.postMessage({ type: "tab_opened", ts: Date.now() });
      } catch (_) {}
    }
    setInterval(() => {
      if (!$("autoRefreshToggle").checked) checkServerInstanceHeartbeat();
    }, 2500);
  }

  wireEvents();
  fetchDashboard();
})();
