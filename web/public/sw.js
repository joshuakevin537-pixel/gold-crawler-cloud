// GOLD CRAWLER service worker: makes the site installable and opens offline.
// Live data (/api/...) is never cached, so prices and signals are always fresh.
const CACHE = "gold-crawler-v2";
const SHELL = ["/", "/manifest.json", "/icon-192.png", "/icon-512.png", "/logo-160.png", "/lib/lightweight-charts-4.2.3.js"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(CACHE).then((c) => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener("activate", (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((k) => k !== CACHE).map((k) => caches.delete(k))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (e) => {
  const req = e.request;
  if (req.method !== "GET") return;
  const url = new URL(req.url);
  if (url.origin !== location.origin || url.pathname.startsWith("/api/")) return; // network only

  if (req.mode === "navigate") {
    // Page: try the network first, fall back to the saved copy when offline.
    e.respondWith(
      fetch(req)
        .then((res) => { const copy = res.clone(); caches.open(CACHE).then((c) => c.put("/", copy)); return res; })
        .catch(() => caches.match("/"))
    );
    return;
  }

  // Icons, logo, chart library: saved copy first, then network.
  e.respondWith(caches.match(req).then((hit) => hit || fetch(req)));
});
