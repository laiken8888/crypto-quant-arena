/* ============================================================================
 * Snowball A 量化戰情室 (v7.0)
 * 極簡 3 分頁：首頁（即時 K 線 + 真實倉位）| 策略回測與模擬倉 | 小幣爆擊雷達
 * ============================================================================ */

const PIN_SESSION_KEY = 'snowball_admin_pin';

const state = {
  activeTab: 'home',
  overview: null,
  security: { pin_configured: false },
  bingxSettings: {},
  telegram: {},
  lanUrl: '',

  selectedSymbol: 'BTC-USDT',
  selectedInterval: '4h',
  showStrategyMarkers: true,
  klinePayload: null,
  liveTicks: {},

  btLoaded: false,
  btSymbol: 'BTC-USDT',
  pendingPinAction: null,
};

let btEquityChartInst = null;
let btDdChartInst = null;
let tvChart = null;
let tvCandleSeries = null;
let tvEma20Series = null;
let tvEma60Series = null;
let tvStopPriceLine = null;

let btTvChart = null;
let btCandleSeries = null;
let btEma20Series = null;
let btEma60Series = null;

function fmtUtc8Short(sec) {
  if (!sec) return '—';
  return new Intl.DateTimeFormat('zh-TW', {
    timeZone: 'Asia/Taipei', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(new Date(sec * 1000));
}

function fmtUtc8Full(sec) {
  if (!sec) return '—';
  return new Intl.DateTimeFormat('zh-TW', {
    timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false,
  }).format(new Date(sec * 1000)) + ' (UTC+8)';
}

function fmtUsd(v, d = 2) {
  const n = Number(v || 0);
  return `${n < 0 ? '-' : ''}$${Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d })}`;
}

function fmtSignedUsd(v, d = 2) {
  const n = Number(v || 0);
  return `${n > 0 ? '+' : (n < 0 ? '-' : '')}$${Math.abs(n).toLocaleString('en-US', { minimumFractionDigits: d, maximumFractionDigits: d })}`;
}

function fmtPrice(px) {
  const n = Number(px || 0);
  if (n === 0) return '—';
  if (n >= 1000) return '$' + n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (n >= 1) return '$' + n.toFixed(4);
  return '$' + n.toFixed(6);
}

function escapeHtml(s) {
  return String(s ?? '').replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function showToast(msg, isErr = false) {
  const box = document.getElementById('toast-box');
  box.textContent = msg;
  box.style.borderColor = isErr ? '#f43f5e' : '#38bdf8';
  box.classList.remove('hidden');
  clearTimeout(box._t);
  box._t = setTimeout(() => box.classList.add('hidden'), 3600);
}

// ==================== PIN 授權 ====================
function getSavedPin() { return sessionStorage.getItem(PIN_SESSION_KEY) || ''; }
function setSavedPin(p) {
  if (p) sessionStorage.setItem(PIN_SESSION_KEY, p.trim());
  else sessionStorage.removeItem(PIN_SESSION_KEY);
}
function buildAuthHeaders(extra = {}) {
  const h = { ...extra };
  const p = getSavedPin();
  if (p) h['X-Admin-Pin'] = p;
  return h;
}

async function authorizedPost(url, payload = {}, desc = '敏感操作') {
  if (!getSavedPin() && state.security.pin_configured) {
    const pin = await requestPinViaModal(desc);
    if (!pin) throw new Error('CANCELLED');
  }
  const res = await fetch(url, {
    method: 'POST',
    headers: buildAuthHeaders({ 'Content-Type': 'application/json' }),
    body: JSON.stringify(payload),
  });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    setSavedPin('');
    const retry = await requestPinViaModal(`${desc}（PIN 錯誤，請重試）`);
    if (!retry) throw new Error('CANCELLED');
    const r2 = await fetch(url, {
      method: 'POST',
      headers: buildAuthHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    });
    const d2 = await r2.json().catch(() => ({}));
    if (!r2.ok || d2.ok === false) throw new Error(d2.error || '操作失敗');
    return d2;
  }
  if (res.status === 403 || !res.ok || data.ok === false) {
    throw new Error(data.error || `HTTP ${res.status}`);
  }
  return data;
}

function requestPinViaModal(desc) {
  return new Promise((resolve) => {
    state.pendingPinAction = resolve;
    document.getElementById('pin-modal-desc').textContent = `執行「${desc}」需驗證 DASHBOARD_ADMIN_PIN：`;
    const inp = document.getElementById('pin-modal-input');
    inp.value = '';
    document.getElementById('pin-modal-err').classList.add('hidden');
    document.getElementById('pin-modal').classList.remove('hidden');
    setTimeout(() => inp.focus(), 50);
  });
}

async function submitPinModal() {
  const pin = document.getElementById('pin-modal-input').value.trim();
  const err = document.getElementById('pin-modal-err');
  if (!pin) { err.textContent = '請輸入 PIN'; err.classList.remove('hidden'); return; }
  const res = await fetch('/api/auth/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'X-Admin-Pin': pin },
    body: JSON.stringify({ admin_pin: pin }),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok || !data.ok) { err.textContent = data.error || 'PIN 錯誤'; err.classList.remove('hidden'); return; }
  setSavedPin(pin);
  document.getElementById('pin-modal').classList.add('hidden');
  if (state.pendingPinAction) { const cb = state.pendingPinAction; state.pendingPinAction = null; cb(pin); }
}

function cancelPinModal() {
  document.getElementById('pin-modal').classList.add('hidden');
  if (state.pendingPinAction) { const cb = state.pendingPinAction; state.pendingPinAction = null; cb(null); }
}

// ==================== 3 分頁與設定彈窗切換 ====================
function switchTab(tab) {
  state.activeTab = tab;
  document.querySelectorAll('.tab-panel').forEach((el) => el.classList.toggle('active', el.id === `tab-${tab}`));
  document.querySelectorAll('.tab-btn, .mnav-btn').forEach((b) => b.classList.toggle('active', b.dataset.tab === tab));
  if (tab === 'home' && tvChart) {
    const c = document.getElementById('tv-kline-container');
    if (c && c.clientWidth > 0) tvChart.applyOptions({ width: c.clientWidth });
  }
  if (tab === 'backtest') {
    if (!state.btLoaded) loadSnowball5yBacktest();
    if (btEquityChartInst && btDdChartInst) { btEquityChartInst.resize(); btDdChartInst.resize(); }
  }
  if (tab === 'radar') {
    fetchPodCRadar(false);
  }
}

function openSettingsModal() {
  const isLocal = location.hostname === '127.0.0.1' || location.hostname === 'localhost';
  const url = isLocal && state.lanUrl ? state.lanUrl : location.origin;
  document.getElementById('pwa-qr-img').src = `https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=${encodeURIComponent(url)}`;
  document.getElementById('pwa-url-label').textContent = url;
  document.getElementById('settings-modal').classList.remove('hidden');
}

function switchSettingsTab(mtab) {
  document.querySelectorAll('.mtab-btn').forEach((b) => b.classList.toggle('active', b.dataset.mtab === mtab));
  document.querySelectorAll('.mtab-panel').forEach((p) => p.classList.toggle('active', p.id === `mtab-${mtab}`));
}

function closeModal(id) { document.getElementById(id).classList.add('hidden'); }
function onBackdropClick(ev, id) { if (ev.target?.id === id) { id === 'pin-modal' ? cancelPinModal() : closeModal(id); } }

// ==================== 主資料拉取與分頁一渲染 ====================
async function fetchOverview() {
  try {
    const res = await fetch('/api/overview', { headers: buildAuthHeaders() });
    const data = await res.json();
    if (!data.ok) return;
    state.security = data.security || { pin_configured: false };
    state.overview = data.overview;
    state.bingxSettings = data.bingx_settings || {};
    state.telegram = data.telegram || {};
    state.lanUrl = data.lan_url || location.origin;
    renderOverview(data.overview);
  } catch (_) {}
}

function renderOverview(ov) {
  if (!ov) return;
  const sys = ov.system || {};
  document.getElementById('server-clock-sub').textContent = `BingX Swap V2 Cross 5x · ${sys.server_time_utc8} (UTC+8)`;

  const connPill = document.getElementById('bingx-conn-pill');
  const connTxt = document.getElementById('bingx-conn-text');
  if (ov.live_account?.connected) {
    connPill.className = 'status-pill conn-ok';
    connTxt.textContent = `BingX 已連線 (${sys.position_mode})`;
  } else {
    connPill.className = 'status-pill conn-wait';
    connTxt.textContent = sys.has_api_key ? 'API 驗證中' : '未串接 API';
  }

  const mb = document.getElementById('run-mode-badge');
  mb.textContent = sys.run_mode;
  mb.className = `mode-badge ${sys.run_mode === 'LIVE' ? 'mode-live' : 'mode-dry'}`;

  // 4 張 KPI
  const la = ov.live_account || {};
  if (la.connected) {
    document.getElementById('kpi-live-badge').className = 'mini-pill pill-ok';
    document.getElementById('kpi-live-badge').textContent = '已連線';
    document.getElementById('kpi-live-equity').textContent = `${fmtUsd(la.equity_usdt)} USDT`;
    document.getElementById('kpi-live-sub').textContent = `可用保證金：${fmtUsd(la.available_margin_usdt)}`;
    document.getElementById('live-unconnected-guide').classList.add('hidden');
    document.getElementById('live-pos-table-wrap').classList.remove('hidden');
    renderLivePositions(la.positions || []);
  } else {
    document.getElementById('kpi-live-badge').className = 'mini-pill pill-warn';
    document.getElementById('kpi-live-badge').textContent = '未串接 API';
    document.getElementById('kpi-live-equity').textContent = '未串接 BingX API';
    document.getElementById('kpi-live-sub').textContent = '點擊前往「⚙️ 設定」填寫 API Key';
    document.getElementById('live-unconnected-guide').classList.remove('hidden');
    document.getElementById('live-pos-table-wrap').classList.add('hidden');
  }

  const sp = ov.snowball_progress || {};
  document.getElementById('kpi-tier-badge').textContent = sp.upgraded ? '5v5 + 8大主流 + 生息' : '3v3 + 4大主流';
  document.getElementById('kpi-snowball-prog').textContent = `${sp.progress_pct || 0}%`;
  document.getElementById('bar-snowball').style.width = `${sp.progress_pct || 0}%`;
  document.getElementById('kpi-snowball-streak').textContent = `站穩 $3,000 進度：${sp.streak_days || 0} / ${sp.required_days || 7} 天`;

  const lg = ov.leverage_gate || {};
  document.getElementById('kpi-leverage-val').textContent = `Gross ${lg.gross_leverage || 0}x / Net ${lg.net_leverage || 0}x`;
  document.getElementById('kpi-margin-badge').textContent = `安全墊 ${lg.avail_margin_pct || 100}%`;

  const pods = ov.pods || {};
  document.getElementById('kpi-pods-status').textContent = `A 🟢 | C ${pods.pod_c_status === 'GREEN' ? '🟢' : '🔴'}`;
  document.getElementById('kpi-pods-sub').textContent = `Pod C 模式：${pods.pod_c_entry_mode === 'MANUAL' ? '手動進場' : '自動進場'}`;

  // 設定彈窗遮罩同步
  document.getElementById('cfg-key-mask').textContent = state.bingxSettings.api_key_masked || '未設定';
  document.getElementById('cfg-run-mode').value = state.bingxSettings.run_mode || 'DRY_RUN';
  document.getElementById('cfg-max-cap').value = state.bingxSettings.max_capital_usdt || 1000;
  if (state.telegram.chat_id && !document.getElementById('tg-chat-id').value) {
    document.getElementById('tg-chat-id').value = state.telegram.chat_id;
  }

  renderHomeCoinQuickbar();
  renderPaperAccount(ov.paper_account || {});
}

function renderLivePositions(list) {
  document.getElementById('live-pos-count').textContent = `${list.length} 筆真實持倉`;
  const tbody = document.getElementById('live-positions-tbody');
  if (!list.length) {
    tbody.innerHTML = `<tr><td colspan="9" class="empty-row">BingX 帳號目前無永續合約持倉</td></tr>`;
    return;
  }
  tbody.innerHTML = list.map((p) => {
    const upnl = Number(p.unrealized_pnl_usd || 0);
    return `
      <tr class="clickable-row" onclick="selectHomeSymbol('${escapeHtml(p.symbol)}')">
        <td class="mono"><strong>${escapeHtml(p.symbol)}</strong></td>
        <td><span class="src-badge pod-a-swap">${escapeHtml(p.source)}</span></td>
        <td><span class="side-tag ${p.side === 'LONG' ? 'side-long' : 'side-short'}">${escapeHtml(p.side)}</span></td>
        <td class="mono">${fmtUsd(p.notional_usd)}</td>
        <td class="mono">${fmtPrice(p.entry_price)}</td>
        <td class="mono">${fmtPrice(p.mark_price)}</td>
        <td class="mono">${p.stop_price ? fmtPrice(p.stop_price) : '—'}</td>
        <td class="mono ${upnl >= 0 ? 'val-pos' : 'val-neg'}">${fmtSignedUsd(upnl)} (${p.unrealized_pnl_pct}%)</td>
        <td class="mono">${fmtSignedUsd(p.cum_funding_usd || 0, 4)}</td>
      </tr>
    `;
  }).join('');
}

// ==================== 即時 K 線預覽與進出場開關 ====================
async function fetchBinanceSymbols() {
  try {
    const res = await fetch('/api/binance/symbols');
    const data = await res.json();
    if (!data.ok || !data.symbols) return;
    const dl = document.getElementById('bn-symbols-datalist');
    if (dl) {
      dl.innerHTML = data.symbols.map((s) => `<option value="${escapeHtml(s)}"></option>`).join('');
    }
  } catch (_) {}
}

function searchHomeCoin() {
  const inp = document.getElementById('home-coin-search');
  let val = (inp.value || '').trim().toUpperCase();
  if (!val) return;
  if (!val.endsWith('USDT')) val += 'USDT';
  const bx = val.includes('-') ? val : val.replace(/USDT$/, '-USDT');
  selectHomeSymbol(bx);
}

function renderHomeCoinQuickbar() {
  const coins = ['BTC-USDT', 'ETH-USDT', 'SOL-USDT', 'BNB-USDT'];
  const bar = document.getElementById('home-coin-quickbar');
  bar.innerHTML = coins.map((s) => `
    <button class="qcoin-btn ${state.selectedSymbol === s ? 'active' : ''}" onclick="selectHomeSymbol('${s}')">${s.replace('-USDT', '')}</button>
  `).join('');
}

function selectHomeSymbol(sym) {
  state.selectedSymbol = sym;
  renderHomeCoinQuickbar();
  loadHomeKline(sym, state.selectedInterval);
}

function switchKlineInterval(tf) {
  state.selectedInterval = tf;
  document.querySelectorAll('#kline-tf-group .seg-btn').forEach((b) => b.classList.toggle('active', b.dataset.tf === tf));
  loadHomeKline(state.selectedSymbol, tf);
}

function toggleStrategyMarkers() {
  state.showStrategyMarkers = !state.showStrategyMarkers;
  const btn = document.getElementById('btn-toggle-markers');
  btn.classList.toggle('active', state.showStrategyMarkers);
  btn.textContent = `🎯 顯示當前策略進出場：${state.showStrategyMarkers ? '開' : '關'}`;
  applyHomeKlineMarkers();
}

function fmtUtc8Exact(sec, showSec = false) {
  if (!sec) return '—';
  const opts = {
    timeZone: 'Asia/Taipei', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', hour12: false,
  };
  if (showSec) opts.second = '2-digit';
  return new Intl.DateTimeFormat('zh-TW', opts).format(new Date(sec * 1000)) + ' (UTC+8)';
}

function ensureTvChart() {
  const c = document.getElementById('tv-kline-container');
  if (tvChart || !c) return;
  tvChart = LightweightCharts.createChart(c, {
    width: c.clientWidth || 860,
    height: 410,
    layout: { background: { type: 'solid', color: '#080d1a' }, textColor: '#94a3b8' },
    localization: { locale: 'zh-TW', timeFormatter: (ts) => fmtUtc8Exact(ts, state.selectedInterval === '1s') },
    crosshair: {
      mode: LightweightCharts.CrosshairMode.Normal,
      vertLine: { visible: true, labelVisible: true, color: 'rgba(56,189,248,0.55)' },
      horzLine: { visible: true, labelVisible: true, color: 'rgba(56,189,248,0.35)' },
    },
    grid: { vertLines: { color: 'rgba(148,163,184,0.06)' }, horzLines: { color: 'rgba(148,163,184,0.06)' } },
    timeScale: { borderColor: 'rgba(148,163,184,0.18)', timeVisible: true, secondsVisible: state.selectedInterval === '1s', tickMarkFormatter: (ts) => fmtUtc8Short(ts) },
  });
  tvCandleSeries = tvChart.addCandlestickSeries({ upColor: '#10b981', downColor: '#f43f5e', borderVisible: false, wickUpColor: '#10b981', wickDownColor: '#f43f5e' });
  tvEma20Series = tvChart.addLineSeries({ color: '#f59e0b', lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
  tvEma60Series = tvChart.addLineSeries({ color: '#38bdf8', lineWidth: 2, priceLineVisible: false, lastValueVisible: false });

  // 按住或滑過 K 線時，於上方即時顯示精確時間 (UTC+8) 與開高低收
  tvChart.subscribeCrosshairMove((param) => {
    const bar = document.getElementById('kline-crosshair-bar');
    if (!bar) return;
    if (!param || !param.time) {
      bar.textContent = '🕒 按住或移動 K 線以查看精確時間 (UTC+8) 與開／高／低／收價格';
      return;
    }
    const ts = typeof param.time === 'number' ? param.time : 0;
    const tStr = fmtUtc8Exact(ts, state.selectedInterval === '1s');
    const cData = param.seriesData ? param.seriesData.get(tvCandleSeries) : null;
    if (cData && cData.open !== undefined) {
      bar.innerHTML = `<span>🕒 <strong>${escapeHtml(tStr)}</strong></span><span>開 ${fmtPrice(cData.open)} ｜ 高 <span class="val-pos">${fmtPrice(cData.high)}</span> ｜ 低 <span class="val-neg">${fmtPrice(cData.low)}</span> ｜ 收 <strong>${fmtPrice(cData.close)}</strong></span>`;
    } else {
      bar.innerHTML = `<span>🕒 <strong>${escapeHtml(tStr)}</strong></span>`;
    }
  });
}

async function loadHomeKline(sym, tf) {
  document.getElementById('kline-sym-title').textContent = sym;
  const reqLim = tf === '1s' ? 1000 : 1500;
  try {
    const res = await fetch(`/api/klines?symbol=${encodeURIComponent(sym)}&interval=${tf}&limit=${reqLim}`);
    const data = await res.json();
    if (!data.ok) return;
    state.klinePayload = data;
    ensureTvChart();
    tvChart.applyOptions({
      localization: { locale: 'zh-TW', timeFormatter: (ts) => fmtUtc8Exact(ts, tf === '1s') },
      timeScale: { timeVisible: true, secondsVisible: tf === '1s' },
    });
    const candles = data.candles || [];
    tvCandleSeries.setData(candles);
    if (candles.length) document.getElementById('kline-live-px').textContent = fmtPrice(candles[candles.length - 1].close);
    document.getElementById('kline-strat-tag').textContent = `${data.overlay?.strategy_label || '雪球 A 策略'} · 共 ${candles.length} 根`;
    applyHomeKlineMarkers();
    if (candles.length > 140) {
      tvChart.timeScale().setVisibleLogicalRange({ from: candles.length - 140, to: candles.length + 5 });
    } else {
      tvChart.timeScale().fitContent();
    }
  } catch (_) {}
}

function applyHomeKlineMarkers() {
  if (!state.klinePayload || !tvCandleSeries) return;
  const ov = state.klinePayload.overlay || {};
  const ind = state.klinePayload.indicators || {};
  const candles = state.klinePayload.candles || [];

  if (tvStopPriceLine) { tvCandleSeries.removePriceLine(tvStopPriceLine); tvStopPriceLine = null; }

  if (!state.showStrategyMarkers) {
    tvEma20Series.setData([]);
    tvEma60Series.setData([]);
    tvCandleSeries.setMarkers([]);
    return;
  }

  tvEma20Series.setData(ind.ema20 || []);
  tvEma60Series.setData(ind.ema60 || []);
  if (ov.chandelier_stop > 0) {
    tvStopPriceLine = tvCandleSeries.createPriceLine({
      price: ov.chandelier_stop, color: '#f43f5e', lineWidth: 2, lineStyle: LightweightCharts.LineStyle.Dashed, axisLabelVisible: true, title: '4.5x ATR 吊燈止損',
    });
  }

  const cTimes = candles.map((x) => x.time);
  const snap = (ts) => {
    let b = cTimes[0] || ts;
    for (let i = 0; i < cTimes.length; i++) { if (cTimes[i] <= ts) b = cTimes[i]; else break; }
    return b;
  };
  const markers = [];
  (ov.trades || []).forEach((t) => {
    const isL = t.side === 'LONG';
    if (t.entry_time) markers.push({ time: snap(t.entry_time), position: isL ? 'belowBar' : 'aboveBar', color: isL ? '#10b981' : '#f43f5e', shape: isL ? 'arrowUp' : 'arrowDown', text: `${isL ? '進多' : '進空'} @ ${fmtPrice(t.entry_price)}` });
    if (t.exit_time) markers.push({ time: snap(t.exit_time), position: isL ? 'aboveBar' : 'belowBar', color: '#38bdf8', shape: 'circle', text: `出場 (${t.pnl_pct >= 0 ? '+' : ''}${t.pnl_pct}%)` });
  });
  markers.sort((a, b) => a.time - b.time);
  tvCandleSeries.setMarkers(markers);
}

async function pollLiveTicks() {
  try {
    const res = await fetch('/api/live_ticks');
    const data = await res.json();
    if (!data.ok || !data.ticks) return;
    state.liveTicks = data.ticks;
    document.getElementById('live-tick-status').textContent = `BingX 即時跳價中 · ${fmtUtc8Short(data.ts)}`;

    // 即時更新首頁 K 線最新價
    if (state.activeTab === 'home') {
      const tk = data.ticks[state.selectedSymbol];
      if (tk && tk.last_price > 0) {
        document.getElementById('kline-live-px').textContent = fmtPrice(tk.last_price);
        if (tvCandleSeries && state.klinePayload?.candles?.length) {
          const arr = state.klinePayload.candles;
          const last = arr[arr.length - 1];
          const upd = { time: last.time, open: last.open, high: Math.max(last.high, tk.last_price), low: Math.min(last.low, tk.last_price), close: tk.last_price };
          arr[arr.length - 1] = upd;
          tvCandleSeries.update(upd);
        }
      }
    }

    // 即時重算並更新模擬倉現價與浮動損益（每 3 秒即時跳動）
    const pa = state.overview?.paper_account;
    if (pa && Array.isArray(pa.positions) && pa.positions.length) {
      let upnlSum = 0;
      pa.positions.forEach((p) => {
        const tk = data.ticks[p.symbol];
        if (tk && tk.last_price > 0) {
          p.mark_price = tk.last_price;
          const pnlU = (tk.last_price - Number(p.entry_price)) / Math.max(Number(p.entry_price), 1e-9) * Number(p.signed_notional);
          p.unrealized_pnl_usd = Math.round(pnlU * 100) / 100;
          p.unrealized_pnl_pct = Math.round((pnlU / Math.max(Math.abs(Number(p.signed_notional)), 1e-9)) * 10000) / 100;
        }
        upnlSum += Number(p.unrealized_pnl_usd || 0);
      });
      pa.unrealized_pnl_usd = Math.round(upnlSum * 100) / 100;
      pa.equity_usdt = Math.round((Number(pa.initial_capital_usdt) + Number(pa.realized_pnl_usd || 0) + upnlSum) * 100) / 100;
      renderPaperAccount(pa);
    }
  } catch (_) {}
}

// ==================== 分頁二：策略回測與模擬倉 ====================
async function loadSnowball5yBacktest() {
  try {
    const res = await fetch('/api/backtest/snowball_a');
    const data = await res.json();
    if (!data.ok) return;
    state.btLoaded = true;
    const bt = data.backtest;
    const m = bt.metrics;
    document.getElementById('bt5y-cagr').textContent = `+${m.cagr_pct}%`;
    document.getElementById('bt5y-mdd').textContent = `-${m.max_drawdown_pct}%`;
    document.getElementById('bt5y-sharpe').textContent = m.sharpe_ratio;
    document.getElementById('bt5y-calmar').textContent = m.calmar_ratio;
    document.getElementById('bt5y-totret').textContent = `+${m.total_return_pct}%`;

    const curve = bt.equity_curve || [];
    const labels = curve.map((x) => fmtUtc8Short(x.time));
    const eqCtx = document.getElementById('btEquityChart').getContext('2d');
    const ddCtx = document.getElementById('btDrawdownChart').getContext('2d');
    if (btEquityChartInst) btEquityChartInst.destroy();
    if (btDdChartInst) btDdChartInst.destroy();
    btEquityChartInst = new Chart(eqCtx, {
      type: 'line',
      data: { labels, datasets: [{ label: '雪球 A 淨值 (USDT)', data: curve.map((x) => x.equity), borderColor: '#38bdf8', backgroundColor: 'rgba(56,189,248,0.12)', fill: true, pointRadius: 0 }] },
      options: { responsive: true, maintainAspectRatio: false, scales: { x: { display: false }, y: { ticks: { color: '#94a3b8' } } } },
    });
    btDdChartInst = new Chart(ddCtx, {
      type: 'line',
      data: { labels, datasets: [{ label: '回撤 %', data: curve.map((x) => x.drawdown_pct), borderColor: '#f43f5e', backgroundColor: 'rgba(244,63,94,0.16)', fill: true, pointRadius: 0 }] },
      options: { responsive: true, maintainAspectRatio: false, plugins: { legend: { display: false } }, scales: { x: { display: false }, y: { max: 0, ticks: { color: '#f43f5e' } } } },
    });
    loadBtReviewKline();
  } catch (_) {}
}

async function loadBtReviewKline() {
  let sym = (document.getElementById('bt-kline-sym').value || 'BTCUSDT').trim().toUpperCase();
  if (!sym.endsWith('USDT')) sym += 'USDT';
  const tf = document.getElementById('bt-kline-tf')?.value || '4h';
  const c = document.getElementById('bt-tv-kline-container');
  if (!btTvChart && c) {
    btTvChart = LightweightCharts.createChart(c, {
      width: c.clientWidth || 860, height: 360,
      layout: { background: { type: 'solid', color: '#080d1a' }, textColor: '#94a3b8' },
      localization: { locale: 'zh-TW', timeFormatter: (ts) => fmtUtc8Exact(ts, tf === '1s') },
      grid: { vertLines: { visible: false }, horzLines: { visible: false } },
      crosshair: {
        mode: LightweightCharts.CrosshairMode.Normal,
        vertLine: { visible: true, labelVisible: true, color: 'rgba(56,189,248,0.5)' },
        horzLine: { visible: true, labelVisible: true, color: 'rgba(56,189,248,0.3)' },
      },
      timeScale: { borderColor: 'rgba(148,163,184,0.18)', timeVisible: true, secondsVisible: tf === '1s', tickMarkFormatter: (ts) => fmtUtc8Short(ts) },
    });
    btCandleSeries = btTvChart.addCandlestickSeries({ upColor: '#10b981', downColor: '#f43f5e', borderVisible: false, wickUpColor: '#10b981', wickDownColor: '#f43f5e' });
    btEma20Series = btTvChart.addLineSeries({ color: '#f59e0b', lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
    btEma60Series = btTvChart.addLineSeries({ color: '#38bdf8', lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
  }
  const reqLim = tf === '1s' ? 1000 : 1500;
  const res = await fetch(`/api/klines?symbol=${encodeURIComponent(sym)}&interval=${encodeURIComponent(tf)}&limit=${reqLim}`);
  const data = await res.json();
  if (!data.ok) return;
  btTvChart.applyOptions({
    localization: { locale: 'zh-TW', timeFormatter: (ts) => fmtUtc8Exact(ts, tf === '1s') },
    timeScale: { timeVisible: true, secondsVisible: tf === '1s' },
  });
  const candles = data.candles || [];
  btCandleSeries.setData(candles);
  btEma20Series.setData(data.indicators?.ema20 || []);
  btEma60Series.setData(data.indicators?.ema60 || []);
  const cTimes = (data.candles || []).map((x) => x.time);
  const snap = (ts) => { let b = cTimes[0] || ts; for (let i = 0; i < cTimes.length; i++) { if (cTimes[i] <= ts) b = cTimes[i]; else break; } return b; };
  const markers = [];
  (data.overlay?.trades || []).forEach((t) => {
    const isL = t.side === 'LONG';
    if (t.entry_time) markers.push({ time: snap(t.entry_time), position: isL ? 'belowBar' : 'aboveBar', color: isL ? '#10b981' : '#f43f5e', shape: isL ? 'arrowUp' : 'arrowDown', text: `${isL ? '進多' : '進空'}` });
    if (t.exit_time) markers.push({ time: snap(t.exit_time), position: isL ? 'aboveBar' : 'belowBar', color: '#38bdf8', shape: 'circle', text: `平倉 (${t.pnl_pct}%)` });
  });
  markers.sort((a, b) => a.time - b.time);
  btCandleSeries.setMarkers(markers);
  if (candles.length > 140) {
    btTvChart.timeScale().setVisibleLogicalRange({ from: candles.length - 140, to: candles.length + 5 });
  } else {
    btTvChart.timeScale().fitContent();
  }
}

function renderPaperAccount(pa) {
  document.getElementById('paper-eq').textContent = fmtUsd(pa.equity_usdt);
  const up = Number(pa.unrealized_pnl_usd || 0);
  const upEl = document.getElementById('paper-upnl');
  upEl.textContent = fmtSignedUsd(up);
  upEl.className = `kpi-main-val mono ${up >= 0 ? 'val-pos' : 'val-neg'}`;
  document.getElementById('paper-rpnl').textContent = fmtSignedUsd(pa.realized_pnl_usd || 0);
  document.getElementById('paper-avail').textContent = fmtUsd(pa.available_margin_usdt);

  const tbody = document.getElementById('paper-positions-tbody');
  const pos = pa.positions || [];
  tbody.innerHTML = pos.length ? pos.map((p) => {
    const u = Number(p.unrealized_pnl_usd || 0);
    return `
      <tr>
        <td class="mono"><strong>${escapeHtml(p.symbol)}</strong></td>
        <td><span class="src-badge pod-a-swap">${escapeHtml(p.engine)}</span></td>
        <td><span class="side-tag ${p.side === 'LONG' ? 'side-long' : 'side-short'}">${escapeHtml(p.side)}</span></td>
        <td class="mono">${fmtUsd(p.notional_usd)}</td>
        <td class="mono">${fmtPrice(p.entry_price)}</td>
        <td class="mono">${fmtPrice(p.mark_price)}</td>
        <td class="mono">${p.stop_price ? fmtPrice(p.stop_price) : '—'}</td>
        <td class="mono ${u >= 0 ? 'val-pos' : 'val-neg'}">${fmtSignedUsd(u)} (${p.unrealized_pnl_pct}%)</td>
      </tr>
    `;
  }).join('') : `<tr><td colspan="8" class="empty-row">模擬倉目前無持倉</td></tr>`;

  renderPaperHistory();
}

function renderPaperHistory() {
  const hist = state.overview?.paper_account?.history || [];
  const flt = document.getElementById('paper-hist-filter').value;
  const rows = flt === 'ALL' ? hist : hist.filter((x) => x.engine === flt);
  const tbody = document.getElementById('paper-history-tbody');
  tbody.innerHTML = rows.length ? rows.map((h) => {
    const u = Number(h.pnl_usd || 0);
    return `
      <tr>
        <td class="mono"><strong>${escapeHtml(h.symbol)}</strong></td>
        <td>${escapeHtml(h.engine)}</td>
        <td><span class="side-tag ${h.side === 'LONG' ? 'side-long' : 'side-short'}">${escapeHtml(h.side)}</span></td>
        <td class="mono">${escapeHtml(h.entry_time_utc8)}<br/>${fmtPrice(h.entry_price)}</td>
        <td class="mono">${escapeHtml(h.exit_time_utc8)}<br/>${fmtPrice(h.exit_price)}</td>
        <td class="mono">${h.hours_held}h</td>
        <td>${escapeHtml(h.exit_reason)}</td>
        <td class="mono">${fmtUsd(h.fee_usd)}</td>
        <td class="mono ${u >= 0 ? 'val-pos' : 'val-neg'}">${fmtSignedUsd(u)} (${h.pnl_pct}%)</td>
      </tr>
    `;
  }).join('') : `<tr><td colspan="9" class="empty-row">尚無已平倉之模擬交易紀錄</td></tr>`;
}

async function handleResetPaper() {
  const cap = Number(document.getElementById('paper-cap-input').value || 1000);
  try {
    const res = await authorizedPost('/api/paper/reset', { initial_capital_usdt: cap }, `重置模擬倉本金為 $${cap}`);
    state.overview = res.overview;
    renderOverview(res.overview);
    showToast(`✅ 已重置模擬倉本金為 ${fmtUsd(cap)}`);
  } catch (e) { if (e.message !== 'CANCELLED') showToast(e.message, true); }
}

// ==================== 分頁三：小幣爆擊雷達 ====================
async function fetchPodCRadar(force = false) {
  try {
    const res = await fetch(`/api/radar/pod_c?force=${force ? '1' : '0'}`);
    const data = await res.json();
    if (!data.ok) return;
    const bt = data.btc_traffic || {};
    const tl = document.getElementById('radar-btc-light');
    tl.textContent = `${bt.green_light ? '🟢 綠燈允許進場' : '🔴 紅燈禁止開倉'} (BTC ${fmtPrice(bt.btc_close)} vs EMA60 ${fmtPrice(bt.btc_ema60)})`;

    const mode = data.pod_c_entry_mode || 'AUTO';
    document.getElementById('btn-mode-auto').classList.toggle('active', mode === 'AUTO');
    document.getElementById('btn-mode-manual').classList.toggle('active', mode === 'MANUAL');

    const r = data.radar || {};
    const trig = r.triggered || [];
    const watch = r.watchlist || [];
    document.getElementById('radar-trig-count').textContent = `${trig.length} 檔觸發`;
    document.getElementById('radar-watch-count').textContent = `${watch.length} 檔觀察`;

    document.getElementById('radar-triggered-tbody').innerHTML = trig.length ? trig.map((x) => `
      <tr>
        <td class="mono"><strong>${escapeHtml(x.symbol)}</strong></td>
        <td class="mono">${fmtPrice(x.last_price)} (${x.chg_4h_pct >= 0 ? '+' : ''}${x.chg_4h_pct}%)</td>
        <td class="mono">${x.vol_mult}x</td>
        <td class="mono val-pos">+${x.oi_24h_pct}%</td>
        <td class="mono">${x.global_ls_ratio} / ${x.top_ls_ratio}</td>
        <td class="mono val-pos">${x.funding_8h_pct}%</td>
        <td class="mono">${x.bingx_spread_pct}%</td>
        <td><button class="action-btn btn-accent" onclick="handleManualEnterPodC('${escapeHtml(x.symbol)}', ${x.last_price}, ${x.suggested_stop_px})">⚡ 一鍵手動進場</button></td>
      </tr>
    `).join('') : `<tr><td colspan="8" class="empty-row">目前無符合完整四維共振之小幣</td></tr>`;

    document.getElementById('radar-watchlist-tbody').innerHTML = watch.length ? watch.map((x) => `
      <tr class="clickable-row" onclick="switchTab('home'); selectHomeSymbol('${escapeHtml(x.symbol)}');">
        <td class="mono"><strong>${escapeHtml(x.symbol)}</strong></td>
        <td><span class="mini-pill pill-info">${x.score}/4 項</span></td>
        <td class="mono">${fmtPrice(x.last_price)} (${x.chg_4h_pct}%)</td>
        <td class="mono">${x.vol_mult}x</td>
        <td class="mono">${x.oi_24h_pct}%</td>
        <td class="mono">${x.global_ls_ratio} / ${x.top_ls_ratio}</td>
        <td class="mono">${x.funding_8h_pct}%</td>
        <td>${x.bingx_ok ? '🟢 合格' : '🔴 點差/未上架'}</td>
      </tr>
    `).join('') : `<tr><td colspan="8" class="empty-row">尚無接近點火名單</td></tr>`;
  } catch (_) {}
}

async function switchPodCMode(mode) {
  try {
    await authorizedPost('/api/radar/mode', { mode }, `切換 Pod C 進場模式為 ${mode}`);
    fetchPodCRadar(false);
    showToast(`✅ Pod C 已切換為 ${mode === 'AUTO' ? '機器人自動進場' : '僅通知手動進場'}`);
  } catch (e) { if (e.message !== 'CANCELLED') showToast(e.message, true); }
}

async function handleManualEnterPodC(sym, px, stopPx) {
  if (!confirm(`確認手動進場 ${sym}？\n預計進場價：$${px}\n-5% 硬止損：$${stopPx}\n系統將接管後續四層快刀風控！`)) return;
  try {
    await authorizedPost('/api/radar/manual_enter', { symbol: sym }, `手動一鍵進場 ${sym}`);
    showToast(`⚡ 已進場 ${sym} 並掛載 -5% 硬止損`);
    fetchOverview();
  } catch (e) { if (e.message !== 'CANCELLED') showToast(e.message, true); }
}

// ==================== 設定與緊急全平 ====================
async function handleKillAll() {
  if (!confirm('🚨 確定要執行【緊急全平】？這將立即清空所有部位！')) return;
  try {
    const res = await authorizedPost('/api/bot/kill_all', {}, '緊急全平 (/kill_all)');
    state.overview = res.overview;
    renderOverview(res.overview);
    showToast(`🚨 緊急全平完成（共清空 ${res.closed_count} 筆部位）`);
  } catch (e) { if (e.message !== 'CANCELLED') showToast(e.message, true); }
}

async function handleSaveBingX() {
  const payload = {
    api_key: document.getElementById('cfg-bingx-key').value.trim() || undefined,
    api_secret: document.getElementById('cfg-bingx-secret').value.trim() || undefined,
    run_mode: document.getElementById('cfg-run-mode').value,
    max_capital_usdt: Number(document.getElementById('cfg-max-cap').value || 1000),
  };
  const msg = document.getElementById('bingx-cfg-msg');
  try {
    const res = await authorizedPost('/api/settings/bingx', payload, '加密儲存 BingX API 設定');
    state.bingxSettings = res.bingx;
    document.getElementById('cfg-bingx-key').value = '';
    document.getElementById('cfg-bingx-secret').value = '';
    msg.textContent = '✅ 已使用 Fernet AES 加密儲存！';
    msg.className = 'feedback-msg msg-ok';
    msg.classList.remove('hidden');
    fetchOverview();
  } catch (e) {
    if (e.message !== 'CANCELLED') {
      msg.textContent = `❌ ${e.message}`;
      msg.className = 'feedback-msg msg-err';
      msg.classList.remove('hidden');
    }
  }
}

async function handleTestBingX() {
  const msg = document.getElementById('bingx-cfg-msg');
  try {
    const res = await authorizedPost('/api/settings/bingx/test', {}, '測試 BingX API 連線');
    msg.textContent = `✅ ${res.message}`;
    msg.className = 'feedback-msg msg-ok';
    msg.classList.remove('hidden');
    fetchOverview();
  } catch (e) {
    if (e.message !== 'CANCELLED') {
      msg.textContent = `❌ ${e.message}`;
      msg.className = 'feedback-msg msg-err';
      msg.classList.remove('hidden');
    }
  }
}

async function handleTgDetectChatId() {
  const token = document.getElementById('tg-bot-token').value.trim();
  const msg = document.getElementById('tg-feedback-msg');
  try {
    const res = await authorizedPost('/api/telegram/detect_chat_id', { bot_token: token }, '抓取 Telegram Chat ID');
    if (res.info?.chat_id) document.getElementById('tg-chat-id').value = res.info.chat_id;
    msg.textContent = res.message;
    msg.className = `feedback-msg ${res.ok ? 'msg-ok' : 'msg-err'}`;
    msg.classList.remove('hidden');
  } catch (e) { if (e.message !== 'CANCELLED') showToast(e.message, true); }
}

async function handleTgSaveConfig() {
  const token = document.getElementById('tg-bot-token').value.trim();
  const chatId = document.getElementById('tg-chat-id').value.trim();
  const msg = document.getElementById('tg-feedback-msg');
  try {
    await authorizedPost('/api/telegram/config', {
      bot_token: token || undefined, chat_id: chatId, enabled: true,
      notify_on_open: document.getElementById('tg-sw-open').checked,
      notify_on_close: document.getElementById('tg-sw-close').checked,
    }, '儲存 Telegram 設定');
    msg.textContent = '✅ Telegram 設定已儲存！';
    msg.className = 'feedback-msg msg-ok';
    msg.classList.remove('hidden');
  } catch (e) { if (e.message !== 'CANCELLED') showToast(e.message, true); }
}

async function handleTgTestAlert() {
  const msg = document.getElementById('tg-feedback-msg');
  try {
    const res = await authorizedPost('/api/telegram/test', {}, '發送 Telegram 測試訊息');
    msg.textContent = res.message;
    msg.className = `feedback-msg ${res.ok ? 'msg-ok' : 'msg-err'}`;
    msg.classList.remove('hidden');
  } catch (e) { if (e.message !== 'CANCELLED') showToast(e.message, true); }
}

document.addEventListener('DOMContentLoaded', () => {
  if ('serviceWorker' in navigator) navigator.serviceWorker.register('/sw.js').catch(() => {});
  fetchBinanceSymbols();
  fetchOverview();
  loadHomeKline(state.selectedSymbol, state.selectedInterval);
  pollLiveTicks();
  setInterval(pollLiveTicks, 3000);
  setInterval(fetchOverview, 15000);
});
