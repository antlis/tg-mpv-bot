(() => {
  "use strict";

  const tg = window.Telegram && window.Telegram.WebApp;
  const initData = tg ? tg.initData : "";
  const $ = (id) => document.getElementById(id);

  const app = $("app");
  const outside = $("outside");
  const outsideTitle = $("outside-title");
  const outsideText = $("outside-text");
  const searchInput = $("search");
  const categoriesEl = $("categories");
  const listEl = $("library-list");
  const emptyEl = $("library-empty");
  const countEl = $("library-count");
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
  let statusData = null;
  let statusInFlight = false;
  let seekDragging = false;
  let toastTimer = null;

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
        renderCategories();
        renderLibrary();
      });
      categoriesEl.appendChild(button);
    });
  }

  function renderLibrary() {
    const query = searchInput.value.trim().toLowerCase();
    const filtered = playlists.filter((item) => {
      if (activeCategory !== "All" && item.category !== activeCategory) return false;
      if (!query) return true;
      return [item.display, item.name, item.category, item.subcategory || ""]
        .join(" ")
        .toLowerCase()
        .includes(query);
    });

    listEl.replaceChildren();
    countEl.textContent = `${filtered.length} of ${playlists.length}`;
    emptyEl.hidden = filtered.length > 0;

    const fragment = document.createDocumentFragment();
    filtered.forEach((item) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = "playlist";

      const copy = document.createElement("span");
      copy.className = "playlist-copy";

      const title = document.createElement("span");
      title.className = "playlist-title";
      title.textContent = item.display;

      const meta = document.createElement("span");
      meta.className = "playlist-meta";
      meta.textContent = item.subcategory
        ? `${item.category} / ${item.subcategory}`
        : item.category;

      copy.append(title, meta);

      const play = document.createElement("span");
      play.className = "playlist-play";
      play.setAttribute("aria-hidden", "true");
      play.textContent = "▶";

      button.append(copy, play);
      button.addEventListener("click", () => playPlaylist(item.id, item.display));
      fragment.appendChild(button);
    });
    listEl.appendChild(fragment);
  }

  async function loadLibrary() {
    const data = await api("api/library");
    playlists = Array.isArray(data.playlists) ? data.playlists : [];
    categories = Array.isArray(data.categories) ? data.categories : [];
    if (activeCategory !== "All" && !categories.includes(activeCategory)) {
      activeCategory = "All";
    }
    renderCategories();
    renderLibrary();
  }

  function bindEvents() {
    document.querySelectorAll("[data-ctl]").forEach((button) => {
      button.addEventListener("click", () => ctl(button.dataset.ctl));
    });

    searchInput.addEventListener("input", renderLibrary);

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
