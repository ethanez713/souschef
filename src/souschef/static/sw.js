// Shell assets are fetched first and kept for offline. Navigations to /shopping and /pantry are
// network-first, and the latest response is kept, so the installed app can
// open that list and a read-only pantry when the server is unreachable. The recipe list and
// the recipes opened last are kept the same way.
// No other page is cached. The app reopens at its start URL (Home) after being killed, so a
// launch that cannot reach the server goes to the cached list; a page asked for from inside
// the app says it needs a connection instead of turning into a different page.
const SHELL = 'souschef-shell-v20';
const OFFLINE_PAGE = '/static/offline.html';
const ASSETS = [
  '/static/app.css', '/static/ds.css', '/static/fonts/fonts.css', '/static/htmx.min.js',
  '/static/list-sync.js', '/static/list-page.js', OFFLINE_PAGE,
];
const LIST_PATHS = ['/shopping', '/pantry'];
const RECIPE_PAGE = /^\/recipes\/\d+$/;
const RECIPES_KEPT = 20;

self.addEventListener('install', (event) => {
  const fresh = ASSETS.map((path) => new Request(path, { cache: 'reload' }));
  event.waitUntil(caches.open(SHELL).then((cache) => cache.addAll(fresh)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== SHELL).map((key) => caches.delete(key))))
      .then(() => self.clients.claim())
  );
});

self.addEventListener('message', (event) => {
  if (!event.data || event.data.type !== 'cache-lists') return;
  event.waitUntil(refreshLists());
});

self.addEventListener('fetch', (event) => {
  const request = event.request;
  if (request.method !== 'GET') return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  if (url.pathname.startsWith('/static/')) {
    event.respondWith(staticAsset(request));
    return;
  }

  const listPath = listPathOf(url);
  if (request.mode !== 'navigate') {
    // list-page.js re-reads the whole list after a tick; htmx asks for fragments.
    const wholePage = url.search === '' && !request.headers.get('HX-Request');
    if (listPath && wholePage) event.respondWith(fetchAndKeep(request, listPath));
    return;
  }
  if (listPath) event.respondWith(networkFirst(request, listPath));
  else if (url.pathname === '/recipes' || RECIPE_PAGE.test(url.pathname)) {
    event.respondWith(keptRecipe(request, url.pathname));
  }
  else if (url.pathname === '/' && !request.referrer) event.respondWith(listWhenUnreachable(request));
  else event.respondWith(offlinePageWhenUnreachable(request));
});

// `tailscale serve` stays up on the Windows host and answers 502 (504 on a hung upstream) while
// the server itself is stopped. Keep in step with proxyAnsweredForStoppedServer in list-sync.js.
function proxyAnsweredForStoppedServer(response) {
  return response.status === 502 || response.status === 504;
}

// The page's /healthz probe waits as long (HEALTH_TIMEOUT_MS in list-sync.js). With the
// laptop asleep the connection hangs instead of failing, and the app would sit on its splash
// screen. A hosted server that has been idle takes a few seconds to start, and must not read
// as down. The network is only abandoned when there is a cached copy to show instead.
const HOME_SERVER = /(^|\.)(ts\.net|localhost|127\.0\.0\.1)$/;
const REACH_TIMEOUT_MS = HOME_SERVER.test(self.location.hostname) ? 3000 : 8000;
// The offline page is no substitute for the page asked for, so a slow server gets longer.
const PAGE_TIMEOUT_MS = 10000;

function fetchOrGiveUp(request, init, hasFallback, timeout = REACH_TIMEOUT_MS) {
  if (!hasFallback) return fetch(request, init);
  let timer;
  const giveUp = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error('server unreachable')), timeout);
  });
  return Promise.race([fetch(request, init), giveUp]).finally(() => clearTimeout(timer));
}

async function listWhenUnreachable(request) {
  const cache = await caches.open(SHELL);
  const haveList = Boolean(await cache.match('/shopping'));
  let response = null;
  try {
    response = await fetchOrGiveUp(request, undefined, haveList);
    if (!proxyAnsweredForStoppedServer(response)) return response;
  } catch (err) {
    if (!haveList) throw err;
  }
  return haveList ? Response.redirect('/shopping', 302) : response;
}

async function offlinePageWhenUnreachable(request) {
  const cache = await caches.open(SHELL);
  const offline = await cache.match(OFFLINE_PAGE);
  let response = null;
  try {
    response = await fetchOrGiveUp(request, undefined, Boolean(offline), PAGE_TIMEOUT_MS);
    if (!proxyAnsweredForStoppedServer(response)) return response;
  } catch (err) {
    if (!offline) throw err;
  }
  return offline || response;
}

async function fetchAndKeep(request, cacheKey) {
  const response = await fetch(request);
  if (response.ok) {
    const cache = await caches.open(SHELL);
    await cache.put(cacheKey, response.clone()).catch(() => {});
  }
  return response;
}

// Pages link assets as app.css?v=<version>. Fetch first so a new version is never
// shadowed, keep each response, and offline fall back to any cached version.
// Modules (list-page.js and its imports) carry no ?v and the server sends no Cache-Control,
// so the browser's HTTP cache would hand back a heuristically fresh old copy: revalidate.
async function staticAsset(request) {
  const cache = await caches.open(SHELL);
  const cached = await cache.match(request, { ignoreSearch: true });
  try {
    const response = await fetchOrGiveUp(request, { cache: 'no-cache' }, Boolean(cached));
    if (proxyAnsweredForStoppedServer(response)) return cached || response;
    if (response.ok) {
      try {
        await cache.put(request, response.clone());
      } catch {
        // A response the cache refuses must still be shown.
      }
    }
    return response;
  } catch (err) {
    if (cached) return cached;
    throw err;
  }
}

function listPathOf(url) {
  let path = url.pathname;
  if (path.length > 1 && path.endsWith('/')) path = path.slice(0, -1);
  return LIST_PATHS.includes(path) ? path : '';
}

// A cache lists its entries oldest write first.
async function dropOldRecipes(cache) {
  const recipes = (await cache.keys()).filter((key) => RECIPE_PAGE.test(new URL(key.url).pathname));
  await Promise.all(recipes.slice(0, -RECIPES_KEPT).map((key) => cache.delete(key)));
}

async function keptRecipe(request, path) {
  const response = await networkFirst(request, path, OFFLINE_PAGE);
  await dropOldRecipes(await caches.open(SHELL));
  return response;
}

async function networkFirst(request, cacheKey, standInKey = '') {
  const cache = await caches.open(SHELL);
  const kept = await cache.match(cacheKey);
  const cached = kept || (standInKey && await cache.match(standInKey));
  try {
    const timeout = kept ? REACH_TIMEOUT_MS : PAGE_TIMEOUT_MS;
    const response = await fetchOrGiveUp(request, undefined, Boolean(cached), timeout);
    if (proxyAnsweredForStoppedServer(response)) return cached || response;
    // A toast query must not replace the clean list the shop will open.
    if (response.ok && new URL(request.url).search === '') {
      try {
        await cache.put(cacheKey, response.clone());
      } catch {
        // A response the cache refuses must still be shown.
      }
    }
    return response;
  } catch (err) {
    if (cached) return cached;
    throw err;
  }
}

async function refreshLists() {
  const cache = await caches.open(SHELL);
  await Promise.all(LIST_PATHS.map(async (path) => {
    try {
      const response = await fetch(path, { cache: 'no-store' });
      if (response.ok) await cache.put(path, response);
    } catch {
      // Keep the last copy. A failed refresh must not wipe it.
    }
  }));
}
