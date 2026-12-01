from __future__ import annotations

from typing import Any, Dict, List

import numpy as np
import pandas as pd


def wilder_atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    """計算 Wilder 真實波動幅度均值 (ATR)"""
    high = df["high"].astype(float)
    low = df["low"].astype(float)
    close = df["close"].astype(float)
    prev_close = close.shift(1)
    tr = pd.concat(
        [
            high - low,
            (high - prev_close).abs(),
            (low - prev_close).abs(),
        ],
        axis=1,
    ).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False, min_periods=period).mean().bfill()


def compute_trend_breakout_state(
    df_4h: pd.DataFrame,
    symbol: str,
    breakout_period: int = 120,
    atr_period: int = 14,
    chandelier_mult: float = 4.5,
) -> Dict[str, Any]:
    """
    帳號一引擎一核心訊號：4H 120 期唐奇安通道突破 + 4.5x ATR Chandelier Exit 棘輪吊燈止損。
    - 多頭突破：收盤突破前 120 根最高價進場；止損價 = 進場後最高價 - 4.5 * ATR (只升不降)
    - 空頭突破：收盤跌破前 120 根最低價進場；止損價 = 進場後最低價 + 4.5 * ATR (只降不升)
    回傳當前最新持倉方向、精確 Chandelier 止損價與歷史進出場紀錄（供 K 線圖疊加檢視）。
    """
    n = len(df_4h)
    if n < breakout_period + 5:
        last_p = float(df_4h["close"].iloc[-1]) if n > 0 else 0.0
        return {
            "symbol": symbol,
            "side": 0,
            "side_label": "FLAT",
            "entry_price": 0.0,
            "entry_time": 0,
            "chandelier_stop": 0.0,
            "atr": 0.0,
            "donchian_high": last_p,
            "donchian_low": last_p,
            "last_price": last_p,
            "trades": [],
            "stop_series": [],
        }

    highs = df_4h["high"].to_numpy(dtype=float)
    lows = df_4h["low"].to_numpy(dtype=float)
    opens = df_4h["open"].to_numpy(dtype=float)
    closes = df_4h["close"].to_numpy(dtype=float)
    times = (
        df_4h["time_sec"].to_numpy(dtype=np.int64)
        if "time_sec" in df_4h.columns
        else (df_4h["open_time"].to_numpy(dtype=np.int64) // 1000)
    )

    atr_s = wilder_atr(df_4h, period=atr_period).to_numpy(dtype=float)
    don_hi = pd.Series(highs).shift(1).rolling(breakout_period, min_periods=breakout_period).max().to_numpy(dtype=float)
    don_lo = pd.Series(lows).shift(1).rolling(breakout_period, min_periods=breakout_period).min().to_numpy(dtype=float)

    pos = 0
    entry_p = 0.0
    entry_t = 0
    entry_idx = 0
    peak_hi = 0.0
    trough_lo = 0.0
    stop_p = 0.0

    trades: List[Dict[str, Any]] = []
    stop_series: List[Dict[str, Any]] = []

    for i in range(breakout_period, n):
        hi = highs[i]
        lo = lows[i]
        op = opens[i]
        cl = closes[i]
        cur_atr = max(atr_s[i], cl * 0.002)

        # 先檢查既有部位是否觸發 Chandelier Exit 止損
        if pos == 1:
            if lo <= stop_p:
                exit_p = min(op, stop_p) if op < stop_p else stop_p
                pnl_pct = ((exit_p - entry_p) / entry_p - 0.0008) * 100.0
                trades.append({
                    "trade_id": len(trades) + 1,
                    "symbol": symbol,
                    "side": "LONG",
                    "regime_at_entry": "TREND",
                    "sub_strategy": "4H-120突破",
                    "entry_time": int(entry_t),
                    "exit_time": int(times[i]),
                    "entry_price": round(entry_p, 6),
                    "exit_price": round(exit_p, 6),
                    "stop_loss": round(stop_p, 6),
                    "take_profit": round(entry_p + 9.0 * cur_atr, 6),
                    "pnl_pct": round(pnl_pct, 3),
                    "pnl_usd": round(pnl_pct * 1.25, 2),
                    "bars_held": int(i - entry_idx),
                    "entry_reason": f"突破4H-{breakout_period}期高點",
                    "exit_reason": f"觸及{chandelier_mult}x ATR吊燈止損",
                })
                pos = 0
            else:
                peak_hi = max(peak_hi, hi)
                new_stop = peak_hi - chandelier_mult * cur_atr
                if new_stop > stop_p:
                    stop_p = new_stop
        elif pos == -1:
            if hi >= stop_p:
                exit_p = max(op, stop_p) if op > stop_p else stop_p
                pnl_pct = ((entry_p - exit_p) / entry_p - 0.0008) * 100.0
                trades.append({
                    "trade_id": len(trades) + 1,
                    "symbol": symbol,
                    "side": "SHORT",
                    "regime_at_entry": "TREND",
                    "sub_strategy": "4H-120突破",
                    "entry_time": int(entry_t),
                    "exit_time": int(times[i]),
                    "entry_price": round(entry_p, 6),
                    "exit_price": round(exit_p, 6),
                    "stop_loss": round(stop_p, 6),
                    "take_profit": round(max(0.0001, entry_p - 9.0 * cur_atr), 6),
                    "pnl_pct": round(pnl_pct, 3),
                    "pnl_usd": round(pnl_pct * 1.25, 2),
                    "bars_held": int(i - entry_idx),
                    "entry_reason": f"跌破4H-{breakout_period}期低點",
                    "exit_reason": f"觸及{chandelier_mult}x ATR吊燈止損",
                })
                pos = 0
            else:
                trough_lo = min(trough_lo, lo)
                new_stop = trough_lo + chandelier_mult * cur_atr
                if new_stop < stop_p:
                    stop_p = new_stop

        # 空手時檢查 120 期通道突破進場
        if pos == 0 and np.isfinite(don_hi[i]) and np.isfinite(don_lo[i]):
            if cl > don_hi[i]:
                pos = 1
                entry_p = cl
                entry_t = int(times[i])
                entry_idx = i
                peak_hi = hi
                stop_p = peak_hi - chandelier_mult * cur_atr
            elif cl < don_lo[i]:
                pos = -1
                entry_p = cl
                entry_t = int(times[i])
                entry_idx = i
                trough_lo = lo
                stop_p = trough_lo + chandelier_mult * cur_atr

        if pos != 0:
            stop_series.append({"time": int(times[i]), "value": round(stop_p, 6), "side": pos})

    return {
        "symbol": symbol,
        "side": pos,
        "side_label": "LONG" if pos == 1 else ("SHORT" if pos == -1 else "FLAT"),
        "entry_price": round(entry_p, 6) if pos != 0 else 0.0,
        "entry_time": int(entry_t) if pos != 0 else 0,
        "chandelier_stop": round(stop_p, 6) if pos != 0 else 0.0,
        "atr": round(float(atr_s[-1]), 6),
        "donchian_high": round(float(don_hi[-1]), 6) if np.isfinite(don_hi[-1]) else float(closes[-1]),
        "donchian_low": round(float(don_lo[-1]), 6) if np.isfinite(don_lo[-1]) else float(closes[-1]),
        "last_price": float(closes[-1]),
        "trades": trades,
        "stop_series": stop_series[-250:],
    }
