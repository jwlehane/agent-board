// Classic Service Worker for Agent Board PWA (zero-build, no ES module imports).
// Caches the app shell and read-only board/Today endpoints for offline viewing.
// NEVER caches sensitive auth, token, invite, audit, or notification-secret endpoints.

const CACHE_VERSION = 16;
const SHELL_CACHE = 'agent-board-shell-v1-r12';
const DATA_CACHE = 'agent-board-data-v1';

const SHELL_ASSETS = [
  '/',
  '/index.html',
  '/app.css',
  '/playbooks.css',
  '/onboarding.css',
  '/cards.css',
  '/focus.css',
  '/workflow.css',
  '/app.js',
  '/decision-modal.js',
  '/playbook-editor.js',
  '/ui-utils.js',
  '/card-ui.js',
  '/recap-docs.js',
  '/workers-ui.js',
  '/tokens-ui.js',
  '/federation.js',
  '/swarms.js',
  '/initiatives.js',
  '/notifications.js',
  '/deliverables.js',
  '/playbooks.js',
  '/byok.js',
  '/onboarding.js',
  '/pwa.js',
  '/manifest.webmanifest',
  '/icon.svg',
  '/icon-192.png',
  '/icon-512.png',
];

const DENY_PREFIXES = [
  '/api/tokens',
  '/api/invites',
  '/api/audit',
  '/api/notifications',
  '/api/federation',
  '/api/workers/pending',
  '/api/workers/join-codes',
  '/oauth/',
  '/mcp',
];

const ALLOW_EXACT = new Set([
  '/api/me',
  '/api/today',
  '/api/tasks',
  '/api/lanes',
  '/api/harnesses',
  '/api/workers',
  '/api/schedules',
  '/api/playbooks',
]);

function isCacheableReadApi(pathname) {
  if (!pathname || typeof pathname !== 'string') return false;
  for (const prefix of DENY_PREFIXES) {
    if (pathname === prefix || pathname.startsWith(prefix.endsWith('/') ? prefix : `${prefix}/`)) {
      return false;
    }
  }
  if (ALLOW_EXACT.has(pathname)) return true;
  // Allow /api/tasks/<id> (3 segments) and /api/playbooks/<id> (3 segments) only.
  const parts = pathname.split('/').filter(Boolean);
  if (parts.length === 3 && parts[0] === 'api' && (parts[1] === 'tasks' || parts[1] === 'playbooks')) {
    return true;
  }
  return false;
}

function isShellAsset(pathname) {
  return SHELL_ASSETS.includes(pathname);
}

function withHeaders(resp, extra) {
  const headers = new Headers(resp.headers);
  for (const [k, v] of Object.entries(extra || {})) {
    headers.set(k, v);
  }
  return resp.clone().arrayBuffer().then((buf) => new Response(buf, {
    status: resp.status,
    statusText: resp.statusText,
    headers,
  }));
}

function offlineJsonResponse(message) {
  return new Response(JSON.stringify({ error: message, offline: true }), {
    status: 503,
    headers: {
      'Content-Type': 'application/json; charset=utf-8',
      'X-Agent-Board-Offline': '1',
      'Cache-Control': 'no-store',
    },
  });
}

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(SHELL_CACHE)
      .then((cache) => cache.addAll(SHELL_ASSETS).catch(() => {}))
      .then(() => self.skipWaiting()),
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(
        keys
          .filter((k) => (k.startsWith('agent-board-shell-') || k.startsWith('agent-board-data-'))
            && k !== SHELL_CACHE && k !== DATA_CACHE)
          .map((k) => caches.delete(k)),
      ))
      .then(() => self.clients.claim()),
  );
});

self.addEventListener('message', (event) => {
  const data = event.data || {};
  if (data.type === 'CLEAR_DATA_CACHE') {
    event.waitUntil(caches.delete(DATA_CACHE));
  } else if (data.type === 'SKIP_WAITING') {
    self.skipWaiting();
  }
});

self.addEventListener('fetch', (event) => {
  const req = event.request;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Non-GET requests never cache; return friendly offline JSON when unreachable.
  if (req.method !== 'GET') {
    if (url.pathname.startsWith('/api/')) {
      event.respondWith(
        fetch(req).catch(() => offlineJsonResponse('Offline — reconnect to make changes.')),
      );
    }
    return;
  }

  // Read-only allowlisted API endpoints: network-first with offline cache fallback.
  if (isCacheableReadApi(url.pathname)) {
    const cacheKey = `${url.pathname}${url.search}`;
    event.respondWith(
      fetch(req)
        .then(async (resp) => {
          if (resp.status === 401 || resp.status === 403) {
            await caches.delete(DATA_CACHE);
            return resp;
          }
          if (resp.ok) {
            const stamped = await withHeaders(resp, {
              'X-Agent-Board-Cached-At': new Date().toISOString(),
            });
            const cache = await caches.open(DATA_CACHE);
            await cache.put(cacheKey, stamped);
          }
          return resp;
        })
        .catch(async () => {
          const cache = await caches.open(DATA_CACHE);
          const cached = await cache.match(cacheKey);
          if (cached) {
            return withHeaders(cached, { 'X-Agent-Board-Offline': '1' });
          }
          return offlineJsonResponse('Offline — no cached copy available for this view yet.');
        }),
    );
    return;
  }

  // Denied API paths: never cache.
  if (url.pathname.startsWith('/api/') || url.pathname.startsWith('/oauth/') || url.pathname === '/mcp') {
    return;
  }

  // App shell & navigation: network-first, falling back to cached shell.
  if (req.mode === 'navigate' || isShellAsset(url.pathname)) {
    event.respondWith(
      fetch(req)
        .then(async (resp) => {
          if (resp.ok) {
            const cache = await caches.open(SHELL_CACHE);
            await cache.put(url.pathname === '/index.html' ? '/index.html' : url.pathname, resp.clone());
          }
          return resp;
        })
        .catch(async () => {
          const cache = await caches.open(SHELL_CACHE);
          const direct = await cache.match(url.pathname);
          if (direct) return direct;
          if (req.mode === 'navigate') {
            return (await cache.match('/')) || (await cache.match('/index.html')) || Response.error();
          }
          return Response.error();
        }),
    );
  }
});
