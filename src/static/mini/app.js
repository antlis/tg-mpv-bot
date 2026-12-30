(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp;
  const initData = tg ? tg.initData : "";
  const $ = (id) => document.getElementById(id);

  const VIEW_KEY = "tg-mpv-bot:view";
  const GRID_COLS_KEY = "tg-mpv-bot:grid-cols";
  const PAGE_SIZE_KEY = "tg-mpv-bot:page-size";
  const THEME_KEY = "tg-mpv-bot:theme";
  const DEFAULT_PAGE_SIZE = 24;
  const DEFAULT_GRID_COLS = 2;
  const PAGE_SIZE_OPTIONS = [8, 12, 24, 48, 96];
  const GRID_COL_OPTIONS = [2, 3, 4];
  const METADATA_POLL_MS = 5000;

  const app = $("app");
  const outside = $("outside");
  const outsideTitle = $("outside-title");
  const outsideText = $("outside-text");
  const searchInput = $("search");
  const categoriesEl = $("categories");
  const listEl = $("library-list");
  const emptyEl = $("library-empty");
  const countEl = $("library-count");
  const genreFilterEl = $("genre-filter");
  const sortOrderEl = $("sort-order");
  const metadataStatusEl = $("metadata-status");
  const pagerEl = $("pager");
  const pagePrevBtn = $("page-prev");
  const pageNextBtn = $("page-next");
  const pageInfoEl = $("page-info");
  const viewListBtn = $("view-list");
  const viewGridBtn = $("view-grid");
  const toastEl = $("toast");
  const seekEl = $("seek");
  const nowTitle = $("now-title");
  const nowSub = $("now-sub");
  const nowStatus = $("now-status");
  const nowPosition = $("now-position");
  const nowDuration = $("now-duration");
  const toggleBtn = $("toggle-btn");
  const nowThumb = $("now-thumb");
  const tracksEl = $("tracks");
  const audioTrackLabel = $("audio-track-label");
  const subTrackLabel = $("sub-track-label");
  const audioTrackEl = $("audio-track");
  const subTrackEl = $("sub-track");
  const urlInput = $("url-input");
  const urlPlayBtn = $("url-play");
  const historySearch = $("history-search");
  const historyList = $("history-list");
  const historyEmpty = $("history-empty");
  const tabLibrary = $("tab-library");
  const tabHistory = $("tab-history");
  const panelLibrary = $("panel-library");
  const panelHistory = $("panel-history");
  const mainView = $("main-view");
  const settingsBtn = $("settings-btn");
  const settingsView = $("settings-view");
  const settingsBack = $("settings-back");
  const themeSelect = $("theme-select");
  const gridColsEl = $("grid-cols");
  const pageSizeEl = $("page-size");
  const muteBtn = $("mute-btn");
  const recordBtn = $("record-btn");
  const nightBtn = $("night-btn");
  const PLACEHOLDER_ART = "/mini/art/placeholder";

  let playlists = [];
  let categories = [];
  let activeCategory = "All";
  let activeGenre = "";
  let sortOrder = "name-asc";
  let viewMode = readViewMode();
  let gridCols = readNumberSetting(GRID_COLS_KEY, DEFAULT_GRID_COLS, GRID_COL_OPTIONS);
  let pageSize = readNumberSetting(PAGE_SIZE_KEY, DEFAULT_PAGE_SIZE, PAGE_SIZE_OPTIONS);
  let theme = readTheme();
  let currentPage = 1;
  let metadataWarming = false;
  let metadataTimer = null;
  let metadataInFlight = false;
  let statusData = null;
  let statusInFlight = false;
  let statusQueued = false;
  let statusAbort = null;
  let statusRequestId = 0;
  let seekDragging = false;
  let toastTimer = null;
  let pendingPlayback = null;
  let tracksSignature = "";
  let historyItems = [];

  function readViewMode() {
    try {
      return window.localStorage.getItem(VIEW_KEY) === "grid" ? "grid" : "list";
    } catch (_) {
      return "list";
    }
  }

  function saveViewMode(mode) {
    try {
      window.localStorage.setItem(VIEW_KEY, mode);
    } catch (_) {
      // Private/embedded WebViews may disable storage; the toggle still works for this session.
    }
  }

  function readNumberSetting(key, fallback, allowed) {
    try {
      const value = Number(window.localStorage.getItem(key));
      return allowed.includes(value) ? value : fallback;
    } catch (_) {
      return fallback;
    }
  }

  function saveNumberSetting(key, value) {
    try {
      window.localStorage.setItem(key, String(value));
    } catch (_) {
      // Private/embedded WebViews may disable storage; the setting still applies for this session.
    }
  }

  function readTheme() {
    const current = document.documentElement.dataset.theme;
    if (current === "light" || current === "dark") return current;
    try {
      const saved = window.localStorage.getItem(THEME_KEY);
      if (saved === "light" || saved === "dark") return saved;
    } catch (_) {
      // fall through to the system preference
    }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  }

  function applyTheme(next, persist = false) {
    theme = next === "dark" ? "dark" : "light";
    document.documentElement.dataset.theme = theme;
    if (persist) {
      try {
        window.localStorage.setItem(THEME_KEY, theme);
      } catch (_) {
        // Private/embedded WebViews may disable storage.
      }
    }
    const meta = document.querySelector('meta[name="theme-color"]');
    if (meta) meta.setAttribute("content", theme === "dark" ? "#0f1115" : "#f4f6fb");
    if (themeSelect) themeSelect.value = theme;
  }

  function renderNightButton(on) {
    if (!nightBtn) return;
    nightBtn.textContent = on ? "☀ Day" : "🌙 Night";
    nightBtn.classList.toggle("active", Boolean(on));
    nightBtn.setAttribute("aria-pressed", String(Boolean(on)));
  }

  function syncSettingsControls() {
    if (themeSelect) themeSelect.value = theme;
    if (gridColsEl) gridColsEl.value = String(gridCols);
    if (pageSizeEl) pageSizeEl.value = String(pageSize);
  }

  function showSettings(open) {
    if (!mainView || !settingsView) return;
    mainView.hidden = open;
    settingsView.hidden = !open;
    if (settingsBtn) settingsBtn.setAttribute("aria-expanded", String(open));
    if (open) window.scrollTo(0, 0);
  }

  function applyViewMode() {
    listEl.classList.toggle("grid", viewMode === "grid");
    listEl.style.setProperty("--grid-cols", String(gridCols));
    [viewListBtn, viewGridBtn].forEach((button) => {
      const active = button === (viewMode === "grid" ? viewGridBtn : viewListBtn);
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    });
  }

  function setViewMode(mode) {
    viewMode = mode === "grid" ? "grid" : "list";
    saveViewMode(viewMode);
    applyViewMode();
    renderLibrary();
  }

  function setActiveTab(tab) {
    const isLibrary = tab !== "history";
    tabLibrary.classList.toggle("active", isLibrary);
    tabHistory.classList.toggle("active", !isLibrary);
    tabLibrary.setAttribute("aria-selected", String(isLibrary));
    tabHistory.setAttribute("aria-selected", String(!isLibrary));
    tabLibrary.tabIndex = isLibrary ? 0 : -1;
    tabHistory.tabIndex = isLibrary ? -1 : 0;
    panelLibrary.hidden = !isLibrary;
    panelHistory.hidden = isLibrary;
  }

  function showOutside(title, text) {
    app.hidden = true;
    outside.hidden = false;
    outsideTitle.textContent = title;
    outsideText.textContent = text;
  }

  function toast(message, isError = false) {
    toastEl.textContent = message;
    toastEl.classList.toggle("error", isError);
    toastEl.hidden = false;
    window.clearTimeout(toastTimer);
    toastTimer = window.setTimeout(() => {
      toastEl.hidden = true;
    }, isError ? 3600 : 2200);
  }

  function setPendingPlayback(title) {
    pendingPlayback = { title: title || "Starting…", until: Date.now() + 20000, epoch: null };
    statusData = null;
    renderStatus();
  }

  function clearPendingPlayback() {
    pendingPlayback = null;
  }

  function setThumb(src) {
    const next = src || PLACEHOLDER_ART;
    if (nowThumb.getAttribute("src") !== next) {
      nowThumb.src = next;
    }
  }

  nowThumb.addEventListener("error", () => {
    if (nowThumb.getAttribute("src") !== PLACEHOLDER_ART) {
      nowThumb.src = PLACEHOLDER_ART;
    }
  });

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {}, {
      "X-Telegram-Init-Data": initData,
    });
    const init = Object.assign({ cache: "no-store" }, options, { headers });
    if (init.body) {
      headers["Content-Type"] = "application/json";
    }
    const response = await fetch(path, init);
    let payload = null;
    try {
      payload = await response.json();
    } catch (_) {
      payload = null;
    }
    if (!response.ok || !payload || payload.ok === false) {
      const error = new Error(
        payload && payload.error ? payload.error : `HTTP ${response.status}`
      );
      error.status = response.status;
      throw error;
    }
    return payload;
  }

  function formatTime(seconds) {
    if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) {
      return "0:00";
    }
    const total = Math.max(0, Math.floor(Number(seconds)));
    const h = Math.floor(total / 3600);
    const m = Math.floor((total % 3600) / 60);
    const s = total % 60;
    if (h > 0) {
      return `${h}:${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}`;
    }
    return `${m}:${String(s).padStart(2, "0")}`;
  }

  function setControlsEnabled(enabled) {
    document.querySelectorAll("[data-ctl]").forEach((button) => {
      button.disabled = !enabled;
    });
    if (nightBtn) nightBtn.disabled = !enabled;
  }

  function renderStatus() {
    const data = statusData;
    if (pendingPlayback && Date.now() < pendingPlayback.until) {
      nowTitle.textContent = pendingPlayback.title;
      nowSub.textContent = "Starting playback…";
      nowStatus.textContent = "Loading";
      nowStatus.classList.add("idle");
      toggleBtn.textContent = "⏸";
      if (muteBtn) muteBtn.textContent = "🔇 Mute";
      renderNightButton(Boolean(statusData && statusData.video_night));
      if (recordBtn) {
        recordBtn.textContent = "⏺ Rec";
        recordBtn.classList.remove("active");
      }
      nowPosition.textContent = "0:00";
      nowDuration.textContent = "0:00";
      if (!seekDragging) seekEl.value = "0";
      seekEl.disabled = true;
      setThumb(PLACEHOLDER_ART);
      setControlsEnabled(false);
      renderTracks(null);
      return;
    }
    if (pendingPlayback) pendingPlayback = null;

    const title = data && (data.title || data.icy || (data.media && data.media.title));
    const queue = data && data.queue;

    if (!data || !title) {
      nowTitle.textContent = queue ? queueTitle(queue) : "Nothing playing";
      nowSub.textContent = "";
      nowStatus.textContent = "Idle";
      nowStatus.classList.add("idle");
      toggleBtn.textContent = "▶";
      if (muteBtn) muteBtn.textContent = "🔇 Mute";
      renderNightButton(false);
      if (recordBtn) {
        recordBtn.textContent = "⏺ Rec";
        recordBtn.classList.remove("active");
      }
      nowPosition.textContent = "0:00";
      nowDuration.textContent = "0:00";
      if (!seekDragging) seekEl.value = "0";
      seekEl.disabled = true;
      setThumb(PLACEHOLDER_ART);
      setControlsEnabled(false);
      renderTracks(null);
      return;
    }

    nowTitle.textContent = title;
    const parts = [];
    if (data.paused) parts.push("Paused");
    if (data.mute) parts.push("Muted");
    if (data.volume !== null && data.volume !== undefined) {
      parts.push(`Vol ${Math.round(Number(data.volume))}%`);
    }
    if (queue) parts.push(`Queue ${queue.position + 1}/${queue.count}`);
    nowSub.textContent = parts.join(" · ");
    nowStatus.textContent = data.paused ? "Paused" : "Playing";
    nowStatus.classList.toggle("idle", Boolean(data.paused));
    toggleBtn.textContent = data.paused ? "▶" : "⏸";
    if (muteBtn) muteBtn.textContent = data.mute ? "🔊 Unmute" : "🔇 Mute";
    renderNightButton(Boolean(data.video_night));
    if (recordBtn) {
      const recording = Boolean(data.recording);
      recordBtn.textContent = recording ? "⏹ Stop" : "⏺ Rec";
      recordBtn.classList.toggle("active", recording);
    }
    setThumb(data.media && data.media.poster ? data.media.poster : PLACEHOLDER_ART);
    renderTracks(data.tracks);

    const position = Number(data.position || 0);
    const duration = Number(data.duration || 0);
    nowPosition.textContent = formatTime(position);
    nowDuration.textContent = duration > 0 ? formatTime(duration) : "Live";
    seekEl.disabled = !(duration > 0);
    if (!seekDragging && duration > 0) {
      const percent = Math.max(0, Math.min(100, (position / duration) * 100));
      seekEl.value = String(Math.round(percent * 10));
    }
    setControlsEnabled(true);
  }

  function renderTracks(tracks) {
    const audio = tracks && Array.isArray(tracks.audio) ? tracks.audio : [];
    const subs = tracks && Array.isArray(tracks.sub) ? tracks.sub : [];
    const showAudio = audio.length > 1;
    const showSubs = subs.length > 0;
    tracksEl.hidden = !showAudio && !showSubs;
    audioTrackLabel.hidden = !showAudio;
    subTrackLabel.hidden = !showSubs;
    const signature = JSON.stringify({ audio, subs });
    if (signature === tracksSignature) return;
    tracksSignature = signature;
    audioTrackEl.replaceChildren();
    audio.forEach((track) => {
      const option = document.createElement("option");
      option.value = String(track.id);
      option.textContent = track.label || `Track ${track.id}`;
      option.selected = Boolean(track.selected);
      audioTrackEl.appendChild(option);
    });
    subTrackEl.replaceChildren();
    const off = document.createElement("option");
    off.value = "no";
    off.textContent = "Off";
    off.selected = !subs.some((track) => track.selected);
    subTrackEl.appendChild(off);
    subs.forEach((track) => {
      const option = document.createElement("option");
      option.value = String(track.id);
      option.textContent = track.label || `Subtitle ${track.id}`;
      option.selected = Boolean(track.selected);
      subTrackEl.appendChild(option);
    });
  }

  function queueTitle(queue) {
    return `Queue ${queue.position + 1}/${queue.count}`;
  }

  async function refreshStatus({ force = false } = {}) {
    if (statusInFlight && !force) {
      statusQueued = true;
      return;
    }
    if (force && statusAbort) statusAbort.abort();
    const requestId = ++statusRequestId;
    const controller = new AbortController();
    statusAbort = controller;
    statusInFlight = true;
    statusQueued = false;
    const timeout = window.setTimeout(() => controller.abort(), 8000);
    try {
      const data = await api("api/status", { signal: controller.signal });
      if (requestId !== statusRequestId) return;
      if (pendingPlayback && Date.now() < pendingPlayback.until) {
        if (
          pendingPlayback.epoch !== null &&
          data &&
          data.playing &&
          data.epoch === pendingPlayback.epoch
        ) {
          pendingPlayback = null;
        }
      } else if (pendingPlayback) {
        pendingPlayback = null;
      }
      if (!pendingPlayback) statusData = data;
    } catch (err) {
      if (requestId !== statusRequestId) return;
      if (err.name !== "AbortError" && err.status !== 503) {
        console.warn("status failed:", err.message);
      }
      statusData = null;
      if (pendingPlayback && Date.now() >= pendingPlayback.until) pendingPlayback = null;
    } finally {
      window.clearTimeout(timeout);
      if (requestId === statusRequestId) {
        statusAbort = null;
        statusInFlight = false;
        renderStatus();
        if (statusQueued) {
          statusQueued = false;
          refreshStatus();
        }
      }
    }
  }

  async function ctl(action, extra = {}, announce = true) {
    try {
      const data = await api("api/ctl", {
        method: "POST",
        body: JSON.stringify(Object.assign({ action }, extra)),
      });
      if (announce) {
        if (action === "snap") toast("📸 Screenshot sent");
        else if (action === "record") {
          toast(data.recording ? "⏺ Recording started" : "⏹ Recording stopped");
        } else toast(actionLabel(action));
      }
      await refreshStatus({ force: true });
      return true;
    } catch (err) {
      toast(err.message || "Control failed", true);
      return false;
    }
  }

  async function toggleNightMode() {
    const ok = await ctl("video_night", {}, false);
    if (ok) {
      toast(statusData && statusData.video_night ? "🌙 Video night mode" : "☀ Day mode");
    }
  }

  function actionLabel(action) {
    const labels = {
      prev: "Previous",
      next: "Next",
      back: "−10 seconds",
      fwd: "+30 seconds",
      toggle: "Play / pause",
      volup: "Volume up",
      voldown: "Volume down",
      mute: "Mute toggled",
      snap: "Screenshot sent",
      record: "Recording toggled",
      night: "Night mode toggled",
      video_night: "Video night mode toggled",
      stop: "Stopped",
    };
    return labels[action] || action;
  }

  async function playRequest(body, title) {
    setPendingPlayback(title);
    try {
      const data = await api("api/play", {
        method: "POST",
        body: JSON.stringify(body),
      });
      if (pendingPlayback) pendingPlayback.epoch = data.epoch ?? null;
      toast(`▶ ${data.title || title || "Playing"}`);
      await refreshStatus();
      if (body.url || body.history_id) {
        await refreshHistory();
      }
    } catch (err) {
      clearPendingPlayback();
      toast(err.message || "Playback failed", true);
      await refreshStatus();
    }
  }

  function playPlaylist(id, title) {
    return playRequest({ id }, title);
  }

  async function removeHistory(item) {
    try {
      await api("api/history/delete", {
        method: "POST",
        body: JSON.stringify({ history_id: item.id }),
      });
      toast("Removed from history");
      await refreshHistory();
    } catch (err) {
      toast(err.message || "Remove failed", true);
    }
  }

  async function refreshHistory() {
    try {
      const data = await api("api/history");
      historyItems = Array.isArray(data.history) ? data.history : [];
    } catch (err) {
      console.warn("history failed:", err.message);
      historyItems = [];
    }
    renderHistory();
  }

  function renderHistory() {
    const query = historySearch ? historySearch.value.trim().toLowerCase() : "";
    const items = historyItems.filter((item) => {
      if (!query) return true;
      return [item.name, item.url, item.kind].join(" ").toLowerCase().includes(query);
    });
    historyList.replaceChildren();
    historyEmpty.hidden = items.length > 0;
    historyEmpty.textContent = query ? "No history matches." : "No history yet.";
    items.forEach((item) => {
      const row = document.createElement("div");
      row.className = "history-item";
      const play = document.createElement("button");
      play.type = "button";
      play.className = "history-play";
      if (item.thumb) {
        const img = document.createElement("img");
        img.className = "history-thumb";
        img.src = item.thumb;
        img.alt = "";
        img.loading = "lazy";
        img.addEventListener("error", () => {
          img.src = PLACEHOLDER_ART;
        });
        play.appendChild(img);
      }
      const copy = document.createElement("span");
      copy.className = "history-copy";
      const name = document.createElement("span");
      name.className = "history-name";
      name.textContent = item.name || item.url || "Untitled";
      const meta = document.createElement("span");
      meta.className = "history-meta";
      const kind = item.kind === "url" ? "Link" : item.kind === "playlist" ? "Playlist" : "File";
      meta.textContent = item.pos > 0 ? `${kind} · resume ${formatTime(item.pos)}` : kind;
      copy.append(name, meta);
      play.appendChild(copy);
      play.addEventListener("click", () => {
        playRequest({ history_id: item.id }, item.name || item.url);
      });
      const remove = document.createElement("button");
      remove.type = "button";
      remove.className = "history-remove";
      remove.textContent = "✕";
      remove.title = "Remove from history";
      remove.setAttribute("aria-label", `Remove ${name.textContent} from history`);
      remove.addEventListener("click", () => {
        removeHistory(item);
      });
      row.append(play, remove);
      historyList.appendChild(row);
    });
  }

  function categoryCount(category) {
    if (category === "All") return playlists.length;
    return playlists.filter((item) => item.category === category).length;
  }

  function renderCategories() {
    categoriesEl.replaceChildren();
    ["All", ...categories].forEach((category) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "chip";
      button.setAttribute("role", "tab");
      button.setAttribute("aria-selected", String(category === activeCategory));
      if (category === activeCategory) button.classList.add("active");
      button.textContent = `${category} (${categoryCount(category)})`;
      button.addEventListener("click", () => {
        activeCategory = category;
        searchInput.value = "";
        activeGenre = "";
        currentPage = 1;
        renderCategories();
        renderGenres();
        renderLibrary();
      });
      categoriesEl.appendChild(button);
    });
  }

  function renderGenres() {
    const genres = new Set();
    playlists.forEach((item) => {
      if (Array.isArray(item.genres)) {
        item.genres.forEach((genre) => {
          if (genre) genres.add(genre);
        });
      }
    });
    const options = Array.from(genres).sort((a, b) => a.localeCompare(b));
    if (activeGenre && !genres.has(activeGenre)) activeGenre = "";
    genreFilterEl.replaceChildren();
    const all = document.createElement("option");
    all.value = "";
    all.textContent = "All genres";
    genreFilterEl.appendChild(all);
    options.forEach((genre) => {
      const option = document.createElement("option");
      option.value = genre;
      option.textContent = genre;
      genreFilterEl.appendChild(option);
    });
    genreFilterEl.value = activeGenre;
    genreFilterEl.hidden = options.length === 0;
  }

  function categoryIcon(category) {
    const key = String(category || "").toLowerCase();
    if (key.includes("cartoon") || key.includes("animation")) return "🎨";
    if (key.includes("show") || key.includes("series")) return "📺";
    if (key.includes("tutorial")) return "🎓";
    if (key.includes("movie") || key.includes("film")) return "🎬";
    return "📁";
  }

  function itemTitle(item) {
    return item.title || item.display || item.name || "";
  }

  function itemMeta(item) {
    const parts = [];
    if (item.year) parts.push(String(item.year));
    if (item.rating) parts.push(`★ ${Number(item.rating).toFixed(1)}`);
    if (item.subcategory) {
      parts.push(`${item.category} / ${item.subcategory}`);
    } else if (item.category) {
      parts.push(item.category);
    }
    return parts.join(" · ");
  }

  function itemSearchText(item) {
    return [
      item.title,
      item.display,
      item.name,
      item.category,
      item.subcategory || "",
      Array.isArray(item.genres) ? item.genres.join(" ") : "",
    ]
      .join(" ")
      .toLowerCase();
  }

  function compareNames(a, b) {
    return itemTitle(a).localeCompare(itemTitle(b), undefined, { sensitivity: "base" });
  }

  function sortItems(items) {
    const sorted = items.slice();
    switch (sortOrder) {
      case "name-desc":
        sorted.sort((a, b) => compareNames(b, a));
        break;
      case "category":
        sorted.sort(
          (a, b) =>
            String(a.category || "").localeCompare(String(b.category || "")) ||
            compareNames(a, b)
        );
        break;
      case "year-desc":
        sorted.sort(
          (a, b) => (Number(b.year) || 0) - (Number(a.year) || 0) || compareNames(a, b)
        );
        break;
      case "rating-desc":
        sorted.sort(
          (a, b) => (Number(b.rating) || 0) - (Number(a.rating) || 0) || compareNames(a, b)
        );
        break;
      default:
        sorted.sort(compareNames);
    }
    return sorted;
  }

  function filteredItems() {
    const query = searchInput.value.trim().toLowerCase();
    const items = playlists.filter((item) => {
      if (activeCategory !== "All" && item.category !== activeCategory) return false;
      if (
        activeGenre &&
        !(Array.isArray(item.genres) && item.genres.includes(activeGenre))
      ) {
        return false;
      }
      if (!query) return true;
      return itemSearchText(item).includes(query);
    });
    return sortItems(items);
  }

  function createPlaylistButton(item) {
    const button = document.createElement("button");
    button.type = "button";
    button.className = "playlist";

    if (viewMode === "grid") {
      button.classList.add("grid-card");
      const poster = document.createElement("span");
      poster.className = "playlist-poster";
      if (item.poster) {
        const img = document.createElement("img");
        img.src = item.poster;
        img.alt = "";
        img.loading = "lazy";
        img.decoding = "async";
        img.addEventListener("error", () => {
          img.remove();
          poster.textContent = categoryIcon(item.category);
        });
        poster.appendChild(img);
      } else {
        poster.textContent = categoryIcon(item.category);
      }

      const title = document.createElement("span");
      title.className = "playlist-title";
      title.textContent = itemTitle(item);

      const meta = document.createElement("span");
      meta.className = "playlist-meta";
      meta.textContent = itemMeta(item);

      button.append(poster, title, meta);
      if (item.overview) {
        const overview = document.createElement("span");
        overview.className = "playlist-overview";
        overview.textContent = item.overview;
        button.appendChild(overview);
      }
    } else {
      const copy = document.createElement("span");
      copy.className = "playlist-copy";

      const title = document.createElement("span");
      title.className = "playlist-title";
      title.textContent = itemTitle(item);

      const meta = document.createElement("span");
      meta.className = "playlist-meta";
      meta.textContent = itemMeta(item);

      copy.append(title, meta);

      const play = document.createElement("span");
      play.className = "playlist-play";
      play.setAttribute("aria-hidden", "true");
      play.textContent = "▶";

      button.append(copy, play);
    }

    button.addEventListener("click", () => playPlaylist(item.id, itemTitle(item)));
    return button;
  }

  function renderLibrary() {
    const filtered = filteredItems();
    const totalPages = Math.max(1, Math.ceil(filtered.length / pageSize));
    currentPage = Math.max(1, Math.min(currentPage, totalPages));
    const start = (currentPage - 1) * pageSize;
    const pageItems = filtered.slice(start, start + pageSize);

    listEl.replaceChildren();
    countEl.textContent = `${filtered.length} of ${playlists.length}`;
    emptyEl.hidden = filtered.length > 0;
    pagerEl.hidden = totalPages <= 1;
    pageInfoEl.textContent = `Page ${currentPage} / ${totalPages}`;
    pagePrevBtn.disabled = currentPage <= 1;
    pageNextBtn.disabled = currentPage >= totalPages;

    const fragment = document.createDocumentFragment();
    pageItems.forEach((item) => fragment.appendChild(createPlaylistButton(item)));
    listEl.appendChild(fragment);
  }

  function updateMetadataStatus() {
    metadataStatusEl.hidden = !metadataWarming;
  }

  function scheduleMetadataRefresh() {
    if (!metadataWarming || metadataTimer) return;
    metadataTimer = window.setTimeout(refreshMetadata, METADATA_POLL_MS);
  }

  async function refreshMetadata() {
    metadataTimer = null;
    if (metadataInFlight) {
      scheduleMetadataRefresh();
      return;
    }
    metadataInFlight = true;
    try {
      const data = await api("api/metadata");
      metadataWarming = Boolean(data.metadata_warming);
      const updates = data.metadata && typeof data.metadata === "object" ? data.metadata : {};
      let changed = false;
      playlists.forEach((item) => {
        const meta = updates[item.id];
        if (!meta) return;
        const genres = Array.isArray(meta.genres) ? meta.genres : [];
        if (
          item.title !== meta.title ||
          item.year !== meta.year ||
          item.overview !== meta.overview ||
          item.rating !== meta.rating ||
          item.poster !== meta.poster ||
          JSON.stringify(item.genres || []) !== JSON.stringify(genres)
        ) {
          item.title = meta.title;
          item.year = meta.year;
          item.overview = meta.overview;
          item.rating = meta.rating;
          item.poster = meta.poster;
          item.genres = genres;
          changed = true;
        }
      });
      if (changed) {
        const scrollY = window.scrollY;
        renderGenres();
        renderLibrary();
        window.scrollTo(0, scrollY);
      }
    } catch (err) {
      console.warn("metadata refresh failed:", err.message);
    } finally {
      metadataInFlight = false;
      updateMetadataStatus();
      if (metadataWarming) scheduleMetadataRefresh();
    }
  }

  async function loadLibrary() {
    const data = await api("api/library");
    playlists = Array.isArray(data.playlists) ? data.playlists : [];
    categories = Array.isArray(data.categories) ? data.categories : [];
    if (activeCategory !== "All" && !categories.includes(activeCategory)) {
      activeCategory = "All";
    }
    metadataWarming = Boolean(data.metadata_warming);
    renderCategories();
    renderGenres();
    renderLibrary();
    updateMetadataStatus();
    scheduleMetadataRefresh();
  }

  function bindEvents() {
    const resync = () => refreshStatus({ force: true });
    window.addEventListener("focus", resync);
    window.addEventListener("pageshow", resync);
    document.addEventListener("visibilitychange", () => {
      if (!document.hidden) resync();
    });
    document.querySelectorAll("[data-ctl]").forEach((button) => {
      button.addEventListener("click", () => ctl(button.dataset.ctl));
    });
    if (settingsBtn) {
      settingsBtn.addEventListener("click", () => showSettings(true));
    }
    if (settingsBack) {
      settingsBack.addEventListener("click", () => showSettings(false));
    }
    if (themeSelect) {
      themeSelect.addEventListener("change", () => {
        applyTheme(themeSelect.value, true);
      });
    }
    if (gridColsEl) {
      gridColsEl.addEventListener("change", () => {
        const value = Number(gridColsEl.value);
        gridCols = GRID_COL_OPTIONS.includes(value) ? value : DEFAULT_GRID_COLS;
        saveNumberSetting(GRID_COLS_KEY, gridCols);
        applyViewMode();
        renderLibrary();
      });
    }
    if (pageSizeEl) {
      pageSizeEl.addEventListener("change", () => {
        const value = Number(pageSizeEl.value);
        pageSize = PAGE_SIZE_OPTIONS.includes(value) ? value : DEFAULT_PAGE_SIZE;
        saveNumberSetting(PAGE_SIZE_KEY, pageSize);
        currentPage = 1;
        renderLibrary();
      });
    }
    if (historySearch) {
      historySearch.addEventListener("input", renderHistory);
    }
    if (nightBtn) {
      nightBtn.addEventListener("click", toggleNightMode);
    }

    searchInput.addEventListener("input", () => {
      currentPage = 1;
      renderLibrary();
    });
    genreFilterEl.addEventListener("change", () => {
      activeGenre = genreFilterEl.value;
      currentPage = 1;
      renderLibrary();
    });
    sortOrderEl.addEventListener("change", () => {
      sortOrder = sortOrderEl.value;
      currentPage = 1;
      renderLibrary();
    });
    tabLibrary.addEventListener("click", () => setActiveTab("library"));
    tabHistory.addEventListener("click", () => setActiveTab("history"));
    viewListBtn.addEventListener("click", () => setViewMode("list"));
    viewGridBtn.addEventListener("click", () => setViewMode("grid"));
    pagePrevBtn.addEventListener("click", () => {
      if (currentPage <= 1) return;
      currentPage -= 1;
      renderLibrary();
      listEl.scrollIntoView({ block: "start", behavior: "smooth" });
    });
    pageNextBtn.addEventListener("click", () => {
      currentPage += 1;
      renderLibrary();
      listEl.scrollIntoView({ block: "start", behavior: "smooth" });
    });

    urlPlayBtn.addEventListener("click", () => {
      const url = urlInput.value.trim();
      if (!/^https?:\/\//i.test(url)) {
        toast("Enter an http(s) link", true);
        return;
      }
      urlInput.value = "";
      playRequest({ url }, url);
    });
    urlInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        urlPlayBtn.click();
      }
    });
    audioTrackEl.addEventListener("change", () => {
      ctl("audio_track", { id: Number(audioTrackEl.value) });
    });
    subTrackEl.addEventListener("change", () => {
      const value = subTrackEl.value;
      ctl("sub_track", { id: value === "no" ? "no" : Number(value) });
    });

    seekEl.addEventListener("input", () => {
      seekDragging = true;
    });
    seekEl.addEventListener("change", async () => {
      seekDragging = false;
      if (pendingPlayback) return;
      const duration = statusData ? Number(statusData.duration || 0) : 0;
      if (!(duration > 0)) return;
      const position = (Number(seekEl.value) / 1000) * duration;
      const ok = await ctl("seek", { position: Math.round(position * 10) / 10 }, false);
      if (ok) {
        toast(`Seek to ${formatTime(position)}`);
      } else {
        renderStatus();
      }
    });
    ["pointerup", "pointercancel", "touchend", "mouseup"].forEach((eventName) => {
      seekEl.addEventListener(eventName, () => {
        seekDragging = false;
      });
    });
  }

  if ("serviceWorker" in navigator) {
    navigator.serviceWorker
      .register("/mini/sw.js", { scope: "/mini/", updateViaCache: "none" })
      .then((registration) => registration.update())
      .catch(() => {});
  }

  async function start() {
    if (tg) {
      tg.ready();
      if (tg.expand) tg.expand();
    }
    app.hidden = false;
    applyTheme(theme);
    syncSettingsControls();
    bindEvents();
    applyViewMode();
    setControlsEnabled(false);

    try {
      await api("api/me");
      await loadLibrary();
      await refreshHistory();
      await refreshStatus();
      window.setInterval(refreshStatus, 3000);
    } catch (err) {
      showOutside(
        "Cannot open Mini App",
        err.status === 401
          ? "Sign in from Telegram or open the browser link from /mini."
          : err.status === 403
            ? "This Telegram account is not allowed to control this bot."
            : `Could not load the Mini App: ${err.message}`
      );
    }
  }

  start();
})();
