// Mar-A-Lavitch Staff Service Worker
// Enables PWA install prompts and "Add to Home Screen" on iOS/Android.
const CACHE = 'maralavitch-v15';

self.addEventListener('install', e => {
  e.waitUntil(
    caches.open(CACHE).then(c => c.addAll([
      '/maralavitchstaff',
      '/worker.html',
      '/pos-shared.js',
      '/theme.css',
      '/logo.png',
    ])).catch(() => {})
  );
  self.skipWaiting();
});

self.addEventListener('activate', e => {
  e.waitUntil(
    caches.keys().then(keys =>
      Promise.all(keys.filter(k => k !== CACHE).map(k => caches.delete(k)))
    )
  );
  self.clients.claim();
});

self.addEventListener('fetch', e => {
  if (e.request.method !== 'GET') return;
  const path = new URL(e.request.url).pathname;

  // API responses are live state — orders, punches, who's clocked in. Serving
  // a cached copy when the network fails would present old data as fresh with
  // no way for the app to tell. Let those requests fail honestly; the pages
  // know how to show "can't reach the kitchen" — they can't know "this answer
  // is from an hour ago".
  // /t/ links are NFC taps, which must never be answered from a saved copy.
  if (path.startsWith('/t/') || path.startsWith('/api/') || path.startsWith('/photos/')) return;

  // The app shell is network-first with cache fallback, so the app still
  // opens on flaky WiFi but picks up deployed changes as soon as it can.
  e.respondWith(
    fetch(e.request)
      .then(resp => {
        const clone = resp.clone();
        caches.open(CACHE).then(c => c.put(e.request, clone)).catch(() => {});
        return resp;
      })
      .catch(() => caches.match(e.request))
  );
});

// ── Guest notifications ─────────────────────────────────────────────────────
// The push carries nothing. It wakes this phone, which asks the club what to say.
self.addEventListener('push', e => e.waitUntil((async () => {
  let notices = [];
  try {
    const sub = await self.registration.pushManager.getSubscription();
    const r = await fetch('/api/guest/notices', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ endpoint: sub.endpoint }) });
    notices = (await r.json()).notices || [];
  } catch (err) { /* no signal: say something general below */ }
  if (!notices.length) notices = [{ title: 'Mar A Lavitch', text: 'Open your pool pass for the latest.', tag: 'general', url: '/mypass' }];
  await Promise.all(notices.map(n => self.registration.showNotification(n.title, { body: n.text, tag: n.tag, icon: '/icon-180.png', data: { url: n.url } })));
})()));

self.addEventListener('notificationclick', e => {
  const url = e.notification.data && e.notification.data.url;
  if (!url) return;          // the staff app's own alerts
  e.notification.close();
  e.waitUntil((async () => {
    const open = await self.clients.matchAll({ type: 'window', includeUncontrolled: true });
    const there = open.find(c => c.url === new URL(url, self.location.origin).href);
    return there ? there.focus() : self.clients.openWindow(url);
  })());
});
