// Carte des localités : un point par fiche, commune ou lieu, avec un calque par groupe.
(() => {
  const zone = document.getElementById('plan-points'), donnees = document.getElementById('plan-donnees');
  if (!zone || !donnees) return;
  const points = JSON.parse(donnees.textContent);
  const BASE = 'https://unpkg.com/leaflet@1.9.4/dist/';
  const COULEURS = ['#1f6feb', '#c2410c', '#15803d', '#b91c1c', '#7e22ce', '#0f766e', '#a16207', '#be185d', '#4d7c0f', '#0369a1', '#6b7280'];
  const VISIBLES = 2;  // au-delà, les groupes attendent d'être cochés : des centaines de points seraient illisibles
  const element = (nom, attributs) => Object.assign(document.createElement(nom), attributs);

  const dessiner = () => {
    const carte = L.map(zone, { scrollWheelZoom: false, preferCanvas: true });
    L.tileLayer('https://tile.openstreetmap.org/{z}/{x}/{y}.png', { maxZoom: 19,
      attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">contributeurs OpenStreetMap</a>' }).addTo(carte);
    const groupes = {};
    points.forEach(p => {
      const g = groupes[p.g] ??= { calque: L.layerGroup(), couleur: COULEURS[Object.keys(groupes).length % COULEURS.length], n: 0 };
      g.n++;
      // Le nom vient de sources ouvertes à tous : inséré comme texte, jamais comme HTML
      const bulle = p.u ? element('a', { href: p.u, textContent: p.n }) : element('span', { textContent: p.n });
      if (p.u && !p.u.startsWith('/')) { bulle.target = '_blank'; bulle.rel = 'nofollow noopener'; }
      L.circleMarker([p.a, p.o], { radius: 7, weight: 2, color: '#fff', fillColor: g.couleur, fillOpacity: .95 })
        .bindPopup(bulle).addTo(g.calque);
    });
    const noms = Object.keys(groupes);
    noms.slice(0, VISIBLES).forEach(n => groupes[n].calque.addTo(carte));
    if (noms.length > 1) L.control.layers(null, Object.fromEntries(noms.map(n => [
      `<span class="plan-pastille" style="background:${groupes[n].couleur}"></span> ${n} (${groupes[n].n})`, groupes[n].calque])),
      { collapsed: noms.length > 6 || matchMedia('(max-width: 640px)').matches }).addTo(carte);
    carte.fitBounds(L.latLngBounds(points.map(p => [p.a, p.o])), { padding: [30, 30], maxZoom: 13 });
  };

  const charger = () => {
    document.head.append(element('link', { rel: 'stylesheet', href: BASE + 'leaflet.css', crossOrigin: '',
      integrity: 'sha256-p4NxAoJBhIIN+hmNHrzRCf9tD/miZyoHS5obTRR9BMY=' }));
    document.head.append(element('script', { src: BASE + 'leaflet.js', crossOrigin: '', onload: dessiner,
      integrity: 'sha256-20nQCchB9co0qIjJZRGuk2/Z9VM+kNiyxNV1lvTlZBo=',
      onerror: () => { zone.textContent = 'La carte ne peut pas être chargée pour le moment.'; } }));
  };
  new IntersectionObserver((vus, o) => { if (vus.some(v => v.isIntersecting)) { o.disconnect(); charger(); } },
    { rootMargin: '200px' }).observe(zone);
})();
