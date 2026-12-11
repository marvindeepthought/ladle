"use strict";
// Kitchen offline cache (K3, tech-design 8.3 "Offline cache"). Scope /kitchen.
// Keeps the page and this week's photos and clips; week.json stays with the page
// (localStorage), so a failed fetch still means offline. App version: __APP_VERSION__
// (a deploy changes these bytes, so the browser installs the new worker).
const CACHE = "ladle-kitchen-v1";
const CACHE_PREFIX = "ladle-kitchen-";
const PAGE = "/kitchen";
const MEDIA = /^\/kitchen\/(photo|audio)\/\d+$/;
const NAV_TIMEOUT_MS = 4000;

self.addEventListener("install", (event) => {
  event.waitUntil(
    (async () => {
      try {
        const response = await fetch(PAGE, { credentials: "same-origin", cache: "no-store" });
        if (response.status === 200) await (await caches.open(CACHE)).put(PAGE, response);
      } catch (_) {
        // offline while installing: the next navigation stores the page
      }
      await self.skipWaiting();
    })(),
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    (async () => {
      for (const name of await caches.keys()) {
        if (name.startsWith(CACHE_PREFIX) && name !== CACHE) await caches.delete(name);
      }
      await self.clients.claim();
    })(),
  );
});

async function forgetAll() {
  for (const name of await caches.keys()) {
    if (name.startsWith(CACHE_PREFIX)) await caches.delete(name);
  }
}

function sameOriginPath(raw) {
  try {
    const url = new URL(raw, self.location.origin);
    return url.origin === self.location.origin && url.search === "" ? url.pathname : null;
  } catch (_) {
    return null;
  }
}

// What the network said about a page or media request: store a 200, forget on 401/404.
async function keep(path, response) {
  if (response.status === 200) {
    await (await caches.open(CACHE)).put(path, response.clone());
  } else if (response.status === 401) {
    await forgetAll(); // unpaired or secret rotated: a revoked screen keeps nothing
  } else if (response.status === 404 && path !== PAGE) {
    await (await caches.open(CACHE)).delete(path);
  }
  return response;
}

async function page(request, event) {
  const network = fetch(request).then((response) => keep(PAGE, response));
  event.waitUntil(network.catch(() => {})); // a late answer still updates the stored page
  const timeout = new Promise((resolve) => setTimeout(() => resolve(null), NAV_TIMEOUT_MS));
  let first = null;
  try {
    first = await Promise.race([network, timeout]);
    // A 5xx (app down behind Fly's proxy) counts as offline, like a network error.
    if (first && first.status < 500) return first;
  } catch (_) {
    // network error: fall back to the stored page
  }
  const stored = await caches.match(PAGE, { cacheName: CACHE });
  return stored || first || network;
}

function fetchMedia(path) {
  return fetch(path, { credentials: "same-origin", cache: "no-store" });
}

async function media(path, event) {
  const stored = await caches.match(path, { cacheName: CACHE });
  if (stored) {
    // Refresh in the background: a 200 replaces the copy, a 404 removes it.
    event.waitUntil(fetchMedia(path).then((r) => keep(path, r)).catch(() => {}));
    return stored;
  }
  // Not stored yet: a plain GET (no Range), so a 200 can be kept and answers any range.
  return fetchMedia(path).then((r) => keep(path, r));
}

self.addEventListener("fetch", (event) => {
  const request = event.request;
  if (request.method !== "GET") return;
  const path = sameOriginPath(request.url);
  if (path === null) return;
  if (request.mode === "navigate" && path === PAGE) {
    event.respondWith(page(request, event));
  } else if (MEDIA.test(path)) {
    event.respondWith(media(path, event));
  }
  // Anything else, week.json included, goes to the network untouched.
});

async function sync(urls) {
  const wanted = new Set();
  for (const raw of Array.isArray(urls) ? urls : []) {
    const path = typeof raw === "string" ? sameOriginPath(raw) : null;
    if (path !== null && MEDIA.test(path)) wanted.add(path);
  }
  const cache = await caches.open(CACHE);
  for (const request of await cache.keys()) {
    const path = new URL(request.url).pathname;
    if (MEDIA.test(path) && !wanted.has(path)) await cache.delete(request);
  }
  for (const path of wanted) {
    if (await cache.match(path)) continue;
    try {
      await keep(path, await fetchMedia(path));
    } catch (_) {
      // offline again: the next sync tries once more
    }
  }
}

self.addEventListener("message", (event) => {
  const data = event.data;
  if (!data || data.type !== "sync" || !event.source) return;
  event.waitUntil(
    sync(data.urls).then(
      () => event.source.postMessage({ type: "synced" }),
      () => event.source.postMessage({ type: "synced" }),
    ),
  );
});
