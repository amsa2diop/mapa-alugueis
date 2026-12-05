// Amsa imóveis: recebe os alertas de anúncios novos (enviados pela coleta) mesmo com o app fechado
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));

self.addEventListener('push', e => {
  let d = {};
  try { d = e.data ? e.data.json() : {}; } catch (_) {}
  const tarefas = [self.registration.showNotification(d.titulo || 'Amsa imóveis', {
    body: d.texto || 'Anúncios novos nos seus filtros salvos',
    tag: 'novos', renotify: true, icon: 'icone-192.png', badge: 'icone-192.png',
    data: {url: d.url || './'}
  })];
  // número no ícone do app: anúncios novos (sem repetir) desde a última vez que cada filtro foi aberto
  if (typeof d.badge === 'number' && self.navigator && self.navigator.setAppBadge)
    tarefas.push((d.badge ? self.navigator.setAppBadge(d.badge) : self.navigator.clearAppBadge()).catch(() => {}));
  e.waitUntil(Promise.all(tarefas));
});

self.addEventListener('notificationclick', e => {
  e.notification.close();
  const url = (e.notification.data && e.notification.data.url) || './';
  e.waitUntil(self.clients.matchAll({type: 'window', includeUncontrolled: true}).then(lista => {
    for (const c of lista) if ('focus' in c) return c.focus();
    return self.clients.openWindow(url);
  }));
});
