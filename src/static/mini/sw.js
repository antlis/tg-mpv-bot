const CACHE = "tg-mpv-bot-shell-v5";
const SHELL = [
  "/mini/",
  "/mini/static/style.css?v=5",
  "/mini/static/app.js?v=5",
  "/mini/manifest.webmanifest",
  "/mini/favicon.svg",
  "/mini/icon-192.png",
  "/mini/icon-512.png",
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE).then((cache) =>
      Promise.all(SHELL.map((url) => cache.add(url).catch(() => undefined)))
    ).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;
  if (
    url.pathname.startsWith("/mini/api/") ||
    url.pathname.startsWith("/mini/auth") ||
    url.pathname === "/mini/sw.js" ||
    url.pathname === "/mini/manifest.webmanifest"
  ) {
    return;
  }
  if (request.mode === "navigate") {
    event.respondWith(
      fetch(request).catch(() => caches.match("/mini/"))
    );
    return;
  }
  if (url.pathname.startsWith("/mini/static/")) {
    event.respondWith(
      fetch(request, { cache: "no-cache" })
        .then((response) => {
          if (response && response.ok) {
            const copy = response.clone();
            caches.open(CACHE).then((cache) => cache.put(request, copy));
          }
          return response;
        })
        .catch(() => caches.match(request))
    );
    return;
  }
  if (
    url.pathname.startsWith("/mini/art/") ||
    url.pathname === "/mini/favicon.svg" ||
    url.pathname === "/mini/icon-192.png" ||
    url.pathname === "/mini/icon-512.png"
  ) {
    event.respondWith(
      caches.match(request).then((cached) => cached || fetch(request))
    );
  }
});
