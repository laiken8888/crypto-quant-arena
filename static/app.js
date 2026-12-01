/* ============================================================================
 * BingX 雙帳號微資金實盤戰情室 (500U Pod A + 500U Pod B2-Spot = 1,000U)
 * 極簡 3 分頁實盤前端控制器 + DASHBOARD_ADMIN_PIN 授權防護
 * ============================================================================ */

const PIN_SESSION_KEY = 'bingx_admin_pin';

const state = {
  activeTab: 'overview',
  equityScope: 'total', // 'total' | 'pod_a' | 'pod_b2'
  overview: null,
  security: { pin_configured: false, lock_read: false },
  telegram: null,
  lanUrl: '',
  selectedSymbol: null, // 點擊策略卡片才載入 K 線
  selectedInterval: '4h', // 僅支援 '4h' | '1d'
  klinePayload: null,
  pendingPinAction: null,
  deferredPwaPrompt: null,
};

let equityChartInst = null;
let ddChartInst = null;
let tvChart = null;
let tvCandleSeries = null;
let tvEma20Series = null;
let tvEma60Series = null;
let tvStopPriceLine = null;

// ==================== UTC+8 統一時間格式化 ====================
function fmtUtc8Short(unixSec) {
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

// ==================== 管理員 PIN 存取與授權請求 ====================
function getSavedPin() {
  return sessionStorage.getItem(PIN_SESSION_KEY) || '';
}

function setSavedPin(pin) {
  if (pin) {
    sessionStorage.setItem(PIN_SESSION_KEY, pin.trim());
  } else {
    sessionStorage.removeItem(PIN_SESSION_KEY);
  }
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
    // 直接向後端發送一次以取得標準 403 錯誤訊息並提示使用者
    const res = await fetch(url, {
      method: 'POST',
      headers: buildAuthHeaders({ 'Content-Type': 'application/json' }),
      body: JSON.stringify(payload),
    });
    const data = await res.json().catch(() => ({}));
    if (res.status === 403 && data.code === 'PIN_NOT_CONFIGURED') {
      showToast('🔒 已阻擋：伺服器未設定 DASHBOARD_ADMIN_PIN 環境變數 (HTTP 403)', true);
      switchTab('audit');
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
    if (!retryRes.ok || retryData.ok === false) {
      throw new Error(retryData.error || '操作失敗');
    }
    return retryData;
  }

  if (res.status === 403) {
    showToast(`🔒 ${data.error || '權限不足 (HTTP 403)'}`, true);
    throw new Error(data.error || 'HTTP 403');
  }

  if (!res.ok || data.ok === false) {
    throw new Error(data.error || '執行失敗');
  }
  return data;
}

function requestPinViaModal(actionDesc) {
  return new Promise((resolve) => {
    state.pendingPinAction = resolve;
    const modal = document.getElementById('pin-modal');
    const desc = document.getElementById('pin-modal-desc');
    const input = document.getElementById('pin-modal-input');
    const err = document.getElementById('pin-modal-err');
    desc.textContent = `您正在執行「${actionDesc}」，請輸入伺服器設定之 DASHBOARD_ADMIN_PIN 授權碼：`;
    input.value = '';
    err.classList.add('hidden');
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
    headers: {
      'Content-Type': 'application/json',
      'Authorization': `Bearer ${pin}`,
      'X-Admin-Pin': pin,
    },
    body: JSON.stringify({ admin_pin: pin }),
  });
  const data = await res.json().catch(() => ({}));
  if (res.ok && data.ok) {
    setSavedPin(pin);
    input.value = '';
    msgBox.textContent = '✅ 管理員 PIN 驗證成功，當前瀏覽器工作階段已解鎖操作權限。';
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

// ==================== 分頁與彈窗切換 ====================
function switchTab(tabName) {
  state.activeTab = tabName;
  document.querySelectorAll('.tab-panel').forEach((el) => {
    el.classList.toggle('active', el.id === `tab-${tabName}`);
  });
  document.querySelectorAll('.tab-btn, .mnav-btn').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tab === tabName);
  });

  if (tabName === 'overview' && equityChartInst && ddChartInst) {
    equityChartInst.resize();
    ddChartInst.resize();
  }
  if (tabName === 'strategy' && tvChart) {
    const container = document.getElementById('tv-kline-container');
    if (container && container.clientWidth > 0) {
      tvChart.applyOptions({ width: container.clientWidth });
    }
  }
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

// ==================== 主資料拉取與渲染 ====================
async function fetchOverview() {
  try {
    const res = await fetch('/api/overview', { headers: buildAuthHeaders() });
    if (res.status === 401 || res.status === 403) {
      const errData = await res.json().catch(() => ({}));
      state.security.pin_configured = errData.code !== 'PIN_NOT_CONFIGURED';
      state.security.lock_read = true;
      if (state.security.pin_configured && !getSavedPin()) {
        const unlocked = await requestPinViaModal('檢視戰情室（伺服器已開啟 DASHBOARD_LOCK_READ 讀取鎖）');
        if (unlocked) return fetchOverview();
      }
      showToast(errData.error || '戰情室已啟用讀取鎖', true);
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

    renderAll(payload.overview);
  } catch (err) {
    const pill = document.getElementById('bingx-conn-pill');
    const txt = document.getElementById('bingx-conn-text');
    pill.className = 'status-pill conn-err';
    txt.textContent = '連線重試中';
  }
}

function renderAll(ov) {
  if (!ov) return;
  renderTopbar(ov.system);
  renderSecurityBadges();
  renderTab1Overview(ov);
  renderTab2Strategy(ov.strategy_view);
  renderTab3Audit(ov.system, ov.audit_view);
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

// ==================== Tab 1：戰情總覽渲染 ====================
function renderTab1Overview(ov) {
  const k = ov.kpis;
  const sys = ov.system;

  // KPI 1：合併總淨值
  const runPill = document.getElementById('kpi-run-state');
  runPill.className = sys.is_running ? 'mini-pill pill-ok' : 'mini-pill pill-warn';
  runPill.textContent = sys.is_running ? '🟢 巡檢運行中' : '⏸ 已暫停開新倉';

  document.getElementById('kpi-total-equity').textContent = `${fmtUsd(k.combined.total_equity_usdt)} USDT`;

  const cumEl = document.getElementById('kpi-cum-ret');
  const cr = Number(k.combined.cum_return_pct || 0);
  cumEl.textContent = `${cr >= 0 ? '+' : ''}${cr.toFixed(2)}%`;
  cumEl.className = `mono ${cr >= 0 ? 'val-pos' : 'val-neg'}`;

  const dpEl = document.getElementById('kpi-daily-pnl');
  const dp = Number(k.combined.daily_pnl_usd || 0);
  const dpp = Number(k.combined.daily_pnl_pct || 0);
  dpEl.textContent = `${fmtSignedUsd(dp)} (${dpp >= 0 ? '+' : ''}${dpp.toFixed(2)}%)`;
  dpEl.className = `mono ${dp >= 0 ? 'val-pos' : 'val-neg'}`;

  document.getElementById('kpi-total-dd').textContent = `-${Number(k.combined.current_drawdown_pct || 0).toFixed(2)}%`;

  // KPI 2：Pod A
  const ha = formatHealthStatus(k.pod_a.health_status, k.pod_a.drawdown_pct);
  const haEl = document.getElementById('kpi-poda-health');
  haEl.className = ha.cls;
  haEl.textContent = ha.text;
  document.getElementById('kpi-poda-equity').textContent = fmtUsd(k.pod_a.actual_equity_usdt);
  document.getElementById('kpi-poda-budget').textContent = fmtUsd(k.pod_a.effective_budget_usdt);
  document.getElementById('kpi-poda-avail').textContent = fmtUsd(k.pod_a.avail_margin_usdt);
  document.getElementById('kpi-poda-dd').textContent = `-${Number(k.pod_a.drawdown_pct || 0).toFixed(2)}%`;

  // KPI 3：Pod B2-Spot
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

  // KPI 4：Meta-Allocator
  document.getElementById('kpi-meta-weights').textContent =
    `A ${k.meta_allocator.weight_pod_a_pct}% : B2 ${k.meta_allocator.weight_pod_b2_pct}%`;
  document.getElementById('kpi-meta-countdown').textContent =
    `${k.meta_allocator.countdown_days}天 ${k.meta_allocator.countdown_hours}小時`;
  document.getElementById('kpi-meta-cash').textContent = `${k.meta_allocator.cash_reserve_pct}%`;

  // 主淨值與回撤曲線
  renderEquityAndDrawdownChart(ov.equity_curves || {});

  // 合併即時持倉表
  renderOpenPositionsTable(ov.open_positions || []);
}

function switchEquityScope(scope) {
  state.equityScope = scope;
  document.querySelectorAll('#curve-scope-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.scope === scope);
  });
  if (state.overview) {
    renderEquityAndDrawdownChart(state.overview.equity_curves || {});
  }
}

function renderEquityAndDrawdownChart(curvesMap) {
  const series = curvesMap[state.equityScope] || [];
  const baseCap = state.equityScope === 'total' ? 1000 : 500;
  const scopeTitle = state.equityScope === 'total'
    ? '總合併 (基準 1,000.00 USDT)'
    : (state.equityScope === 'pod_a' ? '帳號一 Pod A (基準 500.00 USDT)' : '帳號二 Pod B2-Spot (基準 500.00 USDT)');
  document.getElementById('equity-chart-subtitle').textContent = `${scopeTitle} · 時間軸統一 UTC+8`;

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
            label: '帳戶淨值 (USDT)',
            data: eqVals,
            borderColor: '#38bdf8',
            backgroundColor: 'rgba(56, 189, 248, 0.12)',
            borderWidth: 2.2,
            pointRadius: 0,
            pointHoverRadius: 4,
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
        plugins: {
          legend: { labels: { color: '#94a3b8', boxWidth: 14, font: { size: 11 } } },
          tooltip: {
            callbacks: {
              label: (ctx) => `${ctx.dataset.label}: $${Number(ctx.parsed.y).toFixed(2)} USDT`,
            },
          },
        },
        scales: {
          x: { display: false },
          y: {
            grid: { color: 'rgba(148, 163, 184, 0.08)' },
            ticks: { color: '#94a3b8', callback: (v) => `$${v}` },
          },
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
        datasets: [
          {
            label: '水下回撤 (%)',
            data: ddVals,
            borderColor: '#f43f5e',
            backgroundColor: 'rgba(244, 63, 94, 0.18)',
            borderWidth: 1.6,
            pointRadius: 0,
            fill: true,
            tension: 0.2,
          },
        ],
      },
      options: {
        responsive: true,
        maintainAspectRatio: false,
        interaction: { mode: 'index', intersect: false },
        plugins: {
          legend: { display: false },
          tooltip: {
            callbacks: {
              label: (ctx) => `水下回撤: ${Number(ctx.parsed.y).toFixed(2)}%`,
            },
          },
        },
        scales: {
          x: {
            grid: { display: false },
            ticks: { color: '#64748b', maxTicksLimit: 7, font: { size: 10 } },
          },
          y: {
            max: 0,
            suggestedMin: -5,
            grid: { color: 'rgba(148, 163, 184, 0.08)' },
            ticks: { color: '#f43f5e', maxTicksLimit: 4, callback: (v) => `${v}%` },
          },
        },
      },
    });
  } else {
    ddChartInst.data.labels = labels;
    ddChartInst.data.datasets[0].data = ddVals;
    ddChartInst.update('none');
  }
}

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
      <tr class="clickable-row" onclick="jumpToCoinKline('${escapeHtml(p.symbol)}', '${escapeHtml(p.default_tf)}')">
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

// ==================== Tab 2：雙策略透視與連動 K 線渲染 ====================
function renderTab2Strategy(sv) {
  if (!sv) return;
  const pa = sv.pod_a || {};
  const pb = sv.pod_b2 || {};

  // Pod A Net Beta 安全線 (< 0.15)
  const betaBadge = document.getElementById('poda-beta-badge');
  const betaRatio = Number(pa.net_beta_ratio || 0);
  if (pa.is_beta_safe) {
    betaBadge.className = 'health-pill health-normal';
    betaBadge.textContent = `🟢 Net Beta ${(betaRatio * 100).toFixed(1)}% (<15% 安全線)`;
  } else {
    betaBadge.className = 'health-pill health-warn';
    betaBadge.textContent = `🟡 Net Beta ${(betaRatio * 100).toFixed(1)}% (偏離警示)`;
  }

  document.getElementById('poda-next-rebal').textContent = `下次 72H 調倉：約 ${pa.next_72h_hours ?? 72} 小時後`;
  document.getElementById('poda-netting-note').textContent = `內部倉位互抵省額：${fmtUsd(pa.netting_saved_usdt || 0)}`;

  // 做多 3 檔 vs 做空 3 檔
  const renderMomList = (arr, isLong) => {
    if (!arr || !arr.length) {
      return `<div class="muted-note">目前無符合條件標的</div>`;
    }
    return arr.map((item) => {
      const selCls = state.selectedSymbol === item.symbol ? 'selected-coin' : '';
      return `
        <div class="coin-select-row ${selCls}" onclick="selectCoinForKline('${escapeHtml(item.symbol)}', '4h')">
          <div>
            <strong class="mono">#${item.rank} ${escapeHtml(item.symbol)}</strong>
            <span class="muted-note"> · Beta ${Number(item.beta).toFixed(2)}</span>
          </div>
          <div class="mono">
            <span class="${isLong ? 'val-pos' : 'val-neg'}">分數 ${Number(item.score).toFixed(3)}</span>
            <span class="muted-note"> · ${fmtUsd(item.notional_usd)}</span>
          </div>
        </div>
      `;
    }).join('');
  };

  document.getElementById('poda-long-list').innerHTML = renderMomList(pa.long_legs, true);
  document.getElementById('poda-short-list').innerHTML = renderMomList(pa.short_legs, false);

  // 前 4 大主流幣 4H-120 期突破卡片
  const majorsGrid = document.getElementById('poda-majors-grid');
  majorsGrid.innerHTML = (pa.majors_4h || []).map((m) => {
    const selCls = state.selectedSymbol === m.symbol && state.selectedInterval === '4h' ? 'selected-coin' : '';
    const stateCls = m.side === 1 ? 'pill-ok' : (m.side === -1 ? 'pill-danger' : 'pill-info');
    return `
      <div class="major-card ${selCls}" onclick="selectCoinForKline('${escapeHtml(m.symbol)}', '4h')">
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

  // Pod B2-Spot 緩衝帶與 3 張小卡
  const bufBadge = document.getElementById('podb-buffer-badge');
  if (pb.portfolio_buffer_locked) {
    bufBadge.className = 'mini-pill pill-ok';
    bufBadge.textContent = `🔒 15% 緩衝帶鎖倉省手續費中 (總偏離 ${pb.total_deviation_pct}%)`;
  } else {
    bufBadge.className = 'mini-pill pill-info';
    bufBadge.textContent = `⚡ 15% 偏離緩衝帶監控中 (當前偏離 ${pb.total_deviation_pct}%)`;
  }

  const b2Grid = document.getElementById('podb-cards-grid');
  b2Grid.innerHTML = (pb.cards || []).map((c) => {
    const selCls = state.selectedSymbol === c.symbol && state.selectedInterval === '1d' ? 'selected-coin' : '';
    const sc = Number(c.trend_score || 0);
    const scTxt = sc > 0 ? `+${sc.toFixed(1)}` : sc.toFixed(1);
    const scCls = sc > 0 ? 'pill-ok' : (sc < 0 ? 'pill-danger' : 'pill-info');
    const lockTxt = c.locked_by_15pct_buffer
      ? `🔒 鎖倉中 (偏離 ${c.deviation_pct}% < 15%)`
      : `✅ 已對齊目標 (偏離 ${c.deviation_pct}%)`;
    const fundTxt = c.funding_ceiling_hit
      ? `<span class="val-neg">⚠️ ${c.funding_3d_ann_pct}% (觸及 25% 溢位天花板)</span>`
      : `<span class="val-pos">${c.funding_3d_ann_pct}% (&lt;25% 安全)</span>`;

    return `
      <div class="b2-coin-card ${selCls}" onclick="selectCoinForKline('${escapeHtml(c.symbol)}', '1d')">
        <div class="mc-top">
          <span class="mc-sym mono">${escapeHtml(c.base_asset)} / USDT</span>
          <span class="score-pill ${scCls}">1D 趨勢分數 ${scTxt}</span>
        </div>
        <div class="mc-meta">
          <span>當前載體</span>
          <strong>${escapeHtml(c.carrier)}</strong>
        </div>
        <div class="mc-meta">
          <span>配置金額 (現貨 / 合約)</span>
          <strong class="mono">${fmtUsd(c.spot_usd)} / ${fmtUsd(c.swap_usd)}</strong>
        </div>
        <div class="mc-meta">
          <span>15% 偏離緩衝帶</span>
          <span>${lockTxt}</span>
        </div>
        <div class="mc-meta">
          <span>3 日年化資金費率</span>
          <strong class="mono">${fundTxt}</strong>
        </div>
      </div>
    `;
  }).join('');
}

function jumpToCoinKline(symbol, tf) {
  switchTab('strategy');
  selectCoinForKline(symbol, tf || '4h');
}

async function selectCoinForKline(symbol, interval) {
  state.selectedSymbol = symbol;
  state.selectedInterval = interval === '1d' ? '1d' : '4h';

  document.getElementById('kline-empty-prompt').classList.add('hidden');
  document.getElementById('kline-active-wrap').classList.remove('hidden');

  document.querySelectorAll('#kline-tf-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.tf === state.selectedInterval);
  });

  if (state.overview) {
    renderTab2Strategy(state.overview.strategy_view);
  }

  document.getElementById('kline-panel').scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  await loadKlineData(state.selectedSymbol, state.selectedInterval);
}

async function switchKlineInterval(tf) {
  if (tf !== '4h' && tf !== '1d') return;
  state.selectedInterval = tf;
  document.querySelectorAll('#kline-tf-group .seg-btn').forEach((b) => {
    b.classList.toggle('active', b.dataset.tf === tf);
  });
  if (state.selectedSymbol) {
    await loadKlineData(state.selectedSymbol, tf);
  }
}

function ensureTvChart() {
  const container = document.getElementById('tv-kline-container');
  if (tvChart) return;

  tvChart = LightweightCharts.createChart(container, {
    width: container.clientWidth || 800,
    height: container.clientHeight || 420,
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

  window.addEventListener('resize', () => {
    if (tvChart && container.clientWidth > 0) {
      tvChart.applyOptions({ width: container.clientWidth });
    }
  });
}

async function loadKlineData(symbol, interval) {
  document.getElementById('kline-sym-title').textContent = symbol;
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
  } catch (err) {
    showToast('載入 BingX K 線連線異常', true);
  }
}

function renderKlinePayload(data) {
  ensureTvChart();
  const candles = data.candles || [];
  tvCandleSeries.setData(candles);

  if (candles.length) {
    document.getElementById('kline-live-px').textContent = fmtPrice(candles[candles.length - 1].close);
  }

  const ov = data.overlay || {};
  document.getElementById('kline-strat-tag').textContent = ov.strategy_label || `${data.interval.toUpperCase()} 策略透視`;

  // 清除舊止損線並掛載最新 4.5x ATR 吊燈止損線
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
      title: '4.5x ATR 吊燈止損',
    });
  } else {
    document.getElementById('kline-stop-val').textContent = '無 (1D 現貨緩衝模式或未持倉)';
  }

  applyKlineVisibility();
  tvChart.timeScale().fitContent();
}

function applyKlineVisibility() {
  if (!state.klinePayload || !tvCandleSeries) return;
  const showEma = document.getElementById('toggle-ema').checked;
  const showMarkers = document.getElementById('toggle-markers').checked;
  const ind = state.klinePayload.indicators || {};
  const ov = state.klinePayload.overlay || {};
  const candles = state.klinePayload.candles || [];

  tvEma20Series.setData(showEma ? (ind.ema20 || []) : []);
  tvEma60Series.setData(showEma ? (ind.ema60 || []) : []);

  if (!showMarkers || !candles.length) {
    tvCandleSeries.setMarkers([]);
    document.getElementById('kline-trades-summary').textContent = '進出場標記已隱藏';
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
        text: `平倉 (${p >= 0 ? '+' : ''}${p.toFixed(1)}%)`,
      });
    }
  });

  (ov.live_fills || []).forEach((f) => {
    const isBuy = f.side === 'BUY' || f.side === 'LONG';
    markers.push({
      time: snapTime(f.time),
      position: isBuy ? 'belowBar' : 'aboveBar',
      color: '#a78bfa',
      shape: isBuy ? 'arrowUp' : 'arrowDown',
      text: `實盤${isBuy ? '買' : '賣'} $${Number(f.notional_usd).toFixed(0)}`,
    });
  });

  markers.sort((a, b) => a.time - b.time);
  tvCandleSeries.setMarkers(markers);
  document.getElementById('kline-trades-summary').textContent =
    `策略進出場：${(ov.trades || []).length} 趟 · 帳本成交：${(ov.live_fills || []).length} 筆`;
}

// ==================== Tab 3：風控與執行日誌渲染 ====================
function renderTab3Audit(sys, audit) {
  if (!audit) return;

  const pauseBtn = document.getElementById('btn-pause-resume');
  if (sys && sys.is_running) {
    pauseBtn.textContent = '⏸ 暫停開新倉';
  } else {
    pauseBtn.textContent = '▶️ 恢復自動開倉';
  }

  // < 10 USDT 最小金額跳單日誌
  const skips = audit.skipped_orders || [];
  document.getElementById('skip-count-badge').textContent = `${skips.length} 筆`;
  const skipTbody = document.getElementById('skipped-tbody');
  if (!skips.length) {
    skipTbody.innerHTML = `<tr><td colspan="4" class="empty-row">目前無跳單紀錄（所有單腿金額皆符合 &ge; 10 USDT 規格）</td></tr>`;
  } else {
    skipTbody.innerHTML = skips.map((s) => `
      <tr>
        <td class="mono">${escapeHtml(s.time_utc8)}</td>
        <td class="mono">${escapeHtml(s.account_id)}</td>
        <td class="mono"><strong>${escapeHtml(s.symbol)}</strong></td>
        <td>${escapeHtml(s.reason)}</td>
      </tr>
    `).join('');
  }

  // 8H 實際資金費率入帳統計
  const fs = audit.funding_summary || {};
  const totNet = Number(fs.total_net_usd || 0);
  document.getElementById('funding-net-badge').textContent = `累計 ${fs.settlement_count || 0} 筆`;
  const ftEl = document.getElementById('fund-total-usd');
  ftEl.textContent = fmtSignedUsd(totNet, 4);
  ftEl.className = `mono ${totNet >= 0 ? 'val-pos' : 'val-neg'}`;

  document.getElementById('fund-a-usd').textContent = fmtSignedUsd(fs.account_a_net_usd || 0, 4);
  document.getElementById('fund-b-usd').textContent = fmtSignedUsd(fs.account_b_net_usd || 0, 4);

  const fRecs = fs.records || [];
  const fTbody = document.getElementById('funding-tbody');
  if (!fRecs.length) {
    fTbody.innerHTML = `<tr><td colspan="5" class="empty-row">尚無 8H 資金費率結算紀錄</td></tr>`;
  } else {
    fTbody.innerHTML = fRecs.map((r) => {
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
    }).join('');
  }

  // 實盤巡檢紀錄
  const logs = audit.logs || [];
  document.getElementById('logs-count-badge').textContent = `${logs.length} 則`;
  const logsBox = document.getElementById('live-logs-box');
  logsBox.innerHTML = logs.map((l) => `
    <div class="log-line">
      <span class="log-ts">[${escapeHtml(l.time)}]</span>
      <span class="log-lvl lvl-${escapeHtml(l.level)}">${escapeHtml(l.level)}</span>
      <span><strong>[${escapeHtml(l.symbol)}]</strong> ${escapeHtml(l.message)}</span>
    </div>
  `).join('');
}

// ==================== 受 PIN 保護之風控與 Telegram 操作 ====================
async function handleProtectedToggle() {
  try {
    const data = await authorizedPost('/api/bot/toggle', {}, '切換暫停 / 恢復開新倉');
    state.overview = data.overview;
    renderAll(data.overview);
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
    renderAll(data.overview);
    showToast('🔄 雙帳號同步對帳與調倉完成');
  } catch (e) {
    if (e.message !== 'CANCELLED') showToast(e.message, true);
  } finally {
    btn.disabled = false;
  }
}

async function handleProtectedKillAll() {
  if (!confirm('🚨 確定要執行【緊急全平 (/kill_all)】？\n這將立即市價平倉雙帳號所有現貨與永續部位，並切換為暫停開新倉！')) {
    return;
  }
  try {
    const data = await authorizedPost('/api/bot/kill_all', {}, '緊急一鍵全平 (/kill_all)');
    state.overview = data.overview;
    renderAll(data.overview);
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
    renderAll(data.overview);
    showToast(`✅ 已手動平倉 ${symbol}`);
  } catch (e) {
    if (e.message !== 'CANCELLED') showToast(e.message, true);
  }
}

// ==================== 設定 Modal：Telegram 與手機安裝 PWA ====================
function renderTelegramStatus(tg) {
  if (!tg) return;
  const pill = document.getElementById('tg-status-pill');
  if (tg.configured) {
    pill.className = 'mini-pill pill-ok';
    pill.textContent = `已綁定 (${tg.chat_id_masked || tg.chat_id || '啟用中'})`;
  } else {
    pill.className = 'mini-pill pill-warn';
    pill.textContent = '尚未綁定';
  }
  const chatInput = document.getElementById('tg-chat-id');
  if (tg.chat_id && !chatInput.value) {
    chatInput.value = tg.chat_id;
  }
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
    if (res.info && res.info.chat_id) {
      document.getElementById('tg-chat-id').value = res.info.chat_id;
    }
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
    showTgMsg('✅ Telegram 推播與遠端指令設定已儲存！', true);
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
  const qrImg = document.getElementById('pwa-qr-img');
  const urlLbl = document.getElementById('pwa-url-label');
  qrImg.src = `https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=${encodeURIComponent(targetUrl)}`;
  urlLbl.textContent = targetUrl;
}

window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  state.deferredPwaPrompt = e;
  const btn = document.getElementById('btn-install-pwa');
  if (btn) btn.classList.remove('hidden');
});

async function triggerPwaInstall() {
  if (!state.deferredPwaPrompt) return;
  state.deferredPwaPrompt.prompt();
  await state.deferredPwaPrompt.userChoice;
  state.deferredPwaPrompt = null;
  document.getElementById('btn-install-pwa').classList.add('hidden');
}

// ==================== 啟動註冊與定時輪詢 ====================
document.addEventListener('DOMContentLoaded', () => {
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
  fetchOverview();
  setInterval(() => {
    fetchOverview();
    if (state.activeTab === 'strategy' && state.selectedSymbol) {
      loadKlineData(state.selectedSymbol, state.selectedInterval);
    }
  }, 15000);
});
