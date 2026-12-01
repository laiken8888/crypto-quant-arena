from __future__ import annotations

from typing import Tuple
import numpy as np
import pandas as pd


def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()

def sma(series: pd.Series, period: int) -> pd.Series:
    return series.rolling(window=period, min_periods=period).mean()

def true_range(df: pd.DataFrame) -> pd.Series:
    high, low, prev_close = df["high"], df["low"], df["close"].shift(1)
    return pd.concat([high - low, (high - prev_close).abs(), (low - prev_close).abs()], axis=1).max(axis=1)

def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    return true_range(df).ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()

def rsi(series: pd.Series, period: int = 14) -> pd.Series:
    delta = series.diff()
    avg_gain = delta.clip(lower=0.0).ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    avg_loss = (-delta).clip(lower=0.0).ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean()
    rs = avg_gain / avg_loss.replace(0.0, np.nan)
    return (100.0 - (100.0 / (1.0 + rs))).fillna(50.0)

def stoch_rsi(series: pd.Series, rsi_period: int = 14, stoch_period: int = 14, smooth_k: int = 3) -> pd.Series:
    r = rsi(series, rsi_period)
    lo, hi = r.rolling(window=stoch_period, min_periods=4).min(), r.rolling(window=stoch_period, min_periods=4).max()
    return (((r - lo) / (hi - lo).replace(0.0, np.nan) * 100.0).fillna(50.0)).rolling(window=smooth_k, min_periods=1).mean()

def adx(df: pd.DataFrame, period: int = 14) -> Tuple[pd.Series, pd.Series, pd.Series]:
    up_move, down_move = df["high"].diff(), -df["low"].diff()
    plus_dm = np.where((up_move > down_move) & (up_move > 0), up_move, 0.0)
    minus_dm = np.where((down_move > up_move) & (down_move > 0), down_move, 0.0)
    atr_val = atr(df, period).replace(0.0, np.nan)
    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr_val
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr_val
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di).replace(0.0, np.nan)
    return dx.ewm(alpha=1.0 / period, min_periods=period, adjust=False).mean().fillna(0.0), plus_di.fillna(0.0), minus_di.fillna(0.0)

def choppiness_index(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr_sum = true_range(df).rolling(window=period, min_periods=period).sum()
    hl = (df["high"].rolling(window=period, min_periods=period).max() - df["low"].rolling(window=period, min_periods=period).min()).replace(0.0, np.nan)
    return (100.0 * np.log10((tr_sum / hl).clip(lower=1.0)) / np.log10(float(period))).fillna(55.0).clip(0.0, 100.0)

def efficiency_ratio(series: pd.Series, period: int = 16) -> pd.Series:
    return ((series - series.shift(period)).abs() / series.diff().abs().rolling(window=period, min_periods=period).sum().replace(0.0, np.nan)).fillna(0.2).clip(0.0, 1.0)

def classify_market_regime(df: pd.DataFrame) -> pd.DataFrame:
    adx_val, plus_di, minus_di = adx(df, period=14)
    chop_val = choppiness_index(df, period=14)
    er_val = efficiency_ratio(df["close"], period=16)
    raw = 0.36 * ((adx_val - 12.0) / 24.0 * 100.0).clip(0.0, 100.0) + 0.34 * ((62.0 - chop_val) / 24.0 * 100.0).clip(0.0, 100.0) + 0.30 * (er_val / 0.45 * 100.0).clip(0.0, 100.0)
    s_arr = ema(raw, 3).fillna(45.0).to_numpy(dtype=float)
    n = len(df)
    reg = np.zeros(n, dtype=int)
    cur = 1 if (n > 0 and s_arr[0] >= 50.0) else 0
    for i in range(n):
        if cur == 0 and s_arr[i] >= 51.5:
            cur = 1
        elif cur == 1 and s_arr[i] <= 46.0:
            cur = 0
        reg[i] = cur
    return pd.DataFrame({"regime": reg, "regime_score": np.round(s_arr, 2), "adx": adx_val, "plus_di": plus_di, "minus_di": minus_di, "chop": chop_val, "er": er_val}, index=df.index)

def supertrend(df: pd.DataFrame, period: int = 10, multiplier: float = 3.0) -> Tuple[pd.Series, pd.Series]:
    n = len(df)
    high, low, close = df["high"].to_numpy(float), df["low"].to_numpy(float), df["close"].to_numpy(float)
    atr_arr = atr(df, period).bfill().fillna(0.0).to_numpy(float)
    hl2 = (high + low) * 0.5
    basic_u, basic_l = hl2 + multiplier * atr_arr, hl2 - multiplier * atr_arr
    final_u, final_l, direction, st_line = np.copy(basic_u), np.copy(basic_l), np.ones(n, dtype=int), np.copy(basic_l)
    for i in range(1, n):
        final_u[i] = basic_u[i] if (basic_u[i] < final_u[i - 1] or close[i - 1] > final_u[i - 1]) else final_u[i - 1]
        final_l[i] = basic_l[i] if (basic_l[i] > final_l[i - 1] or close[i - 1] < final_l[i - 1]) else final_l[i - 1]
        direction[i] = 1 if (direction[i - 1] == -1 and close[i] > final_u[i - 1]) else (-1 if (direction[i - 1] == 1 and close[i] < final_l[i - 1]) else direction[i - 1])
        st_line[i] = final_l[i] if direction[i] == 1 else final_u[i]
    return pd.Series(st_line, index=df.index), pd.Series(direction, index=df.index)

def bollinger_bands(series: pd.Series, period: int = 20, std_mult: float = 2.0) -> Tuple[pd.Series, pd.Series, pd.Series]:
    mid = sma(series, period)
    std = series.rolling(window=period, min_periods=period).std(ddof=0)
    return mid, mid + std_mult * std, mid - std_mult * std

def keltner_channels(df: pd.DataFrame, period: int = 20, atr_mult: float = 1.5) -> Tuple[pd.Series, pd.Series, pd.Series]:
    mid, a = ema(df["close"], period), atr(df, period)
    return mid, mid + atr_mult * a, mid - atr_mult * a

def macd(series: pd.Series, fast: int = 12, slow: int = 26, signal: int = 9) -> Tuple[pd.Series, pd.Series, pd.Series]:
    m_line = ema(series, fast) - ema(series, slow)
    s_line = ema(m_line, signal)
    return m_line, s_line, m_line - s_line

def rolling_vwap(df: pd.DataFrame, window: int = 24) -> pd.Series:
    pv = ((df["high"] + df["low"] + df["close"]) / 3.0) * df["volume"]
    return (pv.rolling(window=window, min_periods=1).sum() / df["volume"].rolling(window=window, min_periods=1).sum().replace(0.0, np.nan)).bfill()

def vwap_zscore(df: pd.DataFrame, window: int = 24) -> Tuple[pd.Series, pd.Series]:
    vwap = rolling_vwap(df, window=window)
    diff = df["close"] - vwap
    return vwap, (diff / diff.rolling(window=window, min_periods=8).std(ddof=0).replace(0.0, np.nan)).fillna(0.0)
