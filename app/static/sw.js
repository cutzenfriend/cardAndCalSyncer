/* CaCs service worker — makes the installed app start instantly and say
   something sensible when the server is out of reach.

   Deliberately narrow: it caches the interface's own assets and nothing else.
   Run history, counts and status always come from the server, because a cached
   dashboard would quietly show yesterday's numbers as if they were live.

   The version rides in on the script URL (/sw.js?v=…), so a new release
   registers as a new worker and the old cache is dropped on activation. */

const V = new URL(self.location).searchParams.get('v') || 'dev';
const CACHE = `cacs-shell-${V}`;

const SHELL = [
  `/static/style.css?v=${V}`,
  '/static/icons/icon.svg',
  '/static/icons/icon-192.png',
  '/static/icons/apple-touch-icon.png',
  '/static/manifest.webmanifest',
];

const OFFLINE = `<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,viewport-fit=cover">
<title>CaCs is out of reach</title>
<link rel="stylesheet" href="/static/style.css?v=${V}"></head>
<body class="authpage"><div class="authcard">
<div class="brand big">Ca<span>Cs</span></div>
<p class="sub">This device cannot reach the server right now. Syncing carries on
there without the app open — only this view is missing.</p>
<button class="btn primary wide" onclick="location.reload()">Try again</button>
</div></body></html>`;

self.addEventListener('install', e => {
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(SHELL)).then(() => self.skipWaiting()));
});

self.addEventListener('activate', e => {
  e.waitUntil((async () => {
    for (const k of await caches.keys()) if (k !== CACHE) await caches.delete(k);
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', e => {
  const req = e.request;
  if (req.method !== 'GET') return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;

  // Pages: always ask the server, so a signed-out or paused state is the real
  // one. Only when the server cannot be reached do we say so ourselves.
  if (req.mode === 'navigate') {
    e.respondWith(fetch(req).catch(() =>
      new Response(OFFLINE, {headers: {'Content-Type': 'text/html; charset=utf-8'}})));
    return;
  }

  // The interface's own assets: serve from the cache, refresh in the
  // background. They are versioned, so a stale copy can only be this release's.
  if (url.pathname.startsWith('/static/')) {
    e.respondWith(caches.open(CACHE).then(async c => {
      const hit = await c.match(req);
      const net = fetch(req).then(r => {
        if (r.ok && r.type === 'basic') c.put(req, r.clone());
        return r;
      }).catch(() => hit);
      return hit || net;
    }));
  }
  // Everything else (the API) goes straight to the network, untouched.
});
