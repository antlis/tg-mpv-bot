(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp;
  const initData = tg ? tg.initData : "";
  const $ = (id) => document.getElementById(id);

  const VIEW_KEY = "tg-mpv-bot:view";
  const PAGE_SIZE = 24;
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

  let playlists = [];
  let categories = [];
  let activeCategory = "All";
  let activeGenre = "";
  let sortOrder = "name-asc";
  let viewMode = readViewMode();
  let currentPage = 1;
  let metadataWarming = false;
  let metadataTimer = null;
  let metadataInFlight = false;
  let statusData = null;
  let statusInFlight = false;
  let seekDragging = false;
  let toastTimer = null;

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

  function applyViewMode() {
    listEl.classList.toggle("grid", viewMode === "grid");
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

  async function api(path, options = {}) {
    const headers = Object.assign({}, options.headers || {}, {
      "X-Telegram-Init-Data": initData,
    });
    const init = Object.assign({}, options, { headers });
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
      button.disabled = !enabled && button.dataset.ctl !== "toggle";
    });
  }

  function renderStatus() {
    const data = statusData;
    const title = data && (data.title || data.icy);
    const queue = data && data.queue;

    if (!data || !title) {
      nowTitle.textContent = queue ? queueTitle(queue) : "Nothing playing";
      nowSub.textContent = "";
      nowStatus.textContent = "Idle";
      nowStatus.classList.add("idle");
      toggleBtn.textContent = "▶";
      nowPosition.textContent = "0:00";
      nowDuration.textContent = "0:00";
      if (!seekDragging) seekEl.value = "0";
      seekEl.disabled = true;
      setControlsEnabled(false);
      return;
    }

    nowTitle.textContent = title;
    const parts = [];
    if (data.paused) parts.push("Paused");
    if (data.volume !== null && data.volume !== undefined) {
      parts.push(`Vol ${Math.round(Number(data.volume))}%`);
    }
    if (queue) parts.push(`Queue ${queue.position + 1}/${queue.count}`);
    nowSub.textContent = parts.join(" · ");
    nowStatus.textContent = data.paused ? "Paused" : "Playing";
    nowStatus.classList.toggle("idle", Boolean(data.paused));
    toggleBtn.textContent = data.paused ? "▶" : "⏸";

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

  function queueTitle(queue) {
    return `Queue ${queue.position + 1}/${queue.count}`;
  }

  async function refreshStatus() {
    if (statusInFlight) return;
    statusInFlight = true;
    try {
      statusData = await api("api/status");
    } catch (err) {
      if (err.status !== 503) {
        console.warn("status failed:", err.message);
      }
      statusData = null;
    } finally {
      statusInFlight = false;
      renderStatus();
    }
  }

  async function ctl(action, extra = {}, announce = true) {
    try {
      await api("api/ctl", {
        method: "POST",
        body: JSON.stringify(Object.assign({ action }, extra)),
      });
      if (announce) toast(actionLabel(action));
      window.setTimeout(refreshStatus, 180);
      return true;
    } catch (err) {
      toast(err.message || "Control failed", true);
      return false;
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
      stop: "Stopped",
    };
    return labels[action] || action;
  }

  async function playPlaylist(id, title) {
    try {
      const data = await api("api/play", {
        method: "POST",
        body: JSON.stringify({ id }),
      });
      toast(`▶ ${data.title || title}`);
      window.setTimeout(refreshStatus, 700);
    } catch (err) {
      toast(err.message || "Playback failed", true);
    }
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
        currentPage = 1;
        renderCategories();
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
    const totalPages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
    currentPage = Math.max(1, Math.min(currentPage, totalPages));
    const start = (currentPage - 1) * PAGE_SIZE;
    const pageItems = filtered.slice(start, start + PAGE_SIZE);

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
    document.querySelectorAll("[data-ctl]").forEach((button) => {
      button.addEventListener("click", () => ctl(button.dataset.ctl));
    });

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

    seekEl.addEventListener("input", () => {
      seekDragging = true;
    });
    seekEl.addEventListener("change", async () => {
      seekDragging = false;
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

  async function start() {
    if (!tg || !initData) {
      showOutside(
        "Open inside Telegram",
        "This Mini App only works when launched from the bot chat with /mini."
      );
      return;
    }
    tg.ready();
    if (tg.expand) tg.expand();
    app.hidden = false;
    bindEvents();
    applyViewMode();
    setControlsEnabled(false);

    try {
      const me = await api("api/me");
      const user = me.user || {};
      $("user-name").textContent = user.first_name || user.username || "";
      await loadLibrary();
      await refreshStatus();
      window.setInterval(refreshStatus, 3000);
    } catch (err) {
      showOutside(
        "Cannot open Mini App",
        err.status === 401
          ? "Authentication failed — close this window and open it again from the bot with /mini."
          : err.status === 403
            ? "This Telegram account is not allowed to control this bot."
            : `Could not load the Mini App: ${err.message}`
      );
    }
  }

  start();
})();
