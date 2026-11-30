self.addEventListener('install', (e) => self.skipWaiting());
self.addEventListener('activate', (e) => e.waitUntil(self.clients.claim()));
self.addEventListener('message', (e) => {
  fetch(e.data.url, {method: 'POST', body: 'from the service worker'}).catch(() => {});
});
self.addEventListener('fetch', (e) => {
  if (e.request.url.endsWith('/pages/probe-sw')) e.respondWith(new Response('from-sw'));
});
