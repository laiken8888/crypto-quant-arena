/* ============================================================================
 * BingX 雙帳號微資金實盤戰情室 (v6.0)
 * 1. 「🟢 目前模擬金實操戰情」：常駐即時跳動 K 線預覽 + 進出場覆盤明細 + 全策略同頁整合
 * 2. 「🧪 自訂資金一鍵回測室」：獨立歷史沙盒，支援自訂任意資金大小與雙艙一鍵回測
 * ============================================================================ */

const PIN_SESSION_KEY = 'bingx_admin_pin';

const state = {
  workspace: 'live', // 'live' | 'backtest'
  equityScope: 'total',
  overview: null,
  security: { pin_configured: false, lock_read: false },
  telegram: null,
  lanUrl: '',

  // 常駐即時 K 線預覽狀態 (預設一進頁面就開啟 BTC-USDT 4H)
  selectedSymbol: 'BTC-USDT',
  selectedInterval: '4h',
  klinePayload: null,
  liveTicks: {},
  lastLivePx: 0,

  // 獨立自訂資金回測狀態
  btHasRunOnce: false,
  btResult: null,
  btSymbol: 'BTC-USDT',
  btInterval: '4h',
  btKlinePayload: null,

  pendingPinAction: null,
  deferredPwaPrompt: null,
};

let equityChartInst = null;
let ddChartInst = null;
let btEquityChartInst = null;
let btDdChartInst = null;

// 主實操即時 K 線實體
let tvChart = null;
let tvCandleSeries = null;
let tvEma20Series = null;
let tvEma60Series = null;
let tvStopTrailSeries = null;
let tvStopPriceLine = null;

// 獨立回測 K 線實體
let btTvChart = null;
let btCandleSeries = null;
let btEma20Series = null;
let btEma60Series = null;

// ==================== UTC+8 時間與金額格式化 ====================
function fmtUtc8Short(unixSec) {
  if (!unixSec) return '—';
  const d = new Date(unixSec * 1000);
  return new Intl.DateTimeFormat('zh-TW', {
    timeZone: 'Asia/Taipei',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(d);
}

function fmtUtc8Full(unixSec) {
  if (!unixSec) return '—';
  const d = new Date(unixSec * 1000);
  return new Intl.DateTimeFormat('zh-TW', {
    timeZone: 'Asia/Taipei',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    hour12: false,
  }).format(d) + ' (UTC+8)';
}

function fmtUsd(val, digits = 2) {
  const n = Number(val || 0);
  const sign = n < 0 ? '-' : '';
  return `${sign}$${Math.abs(n).toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

function fmtSignedUsd(val, digits = 2) {
  const n = Number(val || 0);
  const sign = n > 0 ? '+' : (n < 0 ? '-' : '');
  return `${sign}$${Math.abs(n).toLocaleString('en-US', {
    minimumFractionDigits: digits,
    maximumFractionDigits: digits,
  })}`;
}

function fmtPrice(px) {
  const n = Number(px || 0);
  if (n === 0) return '—';
  if (n >= 1000) return '$' + n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (n >= 1) return '$' + n.toFixed(4);
  return '$' + n.toFixed(6);
}

function showToast(msg, isErr = false) {
  const box = document.getElementById('toast-box');
  if (!box) return;
  box.textContent = msg;
  box.style.borderColor = isErr ? '#f43f5e' : '#38bdf8';
  box.classList.remove('hidden');
  clearTimeout(box._timer);
  box._timer = setTimeout(() => box.classList.add('hidden'), 3600);
}

function escapeHtml(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

// ==================== 工作區切換（實操 vs 獨立回測） ====================
function switchWorkspace(ws) {
  state.workspace = ws;
  document.querySelectorAll('.ws-panel').forEach((el) => {
    el.classList.toggle('active', el.id === `ws-${ws}`);
  });
  document.querySelectorAll('.ws-btn, .mnav-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.ws === ws);
  });

  if (ws === 'live') {
    if (equityChartInst && ddChartInst) {
      equityChartInst.resize();
      ddChartInst.resize();
    }
    if (tvChart) {
      const box = document.getElementById('tv-kline-container');
      if (box && box.clientWidth > 0) tvChart.applyOptions({ width: box.clientWidth });
    }
  } else if (ws === 'backtest') {
    if (btEquityChartInst && btDdChartInst) {
      btEquityChartInst.resize();
      btDdChartInst.resize();
    }
    if (btTvChart) {
      const box = document.getElementById('bt-tv-kline-container');
      if (box && box.clientWidth > 0) btTvChart.applyOptions({ width: box.clientWidth });
    }
    if (!state.btHasRunOnce) {
      runCustomBacktest();
    }
  }
}

// ==================== 管理員 PIN 存取與授權 ====================
function getSavedPin() {
  return sessionStorage.getItem(PIN_SESSION_KEY) || '';
}

function setSavedPin(pin) {
  if (pin) sessionStorage.setItem(PIN_SESSION_KEY, pin.trim());
  else sessionStorage.removeItem(PIN_SESSION_KEY);
  renderSecurityBadges();
}

function buildAuthHeaders(extra = {}) {
  const headers = { ...extra };
  const pin = getSavedPin();
  if (pin) {
    headers['Authorization'] = `Bearer ${pin}`;
    headers['X-Admin-Pin'] = pin;
  }
  return headers;
}

async function authorizedPost(url, payload = {}, actionDesc = '敏感交易或設定操作') {
  if (!state.security.pin_configured) {
    const res = await fetch(url, {
      method: 'POST',
      headers: buildAuthHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 403 && data.code === 'PIN_NOT_CONFIGURED') {
      showToast('🔒 已阻擋：伺服器未設定 DASHBOARD_ADMIN_PIN 環境變數 (HTTP 403)', true);
      document.getElementById('sec-live-risk')?.scrollIntoView({ behavior: 'smooth' });
      throw new Error(data.error || '未設定 DASHBOARD_ADMIN_PIN');
    }
  }

  if (!getSavedPin()) {
    const pin = await requestPinViaModal(actionDesc);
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
    const retryPin = await requestPinViaModal(`${actionDesc}（PIN 驗證失敗，請重新輸入）`);
    if (!retryPin) throw new Error('CANCELLED');
    const retryRes = await fetch(url, {
      method: 'POST',
      headers: buildAuthHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    });
    const retryData = await retryRes.json().catch(() => ({}));
    if (!retryRes.ok || retryData.ok === false) throw new Error(retryData.error || '操作失敗');
    return retryData;
  }

  if (res.status === 403) {
    showToast(`🔒 ${data.error || '權限不足 (HTTP 403)'}`, true);
    throw new Error(data.error || 'HTTP 403');
  }

  if (!res.ok || data.ok === false) throw new Error(data.error || '執行失敗');
  return data;
}

function requestPinViaModal(actionDesc) {
  return new Promise((resolve) => {
    state.pendingPinAction = resolve;
    const modal = document.getElementById('pin-modal');
    document.getElementById('pin-modal-desc').textContent =
      `您正在執行「${actionDesc}」，請輸入伺服器設定之 DASHBOARD_ADMIN_PIN 授權碼：`;
    const input = document.getElementById('pin-modal-input');
    input.value = '';
    document.getElementById('pin-modal-err').classList.add('hidden');
    modal.classList.remove('hidden');
    setTimeout(() => input.focus(), 60);
  });
}

async function submitPinModal() {
  const input = document.getElementById('pin-modal-input');
  const err = document.getElementById('pin-modal-err');
  const btn = document.getElementById('pin-modal-submit');
  const pin = (input.value || '').trim();
  if (!pin) {
    err.textContent = '請輸入管理員 PIN 碼';
    err.classList.remove('hidden');
    return;
  }
  btn.disabled = true;
  try {
    const res = await fetch('/api/auth/verify', {
      method: 'POST',
      headers: {
        'Content-Type': 'application/json',
        'Authorization': `Bearer ${pin}`,
        'X-Admin-Pin': pin,
      },
      body: JSON.stringify({ admin_pin: pin }),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok || !data.ok) {
      err.textContent = data.error || 'PIN 驗證失敗';
      err.classList.remove('hidden');
      return;
    }
    setSavedPin(pin);
    document.getElementById('pin-modal').classList.add('hidden');
    showToast('🔓 管理員 PIN 驗證通過');
    if (state.pendingPinAction) {
      const cb = state.pendingPinAction;
      state.pendingPinAction = null;
      cb(pin);
    }
  } finally {
    btn.disabled = false;
  }
}

function cancelPinModal() {
  document.getElementById('pin-modal').classList.add('hidden');
  if (state.pendingPinAction) {
    const cb = state.pendingPinAction;
    state.pendingPinAction = null;
    cb(null);
  }
}

async function verifyPinFromSettings() {
  const input = document.getElementById('settings-pin-input');
  const msgBox = document.getElementById('settings-pin-msg');
  const pin = (input.value || '').trim();
  msgBox.classList.remove('hidden', 'msg-ok', 'msg-err');
  if (!pin) {
    msgBox.textContent = '請先輸入 PIN 碼';
    msgBox.classList.add('msg-err');
    return;
  }
  const res = await fetch('/api/auth/verify', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', 'Authorization': `Bearer ${pin}`, 'X-Admin-Pin': pin },
    body: JSON.stringify({ admin_pin: pin }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    setSavedPin(pin);
    input.value = '';
    msgBox.textContent = '✅ 管理員 PIN 驗證成功，已解鎖實操控制權限。';
    msgBox.classList.add('msg-ok');
    fetchOverview();
  } else {
    msgBox.textContent = `❌ ${data.error || '驗證失敗'}`;
    msgBox.classList.add('msg-err');
  }
}

function clearSavedPin() {
  setSavedPin('');
  const msgBox = document.getElementById('settings-pin-msg');
  msgBox.classList.remove('hidden', 'msg-ok', 'msg-err');
  msgBox.textContent = '🔒 已清除瀏覽器暫存之管理員授權。';
  msgBox.classList.add('msg-ok');
}

function openSettingsModal() {
  updateQrGuide();
  renderSecurityBadges();
  document.getElementById('settings-modal').classList.remove('hidden');
}

function closeModal(id) {
  document.getElementById(id).classList.add('hidden');
}

function onBackdropClick(ev, id) {
  if (ev.target && ev.target.id === id) {
    if (id === 'pin-modal') cancelPinModal();
    else closeModal(id);
  }
}

// ==================== 實操總覽拉取與單頁全策略渲染 ====================
async function fetchOverview() {
  try {
    const res = await fetch('/api/overview', { headers: buildAuthHeaders() });
    if (res.status === 401 || res.status === 403) {
      const errData = await res.json().catch(() => ({}));
      state.security.pin_configured = errData.code !== 'PIN_NOT_CONFIGURED';
      state.security.lock_read = true;
      if (state.security.pin_configured && !getSavedPin()) {
        const unlocked = await requestPinViaModal('檢視戰情室（伺服器已啟用讀取鎖）');
        if (unlocked) return fetchOverview();
      }
      return;
    }

    const payload = await res.json();
    if (!payload.ok) return;

    const loader = document.getElementById('loading-overlay');
    if (payload.warming_up && (!payload.overview || !payload.overview.equity_curves || !payload.overview.equity_curves.total)) {
      loader.classList.remove('hidden');
    } else {
      loader.classList.add('hidden');
    }

    state.security = payload.security || { pin_configured: false, lock_read: false };
    state.telegram = payload.telegram || {};
    state.lanUrl = payload.lan_url || window.location.origin;
    state.overview = payload.overview;

    renderAllLive(payload.overview);
  } catch (err) {
    const pill = document.getElementById('bingx-conn-pill');
    pill.className = 'status-pill conn-err';
    document.getElementById('bingx-conn-text').textContent = '連線重試中';
  }
}

function renderAllLive(ov) {
  if (!ov) return;
  renderTopbar(ov.system);
  renderSecurityBadges();
  renderLiveKpis(ov);
  renderCoinQuickbar(ov);
  renderStrategyPanels(ov.strategy_view);
  renderOpenPositionsTable(ov.open_positions || []);
  renderEquityAndDrawdownChart(ov.equity_curves || {});
  renderRiskAndAudit(ov.system, ov.audit_view);
  renderTelegramStatus(state.telegram);
}

function renderTopbar(sys) {
  if (!sys) return;
  document.getElementById('server-clock-sub').textContent =
    `雙獨立帳號 500U + 500U = 1,000U · ${sys.server_time_utc8} (UTC+8)`;

  const connPill = document.getElementById('bingx-conn-pill');
  const connText = document.getElementById('bingx-conn-text');
  if (sys.bingx_connected) {
    connPill.className = 'status-pill conn-ok';
    connText.textContent = `BingX 已連線 (${sys.position_mode_a || 'ONE_WAY'})`;
  } else {
    connPill.className = 'status-pill conn-err';
    connText.textContent = 'BingX 同步中';
  }

  const modeBadge = document.getElementById('run-mode-badge');
  modeBadge.textContent = sys.run_mode;
  modeBadge.className = 'mode-badge ' + (
    sys.run_mode === 'LIVE' ? 'mode-live' : (sys.run_mode === 'VST_DEMO' ? 'mode-vst' : 'mode-dry')
  );
}

function renderSecurityBadges() {
  const auditBadge = document.getElementById('audit-pin-status');
  const warnBanner = document.getElementById('pin-unconfigured-banner');
  const modalBadge = document.getElementById('modal-pin-badge');
  const hasSaved = Boolean(getSavedPin());

  if (!state.security.pin_configured) {
    auditBadge.className = 'health-pill health-danger';
    auditBadge.textContent = '🔒 未設定 PIN（預設硬阻擋寫入）';
    warnBanner.classList.remove('hidden');
    if (modalBadge) {
      modalBadge.className = 'mini-pill pill-danger';
      modalBadge.textContent = '伺服器未設定 PIN (預設拒絕寫入)';
    }
  } else if (hasSaved) {
    auditBadge.className = 'health-pill health-normal';
    auditBadge.textContent = '🔓 管理員 PIN 已授權';
    warnBanner.classList.add('hidden');
    if (modalBadge) {
      modalBadge.className = 'mini-pill pill-ok';
      modalBadge.textContent = '已授權解鎖';
    }
  } else {
    auditBadge.className = 'health-pill health-warn';
    auditBadge.textContent = '🔐 受管理員 PIN 保護中';
    warnBanner.classList.add('hidden');
    if (modalBadge) {
      modalBadge.className = 'mini-pill pill-warn';
      modalBadge.textContent = '操作時需驗證 PIN';
    }
  }
}

function formatHealthStatus(statusCode, ddPct) {
  if (statusCode === 'PROBATION_20PCT' || ddPct >= 20) {
    return { cls: 'health-pill health-danger', text: '🔴 20% 留校察看 (砍半)' };
  }
  if (statusCode === 'ALERT_12PCT' || ddPct >= 12) {
    return { cls: 'health-pill health-warn', text: '🟡 12% 回撤警戒' };
  }
  return { cls: 'health-pill health-normal', text: '🟢 正常 (<12%)' };
}

function renderLiveKpis(ov) {
  const k = ov.kpis;
  const sys = ov.system;

  const runPill = document.getElementById('kpi-run-state');
  runPill.className = sys.is_running ? 'mini-pill pill-ok' : 'mini-pill pill-warn';
  runPill.textContent = sys.is_running ? '🟢 巡檢運行中' : '⏸ 已暫停開新倉';

  document.getElementById('kpi-total-equity').textContent = `${fmtUsd(k.combined.total_equity_usdt)} USDT`;
  const cr = Number(k.combined.cum_return_pct || 0);
  const cumEl = document.getElementById('kpi-cum-ret');
  cumEl.textContent = `${cr >= 0 ? '+' : ''}${cr.toFixed(2)}%`;
  cumEl.className = `mono ${cr >= 0 ? 'val-pos' : 'val-neg'}`;

  const dp = Number(k.combined.daily_pnl_usd || 0);
  const dpp = Number(k.combined.daily_pnl_pct || 0);
  const dpEl = document.getElementById('kpi-daily-pnl');
  dpEl.textContent = `${fmtSignedUsd(dp)} (${dpp >= 0 ? '+' : ''}${dpp.toFixed(2)}%)`;
  dpEl.className = `mono ${dp >= 0 ? 'val-pos' : 'val-neg'}`;
  document.getElementById('kpi-total-dd').textContent = `-${Number(k.combined.current_drawdown_pct || 0).toFixed(2)}%`;

  const ha = formatHealthStatus(k.pod_a.health_status, k.pod_a.drawdown_pct);
  const haEl = document.getElementById('kpi-poda-health');
  haEl.className = ha.cls;
  haEl.textContent = ha.text;
  document.getElementById('kpi-poda-equity').textContent = fmtUsd(k.pod_a.actual_equity_usdt);
  document.getElementById('kpi-poda-budget').textContent = fmtUsd(k.pod_a.effective_budget_usdt);
  document.getElementById('kpi-poda-avail').textContent = fmtUsd(k.pod_a.avail_margin_usdt);
  document.getElementById('kpi-poda-dd').textContent = `-${Number(k.pod_a.drawdown_pct || 0).toFixed(2)}%`;

  const hb = formatHealthStatus(k.pod_b2.health_status, k.pod_b2.drawdown_pct);
  const hbEl = document.getElementById('kpi-podb-health');
  hbEl.className = hb.cls;
  hbEl.textContent = hb.text;
  document.getElementById('kpi-podb-equity').textContent = fmtUsd(k.pod_b2.actual_equity_usdt);
  document.getElementById('kpi-podb-ratios').textContent =
    `${k.pod_b2.spot_ratio_pct}% / ${k.pod_b2.swap_ratio_pct}% / ${k.pod_b2.cash_ratio_pct}%`;
  document.getElementById('kpi-podb-dd').textContent = `-${Number(k.pod_b2.drawdown_pct || 0).toFixed(2)}%`;
  document.getElementById('bar-podb-spot').style.width = `${Math.min(100, k.pod_b2.spot_ratio_pct)}%`;
  document.getElementById('bar-podb-swap').style.width = `${Math.min(100 - k.pod_b2.spot_ratio_pct, k.pod_b2.swap_ratio_pct)}%`;

  document.getElementById('kpi-meta-weights').textContent =
    `A ${k.meta_allocator.weight_pod_a_pct}% : B2 ${k.meta_allocator.weight_pod_b2_pct}%`;
  document.getElementById('kpi-meta-countdown').textContent =
    `${k.meta_allocator.countdown_days}天 ${k.meta_allocator.countdown_hours}小時`;
  document.getElementById('kpi-meta-cash').textContent = `${k.meta_allocator.cash_reserve_pct}%`;
}

// ==================== 常駐即時 K 線預覽 + 秒級跳價串流 + 覆盤表 ====================
function renderCoinQuickbar(ov) {
  const bar = document.getElementById('live-coin-quickbar');
  if (!bar) return;

  const baseCoins = ['BTC-USDT', 'ETH-USDT', 'SOL-USDT', 'BNB-USDT'];
  const extraSet = new Set();
  const pa = (ov.strategy_view && ov.strategy_view.pod_a) || {};
  (pa.long_legs || []).forEach((x) => { if (!baseCoins.includes(x.symbol)) extraSet.add(x.symbol); });
  (pa.short_legs || []).forEach((x) => { if (!baseCoins.includes(x.symbol)) extraSet.add(x.symbol); });

  const allCoins = [...baseCoins, ...Array.from(extraSet)];
  bar.innerHTML = allCoins.map((sym) => {
    const active = state.selectedSymbol === sym ? 'active' : '';
    const tk = state.liveTicks[sym];
    const chg = tk ? Number(tk.change_24h_pct || 0) : null;
    const chgSpan = chg !== null
      ? `<span class="${chg >= 0 ? 'val-pos' : 'val-neg'}">${chg >= 0 ? '+' : ''}${chg.toFixed(1)}%</span>`
      : '';
    const tag = baseCoins.includes(sym) ? '主流' : '動能籃';
    return `
      <button class="qcoin-btn ${active}" onclick="selectCoinForKline('${escapeHtml(sym)}', '${state.selectedInterval}', false)">
        <span>${escapeHtml(sym.replace('-USDT', ''))}</span>
        ${chgSpan}
        <small class="muted-note">${tag}</small>
      </button>
    `;
  }).join('');
}

async function pollLiveTicks() {
  if (state.workspace !== 'live') return;
  try {
    const res = await fetch('/api/live_ticks', { headers: buildAuthHeaders() });
    const data = await res.json();
    if (!data.ok || !data.ticks) return;

    state.liveTicks = data.ticks;
    document.getElementById('live-tick-status').textContent =
      `BingX 即時跳價中 · ${fmtUtc8Short(data.ts)}`;

    if (state.overview) {
      renderCoinQuickbar(state.overview);
    }

    // 即時更新當前預覽幣種的最新成交價、閃爍燈號與最後一根 K 棒！
    const curSym = state.selectedSymbol;
    const tk = data.ticks[curSym];
    if (tk && tk.last_price > 0) {
      const pxEl = document.getElementById('kline-live-px');
      const newPx = Number(tk.last_price);
      pxEl.textContent = fmtPrice(newPx);

      if (state.lastLivePx > 0 && newPx !== state.lastLivePx) {
        pxEl.classList.remove('tick-up', 'tick-down');
        void pxEl.offsetWidth;
        pxEl.classList.add(newPx > state.lastLivePx ? 'tick-up' : 'tick-down');
        setTimeout(() => pxEl.classList.remove('tick-up', 'tick-down'), 650);
      }
      state.lastLivePx = newPx;

      const chgEl = document.getElementById('kline-chg-24h');
      const chg = Number(tk.change_24h_pct || 0);
      chgEl.textContent = `24H ${chg >= 0 ? '+' : ''}${chg.toFixed(2)}%`;
      chgEl.className = `mini-pill mono ${chg >= 0 ? 'pill-ok' : 'pill-danger'}`;

      if (tvCandleSeries && state.klinePayload && state.klinePayload.candles && state.klinePayload.candles.length) {
        const arr = state.klinePayload.candles;
        const lastBar = arr[arr.length - 1];
        const updatedBar = {
          time: lastBar.time,
          open: lastBar.open,
          high: Math.max(lastBar.high, newPx),
          low: Math.min(lastBar.low, newPx),
          close: newPx,
        };
        arr[arr.length - 1] = updatedBar;
        tvCandleSeries.update(updatedBar);
      }
    }
  } catch (_) {}
}

function ensureTvChart() {
  const container = document.getElementById('tv-kline-container');
  if (tvChart || !container) return;

  tvChart = LightweightCharts.createChart(container, {
    width: container.clientWidth || 860,
    height: container.clientHeight || 430,
    layout: {
      background: { type: 'solid', color: '#080d1a' },
      textColor: '#94a3b8',
    },
    localization: {
      locale: 'zh-TW',
      timeFormatter: (ts) => fmtUtc8Full(ts),
    },
    grid: {
      vertLines: { color: 'rgba(148, 163, 184, 0.07)' },
      horzLines: { color: 'rgba(148, 163, 184, 0.07)' },
    },
    rightPriceScale: { borderColor: 'rgba(148, 163, 184, 0.18)' },
    timeScale: {
      borderColor: 'rgba(148, 163, 184, 0.18)',
      timeVisible: true,
      secondsVisible: false,
      tickMarkFormatter: (ts) => fmtUtc8Short(ts),
    },
  });

  tvCandleSeries = tvChart.addCandlestickSeries({
    upColor: '#10b981',
    downColor: '#f43f5e',
    borderVisible: false,
    wickUpColor: '#10b981',
    wickDownColor: '#f43f5e',
  });

  tvEma20Series = tvChart.addLineSeries({
    color: '#f59e0b',
    lineWidth: 2,
    priceLineVisible: false,
    lastValueVisible: false,
  });

  tvEma60Series = tvChart.addLineSeries({
    color: '#38bdf8',
    lineWidth: 2,
    priceLineVisible: false,
    lastValueVisible: false,
  });

  tvStopTrailSeries = tvChart.addLineSeries({
    color: 'rgba(244, 63, 94, 0.78)',
    lineWidth: 1,
    lineStyle: LightweightCharts.LineStyle.Dotted,
    priceLineVisible: false,
    lastValueVisible: false,
  });

  window.addEventListener('resize', () => {
    if (tvChart && container.clientWidth > 0) {
      tvChart.applyOptions({ width: container.clientWidth });
    }
    const btBox = document.getElementById('bt-tv-kline-container');
    if (btTvChart && btBox && btBox.clientWidth > 0) {
      btTvChart.applyOptions({ width: btBox.clientWidth });
    }
  });
}

async function selectCoinForKline(symbol, interval, shouldScroll = true) {
  state.selectedSymbol = symbol;
  state.selectedInterval = interval === '1d' ? '1d' : '4h';
  state.lastLivePx = 0;

  document.querySelectorAll('#kline-tf-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.tf === state.selectedInterval);
  });

  if (state.overview) {
    renderCoinQuickbar(state.overview);
    renderStrategyPanels(state.overview.strategy_view);
  }

  if (shouldScroll) {
    document.getElementById('sec-live-kline')?.scrollIntoView({ behavior: 'smooth', block: 'start' });
  }
  await loadKlineData(state.selectedSymbol, state.selectedInterval);
}

async function switchKlineInterval(tf) {
  if (tf !== '4h' && tf !== '1d') return;
  state.selectedInterval = tf;
  document.querySelectorAll('#kline-tf-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.tf === tf);
  });
  await loadKlineData(state.selectedSymbol, tf);
}

async function loadKlineData(symbol, interval) {
  document.getElementById('kline-sym-title').textContent = symbol;
  document.getElementById('pm-sym-label').textContent = `${symbol} (${interval.toUpperCase()})`;
  try {
    const res = await fetch(`/api/klines?symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}&limit=360`, {
      headers: buildAuthHeaders(),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      showToast(data.error || '載入 K 線失敗', true);
      return;
    }
    state.klinePayload = data;
    renderKlinePayload(data);
  } catch (_) {
    showToast('載入 BingX K 線連線異常', true);
  }
}

function renderKlinePayload(data) {
  ensureTvChart();
  const candles = data.candles || [];
  tvCandleSeries.setData(candles);

  if (candles.length) {
    const lastClose = candles[candles.length - 1].close;
    document.getElementById('kline-live-px').textContent = fmtPrice(lastClose);
    state.lastLivePx = lastClose;
  }

  const ov = data.overlay || {};
  document.getElementById('kline-strat-tag').textContent = ov.strategy_label || `${data.interval.toUpperCase()} 策略透視`;

  if (ov.donchian_high && ov.donchian_low) {
    document.getElementById('kline-channel-info').textContent =
      `120期突破上軌 ${fmtPrice(ov.donchian_high)} / 下軌 ${fmtPrice(ov.donchian_low)}`;
  } else {
    document.getElementById('kline-channel-info').textContent = '1D EMA20/60 結構與 15% 偏離緩衝';
  }

  if (tvStopPriceLine) {
    tvCandleSeries.removePriceLine(tvStopPriceLine);
    tvStopPriceLine = null;
  }
  const stopPx = Number(ov.chandelier_stop || 0);
  if (stopPx > 0) {
    document.getElementById('kline-stop-val').textContent = fmtPrice(stopPx);
    tvStopPriceLine = tvCandleSeries.createPriceLine({
      price: stopPx,
      color: '#f43f5e',
      lineWidth: 2,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title: '當前 4.5x ATR 止損價',
    });
  } else {
    document.getElementById('kline-stop-val').textContent = '目前空手或 1D 現貨模式';
  }

  applyKlineVisibility();
  renderLivePostmortemTable(ov);
  tvChart.timeScale().fitContent();
}

function applyKlineVisibility() {
  if (!state.klinePayload || !tvCandleSeries) return;
  const showEma = document.getElementById('toggle-ema').checked;
  const showTrail = document.getElementById('toggle-stop-trail').checked;
  const showMarkers = document.getElementById('toggle-markers').checked;

  const ind = state.klinePayload.indicators || {};
  const ov = state.klinePayload.overlay || {};
  const candles = state.klinePayload.candles || [];

  tvEma20Series.setData(showEma ? (ind.ema20 || []) : []);
  tvEma60Series.setData(showEma ? (ind.ema60 || []) : []);
  tvStopTrailSeries.setData(
    showTrail && ov.stop_series ? ov.stop_series.map((s) => ({ time: s.time, value: s.value })) : []
  );

  if (!showMarkers || !candles.length) {
    tvCandleSeries.setMarkers([]);
    document.getElementById('kline-trades-summary').textContent = '進出場箭頭已隱藏';
    return;
  }

  const markers = [];
  const candleTimes = candles.map((c) => c.time);
  const snapTime = (ts) => {
    let best = candleTimes[0];
    for (let i = 0; i < candleTimes.length; i++) {
      if (candleTimes[i] <= ts) best = candleTimes[i];
      else break;
    }
    return best;
  };

  (ov.trades || []).forEach((t) => {
    const isLong = t.side === 'LONG';
    if (t.entry_time) {
      markers.push({
        time: snapTime(t.entry_time),
        position: isLong ? 'belowBar' : 'aboveBar',
        color: isLong ? '#10b981' : '#f43f5e',
        shape: isLong ? 'arrowUp' : 'arrowDown',
        text: `${isLong ? '進多' : '進空'} @ ${fmtPrice(t.entry_price)}`,
      });
    }
    if (t.exit_time) {
      const p = Number(t.pnl_pct || 0);
      markers.push({
        time: snapTime(t.exit_time),
        position: isLong ? 'aboveBar' : 'belowBar',
        color: p >= 0 ? '#38bdf8' : '#f59e0b',
        shape: 'circle',
        text: `出場 (${p >= 0 ? '+' : ''}${p.toFixed(1)}%)`,
      });
    }
  });

  // 若當前正在持倉中，也標出當前持倉進場點
  if (ov.current_side && ov.current_side !== 'FLAT' && ov.current_entry_price > 0) {
    const isL = ov.current_side === 'LONG';
    markers.push({
      time: candleTimes[candleTimes.length - 1],
      position: isL ? 'belowBar' : 'aboveBar',
      color: '#facc15',
      shape: 'square',
      text: `持有${isL ? '多單' : '空單'} (均價 ${fmtPrice(ov.current_entry_price)})`,
    });
  }

  (ov.live_fills || []).forEach((f) => {
    const isBuy = f.side === 'BUY' || f.side === 'LONG';
    markers.push({
      time: snapTime(f.time),
      position: isBuy ? 'belowBar' : 'aboveBar',
      color: '#a78bfa',
      shape: isBuy ? 'arrowUp' : 'arrowDown',
      text: `實操${isBuy ? '買' : '賣'} $${Number(f.notional_usd).toFixed(0)}`,
    });
  });

  markers.sort((a, b) => a.time - b.time);
  tvCandleSeries.setMarkers(markers);
  document.getElementById('kline-trades-summary').textContent =
    `策略覆盤：${(ov.trades || []).length} 趟 · 實操帳本成交：${(ov.live_fills || []).length} 筆`;
}

function renderLivePostmortemTable(ov) {
  const tbody = document.getElementById('live-postmortem-tbody');
  const badge = document.getElementById('pm-winrate-badge');
  const trades = [...(ov.trades || [])].reverse();
  const fills = ov.live_fills || [];

  const wins = trades.filter((t) => Number(t.pnl_pct || 0) > 0).length;
  const wr = trades.length ? ((wins / trades.length) * 100).toFixed(1) : '0.0';
  badge.textContent = `策略覆盤 ${trades.length} 趟 (勝率 ${wr}%) · 實操成交 ${fills.length} 筆`;

  const rowsHtml = [];

  fills.slice(0, 8).forEach((f) => {
    const isBuy = f.side === 'BUY' || f.side === 'LONG';
    rowsHtml.push(`
      <tr class="clickable-row" onclick="focusKlineRange(${f.time}, ${f.time})">
        <td><span class="src-badge pod-b2-swap">實操帳本成交</span></td>
        <td><span class="side-tag ${isBuy ? 'side-long' : 'side-short'}">${escapeHtml(f.side)}</span></td>
        <td class="mono">${fmtUtc8Short(f.time)}</td>
        <td class="mono">${fmtPrice(f.price)}</td>
        <td class="mono">—</td>
        <td class="mono">$${Number(f.notional_usd).toFixed(2)}</td>
        <td class="mono muted-note">實操調倉</td>
        <td>${escapeHtml(f.note || f.account_id)}</td>
      </tr>
    `);
  });

  trades.forEach((t) => {
    const isLong = t.side === 'LONG';
    const p = Number(t.pnl_pct || 0);
    rowsHtml.push(`
      <tr class="clickable-row" onclick="focusKlineRange(${t.entry_time}, ${t.exit_time})">
        <td><span class="src-badge pod-a-swap">策略訊號覆盤</span></td>
        <td><span class="side-tag ${isLong ? 'side-long' : 'side-short'}">${escapeHtml(t.side)}</span></td>
        <td class="mono">${fmtUtc8Short(t.entry_time)}</td>
        <td class="mono">${fmtPrice(t.entry_price)}</td>
        <td class="mono">${fmtUtc8Short(t.exit_time)}</td>
        <td class="mono">${fmtPrice(t.exit_price)}</td>
        <td class="mono ${p >= 0 ? 'val-pos' : 'val-neg'}"><strong>${p >= 0 ? '+' : ''}${p.toFixed(2)}%</strong></td>
        <td>${escapeHtml(t.entry_reason || '')} &rarr; ${escapeHtml(t.exit_reason || '')}</td>
      </tr>
    `);
  });

  if (!rowsHtml.length) {
    tbody.innerHTML = `<tr><td colspan="8" class="empty-row">此幣種近期於該週期尚無完整進出場訊號，可切換 4H / 1D 或其他幣種檢視</td></tr>`;
  } else {
    tbody.innerHTML = rowsHtml.join('');
  }
}

function focusKlineRange(entryTs, exitTs) {
  if (!tvChart || !entryTs) return;
  const step = state.selectedInterval === '1d' ? 86400 : 14400;
  const from = entryTs - step * 12;
  const to = (exitTs || entryTs) + step * 12;
  try {
    tvChart.timeScale().setVisibleRange({ from, to });
    document.getElementById('tv-kline-container')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
  } catch (_) {}
}

// ==================== 同頁雙艙全策略面板渲染 ====================
function renderStrategyPanels(sv) {
  if (!sv) return;
  const pa = sv.pod_a || {};
  const pb = sv.pod_b2 || {};

  const betaBadge = document.getElementById('poda-beta-badge');
  const betaRatio = Number(pa.net_beta_ratio || 0);
  if (pa.is_beta_safe) {
    betaBadge.className = 'health-pill health-normal';
    betaBadge.textContent = `🟢 Net Beta ${(betaRatio * 100).toFixed(1)}% (<15% 安全線)`;
  } else {
    betaBadge.className = 'health-pill health-warn';
    betaBadge.textContent = `🟡 Net Beta ${(betaRatio * 100).toFixed(1)}% (偏離警示)`;
  }
  document.getElementById('poda-next-rebal').textContent = `下次 72H 調倉：${pa.next_72h_hours ?? 72}h`;
  document.getElementById('poda-netting-note').textContent = `內部倉位互抵省額：${fmtUsd(pa.netting_saved_usdt || 0)}`;

  const renderMomList = (arr, isLong) => {
    if (!arr || !arr.length) return `<div class="muted-note">無符合條件標的</div>`;
    return arr.map((item) => {
      const selCls = state.selectedSymbol === item.symbol ? 'selected-coin' : '';
      return `
        <div class="coin-select-row ${selCls}" onclick="selectCoinForKline('${escapeHtml(item.symbol)}', '4h', true)">
          <div>
            <strong class="mono">#${item.rank} ${escapeHtml(item.symbol)}</strong>
            <span class="muted-note">· β ${Number(item.beta).toFixed(2)}</span>
          </div>
          <div class="mono">
            <span class="${isLong ? 'val-pos' : 'val-neg'}">${Number(item.score).toFixed(2)}</span>
            <span class="muted-note">· ${fmtUsd(item.notional_usd)}</span>
          </div>
        </div>
      `;
    }).join('');
  };

  document.getElementById('poda-long-list').innerHTML = renderMomList(pa.long_legs, true);
  document.getElementById('poda-short-list').innerHTML = renderMomList(pa.short_legs, false);

  document.getElementById('poda-majors-grid').innerHTML = (pa.majors_4h || []).map((m) => {
    const selCls = state.selectedSymbol === m.symbol && state.selectedInterval === '4h' ? 'selected-coin' : '';
    const stateCls = m.side === 1 ? 'pill-ok' : (m.side === -1 ? 'pill-danger' : 'pill-info');
    return `
      <div class="major-card ${selCls}" onclick="selectCoinForKline('${escapeHtml(m.symbol)}', '4h', true)">
        <div class="mc-top">
          <span class="mc-sym mono">${escapeHtml(m.symbol)}</span>
          <span class="mini-pill ${stateCls}">${escapeHtml(m.state_label)}</span>
        </div>
        <div class="mc-meta">
          <span>最新價</span>
          <strong class="mono">${fmtPrice(m.last_price)}</strong>
        </div>
        <div class="mc-meta">
          <span>4.5x ATR 吊燈止損</span>
          <strong class="mono val-warn">${m.chandelier_stop > 0 ? fmtPrice(m.chandelier_stop) : '待突破掛載'}</strong>
        </div>
      </div>
    `;
  }).join('');

  const bufBadge = document.getElementById('podb-buffer-badge');
  if (pb.portfolio_buffer_locked) {
    bufBadge.className = 'mini-pill pill-ok';
    bufBadge.textContent = `🔒 15% 緩衝帶鎖倉中 (偏離 ${pb.total_deviation_pct}%)`;
  } else {
    bufBadge.className = 'mini-pill pill-info';
    bufBadge.textContent = `⚡ 15% 偏離緩衝帶監控中 (偏離 ${pb.total_deviation_pct}%)`;
  }

  document.getElementById('podb-cards-grid').innerHTML = (pb.cards || []).map((c) => {
    const selCls = state.selectedSymbol === c.symbol && state.selectedInterval === '1d' ? 'selected-coin' : '';
    const sc = Number(c.trend_score || 0);
    const scTxt = sc > 0 ? `+${sc.toFixed(1)}` : sc.toFixed(1);
    const scCls = sc > 0 ? 'pill-ok' : (sc < 0 ? 'pill-danger' : 'pill-info');
    const lockTxt = c.locked_by_15pct_buffer
      ? `🔒 鎖倉中 (偏離 ${c.deviation_pct}% < 15%)`
      : `✅ 已對齊目標 (偏離 ${c.deviation_pct}%)`;
    const fundTxt = c.funding_ceiling_hit
      ? `<span class="val-neg">⚠️ ${c.funding_3d_ann_pct}% (觸及25%上限)</span>`
      : `<span class="val-pos">${c.funding_3d_ann_pct}% (&lt;25% 安全)</span>`;

    return `
      <div class="b2-coin-card ${selCls}" onclick="selectCoinForKline('${escapeHtml(c.symbol)}', '1d', true)">
        <div class="mc-top">
          <span class="mc-sym mono">${escapeHtml(c.base_asset)} / USDT</span>
          <span class="score-pill ${scCls}">1D 趨勢分數 ${scTxt}</span>
        </div>
        <div class="mc-meta"><span>當前載體</span><strong>${escapeHtml(c.carrier)}</strong></div>
        <div class="mc-meta"><span>配置金額 (現貨 / 合約)</span><strong class="mono">${fmtUsd(c.spot_usd)} / ${fmtUsd(c.swap_usd)}</strong></div>
        <div class="mc-meta"><span>15% 偏離緩衝帶</span><span>${lockTxt}</span></div>
        <div class="mc-meta"><span>3 日年化資金費率</span><strong class="mono">${fundTxt}</strong></div>
      </div>
    `;
  }).join('');
}

// ==================== 實操持倉表、實操淨值圖、風控日誌 ====================
function renderOpenPositionsTable(positions) {
  document.getElementById('open-pos-count').textContent = `${positions.length} 筆持倉`;
  const tbody = document.getElementById('positions-tbody');
  if (!positions.length) {
    tbody.innerHTML = `<tr><td colspan="9" class="empty-row">目前雙帳號無持倉部位（空倉待命或已全平）</td></tr>`;
    return;
  }

  tbody.innerHTML = positions.map((p) => {
    const sideCls = p.side === 'LONG' ? 'side-long' : (p.side === 'SHORT' ? 'side-short' : 'side-spot');
    const upnl = Number(p.unrealized_pnl_usd || 0);
    const upnlPct = Number(p.unrealized_pnl_pct || 0);
    const pnlCls = upnl >= 0 ? 'val-pos' : 'val-neg';
    const stopTxt = p.stop_price
      ? `<span class="mono val-warn">${fmtPrice(p.stop_price)}</span> <small class="muted-note">(${escapeHtml(p.stop_note)})</small>`
      : `<span class="muted-note">${escapeHtml(p.stop_note)}</span>`;

    return `
      <tr class="clickable-row" onclick="selectCoinForKline('${escapeHtml(p.symbol)}', '${escapeHtml(p.default_tf)}', true)">
        <td><span class="src-badge ${escapeHtml(p.source_cls)}">${escapeHtml(p.source_tag)}</span></td>
        <td class="mono"><strong>${escapeHtml(p.symbol)}</strong></td>
        <td><span class="side-tag ${sideCls}">${escapeHtml(p.side)}</span></td>
        <td class="mono">${fmtUsd(p.notional_usd)}</td>
        <td class="mono">${fmtPrice(p.entry_price)}</td>
        <td class="mono">${fmtPrice(p.mark_price)}</td>
        <td>${stopTxt}</td>
        <td class="mono ${pnlCls}">${fmtSignedUsd(upnl)} (${upnlPct >= 0 ? '+' : ''}${upnlPct.toFixed(2)}%)</td>
        <td onclick="event.stopPropagation()">
          <button class="btn-mini-close" onclick="handleProtectedClosePosition('${escapeHtml(p.symbol)}', '${escapeHtml(p.account_id)}', '${escapeHtml(p.market_type)}')">平倉</button>
        </td>
      </tr>
    `;
  }).join('');
}

function switchEquityScope(scope) {
  state.equityScope = scope;
  document.querySelectorAll('#curve-scope-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.scope === scope);
  });
  if (state.overview) renderEquityAndDrawdownChart(state.overview.equity_curves || {});
}

function renderEquityAndDrawdownChart(curvesMap) {
  const series = curvesMap[state.equityScope] || [];
  const baseCap = state.equityScope === 'total' ? 1000 : 500;
  const scopeTitle = state.equityScope === 'total'
    ? '實操總合併 (基準 1,000.00 USDT)'
    : (state.equityScope === 'pod_a' ? '帳號一 Pod A (基準 500.00 USDT)' : '帳號二 Pod B2-Spot (基準 500.00 USDT)');
  document.getElementById('equity-chart-subtitle').textContent = `${scopeTitle} · 與獨立回測室完全分開`;

  const labels = series.map((pt) => fmtUtc8Short(pt.time));
  const eqVals = series.map((pt) => pt.equity);
  const baseVals = series.map(() => baseCap);
  const ddVals = series.map((pt) => pt.drawdown_pct);

  const eqCtx = document.getElementById('equityChart').getContext('2d');
  const ddCtx = document.getElementById('drawdownChart').getContext('2d');

  if (!equityChartInst) {
    equityChartInst = new Chart(eqCtx, {
      type: 'line',
      data: {
        labels,
        datasets: [
          {
            label: '實操淨值 (USDT)',
            data: eqVals,
            borderColor: '#10b981',
            backgroundColor: 'rgba(16, 185, 129, 0.12)',
            borderWidth: 2.2,
            pointRadius: 0,
            fill: true,
            tension: 0.2,
          },
          {
            label: '初始基準線',
            data: baseVals,
            borderColor: 'rgba(148, 163, 184, 0.45)',
            borderDash: [5, 5],
            borderWidth: 1.2,
            pointRadius: 0,
            fill: false,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { labels: { color: '#94a3b8', boxWidth: 14, font: { size: 11 } } } },
        scales: {
          x: { display: false },
          y: { grid: { color: 'rgba(148, 163, 184, 0.08)' }, ticks: { color: '#94a3b8', callback: (v) => `$${v}` } },
        },
      },
    });
  } else {
    equityChartInst.data.labels = labels;
    equityChartInst.data.datasets[0].data = eqVals;
    equityChartInst.data.datasets[1].data = baseVals;
    equityChartInst.update('none');
  }

  if (!ddChartInst) {
    ddChartInst = new Chart(ddCtx, {
      type: 'line',
      data: {
        labels,
        datasets: [{
          label: '水下回撤 (%)',
          data: ddVals,
          borderColor: '#f43f5e',
          backgroundColor: 'rgba(244, 63, 94, 0.18)',
          borderWidth: 1.6,
          pointRadius: 0,
          fill: true,
          tension: 0.2,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { display: false } },
        scales: {
          x: { grid: { display: false }, ticks: { color: '#64748b', maxTicksLimit: 7, font: { size: 10 } } },
          y: { max: 0, suggestedMin: -5, grid: { color: 'rgba(148, 163, 184, 0.08)' }, ticks: { color: '#f43f5e', maxTicksLimit: 4, callback: (v) => `${v}%` } },
        },
      },
    });
  } else {
    ddChartInst.data.labels = labels;
    ddChartInst.data.datasets[0].data = ddVals;
    ddChartInst.update('none');
  }
}

function renderRiskAndAudit(sys, audit) {
  if (!audit) return;
  document.getElementById('btn-pause-resume').textContent =
    (sys && sys.is_running) ? '⏸ 暫停開新倉' : '▶️ 恢復自動開倉';

  const skips = audit.skipped_orders || [];
  document.getElementById('skip-count-badge').textContent = `${skips.length} 筆`;
  const skipTbody = document.getElementById('skipped-tbody');
  skipTbody.innerHTML = skips.length ? skips.map((s) => `
    <tr>
      <td class="mono">${escapeHtml(s.time_utc8)}</td>
      <td class="mono">${escapeHtml(s.account_id)}</td>
      <td class="mono"><strong>${escapeHtml(s.symbol)}</strong></td>
      <td>${escapeHtml(s.reason)}</td>
    </tr>
  `).join('') : `<tr><td colspan="4" class="empty-row">無跳單紀錄（單腿金額皆 &ge; 10 USDT）</td></tr>`;

  const fs = audit.funding_summary || {};
  const totNet = Number(fs.total_net_usd || 0);
  document.getElementById('funding-net-badge').textContent = `累計 ${fs.settlement_count || 0} 筆`;
  const ftEl = document.getElementById('fund-total-usd');
  ftEl.textContent = fmtSignedUsd(totNet, 4);
  ftEl.className = `mono ${totNet >= 0 ? 'val-pos' : 'val-neg'}`;
  document.getElementById('fund-a-usd').textContent = fmtSignedUsd(fs.account_a_net_usd || 0, 4);
  document.getElementById('fund-b-usd').textContent = fmtSignedUsd(fs.account_b_net_usd || 0, 4);

  const fRecs = fs.records || [];
  document.getElementById('funding-tbody').innerHTML = fRecs.length ? fRecs.map((r) => {
    const amt = Number(r.amount_usd || 0);
    return `
      <tr>
        <td class="mono">${escapeHtml(r.time_utc8)}</td>
        <td class="mono">${escapeHtml(r.account_id)}</td>
        <td class="mono"><strong>${escapeHtml(r.symbol)}</strong></td>
        <td class="mono">${(Number(r.funding_rate || 0) * 100).toFixed(4)}%</td>
        <td class="mono ${amt >= 0 ? 'val-pos' : 'val-neg'}">${fmtSignedUsd(amt, 4)}</td>
      </tr>
    `;
  }).join('') : `<tr><td colspan="5" class="empty-row">尚無 8H 資金費率結算紀錄</td></tr>`;

  const logs = audit.logs || [];
  document.getElementById('logs-count-badge').textContent = `${logs.length} 則`;
  document.getElementById('live-logs-box').innerHTML = logs.map((l) => `
    <div class="log-line">
      <span class="log-ts">[${escapeHtml(l.time)}]</span>
      <span class="log-lvl lvl-${escapeHtml(l.level)}">${escapeHtml(l.level)}</span>
      <span><strong>[${escapeHtml(l.symbol)}]</strong> ${escapeHtml(l.message)}</span>
    </div>
  `).join('');
}

// ==================== 工作區 2：🧪 自訂資金一鍵回測室 ====================
function setBtCapital(val) {
  document.getElementById('bt-capital-input').value = val;
  onBtCapitalInput();
}

function onBtCapitalInput() {
  const cap = Number(document.getElementById('bt-capital-input').value || 1000);
  const alloc = document.getElementById('bt-alloc-select').value;
  const podABudget = alloc === 'ONLY_POD_A' ? cap : (alloc === 'ONLY_POD_B2' ? 0 : cap * 0.5);
  const badge = document.getElementById('bt-auto-tier-badge');
  if (alloc === 'ONLY_POD_B2') {
    badge.className = 'mini-pill pill-ok';
    badge.textContent = '100% Pod B2 主流幣現貨優先';
  } else if (podABudget < 3000) {
    badge.className = 'mini-pill pill-info';
    badge.textContent = `Pod A 預算 $${podABudget.toLocaleString()} < 3,000U → 微資金 3v3 模式`;
  } else {
    badge.className = 'mini-pill pill-ok';
    badge.textContent = `Pod A 預算 $${podABudget.toLocaleString()} ≥ 3,000U → 完整 5v5 模式`;
  }
}

function onBtAllocChange() {
  onBtCapitalInput();
}

async function runCustomBacktest() {
  const btn = document.getElementById('btn-run-backtest');
  const cap = Math.max(100, Number(document.getElementById('bt-capital-input').value || 1000));
  const days = Number(document.getElementById('bt-days-select').value || 90);
  const allocSel = document.getElementById('bt-alloc-select').value;
  const totalFeeBps = Math.max(0, Number(document.getElementById('bt-fee-input').value || 8));

  let allocation_mode = 'AUTO_META';
  let pod_a_pct = 50.0;
  if (allocSel === 'FIXED_50_50') {
    allocation_mode = 'FIXED_SPLIT';
    pod_a_pct = 50.0;
  } else if (allocSel === 'ONLY_POD_A') {
    allocation_mode = 'FIXED_SPLIT';
    pod_a_pct = 100.0;
  } else if (allocSel === 'ONLY_POD_B2') {
    allocation_mode = 'FIXED_SPLIT';
    pod_a_pct = 0.0;
  }

  btn.disabled = true;
  btn.textContent = '⏳ 正在運算 BingX 歷史回測...';
  try {
    const res = await fetch('/api/backtest/run', {
      method: 'POST',
      headers: buildAuthHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify({
        initial_capital_usdt: cap,
        lookback_days: days,
        allocation_mode,
        pod_a_pct,
        fee_bps: Math.round(totalFeeBps * 0.625 * 10) / 10,
        slippage_bps: Math.round(totalFeeBps * 0.375 * 10) / 10,
      }),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) {
      showToast(data.error || '回測執行失敗', true);
      return;
    }
    state.btHasRunOnce = true;
    state.btResult = data.backtest;
    renderBacktestResult(data.backtest);
    showToast(`✅ 自訂資金 ${fmtUsd(cap)} 回測完成！`);
  } catch (e) {
    showToast('回測連線異常，請稍後重試', true);
  } finally {
    btn.disabled = false;
    btn.textContent = '🚀 一鍵執行策略回測';
  }
}

function renderBacktestResult(bt) {
  const s = bt.summary;
  const p = bt.params;

  document.getElementById('bt-auto-tier-badge').textContent = p.basket_mode_label;
  document.getElementById('bt-range-subtitle').textContent =
    `回測區間：${p.start_utc8} ~ ${p.end_utc8} (共 ${p.lookback_days} 天) · 初始資金 ${fmtUsd(s.initial_capital_usdt)} · 累計扣減手續費 ${fmtUsd(s.total_fees_usd)}`;

  document.getElementById('bt-final-eq').textContent = fmtUsd(s.final_equity_usdt);
  const npEl = document.getElementById('bt-net-profit');
  npEl.textContent = `淨損益：${fmtSignedUsd(s.net_profit_usd)}`;
  npEl.className = `mono ${s.net_profit_usd >= 0 ? 'val-pos' : 'val-neg'}`;

  const retEl = document.getElementById('bt-total-ret');
  retEl.textContent = `${s.total_return_pct >= 0 ? '+' : ''}${s.total_return_pct.toFixed(2)}%`;
  retEl.className = `kpi-main-val mono ${s.total_return_pct >= 0 ? 'val-pos' : 'val-neg'}`;
  document.getElementById('bt-cagr').textContent = `年化 CAGR：${s.cagr_pct >= 0 ? '+' : ''}${s.cagr_pct.toFixed(1)}%`;

  document.getElementById('bt-mdd').textContent = `-${s.max_drawdown_pct.toFixed(2)}%`;
  document.getElementById('bt-sharpe').textContent = `Sharpe Ratio：${s.sharpe_ratio.toFixed(2)}`;

  document.getElementById('bt-winrate').textContent = `${s.win_rate_pct.toFixed(1)}%`;
  document.getElementById('bt-pf-count').textContent =
    `獲利因子 ${s.profit_factor} · 已平倉 ${s.closed_trades} 筆`;

  document.getElementById('bt-poda-final').textContent = fmtUsd(s.pod_a.final_usdt);
  document.getElementById('bt-poda-sub').textContent =
    `報酬 ${s.pod_a.return_pct >= 0 ? '+' : ''}${s.pod_a.return_pct}% · MDD -${s.pod_a.max_dd_pct}%`;

  document.getElementById('bt-podb-final').textContent = fmtUsd(s.pod_b2.final_usdt);
  document.getElementById('bt-podb-sub').textContent =
    `報酬 ${s.pod_b2.return_pct >= 0 ? '+' : ''}${s.pod_b2.return_pct}% · MDD -${s.pod_b2.max_dd_pct}%`;

  const btcTag = document.getElementById('bt-btc-bench-tag');
  btcTag.textContent =
    `同期買入持有 BTC：${fmtUsd(s.btc_hold_final_usdt)} (${s.btc_hold_return_pct >= 0 ? '+' : ''}${s.btc_hold_return_pct}%)`;

  renderBtCharts(bt.equity_curve || []);
  renderBtSymbolsAndTrades(bt);
}

function renderBtCharts(curve) {
  const labels = curve.map((pt) => fmtUtc8Short(pt.time));
  const totVals = curve.map((pt) => pt.total_equity);
  const btcVals = curve.map((pt) => pt.btc_benchmark);
  const aVals = curve.map((pt) => pt.pod_a_equity);
  const bVals = curve.map((pt) => pt.pod_b2_equity);
  const ddVals = curve.map((pt) => pt.drawdown_pct);

  const eqCtx = document.getElementById('btEquityChart').getContext('2d');
  const ddCtx = document.getElementById('btDrawdownChart').getContext('2d');

  if (!btEquityChartInst) {
    btEquityChartInst = new Chart(eqCtx, {
      type: 'line',
      data: {
        labels,
        datasets: [
          { label: '雙艙回測總淨值 (USDT)', data: totVals, borderColor: '#a78bfa', backgroundColor: 'rgba(167, 139, 250, 0.14)', borderWidth: 2.5, pointRadius: 0, fill: true, tension: 0.2 },
          { label: '同資金持有 BTC 基準', data: btcVals, borderColor: '#f59e0b', borderDash: [5, 4], borderWidth: 1.6, pointRadius: 0, fill: false, tension: 0.2 },
          { label: 'Pod A 淨值', data: aVals, borderColor: '#38bdf8', borderWidth: 1.4, pointRadius: 0, fill: false, tension: 0.2 },
          { label: 'Pod B2 淨值', data: bVals, borderColor: '#10b981', borderWidth: 1.4, pointRadius: 0, fill: false, tension: 0.2 },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { labels: { color: '#94a3b8', boxWidth: 14, font: { size: 11 } } } },
        scales: {
          x: { display: false },
          y: { grid: { color: 'rgba(148, 163, 184, 0.08)' }, ticks: { color: '#94a3b8', callback: (v) => `$${v}` } },
        },
      },
    });
  } else {
    btEquityChartInst.data.labels = labels;
    btEquityChartInst.data.datasets[0].data = totVals;
    btEquityChartInst.data.datasets[1].data = btcVals;
    btEquityChartInst.data.datasets[2].data = aVals;
    btEquityChartInst.data.datasets[3].data = bVals;
    btEquityChartInst.update('none');
  }

  if (!btDdChartInst) {
    btDdChartInst = new Chart(ddCtx, {
      type: 'line',
      data: {
        labels,
        datasets: [{
          label: '回測水下回撤 (%)',
          data: ddVals,
          borderColor: '#f43f5e',
          backgroundColor: 'rgba(244, 63, 94, 0.2)',
          borderWidth: 1.6,
          pointRadius: 0,
          fill: true,
          tension: 0.2,
        }],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: { legend: { display: false } },
        scales: {
          x: { grid: { display: false }, ticks: { color: '#64748b', maxTicksLimit: 7, font: { size: 10 } } },
          y: { max: 0, suggestedMin: -8, grid: { color: 'rgba(148, 163, 184, 0.08)' }, ticks: { color: '#f43f5e', maxTicksLimit: 4, callback: (v) => `${v}%` } },
        },
      },
    });
  } else {
    btDdChartInst.data.labels = labels;
    btDdChartInst.data.datasets[0].data = ddVals;
    btDdChartInst.update('none');
  }
}

function renderBtSymbolsAndTrades(bt) {
  const syms = bt.symbols_summary || [];
  if (syms.length && !syms.some((x) => x.symbol === state.btSymbol)) {
    state.btSymbol = syms[0].symbol;
  }

  const chipsBox = document.getElementById('bt-symbol-chips');
  chipsBox.innerHTML = syms.map((item) => `
    <button class="qcoin-btn ${state.btSymbol === item.symbol ? 'active' : ''}" onclick="selectBtSymbol('${escapeHtml(item.symbol)}')">
      <span>${escapeHtml(item.symbol)}</span>
      <small class="muted-note">${item.trades_count} 筆</small>
    </button>
  `).join('');

  const trades = bt.trades || [];
  document.getElementById('bt-trades-badge').textContent = `共 ${trades.length} 筆紀錄`;
  const tbody = document.getElementById('bt-trades-tbody');
  if (!trades.length) {
    tbody.innerHTML = `<tr><td colspan="10" class="empty-row">此回測區間無觸發交易</td></tr>`;
  } else {
    tbody.innerHTML = trades.map((t) => {
      const isLong = t.side === 'LONG' || t.side === 'SPOT_LONG';
      const pnlU = Number(t.pnl_usd || 0);
      const pnlP = Number(t.pnl_pct || 0);
      const podCls = t.pod === 'Pod A' ? 'pod-a-swap' : 'pod-b2-spot';
      return `
        <tr class="clickable-row" onclick="jumpToBtTrade('${escapeHtml(t.symbol)}', '${t.pod === 'Pod B2-Spot' ? '1d' : '4h'}', ${t.entry_time}, ${t.exit_time || 0})">
          <td><span class="src-badge ${podCls}">${escapeHtml(t.pod)} · ${escapeHtml(t.sub_engine)}</span></td>
          <td class="mono"><strong>${escapeHtml(t.symbol)}</strong></td>
          <td><span class="side-tag ${isLong ? 'side-long' : 'side-short'}">${escapeHtml(t.side)}</span></td>
          <td class="mono">${fmtUsd(t.notional_usd)}</td>
          <td class="mono">${escapeHtml(t.entry_time_utc8)}</td>
          <td class="mono">${fmtPrice(t.entry_price)}</td>
          <td class="mono">${escapeHtml(t.exit_time_utc8)}</td>
          <td class="mono">${fmtPrice(t.exit_price)}</td>
          <td class="mono ${pnlU >= 0 ? 'val-pos' : 'val-neg'}"><strong>${fmtSignedUsd(pnlU)} (${pnlP >= 0 ? '+' : ''}${pnlP.toFixed(2)}%)</strong></td>
          <td>${escapeHtml(t.reason)}</td>
        </tr>
      `;
    }).join('');
  }

  loadBtKline(state.btSymbol, state.btInterval);
}

function ensureBtTvChart() {
  const container = document.getElementById('bt-tv-kline-container');
  if (btTvChart || !container) return;

  btTvChart = LightweightCharts.createChart(container, {
    width: container.clientWidth || 860,
    height: container.clientHeight || 420,
    layout: { background: { type: 'solid', color: '#080d1a' }, textColor: '#94a3b8' },
    localization: { locale: 'zh-TW', timeFormatter: (ts) => fmtUtc8Full(ts) },
    grid: {
      vertLines: { color: 'rgba(148, 163, 184, 0.07)' },
      horzLines: { color: 'rgba(148, 163, 184, 0.07)' },
    },
    rightPriceScale: { borderColor: 'rgba(148, 163, 184, 0.18)' },
    timeScale: {
      borderColor: 'rgba(148, 163, 184, 0.18)',
      timeVisible: true,
      secondsVisible: false,
      tickMarkFormatter: (ts) => fmtUtc8Short(ts),
    },
  });

  btCandleSeries = btTvChart.addCandlestickSeries({
    upColor: '#10b981',
    downColor: '#f43f5e',
    borderVisible: false,
    wickUpColor: '#10b981',
    wickDownColor: '#f43f5e',
  });
  btEma20Series = btTvChart.addLineSeries({ color: '#f59e0b', lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
  btEma60Series = btTvChart.addLineSeries({ color: '#38bdf8', lineWidth: 2, priceLineVisible: false, lastValueVisible: false });
}

async function selectBtSymbol(sym) {
  state.btSymbol = sym;
  if (state.btResult) {
    document.querySelectorAll('#bt-symbol-chips .qcoin-btn').forEach((b) => {
      b.classList.toggle('active', b.textContent.trim().startsWith(sym));
    });
  }
  await loadBtKline(sym, state.btInterval);
}

async function switchBtKlineTf(tf) {
  state.btInterval = tf;
  document.querySelectorAll('#bt-kline-tf-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.tf === tf);
  });
  await loadBtKline(state.btSymbol, tf);
}

async function jumpToBtTrade(symbol, tf, entryTs, exitTs) {
  state.btSymbol = symbol;
  state.btInterval = tf;
  document.querySelectorAll('#bt-kline-tf-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.tf === tf);
  });
  await loadBtKline(symbol, tf);
  if (btTvChart && entryTs) {
    const step = tf === '1d' ? 86400 : 14400;
    try {
      btTvChart.timeScale().setVisibleRange({
        from: entryTs - step * 12,
        to: (exitTs || entryTs) + step * 12,
      });
      document.getElementById('bt-tv-kline-container')?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    } catch (_) {}
  }
}

async function loadBtKline(symbol, interval) {
  ensureBtTvChart();
  try {
    const res = await fetch(`/api/klines?symbol=${encodeURIComponent(symbol)}&interval=${encodeURIComponent(interval)}&limit=650`, {
      headers: buildAuthHeaders(),
    });
    const data = await res.json();
    if (!res.ok || !data.ok) return;

    const candles = data.candles || [];
    btCandleSeries.setData(candles);
    btEma20Series.setData((data.indicators && data.indicators.ema20) || []);
    btEma60Series.setData((data.indicators && data.indicators.ema60) || []);

    if (state.btResult && candles.length) {
      const cTimes = candles.map((c) => c.time);
      const snap = (ts) => {
        let best = cTimes[0];
        for (let i = 0; i < cTimes.length; i++) {
          if (cTimes[i] <= ts) best = cTimes[i];
          else break;
        }
        return best;
      };

      const symTrades = (state.btResult.trades || []).filter((t) => t.symbol === symbol);
      const markers = [];
      symTrades.forEach((t) => {
        const isL = t.side === 'LONG' || t.side === 'SPOT_LONG';
        if (t.entry_time) {
          markers.push({
            time: snap(t.entry_time),
            position: isL ? 'belowBar' : 'aboveBar',
            color: isL ? '#10b981' : '#f43f5e',
            shape: isL ? 'arrowUp' : 'arrowDown',
            text: `${isL ? '買進' : '做空'} ${fmtUsd(t.notional_usd, 0)}`,
          });
        }
        if (t.exit_time) {
          const u = Number(t.pnl_usd || 0);
          markers.push({
            time: snap(t.exit_time),
            position: isL ? 'aboveBar' : 'belowBar',
            color: u >= 0 ? '#38bdf8' : '#f59e0b',
            shape: 'circle',
            text: `平倉 ${fmtSignedUsd(u)}`,
          });
        }
      });
      markers.sort((a, b) => a.time - b.time);
      btCandleSeries.setMarkers(markers);
    }
    btTvChart.timeScale().fitContent();
  } catch (_) {}
}

// ==================== 受 PIN 保護之風控與 Telegram 操作 ====================
async function handleProtectedToggle() {
  try {
    const data = await authorizedPost('/api/bot/toggle', {}, '切換暫停 / 恢復開新倉');
    state.overview = data.overview;
    renderAllLive(data.overview);
    showToast(data.overview.system.is_running ? '🟢 已恢復自動巡檢與開倉' : '⏸ 已暫停雙帳號開新倉');
  } catch (e) {
    if (e.message !== 'CANCELLED') showToast(e.message, true);
  }
}

async function handleProtectedRebalance() {
  const btn = document.getElementById('btn-sync-rebalance');
  btn.disabled = true;
  try {
    const data = await authorizedPost('/api/bot/rebalance', {}, '雙帳號手動同步對帳與調倉');
    state.overview = data.overview;
    renderAllLive(data.overview);
    showToast('🔄 雙帳號同步對帳與調倉完成');
  } catch (e) {
    if (e.message !== 'CANCELLED') showToast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function handleProtectedKillAll() {
  if (!confirm('🚨 確定要執行【緊急全平 (/kill_all)】？\n這將立即平倉目前模擬金／實操雙帳號所有部位並暫停開新倉！')) return;
  try {
    const data = await authorizedPost('/api/bot/kill_all', {}, '緊急一鍵全平 (/kill_all)');
    state.overview = data.overview;
    renderAllLive(data.overview);
    showToast(`🚨 緊急全平完成（共清空 ${(data.closed || []).length} 筆部位）`);
  } catch (e) {
    if (e.message !== 'CANCELLED') showToast(e.message, true);
  }
}

async function handleProtectedClosePosition(symbol, accountId, marketType) {
  if (!confirm(`確定要手動平倉 [${accountId} ${marketType}] ${symbol} 嗎？`)) return;
  try {
    const data = await authorizedPost(
      '/api/bot/close',
      { symbol, account_id: accountId, market_type: marketType },
      `手動平倉 ${symbol}`
    );
    state.overview = data.overview;
    renderAllLive(data.overview);
    showToast(`✅ 已手動平倉 ${symbol}`);
  } catch (e) {
    if (e.message !== 'CANCELLED') showToast(e.message, true);
  }
}

function renderTelegramStatus(tg) {
  if (!tg) return;
  const pill = document.getElementById('tg-status-pill');
  if (tg.configured) {
    pill.className = 'mini-pill pill-ok';
    pill.textContent = `已綁定 (${tg.chat_id || '啟用中'})`;
  } else {
    pill.className = 'mini-pill pill-warn';
    pill.textContent = '尚未綁定';
  }
  const chatInput = document.getElementById('tg-chat-id');
  if (tg.chat_id && !chatInput.value) chatInput.value = tg.chat_id;
}

function showTgMsg(text, isOk) {
  const el = document.getElementById('tg-feedback-msg');
  el.textContent = text;
  el.className = `feedback-msg ${isOk ? 'msg-ok' : 'msg-err'}`;
  el.classList.remove('hidden');
}

async function handleTgDetectChatId() {
  const token = document.getElementById('tg-bot-token').value.trim();
  try {
    const res = await authorizedPost('/api/telegram/detect_chat_id', { bot_token: token }, '偵測 Telegram Chat ID');
    if (res.info && res.info.chat_id) document.getElementById('tg-chat-id').value = res.info.chat_id;
    state.telegram = res.telegram;
    renderTelegramStatus(res.telegram);
    showTgMsg(res.message || '已偵測完成', Boolean(res.ok));
  } catch (e) {
    if (e.message !== 'CANCELLED') showTgMsg(e.message, false);
  }
}

async function handleTgSaveConfig() {
  const token = document.getElementById('tg-bot-token').value.trim();
  const chatId = document.getElementById('tg-chat-id').value.trim();
  try {
    const res = await authorizedPost(
      '/api/telegram/config',
      { bot_token: token || undefined, chat_id: chatId, enabled: true },
      '儲存 Telegram Token 與 Chat ID'
    );
    state.telegram = res.telegram;
    renderTelegramStatus(res.telegram);
    document.getElementById('tg-bot-token').value = '';
    showTgMsg('✅ Telegram 設定已儲存！', true);
  } catch (e) {
    if (e.message !== 'CANCELLED') showTgMsg(e.message, false);
  }
}

async function handleTgTestAlert() {
  const token = document.getElementById('tg-bot-token').value.trim();
  const chatId = document.getElementById('tg-chat-id').value.trim();
  try {
    const res = await authorizedPost(
      '/api/telegram/test',
      { bot_token: token || undefined, chat_id: chatId || undefined },
      '發送 Telegram 測試通知'
    );
    state.telegram = res.telegram;
    renderTelegramStatus(res.telegram);
    showTgMsg(res.message || '測試訊息已送出', Boolean(res.ok));
  } catch (e) {
    if (e.message !== 'CANCELLED') showTgMsg(e.message, false);
  }
}

function updateQrGuide() {
  const isLocal = window.location.hostname === '127.0.0.1' || window.location.hostname === 'localhost';
  const targetUrl = isLocal && state.lanUrl ? state.lanUrl : window.location.origin;
  document.getElementById('pwa-qr-img').src =
    `https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=${encodeURIComponent(targetUrl)}`;
  document.getElementById('pwa-url-label').textContent = targetUrl;
}

window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  state.deferredPwaPrompt = e;
  document.getElementById('btn-install-pwa')?.classList.remove('hidden');
});

async function triggerPwaInstall() {
  if (!state.deferredPwaPrompt) return;
  state.deferredPwaPrompt.prompt();
  await state.deferredPwaPrompt.userChoice;
  state.deferredPwaPrompt = null;
  document.getElementById('btn-install-pwa')?.classList.add('hidden');
}

// ==================== 啟動初始化：一進頁面立即開啟常駐即時 K 線預覽 ====================
document.addEventListener('DOMContentLoaded', () => {
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
  onBtCapitalInput();
  fetchOverview();
  // 一進頁面立即載入 BTC-USDT 4H 常駐即時 K 線預覽與進出場覆盤！
  loadKlineData(state.selectedSymbol, state.selectedInterval);
  pollLiveTicks();

  // 每 3 秒串流即時最新成交價跳動更新當前 K 棒
  setInterval(pollLiveTicks, 3000);
  // 每 15 秒同步雙帳號總覽與 K 線完整序列
  setInterval(() => {
    if (state.workspace === 'live') {
      fetchOverview();
      loadKlineData(state.selectedSymbol, state.selectedInterval);
    }
  }, 15000);
});
