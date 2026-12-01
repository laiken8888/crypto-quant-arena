/* ==========================================================================
   Crypto Quant Arena v2 — 雙盤分治(趨勢盤/盤整盤)與跨時區自動覆盤戰情室前端核心
   ========================================================================== */

const STATE = {
  report: null,
  bot: null,
  selectedSymbol: 'BTCUSDT',
  selectedInterval: '1h',
  tzOffsetHours: 8,
  overlayStrategy: 'regime_dual_switch',
  showMarkers: true,
  showEMA: true,
  showBB: false,
  showVWAP: false,
  kpiScopeId: 'regime_dual_switch',
  eqComparePreOpt: false,

  candles: [],
  candleMap: {},
  indicators: {},
  currentBacktest: null,
  focusedTradeId: null,
  priceLines: [],
  lastPrices: {},

  klineWs: null,
  chart: null,
  candleSeries: null,
  volumeSeries: null,
  ema20Series: null,
  ema50Series: null,
  bbUpperSeries: null,
  bbLowerSeries: null,
  vwapSeries: null,

  equityChartInst: null,
  ddChartInst: null,
  pnlChartInst: null,
  tfChartInst: null,
};

/* ---------- 數值與時區格式化工具 ---------- */
function fmtPrice(p) {
  const n = Number(p);
  if (!isFinite(n)) return '--';
  if (n >= 1000) return n.toLocaleString('en-US', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  if (n >= 10) return n.toFixed(3);
  if (n >= 1) return n.toFixed(4);
  if (n >= 0.01) return n.toFixed(5);
  return n.toFixed(7);
}

function fmtMoney(v, decimals = 2) {
  const n = Number(v);
  if (!isFinite(n)) return '--';
  const sign = n < 0 ? '-' : '';
  return sign + '$' + Math.abs(n).toLocaleString('en-US', {
    minimumFractionDigits: decimals,
    maximumFractionDigits: decimals,
  });
}

function fmtPct(v, decimals = 2, withPlus = true) {
  const n = Number(v);
  if (!isFinite(n)) return '--';
  const prefix = withPlus && n > 0 ? '+' : '';
  return prefix + n.toFixed(decimals) + '%';
}

function fmtTzDateTime(unixSec, includeYear = false) {
  if (!unixSec) return '--';
  const shiftedMs = (Number(unixSec) + STATE.tzOffsetHours * 3600) * 1000;
  const d = new Date(shiftedMs);
  const Y = d.getUTCFullYear();
  const M = String(d.getUTCMonth() + 1).padStart(2, '0');
  const D = String(d.getUTCDate()).padStart(2, '0');
  const h = String(d.getUTCHours()).padStart(2, '0');
  const m = String(d.getUTCMinutes()).padStart(2, '0');
  return includeYear ? `${Y}-${M}-${D} ${h}:${m}` : `${M}/${D} ${h}:${m}`;
}

function getTzLabel() {
  const h = STATE.tzOffsetHours;
  return h >= 0 ? `UTC+${h}` : `UTC${h}`;
}

/* ---------- 全球三大盤別開休市時鐘 ---------- */
function updateGlobalClocks() {
  const now = new Date();
  const utcHour = now.getUTCHours() + now.getUTCMinutes() / 60;
  const day = now.getUTCDay();
  const isWeekday = day >= 1 && day <= 5;

  const asiaOpen = isWeekday && utcHour >= 0 && utcHour < 9;
  const euOpen = isWeekday && utcHour >= 7 && utcHour < 16;
  const usOpen = isWeekday && utcHour >= 13.5 && utcHour < 21;

  document.getElementById('dot-asia').className = 'dot' + (asiaOpen ? ' active' : '');
  document.getElementById('dot-eu').className = 'dot' + (euOpen ? ' active' : '');
  document.getElementById('dot-us').className = 'dot' + (usOpen ? ' active' : '');

  const shifted = new Date(now.getTime() + STATE.tzOffsetHours * 3600 * 1000);
  const hh = String(shifted.getUTCHours()).padStart(2, '0');
  const mm = String(shifted.getUTCMinutes()).padStart(2, '0');
  const ss = String(shifted.getUTCSeconds()).padStart(2, '0');
  document.getElementById('live-tz-clock').textContent = `${hh}:${mm}:${ss} (${getTzLabel()})`;
}

/* ---------- 初始化 TradingView Lightweight Charts K 線工作台 ---------- */
function initKlineChart() {
  const container = document.getElementById('kline-container');
  const chart = LightweightCharts.createChart(container, {
    width: container.clientWidth,
    height: container.clientHeight,
    layout: {
      background: { type: 'solid', color: '#090e1a' },
      textColor: '#94a3b8',
      fontSize: 11,
    },
    grid: {
      vertLines: { color: 'rgba(148, 163, 184, 0.06)' },
      horzLines: { color: 'rgba(148, 163, 184, 0.06)' },
    },
    crosshair: {
      mode: LightweightCharts.CrosshairMode.Normal,
      vertLine: { color: 'rgba(0, 229, 255, 0.45)', labelBackgroundColor: '#0e7490' },
      horzLine: { color: 'rgba(0, 229, 255, 0.45)', labelBackgroundColor: '#0e7490' },
    },
    rightPriceScale: {
      borderColor: 'rgba(148, 163, 184, 0.16)',
      scaleMargins: { top: 0.08, bottom: 0.22 },
    },
    localization: {
      timeFormatter: (timestamp) => `${fmtTzDateTime(timestamp, true)} (${getTzLabel()})`,
    },
    timeScale: {
      borderColor: 'rgba(148, 163, 184, 0.16)',
      timeVisible: true,
      secondsVisible: false,
      tickMarkFormatter: (time) => fmtTzDateTime(time, false),
    },
  });

  const candleSeries = chart.addCandlestickSeries({
    upColor: '#10b981',
    downColor: '#f43f5e',
    borderUpColor: '#10b981',
    borderDownColor: '#f43f5e',
    wickUpColor: '#34d399',
    wickDownColor: '#fb7185',
  });

  const volumeSeries = chart.addHistogramSeries({
    priceFormat: { type: 'volume' },
    priceScaleId: '',
  });
  volumeSeries.priceScale().applyOptions({
    scaleMargins: { top: 0.81, bottom: 0 },
  });

  const ema20Series = chart.addLineSeries({
    color: '#38bdf8',
    lineWidth: 1.5,
    priceLineVisible: false,
    lastValueVisible: false,
  });
  const ema50Series = chart.addLineSeries({
    color: '#f59e0b',
    lineWidth: 1.5,
    priceLineVisible: false,
    lastValueVisible: false,
  });
  const bbUpperSeries = chart.addLineSeries({
    color: 'rgba(167, 139, 250, 0.65)',
    lineWidth: 1,
    lineStyle: LightweightCharts.LineStyle.Dashed,
    priceLineVisible: false,
    lastValueVisible: false,
  });
  const bbLowerSeries = chart.addLineSeries({
    color: 'rgba(167, 139, 250, 0.65)',
    lineWidth: 1,
    lineStyle: LightweightCharts.LineStyle.Dashed,
    priceLineVisible: false,
    lastValueVisible: false,
  });
  const vwapSeries = chart.addLineSeries({
    color: '#ec4899',
    lineWidth: 1.6,
    lineStyle: LightweightCharts.LineStyle.Dotted,
    priceLineVisible: false,
    lastValueVisible: false,
  });

  chart.subscribeCrosshairMove((param) => {
    if (!param || !param.time || !param.seriesData) {
      if (STATE.candles.length > 0) {
        renderOhlcvReadout(STATE.candles[STATE.candles.length - 1]);
      }
      return;
    }
    const cData = param.seriesData.get(candleSeries);
    if (cData) {
      const fullBar = STATE.candleMap[param.time] || cData;
      const vData = param.seriesData.get(volumeSeries);
      renderOhlcvReadout({
        time: param.time,
        open: cData.open,
        high: cData.high,
        low: cData.low,
        close: cData.close,
        volume: vData ? vData.value : (fullBar.volume || 0),
        regime: fullBar.regime,
        adx: fullBar.adx,
        chop: fullBar.chop,
      });
    }
  });

  window.addEventListener('resize', () => {
    chart.applyOptions({
      width: container.clientWidth,
      height: container.clientHeight,
    });
  });

  STATE.chart = chart;
  STATE.candleSeries = candleSeries;
  STATE.volumeSeries = volumeSeries;
  STATE.ema20Series = ema20Series;
  STATE.ema50Series = ema50Series;
  STATE.bbUpperSeries = bbUpperSeries;
  STATE.bbLowerSeries = bbLowerSeries;
  STATE.vwapSeries = vwapSeries;
}

function renderOhlcvReadout(bar) {
  if (!bar) return;
  const isUp = bar.close >= bar.open;
  const cls = isUp ? 'pos' : 'neg';
  const chgPct = bar.open > 0 ? ((bar.close - bar.open) / bar.open) * 100 : 0;
  const regHtml = bar.regime === 1
    ? `<span class="cyan">🔥趨勢盤 (ADX:${bar.adx ?? '--'})</span>`
    : `<span style="color:#c4b5fd;">⚖️盤整盤 (CHOP:${bar.chop ?? '--'})</span>`;

  document.getElementById('crosshair-ohlcv').innerHTML = `
    <span>時間: <b>${fmtTzDateTime(bar.time, true)}</b></span>
    <span>開: <b>${fmtPrice(bar.open)}</b></span>
    <span>高: <b class="pos">${fmtPrice(bar.high)}</b></span>
    <span>低: <b class="neg">${fmtPrice(bar.low)}</b></span>
    <span>收: <b class="${cls}">${fmtPrice(bar.close)} (${fmtPct(chgPct)})</b></span>
    <span>量: <b>${Number(bar.volume || 0).toLocaleString('en-US', { maximumFractionDigits: 1 })}</b></span>
    <span>K棒狀態: <b>${regHtml}</b></span>
  `;
}

/* ---------- 載入系統總覽與初始化畫面 ---------- */
async function loadOverview() {
  const res = await fetch('/api/overview');
  const data = await res.json();
  if (!data.ok) return;

  STATE.report = data.report;
  STATE.bot = data.bot;
  STATE.telegram = data.telegram || {};
  STATE.lanUrl = data.lan_url || window.location.origin;
  renderTelegramAndQrHub();

  if (data.warming_up || !STATE.report || !STATE.report.leaderboard) {
    const msg = data.warming_up
      ? '☁️ 雲端主機首次冷啟動中：正在背景執行跨 4 大時區（15m/30m/1h/4h）與雙盤 8 策略全面覆盤優化（約需 25~50 秒），完成後全站排行榜將自動載入...'
      : `⚠️ 尚在等待首次回測報告生成${data.warmup_error ? ' (' + data.warmup_error + ')' : ''}，系統將自動重試...`;
    document.getElementById('verdict-summary-text').textContent = msg;
    if (STATE.candles.length === 0) {
      loadSymbolChartAndBacktest(STATE.selectedSymbol, STATE.selectedInterval, true).catch(() => {});
    }
    setTimeout(loadOverview, 5000);
    return;
  }

  // 自動套用覆盤挑出的「全系統最佳黃金時區」
  const optTf = STATE.report.optimal_interval || STATE.report.interval || '1h';
  STATE.selectedInterval = optTf;
  syncTimeframeButtons(optTf);

  const top10 = STATE.report.top10_coins || [];
  if (top10.length > 0 && !top10.some((c) => c.symbol === STATE.selectedSymbol)) {
    STATE.selectedSymbol = top10[0].symbol;
  }

  // 預設 KPI 視角聚焦雙盤自適應引擎或排行榜第 1 名
  if ((STATE.report.leaderboard || []).some((x) => x.id === 'regime_dual_switch')) {
    STATE.kpiScopeId = 'regime_dual_switch';
  } else if (STATE.report.leaderboard?.length > 0) {
    STATE.kpiScopeId = STATE.report.leaderboard[0].id;
  }

  renderVerdictBanner();
  renderTop10Strip();
  renderKpiScopeTabs();
  renderKpiCards();
  renderTimeframeAndSessionTables();
  renderSplitRegimeLeaderboards();
  renderLeaderboardTable();
  renderHeatmapTable();
  renderEquityAndDrawdownCharts();
  renderPnlAndTfCompareCharts();
  renderBotSection();

  await loadSymbolChartAndBacktest(STATE.selectedSymbol, STATE.selectedInterval, true);
}

function syncTimeframeButtons(activeTf) {
  const optTf = STATE.report?.optimal_interval;
  document.querySelectorAll('.tf-btn').forEach((btn) => {
    const tf = btn.dataset.tf;
    btn.classList.toggle('active', tf === activeTf);
    btn.classList.toggle('optimal-tf', tf === optTf);
    btn.textContent = tf === optTf ? `👑 ${tf}` : tf;
  });
}

/* ---------- 交易員跨時區覆盤結論艙 ---------- */
function renderVerdictBanner() {
  const r = STATE.report;
  if (!r) return;

  const ma = r.meta_allocator || {};
  const modeTag = r.run_mode || STATE.bot?.mode || 'DRY_RUN';
  const wA = ma.weight_pod_a !== undefined ? Math.round(ma.weight_pod_a * 100) : 50;
  const wB = ma.weight_pod_b2 !== undefined ? Math.round(ma.weight_pod_b2 * 100) : 50;

  document.getElementById('verdict-badges').innerHTML = `
    <span class="v-chip gold-chip">
      🛡️ 運行階段: ${modeTag} (${STATE.bot?.position_mode_a || 'ONE_WAY'})
    </span>
    <span class="v-chip trend-chip" style="cursor:pointer;" onclick="switchInterval('4h')">
      🔥 帳號一 Pod A: $${ma.effective_budget_a ?? 500} (權重 ${wA}%)
    </span>
    <span class="v-chip range-chip" style="cursor:pointer;" onclick="switchInterval('1d')">
      ⚖️ 帳號二 Pod B2: $${ma.effective_budget_b ?? 500} (權重 ${wB}%)
    </span>
    <span class="v-chip">
      🎯 追單狀態機: PostOnly 15s / Swap 3m IOC
    </span>
  `;
  document.getElementById('verdict-summary-text').textContent = r.verdict_summary || '';
  document.getElementById('lb-opt-tf').textContent = r.optimal_interval || r.interval || '4h';
}

/* ---------- 前十大成交量幣種報價帶 ---------- */
function renderTop10Strip(liveTickers = null) {
  const strip = document.getElementById('top10-strip');
  const champsMap = {};
  (STATE.report?.coin_champions || []).forEach((c) => {
    champsMap[c.symbol] = c;
  });

  const list = liveTickers || STATE.report?.top10_coins || [];
  strip.innerHTML = list.map((coin) => {
    const sym = coin.symbol;
    const prevP = STATE.lastPrices[sym];
    const curP = Number(coin.last_price);
    let flashCls = '';
    if (prevP !== undefined && curP !== prevP) {
      flashCls = curP > prevP ? 'flash-up' : 'flash-down';
    }
    STATE.lastPrices[sym] = curP;

    const chg = Number(coin.price_change_pct || 0);
    const chgCls = chg >= 0 ? 'pos' : 'neg';
    const selectedCls = sym === STATE.selectedSymbol ? 'selected' : '';
    const champ = champsMap[sym];
    const regIcon = champ?.current_regime === 'TREND' ? '🔥趨勢' : '⚖️盤整';
    const champTxt = champ
      ? `${regIcon} · 最適${champ.optimal_coin_tf} (${fmtPct(champ.metrics.total_return_pct, 1)})`
      : '雙盤就緒';

    return `
      <div class="coin-card ${selectedCls} ${flashCls}" onclick="selectSymbol('${sym}')">
        <div class="coin-top">
          <span class="coin-sym">${coin.base_asset}<span style="color:var(--text-muted);font-weight:500;">/USDT</span></span>
          <span class="coin-rank">#${coin.rank} 量</span>
        </div>
        <div class="coin-price mono ${chgCls}" id="card-price-${sym}">${fmtPrice(curP)}</div>
        <div class="coin-meta mono">
          <span class="${chgCls}">${fmtPct(chg, 2)}</span>
          <span>$${(Number(coin.quote_volume_24h) / 1e6).toFixed(0)}M</span>
        </div>
        <div class="coin-champ-tag">${champTxt}</div>
      </div>
    `;
  }).join('');

  const activeCoin = list.find((x) => x.symbol === STATE.selectedSymbol);
  if (activeCoin) {
    updateHeaderLivePrice(activeCoin.last_price, activeCoin.price_change_pct);
  }
}

function updateHeaderLivePrice(price, chgPct) {
  const pEl = document.getElementById('chart-live-price');
  const cEl = document.getElementById('chart-live-chg');
  pEl.textContent = '$' + fmtPrice(price);
  if (chgPct !== undefined && chgPct !== null) {
    const chg = Number(chgPct);
    pEl.className = 'mono ' + (chg >= 0 ? 'pos' : 'neg');
    cEl.className = 'mono ' + (chg >= 0 ? 'pos' : 'neg');
    cEl.textContent = `24h ${fmtPct(chg, 2)}`;
  }
}

/* ---------- 八宮格量化績效指標 ---------- */
function renderKpiScopeTabs() {
  const wrap = document.getElementById('kpi-scope-tabs');
  const lb = STATE.report?.leaderboard || [];
  wrap.innerHTML = lb.map((row) => {
    const active = row.id === STATE.kpiScopeId ? 'active' : '';
    const icon = row.is_ensemble ? '👑 ' : row.regime_type === 'TREND' ? '🔥 ' : '⚖️ ';
    return `<button class="scope-tab ${active}" onclick="selectKpiScope('${row.id}')">${icon}${row.short_name}</button>`;
  }).join('');

  const r = STATE.report;
  if (r && r.optimal_interval) {
    document.getElementById('arena-meta-summary').textContent =
      `黃金時區: ${r.optimal_interval} | 跨 4 時區累計覆盤: ${Number(r.total_backtests_executed || 0).toLocaleString()} 次 | 運算耗時: ${r.elapsed_seconds || 0}s`;
  }
}

function selectKpiScope(scopeId) {
  STATE.kpiScopeId = scopeId;
  renderKpiScopeTabs();
  renderKpiCards();
  renderLeaderboardTable();
}

function renderKpiCards() {
  const lb = STATE.report?.leaderboard || [];
  const item = lb.find((x) => x.id === STATE.kpiScopeId) || lb[0];
  if (!item) return;

  const m = item.metrics;
  const imp = item.improvement;
  const grid = document.getElementById('kpi-grid');

  const cards = [
    {
      label: `模擬組合最終淨值 (${item.short_name})`,
      value: fmtMoney(m.final_equity, 0),
      cls: m.net_profit_usd >= 0 ? 'pos' : 'neg',
      subL: `初始 $${(m.initial_capital / 1000).toFixed(0)}k`,
      subR: `淨利 ${fmtMoney(m.net_profit_usd, 0)}`,
    },
    {
      label: '優化後總報酬率 (30日區間)',
      value: fmtPct(m.total_return_pct, 2),
      cls: m.total_return_pct >= 0 ? 'pos' : 'neg',
      subL: `優化提升 ${fmtPct(imp.return_delta_pct, 2)}`,
      subR: `Alpha ${fmtPct(m.alpha_pct, 1)}`,
    },
    {
      label: '趨勢盤 vs 盤整盤貢獻拆解',
      value: `${m.trend_trades}筆 / ${m.range_trades}筆`,
      cls: 'gold',
      subL: `趨勢 ${fmtMoney(m.trend_pnl_usd, 0)}`,
      subR: `盤整 ${fmtMoney(m.range_pnl_usd, 0)}`,
    },
    {
      label: '年化夏普比率 (Daily Sharpe)',
      value: m.sharpe_ratio.toFixed(2),
      cls: m.sharpe_ratio >= 1.5 ? 'gold' : (m.sharpe_ratio >= 0 ? 'pos' : 'neg'),
      subL: `Sortino ${m.sortino_ratio.toFixed(2)}`,
      subR: `Calmar ${m.calmar_ratio.toFixed(1)}`,
    },
    {
      label: '最大資金回撤 (Max Drawdown)',
      value: '-' + m.max_drawdown_pct.toFixed(2) + '%',
      cls: m.max_drawdown_pct <= 6 ? 'pos' : 'neg',
      subL: `最長水下 ${m.max_dd_duration_bars} 根`,
      subR: `趨勢佔比 ${m.trend_regime_ratio_pct}%`,
    },
    {
      label: '整體勝率 (Win Rate)',
      value: m.win_rate_pct.toFixed(1) + '%',
      cls: m.win_rate_pct >= 50 ? 'pos' : 'cyan',
      subL: `趨勢勝率 ${m.trend_win_rate_pct.toFixed(0)}%`,
      subR: `盤整勝率 ${m.range_win_rate_pct.toFixed(0)}%`,
    },
    {
      label: '獲利因子 (Profit Factor)',
      value: m.profit_factor.toFixed(2),
      cls: m.profit_factor >= 1.5 ? 'gold' : (m.profit_factor >= 1.0 ? 'pos' : 'neg'),
      subL: `盈虧比 ${m.payoff_ratio.toFixed(2)}`,
      subR: `連勝 ${m.max_win_streak} / 連敗 ${m.max_loss_streak}`,
    },
    {
      label: '總交易筆數與手續費成本',
      value: `${m.total_trades} 筆`,
      cls: 'cyan',
      subL: `多 ${m.long_trades} / 空 ${m.short_trades}`,
      subR: `手續費 $${m.total_fees_usd.toFixed(0)}`,
    },
  ];

  grid.innerHTML = cards.map((c) => `
    <div class="kpi-card">
      <div class="kpi-label">${c.label}</div>
      <div class="kpi-value mono ${c.cls}">${c.value}</div>
      <div class="kpi-sub mono">
        <span>${c.subL}</span>
        <span>${c.subR}</span>
      </div>
    </div>
  `).join('');
}

/* ---------- 跨時區 (15m/30m/1h/4h) 與全球盤別覆盤表 ---------- */
function renderTimeframeAndSessionTables() {
  const tfRows = STATE.report?.timeframe_postmortem || [];
  const tfBody = document.getElementById('tf-postmortem-tbody');

  tfBody.innerHTML = tfRows.map((r) => {
    const isOpt = r.rank === 1;
    const badge = isOpt ? '👑 #1 最佳' : `#${r.rank}`;
    const hiCls = r.interval === STATE.selectedInterval ? 'highlight-row' : '';
    return `
      <tr class="${hiCls}" onclick="switchInterval('${r.interval}')">
        <td>
          <b class="${isOpt ? 'gold' : ''}">${badge} [${r.interval}]</b>
          <span style="color:var(--text-secondary);font-size:11px;margin-left:4px;">${r.label}</span>
        </td>
        <td class="${r.total_return_pct >= 0 ? 'pos' : 'neg'}" style="font-weight:800;">${fmtPct(r.total_return_pct, 2)}</td>
        <td class="gold" style="font-weight:700;">${r.sharpe_ratio.toFixed(2)}</td>
        <td class="neg">-${r.max_drawdown_pct.toFixed(2)}%</td>
        <td>${r.win_rate_pct.toFixed(1)}%</td>
        <td>${r.profit_factor.toFixed(2)}</td>
        <td>${r.total_trades} 筆</td>
        <td style="color:var(--text-secondary);">${r.fee_drag_pct.toFixed(2)}%</td>
        <td class="cyan">${r.best_trend_strategy} (${fmtPct(r.best_trend_return_pct, 1)})</td>
        <td style="color:#c4b5fd;">${r.best_range_strategy} (${fmtPct(r.best_range_return_pct, 1)})</td>
      </tr>
    `;
  }).join('');

  const sessRows = STATE.report?.session_postmortem || [];
  const sessBody = document.getElementById('session-postmortem-tbody');
  sessBody.innerHTML = sessRows.map((s, idx) => `
    <tr class="${idx === 0 ? 'highlight-row' : ''}">
      <td><b>${idx === 0 ? '🏆 ' : ''}${s.session}</b></td>
      <td>${s.trades} 筆</td>
      <td class="${s.win_rate_pct >= 50 ? 'pos' : ''}" style="font-weight:700;">${s.win_rate_pct.toFixed(1)}%</td>
      <td class="${s.avg_pnl_pct >= 0 ? 'pos' : 'neg'}">${fmtPct(s.avg_pnl_pct, 2)}</td>
      <td class="${s.net_pnl_usd >= 0 ? 'pos' : 'neg'}" style="font-weight:700;">${fmtMoney(s.net_pnl_usd, 0)}</td>
      <td class="gold">${s.profit_factor.toFixed(2)}</td>
    </tr>
  `).join('');
}

/* ---------- 雙盤分治競爭雙擂台 (趨勢 4 策略 vs 盤整 4 策略) ---------- */
function renderSplitRegimeLeaderboards() {
  const renderSubTable = (rows, tbodyId) => {
    const el = document.getElementById(tbodyId);
    el.innerHTML = (rows || []).map((r) => {
      const m = r.metrics;
      const bm = r.baseline_metrics || {};
      const medal = r.regime_rank === 1 ? '🥇' : r.regime_rank === 2 ? '🥈' : r.regime_rank === 3 ? '🥉' : `#${r.regime_rank}`;
      return `
        <tr onclick="onOverlayStrategyChange('${r.id}'); document.getElementById('overlay-strategy-select').value='${r.id}';">
          <td>
            <span>${medal}</span>
            <span class="strat-dot" style="background:${r.color};margin-left:4px;"></span>
            <b>${r.short_name}</b>
          </td>
          <td class="${(bm.total_return_pct || 0) >= 0 ? 'pos' : 'neg'}">${fmtPct(bm.total_return_pct || 0, 2)}</td>
          <td class="${m.total_return_pct >= 0 ? 'pos' : 'neg'}" style="font-weight:800;">${fmtPct(m.total_return_pct, 2)}</td>
          <td class="gold">${m.sharpe_ratio.toFixed(2)}</td>
          <td class="neg">-${m.max_drawdown_pct.toFixed(2)}%</td>
          <td>${m.win_rate_pct.toFixed(1)}%</td>
          <td>${m.profit_factor.toFixed(2)}</td>
          <td>${m.total_trades}</td>
        </tr>
      `;
    }).join('');
  };

  renderSubTable(STATE.report?.trend_leaderboard, 'trend-lb-tbody');
  renderSubTable(STATE.report?.range_leaderboard, 'range-lb-tbody');
}

/* ---------- 載入指定幣種 K 線與雙盤回測進出場標記 ---------- */
async function selectSymbol(symbol) {
  STATE.selectedSymbol = symbol;
  STATE.focusedTradeId = null;
  if (window.innerWidth <= 920) {
    switchMobileTab('chart');
  }
  renderTop10Strip();
  await loadSymbolChartAndBacktest(symbol, STATE.selectedInterval, true);
}

async function switchInterval(interval) {
  STATE.selectedInterval = interval;
  syncTimeframeButtons(interval);
  renderTimeframeAndSessionTables();
  await loadSymbolChartAndBacktest(STATE.selectedSymbol, interval, true);
}

async function applyCoinOptimalTf() {
  const champ = (STATE.report?.coin_champions || []).find((c) => c.symbol === STATE.selectedSymbol);
  if (champ && champ.optimal_coin_tf) {
    await switchInterval(champ.optimal_coin_tf);
  }
}

async function loadSymbolChartAndBacktest(symbol, interval, fitRange = false) {
  document.getElementById('chart-symbol-title').textContent = symbol;
  clearFocusedTrade();

  const champInfo = (STATE.report?.coin_champions || []).find((c) => c.symbol === symbol);
  if (champInfo) {
    document.getElementById('chart-champ-badge').textContent =
      `🏆 趨勢王: ${champInfo.trend_champion_name} ⇄ 盤整王: ${champInfo.range_champion_name}`;
    document.getElementById('btn-coin-best-tf').textContent =
      `👑 本幣最佳時區: ${champInfo.optimal_coin_tf} (${fmtPct(champInfo.optimal_coin_tf_return_pct, 1)})`;
  }

  const [klRes, btRes] = await Promise.all([
    fetch(`/api/klines?symbol=${symbol}&interval=${interval}&limit=1000`).then((r) => r.json()),
    fetch(`/api/backtest_overlay?symbol=${symbol}&strategy=${STATE.overlayStrategy}&interval=${interval}&limit=1000`).then((r) => r.json()),
  ]);

  if (klRes.ok) {
    STATE.candles = klRes.candles || [];
    STATE.candleMap = {};
    STATE.candles.forEach((c) => { STATE.candleMap[c.time] = c; });
    STATE.indicators = klRes.indicators || {};

    if (klRes.latest_regime) {
      const lr = klRes.latest_regime;
      const regBadge = document.getElementById('chart-regime-badge');
      regBadge.className = `regime-pill ${lr.regime}`;
      regBadge.textContent = lr.regime === 'TREND'
        ? `${lr.regime_label} (ADX:${lr.adx} · 強度:${lr.regime_score})`
        : `${lr.regime_label} (CHOP:${lr.chop} · 震盪箱體)`;
    }

    const sampleP = STATE.candles.length ? STATE.candles[STATE.candles.length - 1].close : 100;
    let precision = 2;
    let minMove = 0.01;
    if (sampleP < 0.01) { precision = 6; minMove = 0.000001; }
    else if (sampleP < 1) { precision = 4; minMove = 0.0001; }
    else if (sampleP < 20) { precision = 3; minMove = 0.001; }

    STATE.candleSeries.applyOptions({
      priceFormat: { type: 'price', precision, minMove },
    });

    STATE.candleSeries.setData(STATE.candles);
    STATE.volumeSeries.setData(
      STATE.candles.map((c) => ({
        time: c.time,
        value: c.volume,
        color: c.close >= c.open ? 'rgba(16, 185, 129, 0.38)' : 'rgba(244, 63, 94, 0.38)',
      }))
    );

    applyOverlayIndicators();
    if (STATE.candles.length > 0) {
      const lastBar = STATE.candles[STATE.candles.length - 1];
      renderOhlcvReadout(lastBar);
      updateHeaderLivePrice(lastBar.close, champInfo?.price_change_pct);
    }
    if (fitRange && STATE.candles.length > 180) {
      const len = STATE.candles.length;
      STATE.chart.timeScale().setVisibleRange({
        from: STATE.candles[Math.max(0, len - 200)].time,
        to: STATE.candles[len - 1].time,
      });
    } else if (fitRange) {
      STATE.chart.timeScale().fitContent();
    }
  }

  if (btRes.ok && btRes.backtest) {
    STATE.currentBacktest = btRes.backtest;
    renderBacktestMarkersAndList();
  }

  connectBinanceKlineWS(symbol, interval);
}

function applyOverlayIndicators() {
  const ind = STATE.indicators || {};
  STATE.ema20Series.setData(STATE.showEMA ? (ind.ema20 || []) : []);
  STATE.ema50Series.setData(STATE.showEMA ? (ind.ema50 || []) : []);
  STATE.bbUpperSeries.setData(STATE.showBB ? (ind.bb_upper || []) : []);
  STATE.bbLowerSeries.setData(STATE.showBB ? (ind.bb_lower || []) : []);
  STATE.vwapSeries.setData(STATE.showVWAP ? (ind.vwap || []) : []);
}

/* ---------- 將雙盤回測進出場點位渲染至 K 線圖與側邊明細 ---------- */
function snapToCandleTime(targetSec) {
  const arr = STATE.candles;
  if (!arr || arr.length === 0) return targetSec;
  let lo = 0;
  let hi = arr.length - 1;
  let ans = arr[0].time;
  while (lo <= hi) {
    const mid = (lo + hi) >> 1;
    if (arr[mid].time <= targetSec) {
      ans = arr[mid].time;
      lo = mid + 1;
    } else {
      hi = mid - 1;
    }
  }
  return ans;
}

function renderBacktestMarkersAndList() {
  const bt = STATE.currentBacktest;
  if (!bt) return;

  const m = bt.metrics;
  const trades = bt.trades || [];
  const earliestCandleTime = STATE.candles.length ? STATE.candles[0].time : 0;

  const paramPairs = Object.entries(bt.params || {})
    .map(([k, v]) => `${k}=${v}`)
    .join(', ');
  document.getElementById('overlay-param-hint').textContent =
    `${bt.short_name} @ ${bt.interval} | 參數: { ${paramPairs} }`;

  document.getElementById('coin-bt-badge').textContent = `${bt.short_name} (${bt.interval})`;
  document.getElementById('coin-bt-summary').innerHTML = `
    <div>總報酬: <b class="${m.total_return_pct >= 0 ? 'pos' : 'neg'}">${fmtPct(m.total_return_pct, 2)}</b></div>
    <div>Sharpe: <b class="gold">${m.sharpe_ratio.toFixed(2)}</b></div>
    <div>勝率: <b>${m.win_rate_pct.toFixed(1)}%</b></div>
    <div>趨勢獲利: <b class="${m.trend_pnl_usd >= 0 ? 'cyan' : 'neg'}">${fmtMoney(m.trend_pnl_usd, 0)}</b></div>
    <div>盤整獲利: <b style="color:#c4b5fd;">${fmtMoney(m.range_pnl_usd, 0)}</b></div>
    <div>筆數: <b>${m.total_trades} 筆</b></div>
  `;

  if (STATE.showMarkers && STATE.candles.length > 0) {
    const markers = [];
    trades.forEach((t) => {
      if (t.exit_time < earliestCandleTime) return;
      const eTime = snapToCandleTime(t.entry_time);
      const xTime = snapToCandleTime(t.exit_time);
      const isLong = t.side === 'LONG';
      const isWin = t.pnl_usd >= 0;
      const regTag = t.regime_at_entry === 'TREND' ? '趨勢' : '盤整';

      if (t.entry_time >= earliestCandleTime) {
        markers.push({
          time: eTime,
          position: isLong ? 'belowBar' : 'aboveBar',
          color: isLong ? '#10b981' : '#f43f5e',
          shape: isLong ? 'arrowUp' : 'arrowDown',
          text: `[${regTag}]${isLong ? '多' : '空'}#${t.trade_id}`,
        });
      }

      markers.push({
        time: xTime,
        position: isLong ? 'aboveBar' : 'belowBar',
        color: isWin ? '#fbbf24' : '#fb7185',
        shape: 'circle',
        text: `出#${t.trade_id}(${fmtPct(t.pnl_pct, 1)})`,
      });
    });

    markers.sort((a, b) => a.time - b.time);
    STATE.candleSeries.setMarkers(markers);

    // 若當前標的有生效中之 4.5x ATR Chandelier Exit 吊燈止損價，直接標示於 K 線圖上
    if (STATE.FocusedStopLine) {
      try { STATE.candleSeries.removePriceLine(STATE.FocusedStopLine); } catch (_) {}
      STATE.FocusedStopLine = null;
    }
    if (bt.chandelier_stop && Number(bt.chandelier_stop) > 0) {
      STATE.FocusedStopLine = STATE.candleSeries.createPriceLine({
        price: Number(bt.chandelier_stop),
        color: '#f97316',
        lineWidth: 2,
        lineStyle: LightweightCharts.LineStyle.Dashed,
        axisLabelVisible: true,
        title: '4.5x ATR 吊燈止損 (STOP_MARKET)',
      });
    }
  } else {
    STATE.candleSeries.setMarkers([]);
  }

  const listEl = document.getElementById('coin-trades-list');
  if (trades.length === 0) {
    listEl.innerHTML = `<div style="padding:20px;text-align:center;color:var(--text-muted);">此時區與盤勢條件下暫無觸發交易紀錄</div>`;
    return;
  }

  const reversed = [...trades].reverse();
  listEl.innerHTML = reversed.map((t) => {
    const isWin = t.pnl_usd >= 0;
    const focused = STATE.focusedTradeId === t.trade_id ? 'focused' : '';
    const isTrend = t.regime_at_entry === 'TREND';
    const regBadge = isTrend
      ? `<span class="regime-pill TREND" style="font-size:9.5px;padding:1px 5px;">🔥趨勢盤</span>`
      : `<span class="regime-pill RANGE" style="font-size:9.5px;padding:1px 5px;">⚖️盤整盤</span>`;

    return `
      <div class="trade-item ${focused}" id="trade-card-${t.trade_id}" onclick="focusTradeOnChart(${t.trade_id})">
        <div class="trade-row-top mono">
          <div style="display:flex;align-items:center;gap:4px;flex-wrap:wrap;">
            <span class="side-pill ${t.side}">#${t.trade_id} ${t.side}</span>
            ${regBadge}
            <span style="font-size:10px;color:var(--gold);">${t.sub_strategy || ''}</span>
          </div>
          <div class="${isWin ? 'pos' : 'neg'}" style="font-weight:800;">
            ${fmtPct(t.pnl_pct, 2)} (${fmtMoney(t.pnl_usd, 1)})
          </div>
        </div>
        <div class="trade-prices mono">
          進: <b>${fmtPrice(t.entry_price)}</b> (${fmtTzDateTime(t.entry_time)}) →
          出: <b>${fmtPrice(t.exit_price)}</b> (${fmtTzDateTime(t.exit_time)})
        </div>
        <div class="trade-reason">
          📥 ${t.entry_reason} | 📤 <span style="color:#e2e8f0;">${t.exit_reason}</span>
        </div>
      </div>
    `;
  }).join('');
}

/* ---------- 點擊單筆交易聚焦 K 線並繪製價位線 ---------- */
function clearPriceLinesOnly() {
  STATE.priceLines.forEach((pl) => {
    try { STATE.candleSeries.removePriceLine(pl); } catch (_) {}
  });
  STATE.priceLines = [];
}

function clearFocusedTrade() {
  STATE.focusedTradeId = null;
  clearPriceLinesOnly();
  document.getElementById('selected-trade-banner').classList.remove('visible');
  document.querySelectorAll('.trade-item.focused').forEach((el) => el.classList.remove('focused'));
}

function focusTradeOnChart(tradeId) {
  const trades = STATE.currentBacktest?.trades || [];
  const t = trades.find((x) => x.trade_id === tradeId);
  if (!t || STATE.candles.length === 0) return;

  STATE.focusedTradeId = tradeId;
  document.querySelectorAll('.trade-item').forEach((el) => el.classList.remove('focused'));
  const card = document.getElementById(`trade-card-${tradeId}`);
  if (card) card.classList.add('focused');

  clearPriceLinesOnly();

  STATE.priceLines.push(
    STATE.candleSeries.createPriceLine({
      price: t.entry_price,
      color: '#00e5ff',
      lineWidth: 2,
      lineStyle: LightweightCharts.LineStyle.Solid,
      axisLabelVisible: true,
      title: `進場 #${t.trade_id} (${t.side})`,
    }),
    STATE.candleSeries.createPriceLine({
      price: t.exit_price,
      color: '#fbbf24',
      lineWidth: 2,
      lineStyle: LightweightCharts.LineStyle.Dashed,
      axisLabelVisible: true,
      title: `出場 #${t.trade_id} (${fmtPct(t.pnl_pct, 2)})`,
    }),
    STATE.candleSeries.createPriceLine({
      price: t.stop_loss,
      color: '#f43f5e',
      lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dotted,
      axisLabelVisible: true,
      title: '停損線 SL',
    }),
    STATE.candleSeries.createPriceLine({
      price: t.take_profit,
      color: '#10b981',
      lineWidth: 1,
      lineStyle: LightweightCharts.LineStyle.Dotted,
      axisLabelVisible: true,
      title: '停利目標 TP',
    })
  );

  const barSec = STATE.candles.length > 1 ? (STATE.candles[1].time - STATE.candles[0].time) : 3600;
  const padSec = Math.max(barSec * 24, (t.exit_time - t.entry_time) * 1.2);
  STATE.chart.timeScale().setVisibleRange({
    from: Math.max(STATE.candles[0].time, t.entry_time - padSec),
    to: Math.min(STATE.candles[STATE.candles.length - 1].time, t.exit_time + padSec),
  });

  const regTxt = t.regime_at_entry === 'TREND' ? '🔥趨勢盤' : '⚖️盤整盤';
  const banner = document.getElementById('selected-trade-banner');
  banner.classList.add('visible');
  document.getElementById('selected-trade-detail').innerHTML = `
    🎯 已聚焦 <b>#${t.trade_id} [${regTxt} · ${t.sub_strategy || ''} · ${t.side}]</b> |
    進場: <b>$${fmtPrice(t.entry_price)}</b> (${fmtTzDateTime(t.entry_time, true)}) →
    出場: <b>$${fmtPrice(t.exit_price)}</b> (${fmtTzDateTime(t.exit_time, true)}) |
    淨損益: <b class="${t.pnl_usd >= 0 ? 'pos' : 'neg'}">${fmtMoney(t.pnl_usd)} (${fmtPct(t.pnl_pct)})</b>
  `;
}

/* ---------- 工具列互動事件 ---------- */
document.querySelectorAll('.tf-btn').forEach((btn) => {
  btn.addEventListener('click', async () => {
    await switchInterval(btn.dataset.tf);
  });
});

function onTimezoneChange(val) {
  STATE.tzOffsetHours = Number(val);
  updateGlobalClocks();
  STATE.chart.applyOptions({
    localization: {
      timeFormatter: (timestamp) => `${fmtTzDateTime(timestamp, true)} (${getTzLabel()})`,
    },
    timeScale: {
      tickMarkFormatter: (time) => fmtTzDateTime(time, false),
    },
  });
  renderBacktestMarkersAndList();
  if (STATE.focusedTradeId !== null) {
    focusTradeOnChart(STATE.focusedTradeId);
  }
  renderEquityAndDrawdownCharts();
}

async function onOverlayStrategyChange(strategyId) {
  STATE.overlayStrategy = strategyId;
  clearFocusedTrade();
  const res = await fetch(
    `/api/backtest_overlay?symbol=${STATE.selectedSymbol}&strategy=${strategyId}&interval=${STATE.selectedInterval}&limit=1000`
  ).then((r) => r.json());
  if (res.ok && res.backtest) {
    STATE.currentBacktest = res.backtest;
    renderBacktestMarkersAndList();
  }
}

function toggleMarkers() {
  STATE.showMarkers = !STATE.showMarkers;
  document.getElementById('btn-show-markers').classList.toggle('active', STATE.showMarkers);
  renderBacktestMarkersAndList();
}

function toggleIndicator(which) {
  if (which === 'ema') {
    STATE.showEMA = !STATE.showEMA;
    document.getElementById('btn-ind-ema').classList.toggle('active', STATE.showEMA);
  } else if (which === 'bb') {
    STATE.showBB = !STATE.showBB;
    document.getElementById('btn-ind-bb').classList.toggle('active', STATE.showBB);
  } else if (which === 'vwap') {
    STATE.showVWAP = !STATE.showVWAP;
    document.getElementById('btn-ind-vwap').classList.toggle('active', STATE.showVWAP);
  }
  applyOverlayIndicators();
}

function resetChartZoom() {
  if (STATE.candles.length > 150) {
    const len = STATE.candles.length;
    STATE.chart.timeScale().setVisibleRange({
      from: STATE.candles[len - 150].time,
      to: STATE.candles[len - 1].time,
    });
  } else {
    STATE.chart.timeScale().fitContent();
  }
}

/* ---------- 串接幣安即時 WebSocket K線跳動串流 ---------- */
function connectBinanceKlineWS(symbol, interval) {
  if (STATE.klineWs) {
    try { STATE.klineWs.close(); } catch (_) {}
    STATE.klineWs = null;
  }

  const badge = document.getElementById('ws-status-badge');
  const streamUrl = `wss://stream.binance.com:9443/ws/${symbol.toLowerCase()}@kline_${interval}`;

  try {
    const ws = new WebSocket(streamUrl);
    STATE.klineWs = ws;

    ws.onopen = () => {
      badge.textContent = `● WebSocket 即時串流 (${symbol}@${interval})`;
      badge.style.color = '#34d399';
    };

    ws.onmessage = (evt) => {
      if (symbol !== STATE.selectedSymbol || interval !== STATE.selectedInterval) return;
      const msg = JSON.parse(evt.data);
      if (!msg.k) return;
      const k = msg.k;
      const prevBar = STATE.candles.length ? STATE.candles[STATE.candles.length - 1] : {};
      const bar = {
        time: Math.floor(k.t / 1000),
        open: parseFloat(k.o),
        high: parseFloat(k.h),
        low: parseFloat(k.l),
        close: parseFloat(k.c),
        volume: parseFloat(k.v),
        regime: prevBar.regime ?? 1,
        adx: prevBar.adx,
        chop: prevBar.chop,
      };

      STATE.candleSeries.update(bar);
      STATE.volumeSeries.update({
        time: bar.time,
        value: bar.volume,
        color: bar.close >= bar.open ? 'rgba(16, 185, 129, 0.42)' : 'rgba(244, 63, 94, 0.42)',
      });

      STATE.candleMap[bar.time] = bar;
      if (STATE.candles.length > 0 && STATE.candles[STATE.candles.length - 1].time === bar.time) {
        STATE.candles[STATE.candles.length - 1] = bar;
      } else if (STATE.candles.length > 0 && bar.time > STATE.candles[STATE.candles.length - 1].time) {
        STATE.candles.push(bar);
      }

      updateHeaderLivePrice(bar.close, null);
      const cardPriceEl = document.getElementById(`card-price-${symbol}`);
      if (cardPriceEl) cardPriceEl.textContent = fmtPrice(bar.close);
    };

    ws.onerror = () => {
      badge.textContent = '● REST 高頻輪詢盯盤模式';
      badge.style.color = '#fbbf24';
    };
  } catch (_) {
    badge.textContent = '● REST 輪詢盯盤模式';
  }
}

/* ---------- 總排行榜與前十大雙盤熱力矩陣 ---------- */
function renderLeaderboardTable() {
  const tbody = document.getElementById('leaderboard-tbody');
  const lb = STATE.report?.leaderboard || [];

  tbody.innerHTML = lb.map((row) => {
    const m = row.metrics;
    const bm = row.baseline_metrics || {};
    const imp = row.improvement;
    const hiCls = row.id === STATE.kpiScopeId ? 'highlight-row' : '';
    const medal = row.arena_rank === 1 ? '🥇' : row.arena_rank === 2 ? '🥈' : row.arena_rank === 3 ? '🥉' : `#${row.arena_rank}`;
    const regPill = row.is_ensemble
      ? `<span class="v-chip gold-chip" style="padding:1px 7px;font-size:10.5px;">👑 雙盤自動切換</span>`
      : row.regime_type === 'TREND'
      ? `<span class="regime-pill TREND">🔥 趨勢盤</span>`
      : `<span class="regime-pill RANGE">⚖️ 盤整盤</span>`;

    return `
      <tr class="${hiCls}" onclick="selectKpiScope('${row.id}')">
        <td>
          <span style="margin-right:6px;">${medal}</span>
          <span class="strat-dot" style="background:${row.color};"></span>
          <b>${row.name}</b>
        </td>
        <td>${regPill}</td>
        <td style="font-weight:700;">${fmtMoney(m.final_equity, 0)}</td>
        <td class="${(bm.total_return_pct || 0) >= 0 ? 'pos' : 'neg'}">${fmtPct(bm.total_return_pct || 0, 2)}</td>
        <td class="${m.total_return_pct >= 0 ? 'pos' : 'neg'}" style="font-weight:800;">${fmtPct(m.total_return_pct, 2)}</td>
        <td class="${imp.return_delta_pct >= 0 ? 'gold' : 'neg'}">${fmtPct(imp.return_delta_pct, 2)}</td>
        <td class="${m.cagr_pct >= 0 ? 'pos' : 'neg'}">${fmtPct(m.cagr_pct, 1)}</td>
        <td class="gold" style="font-weight:700;">${m.sharpe_ratio.toFixed(2)}</td>
        <td>${m.sortino_ratio.toFixed(2)}</td>
        <td class="neg">-${m.max_drawdown_pct.toFixed(2)}%</td>
        <td>${m.win_rate_pct.toFixed(1)}%</td>
        <td class="${m.profit_factor >= 1.5 ? 'pos' : ''}">${m.profit_factor.toFixed(2)}</td>
        <td>${m.payoff_ratio.toFixed(2)}</td>
        <td>${m.total_trades}</td>
        <td style="color:var(--text-secondary);">$${m.total_fees_usd.toFixed(0)}</td>
      </tr>
    `;
  }).join('');
}

function heatBg(retPct, isChamp) {
  const v = Number(retPct || 0);
  let bg = 'rgba(148, 163, 184, 0.08)';
  if (v >= 20) bg = 'rgba(16, 185, 129, 0.36)';
  else if (v >= 8) bg = 'rgba(16, 185, 129, 0.24)';
  else if (v >= 2) bg = 'rgba(16, 185, 129, 0.14)';
  else if (v < -4) bg = 'rgba(244, 63, 94, 0.28)';
  else if (v < 0) bg = 'rgba(244, 63, 94, 0.14)';
  const border = isChamp ? 'border: 1.5px solid #fbbf24;' : '';
  return `background:${bg};${border}`;
}

function renderHeatmapTable() {
  const metas = STATE.report?.strategies_meta || [];
  const champs = STATE.report?.coin_champions || [];
  const theadRow = document.getElementById('heatmap-thead-row');

  theadRow.innerHTML = `
    <th>幣種 / 當前盤勢</th>
    <th>單幣最適時區</th>
    <th>雙盤切換報酬</th>
    ${metas.map((s) => `<th>${s.regime_type === 'TREND' ? '🔥' : '⚖️'} ${s.short_name}</th>`).join('')}
  `;

  const tbody = document.getElementById('heatmap-tbody');
  tbody.innerHTML = champs.map((c) => {
    const cells = metas.map((s) => {
      const st = c.all_strategies[s.id] || {};
      const isChamp = c.trend_champion_id === s.id || c.range_champion_id === s.id;
      const ret = Number(st.total_return_pct || 0);
      return `
        <td class="heat-cell ${ret >= 0 ? 'pos' : 'neg'}" style="${heatBg(ret, isChamp)}"
            onclick="jumpToCoinAndStrategy('${c.symbol}', '${s.id}')">
          ${isChamp ? '★ ' : ''}${fmtPct(ret, 1)}
        </td>
      `;
    }).join('');

    const regTag = c.current_regime === 'TREND'
      ? `<span class="regime-pill TREND" style="font-size:10px;">🔥趨勢</span>`
      : `<span class="regime-pill RANGE" style="font-size:10px;">⚖️盤整</span>`;

    return `
      <tr>
        <td onclick="selectSymbol('${c.symbol}')">
          <span style="color:var(--text-muted);">#${c.rank}</span>
          <b style="color:#fff;margin:0 4px;">${c.symbol}</b>
          ${regTag}
        </td>
        <td class="gold" onclick="selectSymbol('${c.symbol}'); switchInterval('${c.optimal_coin_tf}');">
          👑 ${c.optimal_coin_tf} (${fmtPct(c.optimal_coin_tf_return_pct, 1)})
        </td>
        <td class="${c.metrics.total_return_pct >= 0 ? 'pos' : 'neg'}" style="font-weight:800;"
            onclick="jumpToCoinAndStrategy('${c.symbol}', 'regime_dual_switch')">
          ${fmtPct(c.metrics.total_return_pct, 2)}
        </td>
        ${cells}
      </tr>
    `;
  }).join('');
}

async function jumpToCoinAndStrategy(symbol, strategyId) {
  STATE.selectedSymbol = symbol;
  STATE.overlayStrategy = strategyId;
  document.getElementById('overlay-strategy-select').value = strategyId;
  if (window.innerWidth <= 920) {
    switchMobileTab('chart');
  }
  renderTop10Strip();
  await loadSymbolChartAndBacktest(symbol, STATE.selectedInterval, true);
  document.getElementById('kline-container').scrollIntoView({ behavior: 'smooth', block: 'center' });
}

/* ---------- Chart.js 淨值曲線、回撤、盈虧分佈與時區對比圖 ---------- */
function toggleEquityComparisonMode() {
  STATE.eqComparePreOpt = !STATE.eqComparePreOpt;
  document.getElementById('btn-eq-mode').textContent = STATE.eqComparePreOpt
    ? '切換：返回雙盤與八策略競爭曲線'
    : '切換：檢視自我優化前後對比';
  renderEquityAndDrawdownCharts();
}

function renderEquityAndDrawdownCharts() {
  const lb = STATE.report?.leaderboard || [];
  if (!lb.length) return;

  const refSeries = lb[0].equity_series || [];
  const labels = refSeries.map((pt) => fmtTzDateTime(pt.time, false));

  let eqDatasets = [];
  if (STATE.eqComparePreOpt) {
    lb.filter((r) => !r.is_ensemble).slice(0, 4).forEach((row) => {
      eqDatasets.push({
        label: `${row.short_name} (優化後)`,
        data: (row.equity_series || []).map((p) => p.equity),
        borderColor: row.color,
        borderWidth: 2.2,
        pointRadius: 0,
        tension: 0.2,
      });
      eqDatasets.push({
        label: `${row.short_name} (優化前)`,
        data: (row.baseline_equity_series || []).map((p) => p.equity),
        borderColor: row.color,
        borderDash: [5, 5],
        borderWidth: 1.2,
        pointRadius: 0,
        tension: 0.2,
      });
    });
  } else {
    lb.slice(0, 7).forEach((row) => {
      eqDatasets.push({
        label: `${row.is_ensemble ? '👑 ' : ''}${row.short_name} (${fmtPct(row.metrics.total_return_pct, 1)})`,
        data: (row.equity_series || []).map((p) => p.equity),
        borderColor: row.color,
        borderWidth: row.is_ensemble ? 3.0 : 1.6,
        pointRadius: 0,
        tension: 0.2,
      });
    });
    eqDatasets.push({
      label: '前十大等權買進持有基準',
      data: refSeries.map((p) => p.benchmark),
      borderColor: 'rgba(148, 163, 184, 0.5)',
      borderDash: [4, 4],
      borderWidth: 1.3,
      pointRadius: 0,
      tension: 0.2,
    });
  }

  if (STATE.equityChartInst) STATE.equityChartInst.destroy();
  STATE.equityChartInst = new Chart(document.getElementById('equityChart'), {
    type: 'line',
    data: { labels, datasets: eqDatasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#cbd5e1', boxWidth: 11, font: { size: 11 } } },
      },
      scales: {
        x: { ticks: { color: '#64748b', maxTicksLimit: 8 }, grid: { color: 'rgba(148,163,184,0.06)' } },
        y: {
          ticks: { color: '#94a3b8', callback: (v) => '$' + (v / 1000).toFixed(0) + 'k' },
          grid: { color: 'rgba(148,163,184,0.08)' },
        },
      },
    },
  });

  const ddDatasets = lb.slice(0, 6).map((row) => ({
    label: row.short_name,
    data: (row.equity_series || []).map((p) => p.drawdown_pct),
    borderColor: row.color,
    backgroundColor: row.color + '18',
    fill: row.is_ensemble,
    borderWidth: row.is_ensemble ? 2.2 : 1.4,
    pointRadius: 0,
    tension: 0.2,
  }));

  if (STATE.ddChartInst) STATE.ddChartInst.destroy();
  STATE.ddChartInst = new Chart(document.getElementById('drawdownChart'), {
    type: 'line',
    data: { labels, datasets: ddDatasets },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: '#cbd5e1', boxWidth: 10, font: { size: 11 } } },
      },
      scales: {
        x: { ticks: { color: '#64748b', maxTicksLimit: 7 }, grid: { color: 'rgba(148,163,184,0.06)' } },
        y: {
          max: 0.5,
          ticks: { color: '#94a3b8', callback: (v) => v.toFixed(1) + '%' },
          grid: { color: 'rgba(148,163,184,0.08)' },
        },
      },
    },
  });
}

function renderPnlAndTfCompareCharts() {
  const dist = STATE.report?.pnl_distribution || [];
  if (STATE.pnlChartInst) STATE.pnlChartInst.destroy();
  STATE.pnlChartInst = new Chart(document.getElementById('pnlDistChart'), {
    type: 'bar',
    data: {
      labels: dist.map((d) => d.bucket),
      datasets: [{
        label: '交易筆數',
        data: dist.map((d) => d.count),
        backgroundColor: dist.map((d) => d.is_positive ? 'rgba(16, 185, 129, 0.72)' : 'rgba(244, 63, 94, 0.72)'),
        borderRadius: 4,
      }],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: { legend: { display: false } },
      scales: {
        x: { ticks: { color: '#94a3b8', font: { size: 10 } }, grid: { display: false } },
        y: { ticks: { color: '#94a3b8' }, grid: { color: 'rgba(148,163,184,0.08)' } },
      },
    },
  });

  // 四大時區 (15m / 30m / 1h / 4h) 報酬率與夏普率對比圖
  const tfOrder = ['15m', '30m', '1h', '4h'];
  const tfMap = {};
  (STATE.report?.timeframe_postmortem || []).forEach((r) => { tfMap[r.interval] = r; });
  const orderedTf = tfOrder.filter((k) => tfMap[k]).map((k) => tfMap[k]);

  if (STATE.tfChartInst) STATE.tfChartInst.destroy();
  STATE.tfChartInst = new Chart(document.getElementById('tfCompareChart'), {
    type: 'bar',
    data: {
      labels: orderedTf.map((r) => r.rank === 1 ? `👑 ${r.interval}` : r.interval),
      datasets: [
        {
          label: '雙盤總報酬率 (%)',
          data: orderedTf.map((r) => r.total_return_pct),
          backgroundColor: orderedTf.map((r) => r.rank === 1 ? 'rgba(251, 191, 36, 0.82)' : 'rgba(0, 229, 255, 0.55)'),
          borderRadius: 5,
        },
        {
          label: '日換算夏普比率 (Sharpe)',
          data: orderedTf.map((r) => r.sharpe_ratio),
          backgroundColor: 'rgba(167, 139, 250, 0.65)',
          borderRadius: 5,
        },
      ],
    },
    options: {
      responsive: true,
      maintainAspectRatio: false,
      plugins: {
        legend: { labels: { color: '#cbd5e1', boxWidth: 11, font: { size: 11 } } },
      },
      scales: {
        x: { ticks: { color: '#e2e8f0', font: { weight: 'bold' } }, grid: { display: false } },
        y: { ticks: { color: '#94a3b8' }, grid: { color: 'rgba(148,163,184,0.08)' } },
      },
    },
  });
}

/* ---------- 雙盤自動交易機器人狀態與即時盤勢雷達 ---------- */
function renderBotSection() {
  const b = STATE.bot;
  if (!b) return;

  const toggleBtn = document.getElementById('btn-toggle-bot');
  toggleBtn.className = b.is_running ? 'btn btn-success' : 'btn btn-danger';
  document.getElementById('bot-state-text').textContent = b.is_running
    ? `BingX 雙帳號運行中 (${b.mode || 'DRY_RUN'})`
    : '雙帳號已暫停 (/pause)';

  document.getElementById('bot-account-summary').innerHTML = `
    合併總淨值: <b>${fmtMoney(b.total_equity)}</b>
    (<span class="${b.total_return_pct >= 0 ? 'pos' : 'neg'}">${fmtPct(b.total_return_pct)}</span>) |
    帳號一(PodA): <b>${fmtMoney(b.account_a_equity ?? 500)}</b> |
    帳號二(PodB2): <b>${fmtMoney(b.account_b_equity ?? 500)}</b> |
    未實現: <b class="${b.unrealized_pnl >= 0 ? 'pos' : 'neg'}">${fmtMoney(b.unrealized_pnl)}</b>
  `;
  document.getElementById('bot-scan-counter').textContent = `累計自動巡檢: ${b.scan_count} 次`;

  const radarBody = document.getElementById('radar-tbody');
  radarBody.innerHTML = (b.signal_radar || []).map((r) => {
    const consCls = r.consensus.includes('多') ? 'pos' : r.consensus.includes('空') ? 'neg' : '';
    return `
      <tr onclick="selectSymbol('${r.symbol}')">
        <td><b>${r.symbol}</b></td>
        <td><span class="regime-pill ${r.regime}" style="font-size:10px;">${r.regime_label}</span></td>
        <td style="color:${r.active_color};font-weight:700;">${r.active_strategy_name}</td>
        <td class="gold">👑 ${r.optimal_tf}</td>
        <td class="${consCls}" style="font-weight:700;">${r.consensus}</td>
      </tr>
    `;
  }).join('');

  const posBody = document.getElementById('bot-positions-tbody');
  const openPos = b.open_positions || [];
  if (openPos.length === 0) {
    posBody.innerHTML = `
      <tr>
        <td colspan="9" style="text-align:center;padding:22px;color:var(--text-secondary);">
          目前空手等待趨勢盤/盤整盤高勝率訊號觸發中（每 ${b.scan_interval_sec} 秒自動診斷前十大幣種盤勢）
        </td>
      </tr>
    `;
  } else {
    posBody.innerHTML = openPos.map((p) => `
      <tr onclick="selectSymbol('${p.symbol}')">
        <td>
          <b>${p.symbol}</b>
          <span class="side-pill ${p.side}" style="margin-left:4px;">${p.side}</span>
        </td>
        <td><b>[${p.regime_mode || '雙盤'}]</b> ${p.strategy_name}</td>
        <td class="gold">${p.interval || '--'}</td>
        <td>$${fmtPrice(p.entry_price)}</td>
        <td>$${fmtPrice(p.mark_price)}</td>
        <td>$${p.margin_usd.toLocaleString()}</td>
        <td><span class="neg">${fmtPrice(p.stop_loss)}</span> / <span class="pos">${fmtPrice(p.take_profit)}</span></td>
        <td class="${p.unrealized_pnl_usd >= 0 ? 'pos' : 'neg'}" style="font-weight:700;">
          ${fmtMoney(p.unrealized_pnl_usd)} (${fmtPct(p.unrealized_pnl_pct)})
        </td>
        <td>
          <button class="btn btn-danger" style="padding:3px 8px;font-size:11px;"
                  onclick="event.stopPropagation(); closeBotPosition('${p.symbol}')">平倉</button>
        </td>
      </tr>
    `).join('');
  }

  const logEl = document.getElementById('bot-log-list');
  logEl.innerHTML = (b.logs || []).map((lg) => `
    <div class="log-entry ${lg.level}">
      <span style="color:var(--text-muted);">[${lg.time}]</span>
      <b style="color:var(--cyan);">[${lg.symbol}]</b>
      <span>${lg.message}</span>
    </div>
  `).join('');
}

async function toggleBotEngine() {
  const res = await fetch('/api/bot/toggle', { method: 'POST' }).then((r) => r.json());
  if (res.ok) {
    STATE.bot = res.bot;
    renderBotSection();
  }
}

async function forceScanNow() {
  const res = await fetch('/api/bot/scan', { method: 'POST' }).then((r) => r.json());
  if (res.ok) {
    STATE.bot = res.bot;
    renderBotSection();
  }
}

async function closeBotPosition(symbol) {
  const res = await fetch('/api/bot/close', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ symbol }),
  }).then((r) => r.json());
  if (res.ok) {
    STATE.bot = res.status;
    renderBotSection();
  }
}

async function triggerKillAll() {
  if (!confirm('確定要執行緊急全平 (/kill_all) 嗎？這將立即清空帳號一與帳號二所有持倉並暫停開新倉！')) {
    return;
  }
  const res = await fetch('/api/bot/kill_all', { method: 'POST' }).then((r) => r.json());
  if (res.ok) {
    STATE.bot = res.status;
    renderBotSection();
  }
}

async function triggerReoptimize() {
  const btn = document.getElementById('btn-reopt');
  const origTxt = btn.textContent;
  btn.disabled = true;
  btn.textContent = '⏳ 正在跨時區覆盤優化...';
  try {
    const res = await fetch('/api/reoptimize', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ interval: 'auto' }),
    }).then((r) => r.json());
    if (res.ok) {
      STATE.report = res.report;
      STATE.bot = res.bot;
      STATE.selectedInterval = STATE.report.optimal_interval || '1h';
      syncTimeframeButtons(STATE.selectedInterval);
      renderVerdictBanner();
      renderTop10Strip();
      renderKpiScopeTabs();
      renderKpiCards();
      renderTimeframeAndSessionTables();
      renderSplitRegimeLeaderboards();
      renderLeaderboardTable();
      renderHeatmapTable();
      renderEquityAndDrawdownCharts();
      renderPnlAndTfCompareCharts();
      renderBotSection();
      await loadSymbolChartAndBacktest(STATE.selectedSymbol, STATE.selectedInterval, true);
    }
  } finally {
    btn.disabled = false;
    btn.textContent = origTxt;
  }
}

/* ---------- PWA 手機分頁導覽、掃碼安裝與 Telegram 即時推播綁定 ---------- */
let deferredInstallPrompt = null;

window.addEventListener('beforeinstallprompt', (e) => {
  e.preventDefault();
  deferredInstallPrompt = e;
  const btn = document.getElementById('btn-pwa-install');
  if (btn) btn.style.display = 'inline-flex';
});

async function installPwaApp() {
  if (!deferredInstallPrompt) return;
  deferredInstallPrompt.prompt();
  await deferredInstallPrompt.userChoice;
  deferredInstallPrompt = null;
  document.getElementById('btn-pwa-install').style.display = 'none';
}

function switchMobileTab(tabId) {
  STATE.mobileTab = tabId;
  document.querySelectorAll('.m-tab').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tab === tabId);
  });

  const settingsHub = document.getElementById('settings-hub');
  if (tabId === 'settings') {
    settingsHub.style.display = 'grid';
  } else if (window.innerWidth <= 920) {
    settingsHub.style.display = 'none';
  }

  document.querySelectorAll('[data-msec]').forEach((sec) => {
    sec.classList.toggle('msec-active', sec.dataset.msec === tabId);
  });

  // 切換回圖表分頁時，確保 Canvas 重新計算寬高
  setTimeout(() => {
    if (tabId === 'chart' && STATE.chart) {
      const container = document.getElementById('kline-container');
      STATE.chart.applyOptions({
        width: container.clientWidth,
        height: container.clientHeight,
      });
    } else if (tabId === 'arena') {
      if (STATE.equityChartInst) STATE.equityChartInst.resize();
      if (STATE.ddChartInst) STATE.ddChartInst.resize();
    } else if (tabId === 'postmortem') {
      if (STATE.pnlChartInst) STATE.pnlChartInst.resize();
      if (STATE.tfChartInst) STATE.tfChartInst.resize();
    }
  }, 40);
}

function openSettingsPanel() {
  if (window.innerWidth <= 920) {
    switchMobileTab('settings');
    window.scrollTo({ top: 0, behavior: 'smooth' });
  } else {
    const hub = document.getElementById('settings-hub');
    const isHidden = hub.style.display === 'none';
    hub.style.display = isHidden ? 'grid' : 'none';
    if (isHidden) {
      hub.scrollIntoView({ behavior: 'smooth', block: 'start' });
    }
  }
}

function closeSettingsDesktop() {
  if (window.innerWidth <= 920) {
    switchMobileTab('chart');
  } else {
    document.getElementById('settings-hub').style.display = 'none';
  }
}

function renderTelegramAndQrHub() {
  const tg = STATE.telegram || {};
  const badge = document.getElementById('tg-conn-badge');
  if (tg.configured && tg.enabled) {
    badge.textContent = `● 已啟用推播 (已發送 ${tg.sent_count || 0} 則)`;
    badge.style.background = 'rgba(16, 185, 129, 0.18)';
    badge.style.color = '#34d399';
    badge.style.borderColor = 'rgba(16, 185, 129, 0.4)';
  } else if (tg.configured) {
    badge.textContent = '⏸ 已暫停推播';
    badge.style.background = 'rgba(251, 191, 36, 0.16)';
    badge.style.color = '#fbbf24';
  } else {
    badge.textContent = '尚未綁定';
    badge.style.background = 'rgba(148, 163, 184, 0.18)';
    badge.style.color = '#cbd5e1';
  }

  const tokInput = document.getElementById('tg-token-input');
  const cidInput = document.getElementById('tg-chatid-input');
  if (tg.masked_token && !tokInput.value) {
    tokInput.placeholder = `已儲存 Token (${tg.masked_token})，留空即保留原設定`;
  }
  if (tg.chat_id && !cidInput.value) {
    cidInput.value = tg.chat_id;
  }
  document.getElementById('tg-enable-chk').checked = tg.enabled !== false;
  document.getElementById('tg-open-chk').checked = tg.notify_on_open !== false;
  document.getElementById('tg-close-chk').checked = tg.notify_on_close !== false;

  // 若在 localhost 開啟，優先顯示區網 IP 方便同 Wi-Fi 手機直接掃碼測試；若在雲端網址開啟則顯示雲端 HTTPS 網址
  const isLocalhost = window.location.hostname === '127.0.0.1' || window.location.hostname === 'localhost';
  const targetUrl = isLocalhost ? (STATE.lanUrl || window.location.origin) : window.location.origin;
  document.getElementById('current-app-url').textContent = targetUrl;
  document.getElementById('app-qr-img').src =
    `https://api.qrserver.com/v1/create-qr-code/?size=160x160&margin=4&data=${encodeURIComponent(targetUrl)}`;
}

function setTgBannerMsg(text, isOk = true) {
  const el = document.getElementById('tg-status-msg');
  el.innerHTML = text;
  el.style.borderColor = isOk ? 'rgba(16, 185, 129, 0.45)' : 'rgba(244, 63, 94, 0.5)';
  el.style.color = isOk ? '#a7f3d0' : '#fecdd3';
}

async function autoDetectTelegramChatId() {
  const token = document.getElementById('tg-token-input').value.trim();
  setTgBannerMsg('🔍 正在向 Telegram 查詢最近對話紀錄...', true);
  const res = await fetch('/api/telegram/detect_chat_id', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ bot_token: token }),
  }).then((r) => r.json());

  if (res.ok && res.info?.chat_id) {
    document.getElementById('tg-chatid-input').value = res.info.chat_id;
    STATE.telegram = res.telegram;
    renderTelegramAndQrHub();
    setTgBannerMsg(`✅ ${res.message}`, true);
  } else {
    setTgBannerMsg(`⚠️ ${res.message || '自動偵測失敗'}`, false);
  }
}

async function saveTelegramConfig() {
  const payload = {
    bot_token: document.getElementById('tg-token-input').value.trim() || null,
    chat_id: document.getElementById('tg-chatid-input').value.trim(),
    enabled: document.getElementById('tg-enable-chk').checked,
    notify_on_open: document.getElementById('tg-open-chk').checked,
    notify_on_close: document.getElementById('tg-close-chk').checked,
  };
  const res = await fetch('/api/telegram/config', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }).then((r) => r.json());

  if (res.ok) {
    STATE.telegram = res.telegram;
    document.getElementById('tg-token-input').value = '';
    renderTelegramAndQrHub();
    setTgBannerMsg('✅ Telegram 推播設定已儲存！當雙盤策略觸發進場或停利/停損時將自動推播至你的手機。', true);
  }
}

async function sendTelegramTest() {
  const payload = {
    bot_token: document.getElementById('tg-token-input').value.trim() || null,
    chat_id: document.getElementById('tg-chatid-input').value.trim() || null,
  };
  setTgBannerMsg('📨 正在發送測試通知到你的手機 Telegram...', true);
  const res = await fetch('/api/telegram/test', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }).then((r) => r.json());

  if (res.telegram) {
    STATE.telegram = res.telegram;
    renderTelegramAndQrHub();
  }
  setTgBannerMsg(res.ok ? `🎉 ${res.message} 請查看手機 Telegram！` : `❌ ${res.message}`, res.ok);
}

async function pollLiveTelemetry() {
  try {
    const [tRes, bRes] = await Promise.all([
      fetch('/api/tickers').then((r) => r.json()),
      fetch('/api/bot/status').then((r) => r.json()),
    ]);
    if (tRes.ok && tRes.tickers) {
      renderTop10Strip(tRes.tickers);
    }
    if (bRes.ok && bRes.bot) {
      STATE.bot = bRes.bot;
      if (bRes.telegram) {
        STATE.telegram = bRes.telegram;
        renderTelegramAndQrHub();
      }
      renderBotSection();
    }
  } catch (_) {}
}

window.addEventListener('DOMContentLoaded', async () => {
  if ('serviceWorker' in navigator) {
    navigator.serviceWorker.register('/sw.js').catch(() => {});
  }
  updateGlobalClocks();
  setInterval(updateGlobalClocks, 1000);

  initKlineChart();
  await loadOverview();
  setInterval(pollLiveTelemetry, 6000);
});
