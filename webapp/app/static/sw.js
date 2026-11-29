/* ChefBot service worker: робить сайт застосунком на телефоні.
   Статика (стилі, скрипти, фото страв) — з кешу; сторінки й чат — завжди з мережі (дані особисті),
   без мережі показуємо сторінку «Немає з'єднання». */
const VERSION = "chefbot-v16";
const CORE = ["/static/style.css", "/static/home.js", "/static/chat.js", "/static/quick.js", "/static/img/cover.jpg",
  "/static/img/marble_light.jpg", "/static/icons/icon-192.png", "/offline"];

self.addEventListener("install", (e) => {
  e.waitUntil(caches.open(VERSION).then((c) => c.addAll(CORE)).then(() => self.skipWaiting()));
});
self.addEventListener("activate", (e) => {
  e.waitUntil(caches.keys().then((keys) => Promise.all(keys.filter((k) => k !== VERSION).map((k) => caches.delete(k))))
    .then(() => self.clients.claim()));
});
self.addEventListener("fetch", (e) => {
  const req = e.request, url = new URL(req.url);
  if (req.method !== "GET" || url.origin !== location.origin) return;
  if (/\.(css|js)$/.test(url.pathname)) {
    // стилі й скрипти: спершу мережа (щоб зміни дизайну з'являлися одразу), без мережі — з кешу
    e.respondWith(fetch(req).then((r) => { if (r.ok) { const cp = r.clone(); caches.open(VERSION).then((c) => c.put(req, cp)); } return r; })
      .catch(() => caches.match(req, { ignoreSearch: true })));
  } else if (url.pathname.startsWith("/static/")) {
    // фото й іконки: спершу кеш, у фоні оновлюємо
    e.respondWith(caches.open(VERSION).then(async (c) => {
      const hit = await c.match(req);
      const net = fetch(req).then((r) => { if (r.ok) c.put(req, r.clone()); return r; }).catch(() => hit);
      return hit || net;
    }));
  } else if (req.mode === "navigate") {
    e.respondWith(fetch(req).catch(() => caches.match("/offline")));
  }
});
