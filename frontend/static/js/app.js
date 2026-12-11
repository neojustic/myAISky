const $ = (id) => document.getElementById(id);
const fmt = (v, d = 1) => (v === null || v === undefined) ? '-' : Number(v).toFixed(d);
const SRC = { 'kma': 'Korea Meteorological Administration (KMA)', 'mock': 'Demo data' };
const SRC_BADGE = { 'kma': 'KMA 초단기실황', 'mock': '데모 데이터' };
const ICONS = { sunny: '☀️', partly: '⛅', cloudy: '☁️', rain: '🌧️', shower: '🌦️', sleet: '🌨️', snow: '❄️' };
let lastTemp = null;
let lastHistoryTop = null;

function render(w) {
  $('s-temp').textContent = fmt(w.temperature) + '°C';
  $('s-city').textContent = w.city;
  $('s-hum').textContent = fmt(w.humidity, 0) + '%';
  $('s-wind').textContent = fmt(w.wind_speed) + ' m/s';
  $('s-src').textContent = w.source_name || SRC[w.source] || w.source;
  $('s-sync').textContent = '마지막 동기화 ' + new Date().toLocaleTimeString('ko-KR');
  const big = $('big-temp');
  big.textContent = fmt(w.temperature) + '°';
  if (lastTemp !== null && lastTemp !== w.temperature) {
    big.classList.remove('temp-flash'); void big.offsetWidth; big.classList.add('temp-flash');
  }
  lastTemp = w.temperature;
  $('cond').textContent = w.condition;
  $('hero').dataset.icon = w.icon || 'cloudy';
  $('hero-icon').textContent = ICONS[w.icon] || '🌡️';
  const badge = $('src-badge');
  badge.textContent = (SRC_BADGE[w.source] || w.source) + (w.stale ? ' (캐시)' : '');
  badge.classList.toggle('warn', w.source !== 'kma' || !!w.stale);
  const rain = (w.precipitation !== null && w.precipitation !== undefined) ? ` · 강수 ${fmt(w.precipitation)}mm` : '';
  $('meta').textContent = `${w.city} · 습도 ${fmt(w.humidity, 0)}% · 풍속 ${fmt(w.wind_speed)} m/s${rain}`;
  $('obs-time').textContent = '관측 ' + new Date(w.observed_at).toLocaleString('ko-KR');
  drawTrend(w.hourly_trend || []);
}

function drawTrend(points) {
  const svg = $('trend');
  if (!points.length) { svg.innerHTML = '<text x="300" y="100" text-anchor="middle">트렌드 데이터 없음</text>'; return; }
  const W = 600, H = 200, P = { l: 34, r: 12, t: 14, b: 26 };
  const temps = points.map(p => p.temp);
  let min = Math.min(...temps), max = Math.max(...temps);
  if (max - min < 2) { min -= 1; max += 1; }
  const x = i => P.l + (W - P.l - P.r) * (points.length === 1 ? 0.5 : i / (points.length - 1));
  const y = t => P.t + (H - P.t - P.b) * (1 - (t - min) / (max - min));
  const line = points.map((p, i) => `${i ? 'L' : 'M'}${x(i).toFixed(1)},${y(p.temp).toFixed(1)}`).join(' ');
  const area = `${line} L${x(points.length - 1)},${H - P.b} L${x(0)},${H - P.b} Z`;
  let html = `<defs><linearGradient id="g" x1="0" y1="0" x2="0" y2="1">
      <stop offset="0" stop-color="#C9824B" stop-opacity=".35"/><stop offset="1" stop-color="#C9824B" stop-opacity="0"/></linearGradient></defs>`;
  [min, (min + max) / 2, max].forEach(t => {
    html += `<line x1="${P.l}" x2="${W - P.r}" y1="${y(t)}" y2="${y(t)}" stroke="#EEE8DB"/>`;
    html += `<text x="${P.l - 6}" y="${y(t) + 4}" text-anchor="end">${t.toFixed(0)}°</text>`;
  });
  html += `<path d="${area}" fill="url(#g)"/><path d="${line}" fill="none" stroke="#C9824B" stroke-width="2.5" stroke-linejoin="round"/>`;
  points.forEach((p, i) => {
    html += `<circle cx="${x(i)}" cy="${y(p.temp)}" r="3" fill="#fff" stroke="#C9824B" stroke-width="2"><title>${p.time} ${p.temp}°C</title></circle>`;
    if (i % 2 === 0) html += `<text x="${x(i)}" y="${H - 6}" text-anchor="middle">${p.time}</text>`;
  });
  svg.innerHTML = html;
}

async function loadLogs() {
  try {
    const logs = await (await fetch('/api/logs?limit=80')).json();
    const box = $('logs');
    const atBottom = box.scrollHeight - box.scrollTop - box.clientHeight < 30;
    box.innerHTML = logs.map(l => {
      const div = document.createElement('div');
      div.textContent = l.message;
      return `<div class="log-line"><span class="log-time">[${l.time}]</span> <span class="lv-${l.level}">${l.level.padEnd(5)}</span> ${div.innerHTML}</div>`;
    }).join('');
    if (atBottom) box.scrollTop = box.scrollHeight;
  } catch (e) { /* 서버 재시작 중 등 */ }
}

async function call(method, url, btn) {
  if (btn) btn.disabled = true;
  try {
    const res = await fetch(url, { method });
    if (!res.ok) throw new Error(res.status);
    return await res.json();
  } finally {
    if (btn) btn.disabled = false;
    loadLogs();
  }
}

async function loadHistory() {
  try {
    const h = await (await fetch('/api/history?limit=20')).json();
    $('h-total').textContent = `weather_logs · ${h.total}건`;
    const tbody = $('h-rows');
    tbody.innerHTML = '';
    if (!h.items.length) {
      tbody.innerHTML = '<tr><td colspan="4" class="empty">아직 적재된 데이터가 없습니다</td></tr>';
      return;
    }
    const top = h.items[0].id;
    h.items.forEach(r => {
      const tr = document.createElement('tr');
      if (lastHistoryTop !== null && r.id > lastHistoryTop) tr.className = 'new';
      [r.id, new Date(r.timestamp).toLocaleString('ko-KR'), fmt(r.temperature) + '°C', r.condition]
        .forEach(v => { const td = document.createElement('td'); td.textContent = v; tr.appendChild(td); });
      tbody.appendChild(tr);
    });
    lastHistoryTop = top;
  } catch (e) { /* 서버 재시작 중 등 */ }
}

async function loadWeather() { render(await call('GET', '/api/weather')); loadHistory(); }

$('btn-sync').onclick = async (e) => { render(await call('POST', '/api/sync', e.currentTarget)); loadHistory(); };
$('btn-report').onclick = async (e) => {
  const r = await call('POST', '/api/report', e.currentTarget);
  render(r.weather);
  const box = $('report');
  box.style.display = 'block';
  box.innerHTML = `<strong>AI 리포트 · ${new Date(r.generated_at).toLocaleString('ko-KR')}</strong><br>`;
  box.appendChild(document.createTextNode(r.summary));
};

loadWeather();
loadLogs();
setInterval(loadLogs, 5000);
setInterval(() => { if ($('auto').checked) loadWeather(); }, 60000);
