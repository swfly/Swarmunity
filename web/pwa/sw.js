// Only the public launch page belongs in this cache. Never store navigations,
// redirects, cookies, API responses or content from signed-in users.
const base = new URL(self.registration.scope);
const prefix = 'swarmunity-launch:' + base.pathname + ':';
const cacheName = prefix + '0e30704e901a3934';
const home = new URL('index.html', base).href;
const files = new Map([
  ['index.html', 'text/html'], ['app.js', 'javascript'], ['register.js', 'javascript'],
  ['app.css', 'text/css'], ['manifest.webmanifest', 'json'],
  ['icons/icon-192.png', 'image/png'], ['icons/icon-512.png', 'image/png'],
  ['icons/maskable-512.png', 'image/png'], ['icons/apple-touch-icon.png', 'image/png']
].map(([name, type]) => [new URL(name, base).href, type]));

self.addEventListener('install', event => {
  event.waitUntil((async () => {
    const cache = await caches.open(cacheName);
    await Promise.all(Array.from(files, async ([url, type]) => {
      const response = await fetch(url, {
        cache: 'no-store', credentials: 'omit', redirect: 'error', mode: 'same-origin'
      });
      const mime = (response.headers.get('content-type') || '').split(';')[0];
      const valid = type === 'json' ? ['application/manifest+json','application/json'].includes(mime)
        : type === 'javascript' ? ['application/javascript','text/javascript'].includes(mime) : mime === type;
      if (response.status !== 200 || !valid) throw new Error('Invalid public asset: ' + url);
      await cache.put(url, response);
    }));
  })());
});

self.addEventListener('activate', event => {
  event.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(keys.filter(k => k.startsWith(prefix) && k !== cacheName)
      .map(k => caches.delete(k)));
    await self.clients.claim();
  })());
});

self.addEventListener('fetch', event => {
  const req = event.request;
  if (req.method !== 'GET' || req.headers.has('authorization') || req.headers.has('range')) return;
  const url = req.url === base.href ? home : req.url;
  if (!files.has(url)) return;
  event.respondWith((async () => {
    try {
      const response = await fetch(req);
      if (response.status < 500) return response;
      return (await caches.match(url, {cacheName})) || response;
    } catch (error) {
      const saved = await caches.match(url, {cacheName});
      if (!saved) throw error;
      return saved;
    }
  })());
});
