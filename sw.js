// Service Worker for Adam's Apartment Hub — Web Push Critical Alerts (litter.exe)
self.addEventListener('install', () => {
    self.skipWaiting();
});

self.addEventListener('activate', (event) => {
    event.waitUntil(self.clients.claim());
});

self.addEventListener('push', (event) => {
    let payload = {
        title: 'litter.exe — Attention Needed',
        body: 'Litter-Robot 4 requires attention.',
        tag: 'litter-alert',
        url: './litter/'
    };

    if (event.data) {
        try {
            const parsed = event.data.json();
            if (parsed && typeof parsed === 'object') {
                payload = Object.assign(payload, parsed);
            }
        } catch (err) {
            const text = event.data.text();
            if (text) payload.body = text;
        }
    }

    const scopeBase = self.registration.scope || self.location.origin + '/';
    const iconUrl = new URL('litter/icon-192.png', scopeBase).href;
    const badgeUrl = new URL('litter/favicon.png', scopeBase).href;
    const rawTarget = payload.url ? payload.url.replace(/^\//, '') : 'litter/';
    const targetUrl = new URL(rawTarget, scopeBase).href;

    event.waitUntil(
        self.registration.showNotification(payload.title, {
            body: payload.body,
            icon: iconUrl,
            badge: badgeUrl,
            tag: payload.tag || 'litter-alert',
            renotify: true,
            data: { url: targetUrl }
        })
    );
});

self.addEventListener('notificationclick', (event) => {
    event.notification.close();
    const scopeBase = self.registration.scope || self.location.origin + '/';
    const targetUrl = (event.notification.data && event.notification.data.url) || new URL('litter/', scopeBase).href;

    event.waitUntil(
        self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((windowClients) => {
            for (const client of windowClients) {
                if (client.url.startsWith(scopeBase) && 'focus' in client) {
                    if ('navigate' in client && client.url !== targetUrl) {
                        return client.navigate(targetUrl).then((c) => (c ? c.focus() : null));
                    }
                    return client.focus();
                }
            }
            if (self.clients.openWindow) {
                return self.clients.openWindow(targetUrl);
            }
            return null;
        })
    );
});
