// Amsa imóveis: funciona sem internet e recebe os alertas de anúncios novos (enviados pela coleta) mesmo com o app fechado
/* ---------- funcionar sem internet ----------
   Com internet, tudo vem da rede e uma cópia fica guardada no aparelho. Sem internet (ou com a rede
   travada), usa a última cópia. Mapa e fotos: só o que já foi visto (o OpenStreetMap não permite
   baixar o mapa inteiro de uma vez). */
const APP = 'app-v1', DADOS = 'dados-v1', MAPA = 'mapa-v1', FOTOS = 'fotos-v1';
const IOS = /iPhone|iPad|iPod/.test(navigator.userAgent) || (/Macintosh/.test(navigator.userAgent) && !/Chrome|Firefox/.test(navigator.userAgent));
// fora do iPhone/Safari cada foto de outro site "pesa" vários MB na cota do navegador: guarda poucas
const LIMITE = {[MAPA]: 2500, [FOTOS]: IOS ? 1000 : 40};
const RAIZ = new URL('./', self.location).href;
const ESSENCIAL = ['./', 'manifest.json', 'icone-180.png', 'icone-192.png', 'config.json', 'perimetro_padrao.json',
  'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.css',
  'https://cdnjs.cloudflare.com/ajax/libs/leaflet.markercluster/1.5.3/MarkerCluster.min.css',
  'https://cdn.jsdelivr.net/npm/@geoman-io/leaflet-geoman-free@2.17.0/dist/leaflet-geoman.css',
  'https://cdnjs.cloudflare.com/ajax/libs/leaflet/1.9.4/leaflet.min.js',
  'https://cdnjs.cloudflare.com/ajax/libs/leaflet.markercluster/1.5.3/leaflet.markercluster.min.js',
  'https://cdn.jsdelivr.net/npm/@geoman-io/leaflet-geoman-free@2.17.0/dist/leaflet-geoman.min.js',
  'https://www.gstatic.com/firebasejs/10.14.1/firebase-app-compat.js',
  'https://www.gstatic.com/firebasejs/10.14.1/firebase-auth-compat.js',
  'https://www.gstatic.com/firebasejs/10.14.1/firebase-firestore-compat.js'];
const BIBLIOTECAS = ['cdnjs.cloudflare.com', 'cdn.jsdelivr.net', 'www.gstatic.com', 'fonts.googleapis.com', 'fonts.gstatic.com'];

self.addEventListener('install', e => {
  self.skipWaiting();
  // um a um: se um arquivo falhar, os outros ficam guardados do mesmo jeito
  e.waitUntil(caches.open(APP).then(c => Promise.all(ESSENCIAL.map(u => {
    const local = !u.startsWith('http');
    const onde = local && u.endsWith('.json') && u !== 'manifest.json' ? caches.open(DADOS) : c;
    return Promise.resolve(onde).then(k => k.add(new Request(u, {cache: local ? 'no-cache' : 'default'}))).catch(() => {});
  }))));
});
self.addEventListener('activate', e => e.waitUntil((async () => {
  // o armazenamento é dividido com os outros sites em amsa2diop.github.io (ex.: "sec-..." do Secretário):
  // apaga só versões antigas das cópias do próprio mapa
  for (const k of await caches.keys())
    if (/^(app|dados|mapa|fotos)-v\d+$/.test(k) && ![APP, DADOS, MAPA, FOTOS].includes(k)) await caches.delete(k);
  await self.clients.claim();
})()));

let gravadas = 0;
async function aparar(){
  for (const [nome, max] of Object.entries(LIMITE)) {
    const c = await caches.open(nome), ks = await c.keys();
    for (const k of ks.slice(0, Math.max(0, ks.length - max))) await c.delete(k);   // saem as mais antigas
  }
}
const marcada = r => new Response(r.body, {status: r.status, statusText: r.statusText, headers: (h => (h.set('x-guardado', '1'), h))(new Headers(r.headers))});

// rede primeiro; se falhar ou passar de `espera` ms, a cópia guardada (a rede continua e atualiza a cópia).
// `inteiro`: só entrega depois de baixar tudo, para uma queda no meio não deixar arquivo pela metade
async function redeOuGuardado(e, pedido, nome, chave, espera, inteiro){
  const c = await caches.open(nome);
  let usouGuardado = false;
  const rede = (async () => {
    const r = await fetch(pedido);
    if (inteiro && r.ok) {
      const copia = r.clone();
      try { await c.put(chave, r); }
      catch (erro) {   // queda no meio: fica a cópia anterior; sem espaço no aparelho: entrega assim mesmo
        if (usouGuardado || (erro.name !== 'QuotaExceededError' && await c.match(chave))) throw erro;
        return copia;
      }
      copia.body && copia.body.cancel && copia.body.cancel().catch(() => {});
      return c.match(chave);
    }
    if (r.ok || r.type === 'opaque') {
      const copia = r.clone();
      e.waitUntil(c.put(chave, copia).then(() => (LIMITE[nome] && ++gravadas % 50 === 0) ? aparar() : null).catch(() => {}));
    }
    return r;
  })();
  e.waitUntil(rede.catch(() => {}));
  const tem = await c.match(chave);
  if (!tem) return rede;
  let relogio;
  const demorou = new Promise(ok => { relogio = setTimeout(() => ok(null), espera); });
  const r = await Promise.race([rede.catch(() => null), demorou]);
  clearTimeout(relogio);
  if (r && r.status < 500) return r;
  usouGuardado = true;
  return nome === DADOS ? marcada(tem) : tem;
}

self.addEventListener('fetch', e => {
  const q = e.request;
  if (q.method !== 'GET') return;
  const u = new URL(q.url);
  if (u.origin === self.location.origin) {
    if (!u.href.startsWith(RAIZ)) return;
    const limpo = u.origin + u.pathname;   // sem ?t= / ?g=: uma cópia só de cada arquivo
    if (q.mode === 'navigate') e.respondWith(redeOuGuardado(e, q, APP, RAIZ, 4000));
    else if (u.pathname.endsWith('.json') && !u.pathname.endsWith('manifest.json'))
      e.respondWith(redeOuGuardado(e, q, DADOS, limpo, 60000, true));   // a página já mostra a cópia sozinha: aqui só cai nela se a rede falhar
    else e.respondWith(redeOuGuardado(e, q, APP, limpo, 4000));
    return;
  }
  if (BIBLIOTECAS.includes(u.hostname)) {   // versões fixas: a cópia vale sempre
    e.respondWith(caches.match(q.url).then(r => r || fetch(q.url, {mode: 'cors', credentials: 'omit'}).then(n => {
      if (n.ok) { const k = n.clone(); e.waitUntil(caches.open(APP).then(c => c.put(q.url, k)).catch(() => {})); }
      return n;
    })));
    return;
  }
  if (q.destination !== 'image') return;
  if (u.hostname === 'tile.openstreetmap.org') {
    e.respondWith(redeOuGuardado(e, new Request(q.url, {mode: 'cors', credentials: 'omit'}), MAPA, q.url, 5000));
    return;
  }
  e.respondWith(redeOuGuardado(e, q, FOTOS, q.url, 8000));
});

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
