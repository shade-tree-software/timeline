// Timeline service worker. Its job is to make the app installable and to
// keep map tiles in a cache.
//
// What it deliberately does NOT do: intercept page navigations or /api calls.
// The whole app sits behind HTTP Basic auth. A 401 that comes back through a
// service-worker fetch() doesn't reliably bring up the browser's login
// prompt. Once Chrome has forgotten the credentials (after a restart, say),
// the installed app would show the raw {"error":"unauthorized"} JSON with no
// way to log in. So pages and location data always go straight to the
// network, exactly as if this worker didn't exist. (The campgrounds app can
// serve pages offline only because it uses a session cookie instead.)
//
// Map tiles: cache-first. Tiles never change for a given z/x/y, and
// revisiting an area is the common case. Leaflet loads tiles as no-cors
// <img>, which gives *opaque* responses. Browsers pad those to a large fixed
// size when counting them against the storage quota, which would fill the
// cache almost immediately. So the worker fetches each tile again itself in
// CORS mode (both tile hosts send Access-Control-Allow-Origin: *) and caches
// that response at its real size. Same approach and reasoning as
// campgrounds/static/sw.js.
//
// Rules from campgrounds (the worker is single-threaded and cache writes
// serialize):
//   1. Never await a cache write before returning a response.
//   2. Never walk the whole cache for every response; trims are coalesced.

const TILE_CACHE = 'timeline-tiles-v1';
const KEEP_CACHES = [TILE_CACHE];
const TILE_CACHE_MAX = 3000;   // tiles are ~10-30 KB, so roughly 30-90 MB
const TRIM_DELAY_MS = 5000;

const TILE_HOSTS = ['tile.openstreetmap.org', 'server.arcgisonline.com'];
function isTileHost(host) {
  return TILE_HOSTS.some((h) => host === h || host.endsWith('.' + h));
}

self.addEventListener('install', () => self.skipWaiting());

self.addEventListener('activate', (e) => {
  e.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys
          .filter((k) => k.startsWith('timeline-') && !KEEP_CACHES.includes(k))
          .map((k) => caches.delete(k))
      ))
      .then(() => trimCache(TILE_CACHE, TILE_CACHE_MAX).catch(() => {}))
      .then(() => self.clients.claim())
  );
});

// Cache keys come back in insertion order, so this evicts roughly oldest-first.
async function trimCache(name, max) {
  const cache = await caches.open(name);
  const keys = await cache.keys();
  for (let i = 0; i < keys.length - max; i++) {
    await cache.delete(keys[i]);
  }
}

const trimPending = new Set();
function scheduleTrim(name, max) {
  if (trimPending.has(name)) return;
  trimPending.add(name);
  setTimeout(() => {
    trimPending.delete(name);
    trimCache(name, max).catch(() => {});
  }, TRIM_DELAY_MS);
}

function storeInBackground(req, res, evt) {
  const done = caches.open(TILE_CACHE)
    .then((cache) => cache.put(req, res))
    .then(() => scheduleTrim(TILE_CACHE, TILE_CACHE_MAX))
    .catch((err) => {
      console.warn('[sw] tile cache put failed', err);
      scheduleTrim(TILE_CACHE, TILE_CACHE_MAX);
    });
  evt.waitUntil(done);
}

async function tileCacheFirst(req, evt) {
  const cache = await caches.open(TILE_CACHE);
  const cached = await cache.match(req);
  if (cached) return cached;
  try {
    const res = await fetch(req.url, { mode: 'cors' });
    if (res && res.status === 200) storeInBackground(req, res.clone(), evt);
    return res;
  } catch (err) {
    // CORS refused or offline: fall back to the page's own request so the
    // tile still renders when it can, just without being cached.
    return fetch(req);
  }
}

self.addEventListener('fetch', (e) => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (isTileHost(url.hostname)) {
    e.respondWith(tileCacheFirst(req, e));
  }
  // Anything else isn't intercepted at all and goes to the network as normal.
});
