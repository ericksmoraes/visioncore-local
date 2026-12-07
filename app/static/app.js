'use strict';
const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];

const state = { cameras: [], view: null, eventsTab: 'lpr' };
const TYPE_LABELS = { plate: 'Placas', vehicle: 'Veículos', person: 'Pessoas', text: 'Texto' };
const FORMAT_LABELS = { mercosul: 'Mercosul', antiga: 'Antiga', invalida: 'Fora do padrão' };
const ACCESS_LABELS = { authorized: 'Autorizada', not_authorized: 'Não autorizada', blocked: 'Bloqueada', expired: 'Fora da validade', unknown: 'Leitura incompleta' };
function accessBadge(status, label) { return `<span class="access ${status}">${esc(label || ACCESS_LABELS[status] || '')}</span>`; }
const STATUS_LABELS = { pending: 'Pendente', confirmed: 'Confirmada', corrected: 'Corrigida', false_positive: 'Falso positivo' };

async function api(path, options = {}) {
  const r = await fetch(path, { ...options, headers: { 'Content-Type': 'application/json', ...(options.headers || {}) } });
  if (!r.ok) {
    let d = {};
    try { d = await r.json(); } catch { /* corpo vazio */ }
    const detail = Array.isArray(d.detail) ? d.detail.map(x => x.msg).join('; ') : d.detail;
    throw Error(detail || `HTTP ${r.status}`);
  }
  if (r.status === 204) return null;
  return r.json();
}
function esc(s) { return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])); }
function fmtDate(iso) { return iso ? new Date(iso).toLocaleString('pt-BR') : '—'; }
function fmtDuration(sec) {
  sec = Math.max(0, Math.round(sec));
  if (sec < 60) return `${sec} s`;
  if (sec < 3600) return `${Math.floor(sec / 60)} min ${sec % 60 ? `${sec % 60} s` : ''}`.trim();
  return `${Math.floor(sec / 3600)} h ${Math.floor(sec % 3600 / 60)} min`;
}
function pct(v) { return `${Math.round((v || 0) * 100)}%`; }
function displayPlate(t) { // placa antiga com hífen: ABC-1234
  const c = String(t || '').toUpperCase().replace(/[^A-Z0-9]/g, '');
  return /^[A-Z]{3}[0-9]{4}$/.test(c) ? `${c.slice(0, 3)}-${c.slice(3)}` : (t || '');
}
function plateChip(text, format) {
  const t = esc(displayPlate(text) || '—');
  return `<span class="plate-chip ${format === 'antiga' ? 'old' : ''} ${format === 'invalida' ? 'invalid' : ''}"><i>${format === 'antiga' ? '' : 'BRASIL'}</i>${t}</span>`;
}
function msg(t, error = false) { const m = $('#message'); m.textContent = t; m.style.color = error ? 'var(--danger)' : 'var(--accent)'; }
function clean(t) { return String(t || '').toUpperCase().replace(/[^A-Z0-9]/g, ''); }
function plateFormat(t) {
  if (/^[A-Z]{3}[0-9][A-Z][0-9]{2}$/.test(t)) return 'mercosul';
  if (/^[A-Z]{3}[0-9]{4}$/.test(t)) return 'antiga';
  return 'invalida';
}

/* ============================== navegação ============================== */
const VIEWS = ['monitor', 'zones', 'events', 'plates', 'training', 'authorized', 'integrations', 'system'];
const LEGACY = { overview: 'monitor', 'camera-management': 'monitor', ocr: 'events' };
function showView() {
  let v = location.hash.slice(1);
  v = LEGACY[v] || v;
  if (!VIEWS.includes(v)) v = 'monitor';
  const previous = state.view;
  state.view = v;
  $$('.view').forEach(s => { s.hidden = s.dataset.view !== v; });
  $$('[data-nav]').forEach(a => a.classList.toggle('active', a.dataset.nav === v));
  $(`[data-nav="${v}"]`)?.scrollIntoView({ inline: 'center', block: 'nearest' });
  live.setActive(v === 'monitor'); // fora da tela Câmeras o navegador não recebe vídeo
  if (v === 'system') system.load();
  if (v === 'integrations') integ.load();
  if (v === 'zones') zone.open();
  if (v === 'events') refreshEvents();
  if (v === 'plates') loadPlatesSummary();
  if (v === 'training') training.load();
  if (v === 'authorized') auth.load();
  window.scrollTo(0, 0);
}
window.addEventListener('hashchange', showView);

/* ============================== câmeras e vídeo ao vivo ============================== */
// Todo o vídeo chega por um único WebSocket, então não há limite de câmeras por tela além do
// que o computador aguenta. A grade mostra só a página atual; o resto não consome nada.
const GRID_SIZES = [1, 4, 9, 16, 25, 36];
const live = {
  ws: null, connected: false, active: false, retry: 1000, page: 0, focus: null,
  tiles: new Map(), // id -> { img, pending, url, live }
  layout() { return $('#grid-layout').value; },
  perPage() {
    if (this.focus) return 1;
    const l = this.layout();
    if (l !== 'auto') return Number(l);
    const n = state.cameras.length;
    return GRID_SIZES.find(s => s >= n) || 36;
  },
  pages() { return Math.max(1, Math.ceil(state.cameras.length / this.perPage())); },
  pageCameras() {
    if (this.focus) return state.cameras.filter(c => c.id === this.focus);
    const per = this.perPage();
    this.page = Math.min(this.page, this.pages() - 1);
    return state.cameras.slice(this.page * per, this.page * per + per);
  },
  fps(n) { return n <= 4 ? 8 : n <= 9 ? 6 : n <= 16 ? 4 : 2; },
  connect() {
    if (this.ws && this.ws.readyState <= 1) return;
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const ws = new WebSocket(`${proto}://${location.host}/ws/live`);
    ws.binaryType = 'arraybuffer';
    this.ws = ws;
    ws.onopen = () => { this.connected = true; this.retry = 1000; this.subscribe(); if (this.hq) ws.send(JSON.stringify({ hq: this.hq })); };
    ws.onmessage = ev => (typeof ev.data === 'string' ? this.onState(JSON.parse(ev.data)) : this.onFrame(ev.data));
    ws.onclose = () => {
      this.connected = false;
      if (this.ws === ws) setTimeout(() => this.connect(), this.retry); // servidor reiniciou: reconecta
      this.retry = Math.min(this.retry * 2, 10000);
    };
  },
  subscribe() {
    const ids = this.active && !document.hidden ? this.pageCameras().map(c => c.id) : [];
    if (this.connected) this.ws.send(JSON.stringify({ subscribe: ids, fps: this.fps(ids.length) }));
    this.updateCount();
  },
  setActive(on) { this.active = on; this.subscribe(); },
  hq: null,
  setHQ(id) { // câmera ampliada com zoom: recebe o quadro em resolução completa
    if (this.hq === id) return;
    this.hq = id;
    if (this.connected) this.ws.send(JSON.stringify({ hq: id }));
  },
  onFrame(buf) {
    const id = new DataView(buf).getUint32(0);
    const t = this.tiles.get(id);
    if (!t || t.pending) return; // navegador ainda desenhando o quadro anterior: pula este
    t.pending = true;
    const url = URL.createObjectURL(new Blob([new Uint8Array(buf, 4)], { type: 'image/jpeg' }));
    t.img.onload = () => {
      if (t.url) URL.revokeObjectURL(t.url);
      t.url = url; t.pending = false;
      if (!t.live) { t.live = true; t.img.classList.remove('stale'); this.setLabel(id, 'Ao vivo'); this.updateCount(); }
    };
    t.img.onerror = () => { URL.revokeObjectURL(url); t.pending = false; };
    t.img.src = url;
  },
  onState(m) {
    if (m.type !== 'state') return;
    const t = this.tiles.get(m.camera_id); if (!t) return;
    const tile = $(`#tile-${m.camera_id}`);
    tile?.classList.toggle('has-error', m.state === 'error');
    const dec = $(`#dec-${m.camera_id}`);
    if (dec) { dec.textContent = m.decoder === 'cpu' ? 'CPU' : m.decoder === 'conectando' ? '' : `GPU ${m.decoder}`; dec.classList.toggle('gpu', !['cpu', 'conectando'].includes(m.decoder)); }
    if (m.state === 'error') {
      t.live = false; this.setLabel(m.camera_id, 'Sem imagem');
      $(`#status-${m.camera_id}`).textContent = `${String(m.message || 'Sem resposta').replace(/[.\s]+$/, '')}. Tentando reconectar…`;
    } else {
      $(`#status-${m.camera_id}`).textContent = '';
      if (m.state === 'connecting' && !t.live) this.setLabel(m.camera_id, t.img.classList.contains('stale') && t.img.naturalWidth ? 'Conectando… (última imagem)' : 'Conectando…');
    }
    this.updateCount();
  },
  setLabel(id, text) { const l = $(`#tile-${id} .stream-label`); if (l) l.textContent = text; },
  updateCount() { $('#online').textContent = String([...this.tiles.values()].filter(t => t.live).length); },
  open(id) { this.focus = id; renderCameras(); },
  close() { this.focus = null; this.setHQ(null); renderCameras(); },
};
document.addEventListener('visibilitychange', () => live.subscribe()); // aba oculta não recebe vídeo

async function loadCameras() {
  try {
    state.cameras = await api('/api/cameras');
    $('#count').textContent = state.cameras.length;
    if (live.focus && !state.cameras.some(c => c.id === live.focus)) live.focus = null;
    renderCameras();
    zone.fillSelect();
  } catch (e) { msg(e.message, true); }
}

function roiOverlay(c) {
  if (!c.roi) return '';
  const pts = c.roi.map(([x, y]) => `${x},${y}`).join(' ');
  return `<svg class="roi-overlay" viewBox="0 0 1 1" preserveAspectRatio="none" aria-hidden="true"><polygon points="${pts}"/></svg>`;
}

function renderCameras() {
  for (const t of live.tiles.values()) if (t.url) URL.revokeObjectURL(t.url);
  live.tiles.clear();
  const grid = $('#camera-grid');
  const cams = live.pageCameras();
  const per = live.perPage();
  const cols = Math.ceil(Math.sqrt(per));
  grid.style.setProperty('--cols', cols);
  grid.classList.toggle('dense', cols >= 4);
  $('#grid-pager').hidden = live.focus || live.pages() <= 1;
  $('#page-label').textContent = `Página ${live.page + 1} de ${live.pages()}`;
  $('#page-prev').disabled = live.page === 0; $('#page-next').disabled = live.page >= live.pages() - 1;
  $('#focus-back').hidden = !live.focus;
  if (!state.cameras.length) {
    grid.innerHTML = '<div class="empty">Nenhuma câmera cadastrada. Adicione uma fonte RTSP acima.</div>';
    live.subscribe(); return;
  }
  grid.innerHTML = cams.map(c => {
    const types = c.detection_types.map(t => `<span class="badge">${TYPE_LABELS[t] || t}</span>`).join('');
    const analysis = c.analysis_enabled ? (c.roi ? 'Área definida' : 'Imagem inteira') : 'Análise pausada';
    return `<article class="camera tile" id="tile-${c.id}" tabindex="0" data-id="${c.id}">
      <div class="preview">
        <div class="zoomable"><img class="frame stale" src="/api/cameras/${c.id}/last.jpg?t=${Date.now()}" alt="Câmera ${esc(c.name)}" onerror="this.removeAttribute('src')">
        ${roiOverlay(c)}</div><span class="stream-label">Conectando…</span><span class="decoder" id="dec-${c.id}"></span>
        <div class="tile-name"><strong>${esc(c.name)}</strong><small>${esc(c.location || '')}</small></div>
      </div>
      <div class="camera-info">
        <div class="badges">${types}<span class="badge ${c.analysis_enabled ? '' : 'off'}">${analysis}</span></div>
        <div class="actions">
          ${live.focus ? '' : `<button class="ghost" data-act="focus" data-id="${c.id}" title="Ver esta câmera em tela cheia">⤢ Ampliar</button>`}
          ${c.detection_types.includes('plate') ? `<button class="ghost" data-act="read" data-id="${c.id}" title="Lê a placa na imagem de agora e mostra o resultado">Ler agora</button>` : ''}
          <button class="ghost" data-act="test" data-id="${c.id}">Testar</button>
          <button class="ghost" data-act="zone" data-id="${c.id}">Área</button>
          <button class="ghost" data-act="edit" data-id="${c.id}">Editar</button>
          <button class="ghost" data-act="snapshot" data-id="${c.id}">Snapshot</button>
          <button class="danger" data-act="remove" data-id="${c.id}">Excluir</button>
        </div>
      </div>
      <small class="tile-status" id="status-${c.id}"></small></article>`;
  }).join('');
  cams.forEach(c => live.tiles.set(c.id, { img: $(`#tile-${c.id} img.frame`), pending: false, url: null, live: false }));
  if (live.focus) viewZoom.attach($(`#tile-${live.focus} .preview`));
  live.subscribe();
}

$('#camera-grid').addEventListener('click', e => {
  const b = e.target.closest('button[data-act]');
  if (!b) return;
  const id = Number(b.dataset.id);
  ({ test: testCam, read: id => processDialog.open(id), focus: id => live.open(id), zone: id => { zone.pending = id; location.hash = 'zones'; },
     edit: editCam, snapshot, remove: removeCam })[b.dataset.act](id);
});
$('#camera-grid').addEventListener('dblclick', e => {
  const tile = e.target.closest('.tile'); if (!tile || e.target.closest('button')) return;
  if (live.focus && viewZoom.s > 1) return viewZoom.reset(); // ampliada com zoom: duplo clique volta ao normal
  live.focus ? live.close() : live.open(Number(tile.dataset.id));
});
$('#grid-layout').addEventListener('change', () => {
  live.page = 0; live.focus = null;
  try { localStorage.setItem('vc-grid', $('#grid-layout').value); } catch { }
  renderCameras();
});
$('#page-prev').addEventListener('click', () => { live.page = Math.max(0, live.page - 1); renderCameras(); });
$('#page-next').addEventListener('click', () => { live.page = Math.min(live.pages() - 1, live.page + 1); renderCameras(); });
$('#focus-back').addEventListener('click', () => live.close());
$('#reload-cameras').addEventListener('click', () => loadCameras());
document.addEventListener('keydown', e => {
  if (state.view !== 'monitor' || e.target.closest('input, select, textarea')) return;
  if (e.key === 'Escape' && live.focus) live.close();
  if (e.key === 'ArrowRight' && !live.focus) $('#page-next').click();
  if (e.key === 'ArrowLeft' && !live.focus) $('#page-prev').click();
});
try { const g = localStorage.getItem('vc-grid'); if (g) $('#grid-layout').value = g; } catch { }

$('#show-url').addEventListener('change', e => { $('#url').type = e.target.checked ? 'text' : 'password'; });
$('#camera-form').addEventListener('submit', async e => {
  e.preventDefault();
  const id = $('#camera-id').value;
  const payload = { name: $('#name').value, location: $('#location').value, rtsp_url: $('#url').value };
  try {
    await api(id ? `/api/cameras/${id}` : '/api/cameras', { method: id ? 'PUT' : 'POST', body: JSON.stringify(payload) });
    resetForm();
    msg(id ? 'Câmera atualizada.' : 'Câmera adicionada. Defina a área de detecção em "Área".');
    await loadCameras();
  } catch (err) { msg(err.message, true); }
});
function resetForm() {
  $('#camera-form').reset(); $('#camera-id').value = ''; $('#url').type = 'password';
  $('#form-title').textContent = 'Adicionar câmera'; $('#submit-camera').textContent = '＋ Adicionar fonte'; $('#cancel-edit').hidden = true;
}
$('#cancel-edit').addEventListener('click', resetForm);
function editCam(id) {
  const c = state.cameras.find(x => x.id === id); if (!c) return;
  $('#camera-id').value = c.id; $('#name').value = c.name; $('#location').value = c.location || ''; $('#url').value = c.rtsp_url;
  $('#url').type = 'text'; $('#show-url').checked = true;
  $('#form-title').textContent = `Editar câmera: ${c.name}`; $('#submit-camera').textContent = 'Salvar alterações'; $('#cancel-edit').hidden = false;
  $('#camera-form').scrollIntoView({ behavior: 'smooth', block: 'center' }); $('#name').focus();
}
async function testCam(id) {
  const s = $(`#status-${id}`); s.textContent = 'Testando stream…';
  try {
    const d = await api(`/api/cameras/${id}/test`, { method: 'POST' });
    s.textContent = `Online: ${d.codec || 'codec?'}, ${d.width || '?'}×${d.height || '?'}, FPS ${d.fps || '?'}`;
  } catch (e) { s.textContent = e.message; }
}
async function fetchSnapshot(id) {
  const r = await fetch(`/api/cameras/${id}/snapshot`, { method: 'POST' });
  if (!r.ok) { let d = {}; try { d = await r.json(); } catch { } throw Error(d.detail || 'Falha ao capturar imagem.'); }
  return r.blob();
}
async function snapshot(id) {
  const s = $(`#status-${id}`); s.textContent = 'Capturando…';
  try {
    const blob = await fetchSnapshot(id);
    const a = document.createElement('a');
    a.href = URL.createObjectURL(blob); a.download = `visioncore-camera-${id}.jpg`; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    s.textContent = 'Snapshot capturado em resolução completa.';
  } catch (e) { s.textContent = e.message; }
}
async function removeCam(id) {
  if (!confirm('Excluir esta câmera?')) return;
  try { await api(`/api/cameras/${id}`, { method: 'DELETE' }); await loadCameras(); } catch (e) { msg(e.message, true); }
}

/* ============================== canvas base ============================== */
// Mantém o canvas do tamanho do contêiner, na proporção da imagem, e converte coordenadas.
function fitCanvas(canvas, wrap, imgW, imgH) {
  const dpr = window.devicePixelRatio || 1;
  const w = wrap.clientWidth;
  const h = Math.round(w * imgH / imgW);
  canvas.style.width = `${w}px`; canvas.style.height = `${h}px`;
  canvas.width = Math.round(w * dpr); canvas.height = Math.round(h * dpr);
  const ctx = canvas.getContext('2d');
  ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
  return { ctx, w, h };
}
function pointerPos(canvas, e) {
  const r = canvas.getBoundingClientRect();
  return { x: e.clientX - r.left, y: e.clientY - r.top, w: r.width, h: r.height };
}
function loadImage(src) {
  return new Promise((resolve, reject) => { const i = new Image(); i.onload = () => resolve(i); i.onerror = () => reject(Error('Imagem indisponível.')); i.src = src; });
}
const css = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();

/* ============================== área de detecção ============================== */
const zone = {
  cameraId: null, img: null, points: [], drag: null, hover: -1, pending: null, dirty: false,
  canvas: $('#zone-canvas'), wrap: $('#zone-wrap'), size: { w: 0, h: 0 },

  fillSelect() {
    const sel = $('#zone-camera');
    const current = this.cameraId;
    sel.innerHTML = state.cameras.length
      ? state.cameras.map(c => `<option value="${c.id}">${esc(c.name)}</option>`).join('')
      : '<option value="">Nenhuma câmera cadastrada</option>';
    if (current && state.cameras.some(c => c.id === current)) sel.value = current;
  },
  open() {
    this.fillSelect();
    const target = this.pending || this.cameraId || state.cameras[0]?.id;
    this.pending = null;
    if (target && target !== this.cameraId) this.select(target);
    else this.draw();
  },
  camera() { return state.cameras.find(c => c.id === this.cameraId); },
  select(id) {
    if (this.dirty && !confirm('Descartar as alterações não salvas desta área?')) { $('#zone-camera').value = this.cameraId; return; }
    this.cameraId = Number(id); $('#zone-camera').value = this.cameraId;
    const c = this.camera(); if (!c) return;
    this.points = (c.roi || []).map(([x, y]) => ({ x, y }));
    $$('input[name=dtype]').forEach(i => { i.checked = c.detection_types.includes(i.value); });
    $('#zone-enabled').checked = c.analysis_enabled;
    $('#zone-alert').checked = c.alert_unauthorized;
    $('#zone-trigger').value = c.trigger_mode || 'continuous';
    $('#zone-window').value = c.trigger_window_s ?? 10;
    const mt = c.motion_threshold ?? 0.02;
    $('#zone-motion').value = ['0.005', '0.02', '0.06'].reduce((a, b) => Math.abs(b - mt) < Math.abs(a - mt) ? b : a);
    $('#zone-absence').value = c.plate_absence_s ?? 30;
    $('#zone-strict').checked = c.plate_strict !== false;
    const z = c.analysis_zoom || 1;
    $('#zone-zoom').value = ['1', '1.5', '2', '3'].reduce((a, b) => Math.abs(b - z) < Math.abs(a - z) ? b : a);
    $('#zone-native').checked = !!c.native_resolution;
    $('#zone-repeat').value = Math.round((c.plate_repeat_s ?? 0) / 60);
    zoneTriggerUI();
    this.img = null; this.dirty = false; $('#zone-message').textContent = '';
    this.draw();
    this.capture();
  },
  async capture() {
    const id = this.cameraId; if (!id) return;
    $('#zone-empty').textContent = 'Capturando imagem da câmera…'; $('#zone-empty').hidden = false;
    try {
      const blob = await fetchSnapshot(id);
      const url = URL.createObjectURL(blob);
      const img = await loadImage(url);
      if (id !== this.cameraId) return;
      this.img = img; this.draw();
    } catch (e) {
      $('#zone-empty').textContent = `${e.message} Você ainda pode desenhar a área sobre o fundo vazio.`;
      if (!this.img) { this.img = { width: 16, height: 9, placeholder: true }; this.draw(); $('#zone-empty').hidden = false; }
    }
  },
  draw() {
    const img = this.img;
    $('#zone-empty').hidden = !!img && !img.placeholder;
    if (!img) { this.canvas.style.height = '0px'; this.updateSummary(); return; }
    const { ctx, w, h } = fitCanvas(this.canvas, this.wrap, img.width, img.height);
    this.size = { w, h };
    if (img.placeholder) { ctx.fillStyle = css('--panel2'); ctx.fillRect(0, 0, w, h); } else ctx.drawImage(img, 0, 0, w, h);
    const pts = this.points.map(p => ({ x: p.x * w, y: p.y * h }));
    if (pts.length >= 3) {
      ctx.save(); // escurece o que fica fora da área
      ctx.beginPath(); ctx.rect(0, 0, w, h);
      ctx.moveTo(pts[0].x, pts[0].y); pts.slice(1).forEach(p => ctx.lineTo(p.x, p.y)); ctx.closePath();
      ctx.fillStyle = 'rgba(4,8,14,.55)'; ctx.fill('evenodd'); ctx.restore();
    }
    if (pts.length) {
      ctx.beginPath(); ctx.moveTo(pts[0].x, pts[0].y); pts.slice(1).forEach(p => ctx.lineTo(p.x, p.y));
      if (pts.length >= 3) ctx.closePath();
      ctx.lineWidth = 2; ctx.strokeStyle = css('--accent'); ctx.setLineDash(pts.length >= 3 ? [] : [6, 4]); ctx.stroke(); ctx.setLineDash([]);
      pts.forEach((p, i) => {
        ctx.beginPath(); ctx.arc(p.x, p.y, i === this.hover ? 7 : 5, 0, Math.PI * 2);
        ctx.fillStyle = i === 0 ? css('--accent') : '#fff'; ctx.fill();
        ctx.lineWidth = 2; ctx.strokeStyle = '#0a111c'; ctx.stroke();
      });
    }
    this.updateSummary();
  },
  updateSummary() {
    const n = this.points.length;
    let text;
    if (n === 0) text = 'Sem área: a imagem inteira será analisada.';
    else if (n < 3) text = `${n} ponto${n > 1 ? 's' : ''}. A área precisa de pelo menos 3.`;
    else {
      let a = 0; // área do polígono (fórmula do laço)
      for (let i = 0; i < n; i++) { const p = this.points[i], q = this.points[(i + 1) % n]; a += p.x * q.y - q.x * p.y; }
      text = `Área com ${n} pontos, cobrindo ${Math.round(Math.abs(a) / 2 * 100)}% da imagem.`;
    }
    $('#zone-summary').textContent = text + (this.dirty ? ' Alterações não salvas.' : '');
  },
  changed() { this.dirty = true; this.draw(); },
  hit(px, py) {
    const { w, h } = this.size;
    return this.points.findIndex(p => Math.hypot(p.x * w - px, p.y * h - py) <= 10);
  },
  edgeHit(px, py) {
    const { w, h } = this.size; const n = this.points.length;
    if (n < 3) return -1;
    for (let i = 0; i < n; i++) {
      const a = this.points[i], b = this.points[(i + 1) % n];
      const ax = a.x * w, ay = a.y * h, bx = b.x * w, by = b.y * h;
      const len2 = (bx - ax) ** 2 + (by - ay) ** 2; if (!len2) continue;
      const t = Math.max(0, Math.min(1, ((px - ax) * (bx - ax) + (py - ay) * (by - ay)) / len2));
      if (Math.hypot(ax + t * (bx - ax) - px, ay + t * (by - ay) - py) <= 7) return i;
    }
    return -1;
  },
  inside(px, py) {
    const { w, h } = this.size; const pts = this.points; let inside = false;
    if (pts.length < 3) return false;
    for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
      const xi = pts[i].x * w, yi = pts[i].y * h, xj = pts[j].x * w, yj = pts[j].y * h;
      if ((yi > py) !== (yj > py) && px < (xj - xi) * (py - yi) / (yj - yi) + xi) inside = !inside;
    }
    return inside;
  },
  async save() {
    if (!this.cameraId) return;
    if (this.points.length > 0 && this.points.length < 3) { $('#zone-message').textContent = 'Adicione pelo menos 3 pontos ou limpe a área.'; return; }
    const payload = {
      roi: this.points.length ? this.points.map(p => [p.x, p.y]) : null,
      detection_types: $$('input[name=dtype]:checked').map(i => i.value),
      enabled: $('#zone-enabled').checked,
      alert_unauthorized: $('#zone-alert').checked,
      trigger_mode: $('#zone-trigger').value,
      trigger_window_s: Math.max(2, Math.min(300, Number($('#zone-window').value) || 10)),
      motion_threshold: Number($('#zone-motion').value),
      plate_strict: $('#zone-strict').checked,
      analysis_zoom: Number($('#zone-zoom').value),
      native_resolution: $('#zone-native').checked,
      plate_absence_s: Math.max(5, Math.min(3600, Number($('#zone-absence').value) || 30)),
      plate_repeat_s: Math.max(0, Math.min(1440, Number($('#zone-repeat').value) || 0)) * 60,
    };
    try {
      const updated = await api(`/api/cameras/${this.cameraId}/analysis`, { method: 'PUT', body: JSON.stringify(payload) });
      const i = state.cameras.findIndex(c => c.id === updated.id); if (i >= 0) state.cameras[i] = updated;
      renderCameras();
      this.dirty = false; this.updateSummary();
      $('#zone-message').textContent = payload.detection_types.length ? 'Configuração salva. Vale a partir do próximo ciclo da análise.' : 'Salvo. Nenhum tipo marcado: esta câmera não será analisada.';
    } catch (e) { $('#zone-message').textContent = e.message; }
  },
};
(function bindZone() {
  const c = zone.canvas;
  const clamp = v => Math.max(0, Math.min(1, v));
  c.addEventListener('pointerdown', e => {
    if (e.button !== 0 || !zone.img) return;
    const p = pointerPos(c, e); c.setPointerCapture(e.pointerId);
    let i = zone.hit(p.x, p.y);
    if (i >= 0) { zone.drag = { type: 'vertex', i }; return; }
    const edge = zone.edgeHit(p.x, p.y);
    if (edge >= 0) { zone.points.splice(edge + 1, 0, { x: p.x / p.w, y: p.y / p.h }); zone.drag = { type: 'vertex', i: edge + 1 }; zone.changed(); return; }
    if (zone.inside(p.x, p.y)) { zone.drag = { type: 'move', sx: p.x, sy: p.y, orig: zone.points.map(q => ({ ...q })), moved: false }; return; }
    zone.points.push({ x: clamp(p.x / p.w), y: clamp(p.y / p.h) });
    zone.drag = { type: 'vertex', i: zone.points.length - 1 }; zone.changed();
  });
  c.addEventListener('pointermove', e => {
    if (!zone.img) return;
    const p = pointerPos(c, e);
    const d = zone.drag;
    if (!d) {
      const i = zone.hit(p.x, p.y);
      if (i !== zone.hover) { zone.hover = i; zone.draw(); }
      c.style.cursor = i >= 0 ? 'grab' : zone.edgeHit(p.x, p.y) >= 0 ? 'copy' : zone.inside(p.x, p.y) ? 'move' : 'crosshair';
      return;
    }
    if (d.type === 'vertex') { zone.points[d.i] = { x: clamp(p.x / p.w), y: clamp(p.y / p.h) }; zone.changed(); }
    else {
      let dx = (p.x - d.sx) / p.w, dy = (p.y - d.sy) / p.h;
      const xs = d.orig.map(q => q.x), ys = d.orig.map(q => q.y);
      dx = Math.max(-Math.min(...xs), Math.min(1 - Math.max(...xs), dx));
      dy = Math.max(-Math.min(...ys), Math.min(1 - Math.max(...ys), dy));
      zone.points = d.orig.map(q => ({ x: q.x + dx, y: q.y + dy })); zone.changed();
    }
  });
  const end = () => { zone.drag = null; };
  c.addEventListener('pointerup', end); c.addEventListener('pointercancel', end);
  c.addEventListener('contextmenu', e => {
    e.preventDefault();
    const p = pointerPos(c, e); const i = zone.hit(p.x, p.y);
    if (i >= 0) { zone.points.splice(i, 1); zone.hover = -1; zone.changed(); }
  });
  $('#zone-camera').addEventListener('change', e => e.target.value && zone.select(e.target.value));
  $('#zone-capture').addEventListener('click', () => zone.capture());
  $('#zone-rect').addEventListener('click', () => { zone.points = [{ x: .15, y: .35 }, { x: .85, y: .35 }, { x: .85, y: .9 }, { x: .15, y: .9 }]; zone.changed(); });
  $('#zone-undo').addEventListener('click', () => { zone.points.pop(); zone.changed(); });
  $('#zone-clear').addEventListener('click', () => { zone.points = []; zone.changed(); });
  $('#zone-save').addEventListener('click', () => zone.save());
  $$('#zone-trigger, #zone-window, #zone-motion, #zone-absence, #zone-repeat, #zone-strict, #zone-zoom, #zone-native').forEach(i => i.addEventListener('input', () => { zone.dirty = true; zone.updateSummary(); zoneTriggerUI(); }));
$$('input[name=dtype], #zone-enabled, #zone-alert').forEach(i => i.addEventListener('change', () => { zone.dirty = true; zone.updateSummary(); }));
  window.addEventListener('resize', () => { if (state.view === 'zones') zone.draw(); if (state.view === 'training') training.draw(); });
})();

/* ============================== análise e eventos ============================== */
let analysisRunning = false;
async function loadAnalysisStatus() {
  try {
    const s = await api('/api/analysis/status');
    analysisRunning = s.running;
    const label = s.stopping ? 'Finalizando a captura atual…' : s.running ? `Análise ativa, a cada ${s.interval} s (${s.phase})` : 'Análise parada';
    $('#ocr-state').classList.toggle('running', s.running); $('#pill-dot').classList.toggle('running', s.running);
    $('#ocr-status-text').textContent = label;
    $('#pill-text').textContent = s.running ? `Análise ativa (${s.interval} s)` : 'Análise parada';
    $('#ocr-toggle').textContent = s.running ? '■ Parar análise' : '▶ Iniciar análise';
    $('#ocr-toggle').disabled = s.stopping;
    $('#ocr-error').textContent = s.stalled
      ? `A análise parece travada há ${s.stalled_for} s (${s.phase}). Clique em Parar e depois Iniciar; se repetir, veja a mensagem no console do servidor.`
      : s.last_error ? `Último erro: ${s.last_error}` : '';
    const en = s.engine;
    const detector = en.plate_detector === 'opencv'
      ? 'Placas: método clássico OpenCV (sem models/plate.pt)'
      : `Placas: YOLO (${esc(en.plate_model)})`;
    const device = en.device === 'cuda' ? `GPU NVIDIA${en.gpu_name ? ` (${esc(en.gpu_name)})` : ''}` : 'CPU';
    $('#engine-info').innerHTML = [
      `<span>Processamento: <b>${device}</b></span>`,
      `<span>${detector}</span>`,
      `<span>Veículos e pessoas: ${en.object_model_error ? '<b class="warn">indisponível</b>' : en.object_model_loaded ? 'YOLO carregado' : 'carrega no primeiro uso'}</span>`,
      `<span>OCR: ${en.ocr_loaded ? 'EasyOCR carregado' : 'carrega no primeiro uso'}</span>`,
      s.last_cycle_seconds != null ? `<span>Último ciclo: ${s.last_cycle_seconds} s</span>` : '',
    ].join('');
  } catch (e) { $('#ocr-error').textContent = e.message; }
}
$('#ocr-toggle').addEventListener('click', async () => {
  try {
    if (analysisRunning) await api('/api/analysis/stop', { method: 'POST' });
    else await api(`/api/analysis/start?interval=${encodeURIComponent($('#ocr-interval').value)}`, { method: 'POST' });
  } catch (e) { $('#ocr-error').textContent = e.message; }
  await loadAnalysisStatus();
});

$$('.tab').forEach(t => t.addEventListener('click', () => {
  state.eventsTab = t.dataset.tab;
  $$('.tab').forEach(x => x.classList.toggle('active', x === t));
  $$('[data-tabpanel]').forEach(p => { p.hidden = p.dataset.tabpanel !== state.eventsTab; });
  refreshEvents();
}));
const emptyRow = (cols, text) => `<tr><td colspan="${cols}" class="empty-cell">${text}</td></tr>`;
async function refreshEvents() {
  try {
    if (state.eventsTab === 'lpr') {
      const access = $('#lpr-access').value;
      const rows = await api(`/api/plates?limit=100${access ? `&access=${access}` : ''}`);
      $('#lpr-events').innerHTML = rows.length ? rows.map(e => `<tr class="${e.alert && !e.alert_ack ? 'row-alert' : ''}">
        <td><img class="thumb" loading="lazy" src="/api/plates/${e.id}/crop.jpg" alt=""></td>
        <td>${plateChip(e.final_plate, plateFormat(e.final_plate))}${e.corrected_text ? `<small class="muted-line">lido como ${esc(e.plate)}</small>` : ''}</td>
        <td>${accessBadge(e.access_status, e.access_label)}</td>
        <td>${esc(e.camera_name)}</td><td>${fmtDate(e.created_at)}</td>
        <td>${e.last_seen_at && e.sightings > 1 ? `${fmtDuration((new Date(e.last_seen_at) - new Date(e.created_at)) / 1000)}<small class="muted-line">vista ${e.sightings}×, última ${new Date(e.last_seen_at).toLocaleTimeString('pt-BR')}</small>` : '—'}</td>
        <td>${pct(e.confidence)}</td>
        <td><span class="status ${e.status}">${STATUS_LABELS[e.status]}</span></td>
        <td><button class="ghost small-btn" data-reprocess="${e.id}" title="Procura e lê a placa de novo no quadro guardado, com o zoom atual da câmera">⟳ Reprocessar</button></td></tr>`).join('')
        : emptyRow(9, access ? 'Nenhuma leitura com essa situação de acesso.' : 'Nenhuma placa lida ainda. Marque "Placas" na Área de detecção e inicie a análise.');
    } else if (state.eventsTab === 'objects') {
      const rows = await api('/api/objects/events?limit=100');
      $('#object-events').innerHTML = rows.length ? rows.map(e => `<tr><td>${fmtDate(e.created_at)}</td><td>${esc(e.camera_name)}</td>
        <td>${e.kind === 'person' ? 'Pessoa' : 'Veículo'}</td><td>${esc(e.labels)}</td><td>${e.count}</td><td>${pct(e.confidence)}</td></tr>`).join('')
        : emptyRow(6, 'Nenhum veículo ou pessoa registrado.');
    } else {
      const rows = await api('/api/ocr/events?limit=100');
      $('#ocr-events').innerHTML = rows.length ? rows.map(e => `<tr><td>${fmtDate(e.created_at)}</td><td>${esc(e.camera_name)}</td>
        <td class="ocr-text">${esc(e.text)}</td><td>${pct(e.confidence)}</td></tr>`).join('')
        : emptyRow(4, 'Nenhum texto registrado.');
    }
  } catch (e) { $('#ocr-error').textContent = e.message; }
}
$('#events-refresh').addEventListener('click', refreshEvents);
$('#lpr-access').addEventListener('change', refreshEvents);
$('#events-clear').addEventListener('click', async () => {
  const conf = { lpr: ['/api/plates', 'Apagar todas as leituras de placas, inclusive as revisadas e suas imagens?'],
                 objects: ['/api/objects/events', 'Apagar o histórico de veículos e pessoas?'],
                 text: ['/api/ocr/events', 'Apagar o histórico de texto livre?'] }[state.eventsTab];
  if (!confirm(conf[1])) return;
  try { await api(conf[0], { method: 'DELETE' }); await refreshEvents(); loadOverview(); } catch (e) { $('#ocr-error').textContent = e.message; }
});

/* ============================== placas reconhecidas ============================== */
let searchTimer;
async function loadPlatesSummary() {
  try {
    const q = $('#plate-search').value.trim();
    const rows = await api(`/api/plates/summary${q ? `?q=${encodeURIComponent(q)}` : ''}`);
    $('#plates-summary').innerHTML = rows.length ? rows.map(r => `<tr>
      <td>${plateChip(r.plate, r.format)}${r.other_forms.length ? `<small class="muted-line">também lida como ${esc(r.other_forms.join(', '))}</small>` : ''}</td>
      <td>${accessBadge(r.access_status, r.access_label)}</td><td>${esc([r.owner, r.unit].filter(Boolean).join(', ') || '—')}</td><td>${r.count}</td>
      <td>${fmtDate(r.first_seen)}</td><td>${fmtDate(r.last_seen)}</td><td>${esc(r.cameras.join(', '))}</td>
      <td>${r.reviewed ? '<span class="status confirmed">Sim</span>' : '<span class="status pending">Não</span>'}</td></tr>`).join('')
      : emptyRow(8, q ? 'Nenhuma placa encontrada para essa busca.' : 'Nenhuma placa válida registrada ainda.');
  } catch (e) { $('#plates-summary').innerHTML = emptyRow(8, esc(e.message)); }
}
$('#plate-search').addEventListener('input', () => { clearTimeout(searchTimer); searchTimer = setTimeout(loadPlatesSummary, 250); });
$('#plates-refresh').addEventListener('click', loadPlatesSummary);

/* ============================== treinamento ============================== */
const training = {
  items: [], current: null, img: null, box: null, origBox: null, drag: null, zoomed: false, view: null,
  canvas: $('#train-canvas'), wrap: $('#train-wrap'), size: { w: 0, h: 0, sx: 1, sy: 1 },

  async load(keepId) {
    try {
      const [stats, items] = await Promise.all([
        api('/api/training/stats'),
        api(`/api/plates?status=${$('#train-filter').value}&limit=60`),
      ]);
      this.renderStats(stats);
      this.items = items;
      this.renderThumbs();
      const next = items.find(i => i.id === keepId) || items[0];
      next ? this.select(next.id) : this.clear();
    } catch (e) { $('#train-message').textContent = e.message; }
  },
  renderStats(s) {
    $('#t-pending').textContent = s.pending; $('#t-confirmed').textContent = s.confirmed;
    $('#t-corrected').textContent = s.corrected; $('#t-fp').textContent = s.false_positive;
    setPendingBadge(s.pending);
    $('#learned-list').innerHTML = s.learned_confusions.length
      ? `<p><b>Correções aprendidas</b> (${s.labeled_frames} imagens já rotuladas para o detector):</p><ul>${s.learned_confusions.map(c =>
        `<li>${c.kind === 'letter' ? 'Posição de letra' : 'Posição de número'}: “${esc(c.read)}” → “${esc(c.true)}”, ${c.count}× ${c.active ? '<span class="status confirmed">em uso</span>' : '<span class="status pending">precisa de 2</span>'}</li>`).join('')}</ul>`
      : `<p>Nenhuma correção de caractere registrada ainda. ${s.labeled_frames} imagens já rotuladas para o detector.</p>`;
  },
  renderThumbs() {
    $('#train-thumbs').innerHTML = this.items.map(i =>
      `<button class="thumb-btn ${this.current?.id === i.id ? 'active' : ''}" data-id="${i.id}" title="${esc(i.final_plate)}"><img loading="lazy" src="/api/plates/${i.id}/crop.jpg?v=${i.reviewed_at || ''}" alt=""><span>${esc(i.final_plate || '?')}</span></button>`).join('');
  },
  clear() {
    this.current = null; this.img = null;
    $('#train-empty').hidden = false; this.canvas.style.height = '0px';
    $('#train-side').classList.add('disabled'); $('#train-position').textContent = '';
    $('#train-crop').removeAttribute('src'); $('#train-processed').removeAttribute('src');
    $('#train-text').value = ''; $('#train-meta').innerHTML = ''; $('#train-format').textContent = '';
  },
  async select(id) {
    const item = this.items.find(i => i.id === id); if (!item) return;
    this.current = item; this.box = [...item.bbox]; this.origBox = [...item.bbox];
    $('#train-side').classList.remove('disabled'); $('#train-message').textContent = '';
    const idx = this.items.indexOf(item);
    $('#train-position').textContent = `${idx + 1} de ${this.items.length}${this.items.length === 60 ? '+' : ''}`;
    $$('.thumb-btn').forEach(b => b.classList.toggle('active', Number(b.dataset.id) === id));
    this.fillSide(item);
    try {
      const img = await loadImage(`/api/plates/${id}/frame.jpg`);
      if (this.current?.id !== id) return;
      this.img = img; $('#train-empty').hidden = true; this.setZoom(this.zoomed);
    } catch (e) { $('#train-empty').hidden = false; $('#train-empty').textContent = 'O quadro original desta leitura não está mais disponível.'; }
  },
  fillSide(item) {
    const v = Date.now();
    $('#train-crop').src = `/api/plates/${item.id}/crop.jpg?v=${v}`;
    $('#train-processed').src = `/api/plates/${item.id}/plate.jpg?v=${v}`;
    $('#train-text').value = displayPlate(item.final_plate) || '';
    $('#train-meta').innerHTML = `
      <dt>Câmera</dt><dd>${esc(item.camera_name)}</dd>
      <dt>Data/hora</dt><dd>${fmtDate(item.created_at)}</dd>
      <dt>Texto bruto do OCR</dt><dd><code>${esc(item.raw_text || '—')}</code></dd>
      <dt>Confiança</dt><dd>leitura ${pct(item.confidence)}, detecção ${pct(item.det_confidence)} (${item.detector === 'yolo' ? 'YOLO' : 'OpenCV'})</dd>
      ${item.status !== 'pending' ? `<dt>Situação</dt><dd><span class="status ${item.status}">${STATUS_LABELS[item.status]}</span></dd>` : ''}`;
    this.updateFormat();
  },
  updateFormat() {
    const t = $('#train-text').value.toUpperCase().replace(/[^A-Z0-9]/g, '');
    const f = plateFormat(t);
    $('#train-format').textContent = t ? (f === 'invalida' ? 'Fora do padrão: use ABC1234 ou ABC1D23' : `Formato ${FORMAT_LABELS[f]}`) : '';
    $('#train-format').className = `format-hint ${f === 'invalida' && t ? 'bad' : 'ok'}`;
    const changed = this.current && t !== clean(this.current.final_plate);
    $('#train-confirm').textContent = changed ? '✓ Salvar correção' : '✓ Confirmar';
  },
  draw() {
    if (!this.img) return;
    const { ctx, w, h } = fitCanvas(this.canvas, this.wrap, this.img.width, this.img.height);
    const v = this.view || { x: 0, y: 0, w: this.img.width, h: this.img.height };
    this.size = { w, h, sx: w / v.w, sy: h / v.h, ox: v.x, oy: v.y };
    ctx.drawImage(this.img, v.x, v.y, v.w, v.h, 0, 0, w, h);
    if (!this.box) return;
    const [x1, y1, x2, y2] = this.box;
    const r = { x: (x1 - v.x) * this.size.sx, y: (y1 - v.y) * this.size.sy, w: (x2 - x1) * this.size.sx, h: (y2 - y1) * this.size.sy };
    ctx.fillStyle = 'rgba(4,8,14,.45)';
    ctx.beginPath(); ctx.rect(0, 0, w, h); ctx.rect(r.x, r.y, r.w, r.h); ctx.fill('evenodd');
    ctx.lineWidth = 2; ctx.strokeStyle = css('--accent'); ctx.strokeRect(r.x, r.y, r.w, r.h);
    const label = $('#train-text').value.toUpperCase() || '?';
    ctx.font = '600 13px Consolas, "Roboto Mono", monospace';
    const tw = ctx.measureText(label).width + 12;
    ctx.fillStyle = css('--accent'); ctx.fillRect(r.x, Math.max(0, r.y - 20), tw, 20);
    ctx.fillStyle = '#062420'; ctx.fillText(label, r.x + 6, Math.max(14, r.y - 6));
  },
  setZoom(on) {
    this.zoomed = on;
    $('#train-zoom').classList.toggle('on', on); $('#train-zoom').setAttribute('aria-pressed', String(on));
    $('#train-zoom').textContent = on ? '⊖ Ver quadro inteiro' : '⊕ Aproximar da placa';
    this.view = null;
    if (on && this.img && this.box) {
      // Janela com a mesma proporção da imagem, centrada na caixa e ~4× maior que ela.
      const W = this.img.width, H = this.img.height;
      const [x1, y1, x2, y2] = this.box;
      const factor = Math.max(1, Math.min(6, W / ((x2 - x1) * 4), H / ((y2 - y1) * 6)));
      const vw = W / factor, vh = H / factor;
      const cx = (x1 + x2) / 2, cy = (y1 + y2) / 2;
      this.view = { x: Math.max(0, Math.min(W - vw, cx - vw / 2)), y: Math.max(0, Math.min(H - vh, cy - vh / 2)), w: vw, h: vh };
    }
    this.draw();
  },
  boxChanged() { return this.box && this.origBox && this.box.some((v, i) => Math.abs(v - this.origBox[i]) > 0.5); },
  async review(action) {
    const item = this.current; if (!item) return;
    const text = $('#train-text').value;
    const body = { action, text, bbox: this.boxChanged() ? this.box.map(v => Math.round(v * 10) / 10) : null };
    try {
      await api(`/api/plates/${item.id}/review`, { method: 'POST', body: JSON.stringify(body) });
      const idx = this.items.indexOf(item);
      const nextId = this.items[idx + 1]?.id;
      await this.load(nextId);
      const saved = (item.final_plate || '').trim();
      $('#train-message').textContent = action === 'false_positive'
        ? `Leitura ${displayPlate(saved)} marcada como "não é placa".`
        : `Leitura ${displayPlate(clean(text) || saved)} salva. Próxima amostra carregada.`;
    } catch (e) { $('#train-message').textContent = e.message; }
  },
  async reread() {
    const item = this.current; if (!item) return;
    $('#train-message').textContent = 'Lendo o recorte… (na primeira vez o OCR pode levar alguns segundos para carregar)';
    try {
      const body = { bbox: this.boxChanged() ? this.box.map(v => Math.round(v * 10) / 10) : null };
      const updated = await api(`/api/plates/${item.id}/reread`, { method: 'POST', body: JSON.stringify(body) });
      Object.assign(item, updated); this.origBox = [...updated.bbox]; this.box = [...updated.bbox];
      this.fillSide(item); this.setZoom(this.zoomed); this.renderThumbs();
      $('#train-message').textContent = `Nova leitura: ${updated.plate || 'nada legível'} (${FORMAT_LABELS[updated.format]}).`;
    } catch (e) { $('#train-message').textContent = e.message; }
  },
};
function setPendingBadge(n) { const b = $('#pending-badge'); b.hidden = !n; b.textContent = n > 99 ? '99+' : n; }
(function bindTraining() {
  const c = training.canvas;
  const toImg = p => [training.size.ox + p.x / training.size.sx, training.size.oy + p.y / training.size.sy];
  c.addEventListener('pointerdown', e => {
    if (e.button !== 0 || !training.img) return;
    c.setPointerCapture(e.pointerId);
    const p = pointerPos(c, e); const [ix, iy] = toImg(p);
    const b = training.box;
    if (b && ix >= b[0] && ix <= b[2] && iy >= b[1] && iy <= b[3]) training.drag = { type: 'move', sx: ix, sy: iy, orig: [...b] };
    else training.drag = { type: 'new', sx: ix, sy: iy };
  });
  c.addEventListener('pointermove', e => {
    if (!training.img) return;
    const p = pointerPos(c, e); const [ix, iy] = toImg(p); const d = training.drag;
    const W = training.img.width, H = training.img.height;
    if (!d) {
      const b = training.box;
      c.style.cursor = b && ix >= b[0] && ix <= b[2] && iy >= b[1] && iy <= b[3] ? 'move' : 'crosshair';
      return;
    }
    if (d.type === 'move') {
      const [x1, y1, x2, y2] = d.orig;
      const dx = Math.max(-x1, Math.min(W - x2, ix - d.sx)), dy = Math.max(-y1, Math.min(H - y2, iy - d.sy));
      training.box = [x1 + dx, y1 + dy, x2 + dx, y2 + dy];
    } else {
      const cx = Math.max(0, Math.min(W, ix)), cy = Math.max(0, Math.min(H, iy));
      if (Math.abs(cx - d.sx) > 4 && Math.abs(cy - d.sy) > 3)
        training.box = [Math.min(d.sx, cx), Math.min(d.sy, cy), Math.max(d.sx, cx), Math.max(d.sy, cy)];
    }
    training.draw();
  });
  const end = () => { training.drag = null; };
  c.addEventListener('pointerup', end); c.addEventListener('pointercancel', end);
  $('#train-filter').addEventListener('change', () => training.load());
  $('#train-zoom').addEventListener('click', () => training.setZoom(!training.zoomed));
  $('#train-thumbs').addEventListener('click', e => { const b = e.target.closest('.thumb-btn'); if (b) training.select(Number(b.dataset.id)); });
  $('#train-text').addEventListener('input', e => {
    const pos = e.target.selectionStart;
    e.target.value = e.target.value.toUpperCase().replace(/[^A-Z0-9-]/g, '');
    e.target.setSelectionRange(pos, pos);
    training.updateFormat(); training.draw();
  });
  $('#train-text').addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); training.review('confirm'); } });
  $('#train-confirm').addEventListener('click', () => training.review('confirm'));
  $('#train-fp').addEventListener('click', () => training.review('false_positive'));
  $('#train-reread').addEventListener('click', () => training.reread());
  $('#train-skip').addEventListener('click', () => {
    const idx = training.items.indexOf(training.current);
    const next = training.items[idx + 1] || training.items[0];
    if (next) training.select(next.id);
  });
  $('#export-dataset').addEventListener('click', async () => {
    try {
      const r = await fetch('/api/training/export');
      if (!r.ok) { const d = await r.json().catch(() => ({})); throw Error(d.detail || 'Falha ao exportar.'); }
      const blob = await r.blob();
      const name = (r.headers.get('Content-Disposition') || '').match(/filename="?([^"]+)"?/)?.[1] || 'visioncore_dataset.zip';
      const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = name; a.click();
      setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    } catch (e) { $('#train-message').textContent = e.message; }
  });
})();


/* ============================== placas autorizadas ============================== */
const KIND_LABELS = { allowed: 'Liberada', blocked: 'Bloqueada' };
const STATE_LABELS = { valid: 'Válida', expired: 'Fora da validade', blocked: 'Bloqueada', inactive: 'Inativa' };
function fmtDay(iso) { return iso ? iso.split('-').reverse().join('/') : ''; }
const auth = {
  items: [], timer: null,
  async load() {
    try {
      const q = $('#auth-search').value.trim(), kind = $('#auth-filter').value;
      const params = new URLSearchParams(); if (q) params.set('q', q); if (kind) params.set('kind', kind);
      this.items = await api(`/api/authorized?${params}`);
      this.render();
    } catch (e) { $('#auth-message').textContent = e.message; }
  },
  render() {
    const filtered = $('#auth-search').value || $('#auth-filter').value;
    $('#auth-list').innerHTML = this.items.length ? this.items.map(e => {
      const validity = e.valid_from || e.valid_until
        ? `${e.valid_from ? `de ${fmtDay(e.valid_from)} ` : ''}${e.valid_until ? `até ${fmtDay(e.valid_until)}` : 'sem fim'}` : 'Sem prazo';
      return `<tr class="${e.active ? '' : 'row-inactive'}">
        <td>${plateChip(e.plate, plateFormat(e.plate))}${e.canonical !== e.plate ? `<small class="muted-line">Mercosul: ${esc(e.canonical)}</small>` : ''}</td>
        <td><span class="auth-state ${e.state}">${STATE_LABELS[e.state]}</span></td>
        <td>${esc(e.owner || '—')}</td><td>${esc(e.unit || '—')}</td><td>${validity}</td>
        <td class="notes-cell">${esc(e.notes)}</td>
        <td class="row-actions"><button class="ghost" data-auth-edit="${e.id}">Editar</button><button class="danger" data-auth-del="${e.id}">Remover</button></td></tr>`;
    }).join('') : emptyRow(7, filtered ? 'Nenhuma placa encontrada.' : 'A lista está vazia. Adicione placas acima ou importe um CSV.');
  },
  reset() {
    $('#auth-form').reset(); $('#auth-id').value = ''; $('#auth-active').checked = true;
    $('#auth-form-title').textContent = 'Adicionar placa'; $('#auth-submit').textContent = '＋ Adicionar placa'; $('#auth-cancel').hidden = true;
  },
  edit(id) {
    const e = this.items.find(x => x.id === id); if (!e) return;
    $('#auth-id').value = e.id; $('#auth-plate').value = e.plate; $('#auth-kind').value = e.kind;
    $('#auth-owner').value = e.owner; $('#auth-unit').value = e.unit; $('#auth-notes').value = e.notes;
    $('#auth-from').value = e.valid_from || ''; $('#auth-until').value = e.valid_until || ''; $('#auth-active').checked = e.active;
    $('#auth-form-title').textContent = `Editar ${e.plate}`; $('#auth-submit').textContent = 'Salvar alterações'; $('#auth-cancel').hidden = false;
    $('#auth-form').scrollIntoView({ behavior: 'smooth', block: 'center' }); $('#auth-owner').focus();
  },
  async save(ev) {
    ev.preventDefault();
    const id = $('#auth-id').value;
    const body = {
      plate: clean($('#auth-plate').value), kind: $('#auth-kind').value, owner: $('#auth-owner').value,
      unit: $('#auth-unit').value, notes: $('#auth-notes').value, active: $('#auth-active').checked,
      valid_from: $('#auth-from').value || null, valid_until: $('#auth-until').value || null,
    };
    try {
      const saved = await api(id ? `/api/authorized/${id}` : '/api/authorized', { method: id ? 'PUT' : 'POST', body: JSON.stringify(body) });
      $('#auth-message').textContent = id ? `${saved.plate} atualizada.` : `${saved.plate} adicionada à lista.`;
      this.reset(); await this.load();
    } catch (e) { $('#auth-message').textContent = e.message; }
  },
  async remove(id) {
    const e = this.items.find(x => x.id === id);
    if (!confirm(`Remover ${e ? e.plate : 'esta placa'} da lista? Leituras futuras dela passarão a gerar alerta.`)) return;
    try { await api(`/api/authorized/${id}`, { method: 'DELETE' }); $('#auth-message').textContent = 'Placa removida.'; await this.load(); }
    catch (err) { $('#auth-message').textContent = err.message; }
  },
  async importFile(file) {
    if (!file) return;
    const buf = await file.arrayBuffer();
    let text = new TextDecoder('utf-8').decode(buf);
    if (text.includes('\uFFFD')) text = new TextDecoder('windows-1252').decode(buf); // CSV salvo pelo Excel em ANSI
    try {
      const r = await api('/api/authorized/import', { method: 'POST', body: JSON.stringify({ csv: text }) });
      const parts = [`${r.added} adicionada${r.added === 1 ? '' : 's'}`, `${r.updated} atualizada${r.updated === 1 ? '' : 's'}`];
      let m = `Importação concluída: ${parts.join(', ')}.`;
      if (r.error_count) m += ` ${r.error_count} linha${r.error_count === 1 ? '' : 's'} ignorada${r.error_count === 1 ? '' : 's'}: ${r.errors.slice(0, 5).join('; ')}${r.error_count > 5 ? '…' : ''}`;
      $('#auth-message').textContent = m;
      await this.load();
    } catch (e) { $('#auth-message').textContent = e.message; }
    $('#auth-file').value = '';
  },
};
(function bindAuth() {
  $('#auth-form').addEventListener('submit', e => auth.save(e));
  $('#auth-cancel').addEventListener('click', () => auth.reset());
  $('#auth-plate').addEventListener('input', e => { e.target.value = e.target.value.toUpperCase().replace(/[^A-Z0-9-]/g, ''); });
  $('#auth-list').addEventListener('click', e => {
    const ed = e.target.closest('[data-auth-edit]'); if (ed) return auth.edit(Number(ed.dataset.authEdit));
    const del = e.target.closest('[data-auth-del]'); if (del) auth.remove(Number(del.dataset.authDel));
  });
  $('#auth-search').addEventListener('input', () => { clearTimeout(auth.timer); auth.timer = setTimeout(() => auth.load(), 250); });
  $('#auth-filter').addEventListener('change', () => auth.load());
  $('#auth-import-btn').addEventListener('click', () => $('#auth-file').click());
  $('#auth-file').addEventListener('change', e => auth.importFile(e.target.files[0]));
  $('#auth-export').addEventListener('click', () => { location.href = '/api/authorized/export'; });
})();

/* ============================== alertas ============================== */
const alerts = {
  lastId: 0, shown: new Map(), sound: false, started: false,
  hideAfter: 10, keepBlocked: true, // segundos até o aviso sair da tela (0 = não sai); bloqueadas ficam
  autoHide(el, a) {
    const secs = this.hideAfter;
    if (!secs || (this.keepBlocked && a.access_status === 'blocked')) return;
    // Sair da tela não é "ciente": o alerta continua aberto no contador e em Eventos.
    let remaining = secs * 1000, started = 0, timer = null;
    el.style.setProperty('--life', `${secs}s`);
    el.classList.add('timed');
    const run = () => { if (timer) return; started = Date.now(); el.classList.remove('paused'); timer = setTimeout(() => this.dismiss(a.id, false), remaining); };
    const pause = () => { if (!timer) return; clearTimeout(timer); timer = null; remaining = Math.max(1000, remaining - (Date.now() - started)); el.classList.add('paused'); };
    el.addEventListener('mouseenter', pause); el.addEventListener('mouseleave', run);
    el.addEventListener('focusin', pause); el.addEventListener('focusout', e => { if (!el.contains(e.relatedTarget)) run(); });
    el._stopTimer = () => clearTimeout(timer);
    run();
  },
  async poll() {
    try {
      const r = await api(`/api/alerts?after_id=${this.lastId}&limit=20`);
      const items = r.items.slice().reverse(); // mais antigos primeiro
      // Na primeira consulta, mostra só os 3 mais recentes já abertos.
      const toShow = this.started ? items : items.slice(-3);
      if (items.length) this.lastId = Math.max(this.lastId, ...items.map(i => i.id));
      toShow.forEach(a => this.toast(a));
      if (this.started && items.length) this.beep();
      this.started = true;
      const b = $('#alert-badge'); b.hidden = !r.open; b.textContent = r.open > 99 ? '99+' : r.open;
    } catch { /* tenta de novo no próximo ciclo */ }
  },
  toast(a) {
    if (this.shown.has(a.id)) return;
    const stack = $('#alert-stack');
    while (stack.children.length >= 3) this.dismiss(Number(stack.lastElementChild.dataset.id), false);
    const el = document.createElement('div');
    el.className = `alert-toast ${a.access_status}`; el.dataset.id = a.id; el.setAttribute('role', 'alert');
    const canAuthorize = a.access_status === 'not_authorized';
    el.innerHTML = `<button class="alert-close" data-alert-close aria-label="Fechar aviso (o alerta continua aberto)" title="Fechar (continua em Eventos)">×</button>
      <img src="/api/plates/${a.id}/crop.jpg" alt="">
      <div class="alert-body">
        <div class="alert-title">${plateChip(a.final_plate, plateFormat(a.final_plate))} ${accessBadge(a.access_status, a.access_label)}</div>
        <small>${esc(a.camera_name)}, ${fmtDate(a.created_at)}</small>
        <div class="alert-actions">
          <button class="ghost" data-alert-ack>Ciente</button>
          ${canAuthorize ? '<button class="ghost" data-alert-auth>Autorizar placa</button>' : '<button class="ghost" data-alert-list>Ver na lista</button>'}
          <button class="ghost" data-alert-open>Ver leitura</button>
        </div>
        <small class="alert-msg"></small>
      </div>`;
    stack.prepend(el);
    this.shown.set(a.id, el);
    this.autoHide(el, a);
    el.addEventListener('click', async e => {
      if (e.target.closest('[data-alert-close]')) return this.dismiss(a.id, false);
      if (e.target.closest('[data-alert-ack]')) return this.dismiss(a.id, true);
      if (e.target.closest('[data-alert-list]')) { $('#auth-search').value = a.final_plate; location.hash = 'authorized'; auth.load(); return; }
      if (e.target.closest('[data-alert-open]')) { $('#lpr-access').value = 'alert'; location.hash = 'events'; refreshEvents(); return; }
      if (e.target.closest('[data-alert-auth]')) {
        try {
          await api(`/api/authorized?ack_event=${a.id}`, { method: 'POST', body: JSON.stringify({ plate: a.final_plate }) });
          $('.alert-msg', el).textContent = 'Placa adicionada à lista. Complete os dados em Placas autorizadas.';
          setTimeout(() => this.dismiss(a.id, false), 2500); loadOverview();
          if (state.view === 'authorized') auth.load();
        } catch (err) { $('.alert-msg', el).textContent = err.message; }
      }
    });
  },
  async dismiss(id, ack) {
    const el = this.shown.get(id); if (el) { el._stopTimer?.(); el.remove(); } this.shown.delete(id);
    if (ack) { try { await api(`/api/alerts/${id}/ack`, { method: 'POST' }); } catch { } loadOverview(); if (state.view === 'events') refreshEvents(); }
  },
  beep() {
    if (!this.sound) return;
    try {
      const ctx = this.ctx || (this.ctx = new AudioContext());
      [0, 0.22].forEach(t => {
        const o = ctx.createOscillator(), g = ctx.createGain();
        o.frequency.value = 880; o.connect(g); g.connect(ctx.destination);
        g.gain.setValueAtTime(0.0001, ctx.currentTime + t); g.gain.exponentialRampToValueAtTime(0.2, ctx.currentTime + t + 0.02);
        g.gain.exponentialRampToValueAtTime(0.0001, ctx.currentTime + t + 0.18);
        o.start(ctx.currentTime + t); o.stop(ctx.currentTime + t + 0.2);
      });
    } catch { /* navegador sem áudio */ }
  },
};
(function bindAlerts() {
  try {
    alerts.sound = localStorage.getItem('vc-alert-sound') === '1';
    const h = localStorage.getItem('vc-alert-hide'); if (h !== null) alerts.hideAfter = Number(h);
    alerts.keepBlocked = localStorage.getItem('vc-alert-keep-blocked') !== '0';
  } catch { }
  $('#alert-hide').value = String(alerts.hideAfter);
  $('#alert-keep-blocked').checked = alerts.keepBlocked;
  $('#alert-keep-blocked').closest('label').hidden = alerts.hideAfter === 0;
  $('#alert-hide').addEventListener('change', e => {
    alerts.hideAfter = Number(e.target.value);
    try { localStorage.setItem('vc-alert-hide', e.target.value); } catch { }
    $('#alert-keep-blocked').closest('label').hidden = alerts.hideAfter === 0;
  });
  $('#alert-keep-blocked').addEventListener('change', e => {
    alerts.keepBlocked = e.target.checked;
    try { localStorage.setItem('vc-alert-keep-blocked', e.target.checked ? '1' : '0'); } catch { }
  });
  const cb = $('#alert-sound'); cb.checked = alerts.sound;
  cb.addEventListener('change', () => { alerts.sound = cb.checked; try { localStorage.setItem('vc-alert-sound', cb.checked ? '1' : '0'); } catch { } if (cb.checked) alerts.beep(); });
  $('#alerts-ack-all').addEventListener('click', async () => {
    try { const r = await api('/api/alerts/ack-all', { method: 'POST' }); [...alerts.shown.keys()].forEach(id => alerts.dismiss(id, false)); $('#ocr-error').textContent = `${r.acknowledged} alerta(s) marcados como ciente.`; loadOverview(); refreshEvents(); }
    catch (e) { $('#ocr-error').textContent = e.message; }
  });
  alerts.poll(); setInterval(() => alerts.poll(), 3000);
})();


/* ============================== sistema e GPU ============================== */
const STATE_LABELS_STREAM = { live: 'Ao vivo', connecting: 'Conectando', error: 'Sem imagem' };
const system = {
  timer: null,
  async load() {
    clearInterval(this.timer);
    await this.refresh();
    this.timer = setInterval(() => { if (state.view === 'system') this.refresh(); else clearInterval(this.timer); }, 3000);
  },
  async refresh() {
    try { this.render(await api('/api/system')); } catch (e) { $('#sys-message').textContent = e.message; }
  },
  render(s) {
    const d = s.decode;
    $('#sys-warnings').innerHTML = s.warnings.map(w => `<div class="sys-warning">${esc(w)}</div>`).join('');
    // GPU NVIDIA
    $('#sys-gpu').innerHTML = s.nvidia && s.nvidia.length ? s.nvidia.map(g => `
      <div class="gpu-card"><b>${esc(g.name)}</b><small>Driver ${esc(g.driver)}</small>
        ${meter('Uso geral', g.util)}${meter('Decodificador de vídeo (NVDEC)', g.decoder_util)}
        ${meter(`Memória (${Math.round(g.mem_used)} de ${Math.round(g.mem_total)} MB)`, g.mem_total ? g.mem_used / g.mem_total * 100 : null)}
        ${g.temp != null ? `<small>Temperatura ${g.temp} °C</small>` : ''}</div>`).join('')
      : '<p class="hint">Nenhuma GPU NVIDIA encontrada (nvidia-smi). Outras GPUs podem decodificar vídeo pelo DirectX (d3d11va); o uso aparece no Gerenciador de Tarefas do Windows, aba Desempenho, item "Video Decode".</p>';
    const l = s.load;
    $('#sys-load').innerHTML = l.cpu_percent != null
      ? `${meter(`CPU (${l.cpu_count} ${l.cpu_count === 1 ? 'núcleo' : 'núcleos'})`, l.cpu_percent)}${meter(`Memória (${l.mem_used_gb} de ${l.mem_total_gb} GB)`, l.mem_percent)}`
      : '<p class="hint">Instale o pacote psutil para ver o uso de CPU e memória.</p>';
    // Decodificação
    const sel = $('#sys-decode');
    if (document.activeElement !== sel) {
      const opts = [['auto', `Automático${d.best ? ` (usando ${d.options[d.best]})` : ' (nenhuma GPU disponível: CPU)'}`], ['none', d.options.none],
        ...d.working.map(hw => [hw, d.options[hw]])];
      sel.innerHTML = opts.map(([v, t]) => `<option value="${v}">${esc(t)}</option>`).join('');
      sel.value = opts.some(o => o[0] === d.mode) ? d.mode : 'auto';
    }
    const tested = Object.entries(d.tested);
    $('#sys-hw-tests').innerHTML = tested.length ? tested.map(([hw, r]) => `<li><span class="status ${r.ok ? 'confirmed' : 'false_positive'}">${r.ok ? 'Funciona' : 'Indisponível'}</span> ${esc(r.label)}${r.ok ? '' : `<small>${esc(r.detail)}</small>`}</li>`).join('')
      : '<li class="hint">O FFmpeg instalado não oferece decodificação por GPU neste sistema.</li>';
    // Processamento
    const t = s.processing.torch;
    $('#sys-proc').innerHTML = `
      <dt>YOLO e OCR rodam em</dt><dd><b>${s.processing.device === 'cuda' ? `GPU (${esc(s.processing.gpu_name || 'CUDA')})` : 'CPU'}</b>${s.processing.half_precision ? ', meia precisão (FP16)' : ''}</dd>
      <dt>PyTorch</dt><dd>${t.installed ? `${esc(t.version)}${t.cuda_build ? `, CUDA ${esc(t.cuda_build)}` : ', só CPU'}` : 'não instalado'}</dd>`;
    // Câmeras conectadas
    $('#sys-streams').innerHTML = s.streams.length ? s.streams.map(c => `<tr>
      <td>${esc(c.name)}</td><td><span class="stream-state ${c.state}">${STATE_LABELS_STREAM[c.state]}</span></td>
      <td>${c.decoder === 'cpu' ? 'CPU' : c.decoder === 'conectando' ? '—' : `GPU (${esc(c.decoder)})`}${c.decoder_note ? `<small class="muted-line">${esc(c.decoder_note)}</small>` : ''}</td>
      <td>${c.fps || '—'}</td><td>${c.viewers}</td><td class="notes-cell">${esc(c.error || '')}</td></tr>`).join('')
      : emptyRow(6, 'Nenhuma câmera conectada agora. Elas conectam ao abrir a tela Câmeras ou ao iniciar a análise.');
    const act = s.analysis.activity;
    const ago = iso => { if (!iso) return 'nunca'; const sec = Math.round((Date.now() - new Date(iso)) / 1000); return sec < 2 ? 'agora' : `há ${fmtDuration(sec)}`; };
    $('#sys-activity').innerHTML = !s.analysis.running && !act.length ? emptyRow(9, 'A análise está parada. Inicie em Eventos OCR/LPR.')
      : act.length ? act.map(c => `<tr><td>${esc(c.name)}${c.mode && c.mode !== 'continuous' ? `<small class="muted-line">${c.mode === 'sensor' ? 'sensor' : 'movimento'}${c.waiting ? ', aguardando disparo' : ', analisando'}</small>` : ''}</td>
        <td>${ago(c.last_analysis_at)}</td><td>${c.analyses || 0}</td><td>${c.ocr_runs || 0}</td><td>${c.ocr_skipped || 0}</td><td>${c.new_events || 0}</td>
        <td>${c.discarded || 0}${c.last_discard ? `<small class="muted-line">última: “${esc(c.last_discard.text)}” (${esc(c.last_discard.reason)})</small>` : ''}</td>
        <td>${c.fp_ignored || 0}</td><td>${(c.present || []).map(p => plateChip(p, plateFormat(clean(p)))).join(' ') || '—'}</td></tr>`).join('')
      : emptyRow(9, 'Aguardando a primeira análise…');
    $('#sys-settings').textContent = `Prévia da grade: ${s.settings.preview_width} px, ${s.settings.preview_fps} quadros/s. Quadro completo para placas: até 1920 px, ${s.settings.full_fps} quadros/s. Conexão mantida por ${s.settings.linger} s sem uso.`;
  },
};
function meter(label, value) {
  const v = value == null ? null : Math.max(0, Math.min(100, value));
  return `<div class="meter"><span>${esc(label)}</span><b>${v == null ? '—' : Math.round(v) + '%'}</b><i style="--v:${v ?? 0}%"></i></div>`;
}
$('#sys-decode').addEventListener('change', async e => {
  $('#sys-message').textContent = 'Aplicando… as câmeras vão reconectar.';
  try { await api('/api/system/decode', { method: 'PUT', body: JSON.stringify({ mode: e.target.value }) }); $('#sys-message').textContent = 'Modo de decodificação aplicado.'; system.refresh(); }
  catch (err) { $('#sys-message').textContent = err.message; }
});
$('#sys-probe').addEventListener('click', async () => {
  $('#sys-message').textContent = 'Testando a GPU…';
  try { await api('/api/system/probe', { method: 'POST' }); $('#sys-message').textContent = 'Teste concluído.'; system.refresh(); }
  catch (err) { $('#sys-message').textContent = err.message; }
});


/* ============================== disparo (Área de detecção) ============================== */
let zoneSensors = [];
function zoneTriggerUI() {
  const mode = $('#zone-trigger').value;
  $('#zone-trigger-extra').hidden = mode === 'continuous';
  $('#zone-motion-label').hidden = mode !== 'motion';
  $('#zone-window-label').firstChild.textContent = mode === 'motion' ? 'Depois do movimento, analisar por ' : 'Depois do pulso do sensor, analisar por ';
  const hint = $('#zone-sensor-hint');
  if (mode === 'sensor') {
    const linked = zoneSensors.filter(s => s.camera_ids.includes(zone.cameraId));
    hint.innerHTML = linked.length
      ? `Sensores ligados a esta câmera: ${linked.map(s => `<b>${esc(s.name)}</b>`).join(', ')}.`
      : 'Nenhum sensor está ligado a esta câmera ainda. Crie um em <a href="#integrations">Sensores e API</a>.';
  } else hint.textContent = 'O movimento é medido só dentro da área desenhada, em uma imagem reduzida, para gastar pouca CPU.';
}
async function refreshZoneSensors() { try { zoneSensors = await api('/api/sensors'); zoneTriggerUI(); } catch { } }
setInterval(async () => { // movimento ao vivo e leituras descartadas pela validação
  if (state.view !== 'zones' || !zone.cameraId) return;
  try {
    const s = await api('/api/analysis/status');
    const info = s.cameras[String(zone.cameraId)];
    const d = info?.discarded || 0;
    $('#zone-discards').textContent = !s.running ? '' : d
      ? `Descartadas por não parecerem placa desde que a análise começou: ${d}. Última: “${info.last_discard.text}” (${info.last_discard.reason}).`
      : 'Nenhuma leitura descartada desde que a análise começou.';
    if ($('#zone-trigger').value !== 'motion') return;
    $('#zone-motion-now').textContent = !s.running ? 'Inicie a análise para ver o movimento medido agora.'
      : info && info.motion != null ? `Movimento medido agora: ${(info.motion * 100).toFixed(1)}% da área${info.waiting ? '' : ' (analisando)'}` : 'Aguardando imagem…';
  } catch { }
}, 1500);

/* ============================== sensores, webhooks e chaves ============================== */
const integ = {
  info: null,
  async load() {
    try {
      const [info, sensors, events, hooks, keys] = await Promise.all([
        api('/api/integrations/info'), api('/api/sensors'), api('/api/sensors/events?limit=20'), api('/api/webhooks'), api('/api/apikeys')]);
      this.info = info;
      this.renderNetwork(info); this.renderSensors(sensors); this.renderEvents(events); this.renderHooks(hooks); this.renderKeys(keys);
      if (!$('#sensor-id').value) this.renderCamPick([]);
    } catch (e) { $('#sensor-message').textContent = e.message; }
  },
  base() { return this.info?.base_urls?.[0] || location.origin; },
  renderNetwork(i) {
    $('#int-network').innerHTML = i.lan_enabled
      ? `<div class="sys-note">Acessível na rede em ${i.base_urls.map(u => `<code>${esc(u)}</code>`).join(', ') || 'todas as interfaces'}. Pela rede só a API <code>/api/v1</code> responde (com chave ou URL de sensor); a interface continua só neste computador.</div>`
      : `<div class="sys-warning">O VisionCore está aceitando conexões só deste computador (127.0.0.1). Para sensores e outros sistemas da rede chegarem até ele, defina <code>VISIONCORE_HOST=0.0.0.0</code> no arquivo .env e reinicie pelo run.bat. A interface continuará acessível só neste computador; pela rede, só a API.</div>`;
  },
  renderCamPick(selected) {
    $('#sensor-cams').innerHTML = state.cameras.length ? state.cameras.map(c => `<label class="show"><input type="checkbox" name="sensor-cam" value="${c.id}" ${selected.includes(c.id) ? 'checked' : ''}> ${esc(c.name)}${c.trigger_mode !== 'sensor' ? ' <small class="hint">(não está em "Sensor externo")</small>' : ''}</label>`).join('')
      : '<span class="hint">Cadastre uma câmera primeiro.</span>';
  },
  renderSensors(list) {
    this.sensors = list;
    const name = id => state.cameras.find(c => c.id === id)?.name || `Câmera ${id}`;
    $('#sensor-list').innerHTML = list.length ? list.map(s => {
      const url = this.base() + s.trigger_path;
      const open = Object.values(s.windows).some(v => v > 0);
      return `<article class="int-card">
        <div class="int-head"><b>${esc(s.name)}</b>${open ? '<span class="status confirmed">analisando agora</span>' : ''}<span class="spacer"></span>
          <button class="ghost" data-s-test="${s.id}">Testar pulso</button><button class="ghost" data-s-edit="${s.id}">Editar</button>
          <button class="ghost" data-s-token="${s.id}">Gerar nova URL</button><button class="danger" data-s-del="${s.id}">Remover</button></div>
        <small>Câmeras: ${s.camera_ids.length ? s.camera_ids.map(name).map(esc).join(', ') : '<b>nenhuma</b>'}. Último sinal: ${s.last_triggered_at ? `${esc(s.last_state)} em ${fmtDate(s.last_triggered_at)}` : 'nunca'}.</small>
        <div class="url-row"><code>${esc(url)}</code><button class="ghost" data-copy="${esc(url)}">Copiar pulso</button><button class="ghost" data-copy="${esc(url)}?state=on">Copiar "ligado"</button><button class="ghost" data-copy="${esc(url)}?state=off">Copiar "desligado"</button></div>
      </article>`;
    }).join('') : '<p class="hint">Nenhum sensor cadastrado.</p>';
  },
  renderEvents(rows) {
    const label = { pulse: 'Pulso', on: 'Ligado', off: 'Desligado' };
    $('#sensor-events').innerHTML = rows.length ? rows.map(r => `<tr><td>${fmtDate(r.created_at)}</td><td>${esc(r.sensor)}</td><td>${label[r.state] || esc(r.state)}</td><td>${esc(r.source)}</td></tr>`).join('')
      : emptyRow(4, 'Nenhum acionamento ainda.');
  },
  renderHooks(list) {
    const ev = { 'plate.read': 'placa lida', 'plate.alert': 'alerta', 'sensor.triggered': 'sensor' };
    $('#hook-list').innerHTML = list.length ? list.map(h => `<article class="int-card">
      <div class="int-head"><b>${esc(h.name)}</b><span class="hint">${h.events.map(e => ev[e] || e).join(', ')}</span><span class="spacer"></span>
        <button class="ghost" data-h-test="${h.id}">Enviar teste</button><button class="danger" data-h-del="${h.id}">Remover</button></div>
      <div class="url-row"><code>${esc(h.url)}</code></div>
      <small>Último envio: ${h.last_at ? `${esc(h.last_status)} em ${fmtDate(h.last_at)}` : 'nenhum'}. Segredo para validar a assinatura: <code class="secret" tabindex="0">${esc(h.secret)}</code></small>
    </article>`).join('') : '<p class="hint">Nenhum webhook cadastrado.</p>';
  },
  renderKeys(list) {
    $('#key-list').innerHTML = list.length ? list.map(k => `<tr class="${k.revoked ? 'row-inactive' : ''}"><td>${esc(k.name)}</td><td><code>${esc(k.prefix)}…</code></td>
      <td>${fmtDate(k.created_at)}</td><td>${k.last_used_at ? fmtDate(k.last_used_at) : 'nunca'}</td>
      <td class="row-actions">${k.revoked ? 'Revogada' : `<button class="danger" data-k-del="${k.id}">Revogar</button>`}</td></tr>`).join('')
      : emptyRow(5, 'Nenhuma chave criada.');
  },
};
function showMsg(sel, text, error = false) { const el = $(sel); el.textContent = text; el.classList.toggle('err', error); }
async function copyText(t, btn) {
  try { await navigator.clipboard.writeText(t); } catch {
    const ta = Object.assign(document.createElement('textarea'), { value: t }); document.body.append(ta); ta.select(); document.execCommand('copy'); ta.remove();
  }
  if (btn) { const o = btn.textContent; btn.textContent = 'Copiado'; setTimeout(() => { btn.textContent = o; }, 1200); }
}
(function bindIntegrations() {
  $('#sensor-form').addEventListener('submit', async e => {
    e.preventDefault();
    const id = $('#sensor-id').value;
    const body = { name: $('#sensor-name').value, camera_ids: $$('input[name=sensor-cam]:checked').map(i => Number(i.value)) };
    try {
      await api(id ? `/api/sensors/${id}` : '/api/sensors', { method: id ? 'PUT' : 'POST', body: JSON.stringify(body) });
      $('#sensor-message').textContent = id ? 'Sensor atualizado.' : 'Sensor criado. Copie a URL abaixo para o dispositivo.';
      $('#sensor-form').reset(); $('#sensor-id').value = ''; $('#sensor-submit').textContent = '＋ Adicionar sensor'; $('#sensor-cancel').hidden = true;
      await integ.load(); refreshZoneSensors();
    } catch (err) { showMsg('#sensor-message', err.message, true); }
  });
  $('#sensor-cancel').addEventListener('click', () => { $('#sensor-form').reset(); $('#sensor-id').value = ''; $('#sensor-submit').textContent = '＋ Adicionar sensor'; $('#sensor-cancel').hidden = true; integ.renderCamPick([]); });
  $('#sensor-list').addEventListener('click', async e => {
    const b = e.target.closest('button'); if (!b) return;
    if (b.dataset.copy) return copyText(b.dataset.copy, b);
    const s = integ.sensors.find(x => x.id === Number(b.dataset.sEdit || b.dataset.sTest || b.dataset.sDel || b.dataset.sToken));
    try {
      if (b.dataset.sTest) { const r = await api(`/api/sensors/${s.id}/test`, { method: 'POST' }); $('#sensor-message').textContent = r.camera_ids.length ? `Pulso enviado. ${analysisRunning ? 'As câmeras ligadas vão analisar agora.' : 'A análise está parada: inicie-a em Eventos para o sensor ter efeito.'}` : 'Pulso registrado, mas este sensor não tem câmeras.'; }
      if (b.dataset.sEdit) { $('#sensor-id').value = s.id; $('#sensor-name').value = s.name; integ.renderCamPick(s.camera_ids); $('#sensor-submit').textContent = 'Salvar sensor'; $('#sensor-cancel').hidden = false; $('#sensor-name').focus(); return; }
      if (b.dataset.sToken && confirm('Gerar uma nova URL? A URL antiga para de funcionar e o dispositivo precisa ser reconfigurado.')) await api(`/api/sensors/${s.id}/token`, { method: 'POST' });
      if (b.dataset.sDel && confirm(`Remover o sensor "${s.name}"?`)) await api(`/api/sensors/${s.id}`, { method: 'DELETE' });
      await integ.load();
    } catch (err) { showMsg('#sensor-message', err.message, true); }
  });
  $('#hook-form').addEventListener('submit', async e => {
    e.preventDefault();
    const body = { name: $('#hook-name').value, url: $('#hook-url').value, events: $$('input[name=hook-ev]:checked').map(i => i.value) };
    if (!body.events.length) { $('#hook-message').textContent = 'Escolha pelo menos um evento.'; return; }
    try { await api('/api/webhooks', { method: 'POST', body: JSON.stringify(body) }); $('#hook-form').reset(); $('#hook-message').textContent = 'Webhook criado. Use "Enviar teste" para conferir.'; await integ.load(); }
    catch (err) { showMsg('#hook-message', err.message, true); }
  });
  $('#hook-list').addEventListener('click', async e => {
    const b = e.target.closest('button'); if (!b) return;
    try {
      if (b.dataset.hTest) { showMsg('#hook-message', 'Enviando…'); const r = await api(`/api/webhooks/${b.dataset.hTest}/test`, { method: 'POST' }); showMsg('#hook-message', `Teste recebido pelo outro sistema (${r.status}).`); }
      if (b.dataset.hDel && confirm('Remover este webhook?')) await api(`/api/webhooks/${b.dataset.hDel}`, { method: 'DELETE' });
    } catch (err) { showMsg('#hook-message', err.message, true); }
    integ.load();
  });
  $('#key-form').addEventListener('submit', async e => {
    e.preventDefault();
    try {
      const r = await api('/api/apikeys', { method: 'POST', body: JSON.stringify({ name: $('#key-name').value }) });
      $('#key-form').reset();
      const box = $('#key-new'); box.hidden = false;
      box.innerHTML = `<b>Chave criada para ${esc(r.name)}.</b> Copie agora: ela não será mostrada de novo.<div class="url-row"><code>${esc(r.key)}</code><button class="ghost" id="key-copy">Copiar</button></div>`;
      $('#key-copy').addEventListener('click', ev => copyText(r.key, ev.target));
      await integ.load();
    } catch (err) { $('#key-new').hidden = false; $('#key-new').textContent = err.message; }
  });
  $('#key-list').addEventListener('click', async e => {
    const b = e.target.closest('[data-k-del]'); if (!b || !confirm('Revogar esta chave? O sistema que a usa perde o acesso na hora.')) return;
    try { await api(`/api/apikeys/${b.dataset.kDel}`, { method: 'DELETE' }); await integ.load(); } catch (err) { alert(err.message); }
  });
  setInterval(() => { if (state.view === 'integrations') api('/api/sensors').then(l => integ.renderSensors(l)).catch(() => { }); }, 3000);
})();


/* ============================== testar leitura / reprocessar ============================== */
const processDialog = {
  cameraId: null,
  async open(id) {
    this.cameraId = id;
    const dlg = $('#process-dialog');
    const cam = state.cameras.find(c => c.id === id);
    $('#process-title').textContent = `Teste de leitura: ${cam ? cam.name : 'câmera ' + id}`;
    $('#process-body').innerHTML = '<p class="hint">Capturando e lendo a imagem de agora… (na primeira vez, o OCR leva alguns segundos para carregar)</p>';
    if (!dlg.open) dlg.showModal();
    $('#process-again').disabled = true;
    try {
      const r = await api(`/api/cameras/${id}/process`, { method: 'POST' });
      this.render(r);
      loadOverview(); if (state.view === 'events') refreshEvents();
    } catch (e) { $('#process-body').innerHTML = `<p class="small-msg err">${esc(e.message)}</p>`; }
    $('#process-again').disabled = false;
  },
  render(r) {
    const color = o => o.startsWith('registrada') || o.startsWith('mesmo') ? 'confirmed' : o.startsWith('descartada') ? 'false_positive' : 'pending';
    const bandLabel = { mercosul: 'faixa azul (Mercosul)', antiga: 'sem faixa' };
    $('#process-body').innerHTML = `
      <p class="hint">Imagem de ${r.frame_size[0]}×${r.frame_size[1]} px, zoom para leitura ${String(r.zoom).replace('.', ',')}×${r.native_resolution ? ', resolução máxima' : ''}.
        ${r.created.length ? `<b>${r.created.length} nova(s) leitura(s) registrada(s).</b>` : ''}</p>
      ${r.hint ? `<div class="sys-warning">${esc(r.hint)}</div>` : ''}
      <div class="process-img"><img src="${r.image_url}" alt="Imagem analisada com as placas encontradas"></div>
      ${r.results.length ? `<div class="table-wrap"><table class="data-table"><thead><tr><th>#</th><th>Imagem</th><th>Leitura</th><th>Texto bruto do OCR</th><th>Altura da placa</th><th>Confiança</th><th>Cor</th><th>Resultado</th></tr></thead><tbody>
        ${r.results.map((d, i) => `<tr><td>${i + 1}</td><td>${d.crop_url ? `<img class="diag-crop" src="${d.crop_url}" alt="Placa ${i + 1} ampliada">` : ''}</td><td>${d.plate ? plateChip(d.plate, d.format) : '—'}</td><td><code>${esc(d.raw_text || '—')}</code></td>
          <td>${d.height_px} px${d.height_px < 22 ? ' <span class="status pending">pequena</span>' : ''}</td><td>${d.ocr_conf != null ? pct(d.ocr_conf) : '—'}</td>
          <td>${bandLabel[d.band] || '—'}</td><td><span class="status ${color(d.outcome)}">${esc(d.outcome)}</span></td></tr>`).join('')}
      </tbody></table></div>` : ''}`;
  },
};
$('#process-close').addEventListener('click', () => $('#process-dialog').close());
$('#process-again').addEventListener('click', () => processDialog.open(processDialog.cameraId));
$('#process-dialog').addEventListener('click', e => { if (e.target.id === 'process-dialog') e.target.close(); }); // clique fora fecha
$('#zone-test').addEventListener('click', async () => {
  if (!zone.cameraId) return;
  if (zone.dirty) await zone.save(); // testa já com as configurações da tela
  processDialog.open(zone.cameraId);
});
$('#lpr-events').addEventListener('click', async e => {
  const b = e.target.closest('[data-reprocess]'); if (!b) return;
  b.disabled = true; b.textContent = 'Reprocessando…';
  try { const r = await api(`/api/plates/${b.dataset.reprocess}/reprocess`, { method: 'POST' }); $('#ocr-error').textContent = r.message; await refreshEvents(); }
  catch (err) { $('#ocr-error').textContent = err.message; b.disabled = false; b.textContent = '⟳ Reprocessar'; }
});
$('#train-reprocess').addEventListener('click', async () => {
  const item = training.current; if (!item) return;
  $('#train-message').textContent = 'Reprocessando o quadro com o zoom atual da câmera…';
  try {
    const r = await api(`/api/plates/${item.id}/reprocess`, { method: 'POST' });
    Object.assign(item, r.event); training.box = [...item.bbox]; training.origBox = [...item.bbox];
    training.fillSide(item); training.setZoom(training.zoomed); training.renderThumbs();
    showMsg('#train-message', r.message, !r.found);
  } catch (err) { showMsg('#train-message', err.message, true); }
});

/* ============================== zoom na câmera ampliada ============================== */
// Roda do mouse aproxima no ponto do cursor; arrastar move; duplo clique volta ao normal.
const viewZoom = {
  s: 1, x: 0, y: 0, el: null, box: null,
  attach(preview) {
    this.reset(); this.box = preview; this.el = $('.zoomable', preview);
    if (!preview || preview.dataset.zoomBound) return;
    preview.dataset.zoomBound = '1';
    preview.insertAdjacentHTML('beforeend', `<div class="zoom-ctl"><button class="ghost" data-z="in" aria-label="Aproximar">＋</button><button class="ghost" data-z="out" aria-label="Afastar">－</button><button class="ghost" data-z="reset" aria-label="Tamanho normal">1:1</button></div>`);
    preview.addEventListener('wheel', e => { e.preventDefault(); const r = preview.getBoundingClientRect(); this.zoomAt(e.deltaY < 0 ? 1.25 : 0.8, e.clientX - r.left, e.clientY - r.top); }, { passive: false });
    let drag = null;
    preview.addEventListener('pointerdown', e => { if (e.target.closest('button') || this.s === 1) return; drag = { x: e.clientX - this.x, y: e.clientY - this.y }; preview.setPointerCapture(e.pointerId); preview.classList.add('dragging'); });
    preview.addEventListener('pointermove', e => { if (!drag) return; this.x = e.clientX - drag.x; this.y = e.clientY - drag.y; this.apply(); });
    const end = () => { drag = null; preview.classList.remove('dragging'); };
    preview.addEventListener('pointerup', end); preview.addEventListener('pointercancel', end);
    preview.addEventListener('click', e => {
      const b = e.target.closest('[data-z]'); if (!b) return;
      const r = preview.getBoundingClientRect();
      if (b.dataset.z === 'reset') this.reset(); else this.zoomAt(b.dataset.z === 'in' ? 1.5 : 1 / 1.5, r.width / 2, r.height / 2);
    });
  },
  zoomAt(f, cx, cy) {
    const s = Math.max(1, Math.min(8, this.s * f)); const k = s / this.s;
    this.x = cx - (cx - this.x) * k; this.y = cy - (cy - this.y) * k; this.s = s; this.apply();
  },
  apply() {
    if (!this.el || !this.box) return;
    const w = this.box.clientWidth, h = this.box.clientHeight;
    if (this.s === 1) { this.x = 0; this.y = 0; }
    this.x = Math.min(0, Math.max(w - w * this.s, this.x)); this.y = Math.min(0, Math.max(h - h * this.s, this.y));
    this.el.style.transform = `translate(${this.x}px, ${this.y}px) scale(${this.s})`;
    this.box.classList.toggle('zoomed', this.s > 1);
    live.setHQ(this.s > 1 ? live.focus : null);
  },
  reset() { this.s = 1; this.x = 0; this.y = 0; this.apply(); },
};

/* ============================== visão geral e ciclo ============================== */
async function loadOverview() {
  try {
    const o = await api('/api/overview');
    $('#plates-24h').textContent = o.plates_24h;
    $('#pending-hint').textContent = o.pending_review ? `${o.pending_review} aguardando revisão no Treinamento` : 'Nenhuma leitura aguardando revisão';
    setPendingBadge(o.pending_review);
    const b = $('#alert-badge'); b.hidden = !o.open_alerts; b.textContent = o.open_alerts > 99 ? '99+' : o.open_alerts;
  } catch { /* silencioso: a tela continua utilizável */ }
}

live.connect();
loadCameras().then(showView);
refreshZoneSensors();
loadAnalysisStatus(); loadOverview();
setInterval(() => {
  loadAnalysisStatus(); loadOverview();
  if (state.view === 'events') refreshEvents();
  if (state.view === 'plates' && !$('#plate-search').value) loadPlatesSummary();
}, 5000);
