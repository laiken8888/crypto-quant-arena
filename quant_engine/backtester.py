from __future__ import annotations

import math
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from .strategies import (
    STRATEGY_CATALOG,
    attach_regime_features,
    generate_dual_regime_signals,
    generate_signals,
)

INTERVAL_BARS_PER_YEAR: Dict[str, float] = {
    "1m": 365.0 * 24.0 * 60.0,
    "5m": 365.0 * 24.0 * 12.0,
    "15m": 365.0 * 24.0 * 4.0,
    "30m": 365.0 * 24.0 * 2.0,
    "1h": 365.0 * 24.0,
    "4h": 365.0 * 6.0,
    "1d": 365.0,
}


def run_backtest(
    df: pd.DataFrame,
    symbol: str,
    strategy_id: str,
    params: Dict[str, Any],
    interval: str = "1h",
    initial_capital: float = 10000.0,
    fee_rate: float = 0.0004,
    slippage_rate: float = 0.0002,
    risk_per_trade: float = 0.022,
    max_alloc_pct: float = 0.95,
    include_details: bool = True,
    precomputed_sig_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    高速逐根 K 棒模擬回測引擎（支援單一趨勢/盤整策略，以及雙盤自適應切換策略 `regime_dual_switch`）
    """
    n = len(df)
    if n < 50:
        return _empty_result(symbol, strategy_id, params, initial_capital)

    work_df = attach_regime_features(df)
    if precomputed_sig_df is not None:
        sig_df = precomputed_sig_df
    elif strategy_id == "regime_dual_switch":
        sig_df = generate_dual_regime_signals(
            work_df,
            trend_strategy_id=params["trend_strategy_id"],
            trend_params=params["trend_params"],
            range_strategy_id=params["range_strategy_id"],
            range_params=params["range_params"],
        )
    else:
        sig_df = generate_signals(work_df, strategy_id, params)

    times = work_df["time_sec"].to_numpy(dtype=np.int64)
    opens = work_df["open"].to_numpy(dtype=float)
    highs = work_df["high"].to_numpy(dtype=float)
    lows = work_df["low"].to_numpy(dtype=float)
    closes = work_df["close"].to_numpy(dtype=float)
    regimes = work_df["_regime"].to_numpy(dtype=int)

    entry_sigs = sig_df["entry_signal"].to_numpy(dtype=int)
    exit_longs = sig_df["exit_long"].to_numpy(dtype=bool)
    exit_shorts = sig_df["exit_short"].to_numpy(dtype=bool)
    atrs = sig_df["atr"].to_numpy(dtype=float)
    entry_tags = sig_df["entry_tag"].to_numpy(dtype=object)
    exit_tags = sig_df["exit_tag"].to_numpy(dtype=object)

    has_dynamic_sl = "sl_atr" in sig_df.columns
    sl_arr = sig_df["sl_atr"].to_numpy(dtype=float) if has_dynamic_sl else np.full(n, float(params.get("sl_atr", 2.0)))
    tp_arr = sig_df["tp_atr"].to_numpy(dtype=float) if has_dynamic_sl else np.full(n, float(params.get("tp_atr", 4.2)))
    tr_arr = sig_df["trail_atr"].to_numpy(dtype=float) if has_dynamic_sl else np.full(n, float(params.get("trail_atr", 2.2)))
    sub_strat_arr = (
        sig_df["sub_strategy"].to_numpy(dtype=object)
        if "sub_strategy" in sig_df.columns
        else np.full(n, STRATEGY_CATALOG.get(strategy_id, {}).get("short_name", strategy_id), dtype=object)
    )

    equity = initial_capital
    equity_curve = np.full(n, initial_capital, dtype=float)

    pos_side = 0
    pos_qty = 0.0
    pos_notional = 0.0
    entry_price = 0.0
    entry_idx = 0
    entry_time = 0
    entry_fee = 0.0
    stop_loss = 0.0
    take_profit = 0.0
    active_trail_mult = 2.2
    highest_since_entry = 0.0
    lowest_since_entry = 0.0
    cur_entry_reason = ""
    cur_entry_regime = "TREND"
    cur_sub_strat = ""
    trailing_armed = False

    trades: List[Dict[str, Any]] = []
    total_fees = 0.0
    bars_in_market = 0
    cooldown_until_idx = 0

    for i in range(1, n):
        bar_high = highs[i]
        bar_low = lows[i]
        bar_close = closes[i]
        bar_open = opens[i]
        bar_atr = max(atrs[i], bar_close * 0.002)

        if pos_side != 0:
            bars_in_market += 1
            exit_triggered = False
            raw_exit_price = bar_close
            exit_reason = ""
            was_stop_loss = False

            if pos_side == 1:
                if bar_low <= stop_loss:
                    exit_triggered = True
                    raw_exit_price = min(bar_open, stop_loss) if bar_open < stop_loss else stop_loss
                    is_profit_lock = trailing_armed and stop_loss > entry_price
                    exit_reason = "移動停利鎖盈" if is_profit_lock else "觸及ATR停損 (SL)"
                    was_stop_loss = not is_profit_lock
                elif bar_high >= take_profit:
                    exit_triggered = True
                    raw_exit_price = max(bar_open, take_profit) if bar_open > take_profit else take_profit
                    exit_reason = "觸及目標停利 (TP)"
                elif exit_longs[i] or entry_sigs[i] == -1:
                    exit_triggered = True
                    raw_exit_price = bar_close
                    exit_reason = "反向訊號平倉" if entry_sigs[i] == -1 else str(exit_tags[i] or "策略出場訊號")
                else:
                    highest_since_entry = max(highest_since_entry, bar_high)
                    if (highest_since_entry - entry_price) >= 1.45 * bar_atr:
                        trailing_armed = True
                        trail_stop = highest_since_entry - active_trail_mult * bar_atr
                        if trail_stop > stop_loss:
                            stop_loss = trail_stop
            else:
                if bar_high >= stop_loss:
                    exit_triggered = True
                    raw_exit_price = max(bar_open, stop_loss) if bar_open > stop_loss else stop_loss
                    is_profit_lock = trailing_armed and stop_loss < entry_price
                    exit_reason = "移動停利鎖盈" if is_profit_lock else "觸及ATR停損 (SL)"
                    was_stop_loss = not is_profit_lock
                elif bar_low <= take_profit:
                    exit_triggered = True
                    raw_exit_price = min(bar_open, take_profit) if bar_open < take_profit else take_profit
                    exit_reason = "觸及目標停利 (TP)"
                elif exit_shorts[i] or entry_sigs[i] == 1:
                    exit_triggered = True
                    raw_exit_price = bar_close
                    exit_reason = "反向訊號平倉" if entry_sigs[i] == 1 else str(exit_tags[i] or "策略出場訊號")
                else:
                    lowest_since_entry = min(lowest_since_entry, bar_low)
                    if (entry_price - lowest_since_entry) >= 1.45 * bar_atr:
                        trailing_armed = True
                        trail_stop = lowest_since_entry + active_trail_mult * bar_atr
                        if trail_stop < stop_loss:
                            stop_loss = trail_stop

            if exit_triggered:
                exec_exit = raw_exit_price * (1.0 - slippage_rate * pos_side)
                exit_notional = pos_qty * exec_exit
                exit_fee = exit_notional * fee_rate
                gross_pnl = (exec_exit - entry_price) * pos_qty * pos_side
                net_pnl = gross_pnl - entry_fee - exit_fee
                pnl_pct = (net_pnl / pos_notional) * 100.0 if pos_notional > 0 else 0.0

                equity += net_pnl
                total_fees += entry_fee + exit_fee

                if include_details:
                    trades.append({
                        "trade_id": len(trades) + 1,
                        "symbol": symbol,
                        "strategy_id": strategy_id,
                        "sub_strategy": cur_sub_strat,
                        "regime_at_entry": cur_entry_regime,
                        "side": "LONG" if pos_side == 1 else "SHORT",
                        "entry_idx": int(entry_idx),
                        "exit_idx": int(i),
                        "entry_time": int(entry_time),
                        "exit_time": int(times[i]),
                        "entry_price": round(float(entry_price), 6),
                        "exit_price": round(float(exec_exit), 6),
                        "stop_loss": round(float(stop_loss), 6),
                        "take_profit": round(float(take_profit), 6),
                        "size_usd": round(float(pos_notional), 2),
                        "qty": round(float(pos_qty), 6),
                        "pnl_usd": round(float(net_pnl), 2),
                        "pnl_pct": round(float(pnl_pct), 3),
                        "fee_usd": round(float(entry_fee + exit_fee), 2),
                        "bars_held": int(i - entry_idx),
                        "entry_reason": cur_entry_reason,
                        "exit_reason": exit_reason,
                    })
                else:
                    trades.append({
                        "side": "LONG" if pos_side == 1 else "SHORT",
                        "regime_at_entry": cur_entry_regime,
                        "entry_time": int(entry_time),
                        "pnl_usd": float(net_pnl),
                        "pnl_pct": float(pnl_pct),
                        "bars_held": int(i - entry_idx),
                    })

                pos_side = 0
                pos_qty = 0.0
                pos_notional = 0.0
                trailing_armed = False
                if was_stop_loss:
                    cooldown_until_idx = i + 2

        if pos_side == 0 and i >= cooldown_until_idx and entry_sigs[i] != 0 and equity > initial_capital * 0.15:
            sig = int(entry_sigs[i])
            exec_entry = bar_close * (1.0 + slippage_rate * sig)
            sl_m = float(sl_arr[i])
            tp_m = float(tp_arr[i])
            active_trail_mult = float(tr_arr[i])

            stop_dist = sl_m * bar_atr
            stop_pct = max(stop_dist / exec_entry, 0.0035)

            risk_budget = equity * risk_per_trade
            desired_notional = risk_budget / stop_pct
            pos_notional = min(equity * max_alloc_pct, desired_notional)
            pos_qty = pos_notional / exec_entry
            entry_fee = pos_notional * fee_rate

            pos_side = sig
            entry_price = exec_entry
            entry_idx = i
            entry_time = int(times[i])
            cur_entry_reason = str(entry_tags[i] or ("多方訊號" if sig == 1 else "空方訊號"))
            cur_entry_regime = "TREND" if regimes[i] == 1 else "RANGE"
            cur_sub_strat = str(sub_strat_arr[i])
            trailing_armed = False

            if sig == 1:
                stop_loss = exec_entry - stop_dist
                take_profit = exec_entry + tp_m * bar_atr
                highest_since_entry = bar_high
            else:
                stop_loss = exec_entry + stop_dist
                take_profit = exec_entry - tp_m * bar_atr
                lowest_since_entry = bar_low

        if pos_side != 0:
            unrealized = (bar_close - entry_price) * pos_qty * pos_side - entry_fee
            equity_curve[i] = max(0.0, equity + unrealized)
        else:
            equity_curve[i] = max(0.0, equity)

    trend_bars = int(np.sum(regimes == 1))
    trend_ratio_pct = round(trend_bars / max(n, 1) * 100.0, 1)

    metrics = compute_performance_metrics(
        equity_curve=equity_curve,
        times=times,
        closes=closes,
        trades=trades,
        initial_capital=initial_capital,
        interval=interval,
        bars_in_market=bars_in_market,
        total_fees=total_fees,
        trend_ratio_pct=trend_ratio_pct,
    )

    result: Dict[str, Any] = {
        "symbol": symbol,
        "strategy_id": strategy_id,
        "interval": interval,
        "params": params,
        "metrics": metrics,
    }
    if include_details:
        step = max(1, n // 450)
        sampled_indices = list(range(0, n, step))
        if sampled_indices[-1] != n - 1:
            sampled_indices.append(n - 1)

        peak = np.maximum.accumulate(equity_curve)
        dd_series = np.where(peak > 0, (equity_curve - peak) / peak * 100.0, 0.0)

        result["equity_series"] = [
            {
                "time": int(times[idx]),
                "equity": round(float(equity_curve[idx]), 2),
                "drawdown_pct": round(float(dd_series[idx]), 3),
                "benchmark": round(float(initial_capital * (closes[idx] / max(closes[0], 1e-9))), 2),
                "regime": int(regimes[idx]),
            }
            for idx in sampled_indices
        ]
        result["full_equity"] = equity_curve.tolist()
        result["full_times"] = times.tolist()
        result["trades"] = trades

    return result


def compute_performance_metrics(
    equity_curve: np.ndarray,
    times: np.ndarray,
    closes: np.ndarray,
    trades: List[Dict[str, Any]],
    initial_capital: float,
    interval: str = "1h",
    bars_in_market: int = 0,
    total_fees: float = 0.0,
    trend_ratio_pct: float = 50.0,
) -> Dict[str, Any]:
    """計算機構級量化交易統計指標（含趨勢盤 vs 盤整盤交易表現拆解）"""
    n = len(equity_curve)
    final_equity = float(equity_curve[-1]) if n > 0 else initial_capital
    total_return_pct = ((final_equity - initial_capital) / initial_capital) * 100.0

    bnh_return_pct = ((float(closes[-1]) - float(closes[0])) / max(float(closes[0]), 1e-9)) * 100.0 if n > 1 else 0.0
    alpha_pct = total_return_pct - bnh_return_pct

    bars_per_year = INTERVAL_BARS_PER_YEAR.get(interval, 8760.0)
    years = max(n / bars_per_year, 1.0 / 365.0)
    if final_equity > 0 and initial_capital > 0:
        cagr_pct = ((final_equity / initial_capital) ** (1.0 / years) - 1.0) * 100.0
        cagr_pct = max(-99.9, min(cagr_pct, 9999.0))
    else:
        cagr_pct = -100.0

    bars_per_day = max(1, int(round(bars_per_year / 365.0)))
    if n >= bars_per_day * 5:
        day_eq = equity_curve[::bars_per_day]
        if (n - 1) % bars_per_day != 0:
            day_eq = np.append(day_eq, equity_curve[-1])
        prev_eq = np.maximum(day_eq[:-1], 1e-9)
        period_rets = np.diff(day_eq) / prev_eq
        ann_factor = math.sqrt(365.0)
    else:
        prev_eq = np.maximum(equity_curve[:-1], 1e-9)
        period_rets = np.diff(equity_curve) / prev_eq
        ann_factor = math.sqrt(bars_per_year)

    mean_ret = float(np.mean(period_rets)) if len(period_rets) > 0 else 0.0
    std_ret = float(np.std(period_rets, ddof=1)) if len(period_rets) > 1 else 0.0
    sharpe = (mean_ret / std_ret) * ann_factor if std_ret > 1e-12 else 0.0

    downside = np.minimum(period_rets, 0.0)
    down_std = float(np.sqrt(np.mean(downside ** 2))) if len(downside) > 1 else 0.0
    sortino = (mean_ret / down_std) * ann_factor if down_std > 1e-12 else sharpe

    peak = np.maximum.accumulate(equity_curve)
    dd = np.where(peak > 0, (peak - equity_curve) / peak * 100.0, 0.0)
    max_dd_pct = float(np.max(dd)) if len(dd) > 0 else 0.0

    max_dd_dur = 0
    cur_dur = 0
    for d_val in dd:
        if d_val > 0.01:
            cur_dur += 1
            if cur_dur > max_dd_dur:
                max_dd_dur = cur_dur
        else:
            cur_dur = 0

    calmar = (cagr_pct / max_dd_pct) if max_dd_pct > 0.05 else (cagr_pct if cagr_pct > 0 else 0.0)

    total_trades = len(trades)
    if total_trades > 0:
        pnls_usd = [float(t["pnl_usd"]) for t in trades]
        pnls_pct = [float(t["pnl_pct"]) for t in trades]
        wins = [p for p in pnls_usd if p > 0]
        losses = [p for p in pnls_usd if p <= 0]
        wins_pct = [p for p in pnls_pct if p > 0]
        losses_pct = [p for p in pnls_pct if p <= 0]

        win_rate = (len(wins) / total_trades) * 100.0
        gross_profit = sum(wins)
        gross_loss = abs(sum(losses))
        profit_factor = (gross_profit / gross_loss) if gross_loss > 1e-6 else (9.99 if gross_profit > 0 else 0.0)
        avg_win_pct = float(np.mean(wins_pct)) if wins_pct else 0.0
        avg_loss_pct = abs(float(np.mean(losses_pct))) if losses_pct else 0.0
        payoff_ratio = (avg_win_pct / avg_loss_pct) if avg_loss_pct > 1e-6 else (9.99 if avg_win_pct > 0 else 0.0)
        expectancy_pct = float(np.mean(pnls_pct))
        best_trade_pct = float(max(pnls_pct))
        worst_trade_pct = float(min(pnls_pct))
        avg_bars = float(np.mean([t.get("bars_held", 1) for t in trades]))

        long_list = [t for t in trades if t["side"] == "LONG"]
        short_list = [t for t in trades if t["side"] == "SHORT"]
        long_wr = (sum(1 for t in long_list if t["pnl_usd"] > 0) / len(long_list) * 100.0) if long_list else 0.0
        short_wr = (sum(1 for t in short_list if t["pnl_usd"] > 0) / len(short_list) * 100.0) if short_list else 0.0

        trend_t = [t for t in trades if t.get("regime_at_entry") == "TREND"]
        range_t = [t for t in trades if t.get("regime_at_entry") == "RANGE"]
        trend_pnl_usd = sum(float(t["pnl_usd"]) for t in trend_t)
        range_pnl_usd = sum(float(t["pnl_usd"]) for t in range_t)
        trend_wr = (sum(1 for t in trend_t if t["pnl_usd"] > 0) / len(trend_t) * 100.0) if trend_t else 0.0
        range_wr = (sum(1 for t in range_t if t["pnl_usd"] > 0) / len(range_t) * 100.0) if range_t else 0.0

        max_win_streak = 0
        max_loss_streak = 0
        cur_w = 0
        cur_l = 0
        for p in pnls_usd:
            if p > 0:
                cur_w += 1
                cur_l = 0
                max_win_streak = max(max_win_streak, cur_w)
            else:
                cur_l += 1
                cur_w = 0
                max_loss_streak = max(max_loss_streak, cur_l)
    else:
        win_rate = 0.0
        profit_factor = 0.0
        payoff_ratio = 0.0
        expectancy_pct = 0.0
        best_trade_pct = 0.0
        worst_trade_pct = 0.0
        avg_bars = 0.0
        long_list = []
        short_list = []
        long_wr = 0.0
        short_wr = 0.0
        trend_t = []
        range_t = []
        trend_pnl_usd = 0.0
        range_pnl_usd = 0.0
        trend_wr = 0.0
        range_wr = 0.0
        max_win_streak = 0
        max_loss_streak = 0

    exposure_pct = (bars_in_market / max(n, 1)) * 100.0

    pf_clamped = min(profit_factor, 4.0)
    calmar_clamped = max(-3.0, min(calmar, 8.0))
    trade_validity = 1.0 if total_trades >= 5 else (total_trades / 5.0)
    fitness_score = (
        sharpe * 16.0
        + calmar_clamped * 4.0
        + (pf_clamped - 1.0) * 14.0
        + total_return_pct * 0.55
        - max_dd_pct * 0.90
    ) * trade_validity

    return {
        "initial_capital": round(initial_capital, 2),
        "final_equity": round(final_equity, 2),
        "net_profit_usd": round(final_equity - initial_capital, 2),
        "total_return_pct": round(total_return_pct, 2),
        "cagr_pct": round(cagr_pct, 2),
        "benchmark_return_pct": round(bnh_return_pct, 2),
        "alpha_pct": round(alpha_pct, 2),
        "sharpe_ratio": round(sharpe, 2),
        "sortino_ratio": round(sortino, 2),
        "calmar_ratio": round(min(calmar, 99.9), 2),
        "max_drawdown_pct": round(max_dd_pct, 2),
        "max_dd_duration_bars": int(max_dd_dur),
        "win_rate_pct": round(win_rate, 2),
        "profit_factor": round(min(profit_factor, 99.9), 2),
        "payoff_ratio": round(min(payoff_ratio, 99.9), 2),
        "expectancy_pct": round(expectancy_pct, 3),
        "total_trades": int(total_trades),
        "long_trades": int(len(long_list)),
        "short_trades": int(len(short_list)),
        "long_win_rate_pct": round(long_wr, 2),
        "short_win_rate_pct": round(short_wr, 2),
        "trend_trades": int(len(trend_t)),
        "range_trades": int(len(range_t)),
        "trend_pnl_usd": round(trend_pnl_usd, 2),
        "range_pnl_usd": round(range_pnl_usd, 2),
        "trend_win_rate_pct": round(trend_wr, 2),
        "range_win_rate_pct": round(range_wr, 2),
        "trend_regime_ratio_pct": trend_ratio_pct,
        "range_regime_ratio_pct": round(100.0 - trend_ratio_pct, 1),
        "avg_bars_held": round(avg_bars, 1),
        "best_trade_pct": round(best_trade_pct, 2),
        "worst_trade_pct": round(worst_trade_pct, 2),
        "max_win_streak": int(max_win_streak),
        "max_loss_streak": int(max_loss_streak),
        "exposure_pct": round(exposure_pct, 1),
        "total_fees_usd": round(total_fees, 2),
        "fitness_score": round(fitness_score, 2),
        "period_start": int(times[0]) if n > 0 else 0,
        "period_end": int(times[-1]) if n > 0 else 0,
        "bars_count": int(n),
    }


def _empty_result(symbol: str, strategy_id: str, params: Dict[str, Any], initial_capital: float) -> Dict[str, Any]:
    return {
        "symbol": symbol,
        "strategy_id": strategy_id,
        "params": params,
        "metrics": {
            "initial_capital": initial_capital,
            "final_equity": initial_capital,
            "net_profit_usd": 0.0,
            "total_return_pct": 0.0,
            "cagr_pct": 0.0,
            "benchmark_return_pct": 0.0,
            "alpha_pct": 0.0,
            "sharpe_ratio": 0.0,
            "sortino_ratio": 0.0,
            "calmar_ratio": 0.0,
            "max_drawdown_pct": 0.0,
            "max_dd_duration_bars": 0,
            "win_rate_pct": 0.0,
            "profit_factor": 0.0,
            "payoff_ratio": 0.0,
            "expectancy_pct": 0.0,
            "total_trades": 0,
            "long_trades": 0,
            "short_trades": 0,
            "long_win_rate_pct": 0.0,
            "short_win_rate_pct": 0.0,
            "trend_trades": 0,
            "range_trades": 0,
            "trend_pnl_usd": 0.0,
            "range_pnl_usd": 0.0,
            "trend_win_rate_pct": 0.0,
            "range_win_rate_pct": 0.0,
            "trend_regime_ratio_pct": 50.0,
            "range_regime_ratio_pct": 50.0,
            "avg_bars_held": 0.0,
            "best_trade_pct": 0.0,
            "worst_trade_pct": 0.0,
            "max_win_streak": 0,
            "max_loss_streak": 0,
            "exposure_pct": 0.0,
            "total_fees_usd": 0.0,
            "fitness_score": -999.0,
            "period_start": 0,
            "period_end": 0,
            "bars_count": 0,
        },
        "equity_series": [],
        "full_equity": [],
        "full_times": [],
        "trades": [],
    }
