from __future__ import annotations

from typing import Any, Dict, List

import numpy as np
import pandas as pd

from .indicators import (
    atr,
    bollinger_bands,
    classify_market_regime,
    ema,
    keltner_channels,
    macd,
    rolling_vwap,
    rsi,
    sma,
    stoch_rsi,
    supertrend,
    vwap_zscore,
)


def attach_regime_features(df: pd.DataFrame) -> pd.DataFrame:
    """預先計算並掛載市場狀態（趨勢盤 vs 盤整盤）與基礎 ATR 欄位，大幅加速多時區千組參數優化"""
    if "_regime_ready" in df.columns:
        return df
    out = df.copy()
    reg_df = classify_market_regime(out)
    out["_atr14"] = atr(out, 14).bfill().fillna(out["close"] * 0.01)
    out["_regime"] = reg_df["regime"]  # 1 = TREND (趨勢盤), 0 = RANGE (盤整盤)
    out["_regime_score"] = reg_df["regime_score"]
    out["_adx"] = reg_df["adx"]
    out["_plus_di"] = reg_df["plus_di"]
    out["_minus_di"] = reg_df["minus_di"]
    out["_chop"] = reg_df["chop"]
    out["_er"] = reg_df["er"]
    out["_regime_ready"] = 1
    return out


# 八大專業量化策略：分為「趨勢盤競爭池 (TREND, 4支)」與「盤整盤競爭池 (RANGE, 4支)」
STRATEGY_CATALOG: Dict[str, Dict[str, Any]] = {
    # ===================== 🔥 趨勢盤競爭賽區 (TREND REGIME ARENA) =====================
    "trend_supertrend": {
        "id": "trend_supertrend",
        "regime_type": "TREND",
        "name": "超級趨勢回踩動能策略",
        "short_name": "Supertrend 回踩",
        "style": "趨勢盤 · 波段追蹤",
        "color": "#00e5ff",
        "description": "【趨勢盤專用】僅於市場判定為趨勢盤時啟動，利用 ATR Supertrend 多空翻轉與 EMA20 回踩轉強切入波段主升/主跌浪。",
        "default_params": {
            "st_period": 10,
            "st_mult": 2.8,
            "adx_min": 20,
            "sl_atr": 2.2,
            "tp_atr": 5.2,
            "trail_atr": 2.5,
        },
        "param_grid": [
            {"st_period": p, "st_mult": m, "adx_min": a, "sl_atr": sl, "tp_atr": tp, "trail_atr": round(m * 0.9, 2)}
            for p in (8, 12)
            for m in (2.3, 3.1)
            for a in (19, 24)
            for sl, tp in ((2.0, 4.8), (2.6, 6.4))
        ],
    },
    "trend_donchian": {
        "id": "trend_donchian",
        "regime_type": "TREND",
        "name": "海龜通道防誘多突破策略",
        "short_name": "Donchian 突破",
        "style": "趨勢盤 · 量價突破",
        "color": "#f59e0b",
        "description": "【趨勢盤專用】於趨勢啟動期突破 N 根唐奇安高低點通道且溫和放量時順大勢追擊，嚴格過濾異常巨幅插針誘多 K 棒。",
        "default_params": {
            "entry_len": 24,
            "exit_len": 12,
            "vol_mult": 1.15,
            "trend_ema": 80,
            "sl_atr": 2.2,
            "tp_atr": 5.6,
            "trail_atr": 2.6,
        },
        "param_grid": [
            {
                "entry_len": el,
                "exit_len": max(8, el // 2),
                "vol_mult": vm,
                "trend_ema": 75,
                "sl_atr": sl,
                "tp_atr": tp,
                "trail_atr": round(sl * 1.15, 2),
            }
            for el in (18, 28, 42)
            for vm in (1.05, 1.3)
            for sl, tp in ((2.0, 5.0), (2.6, 6.8))
        ],
    },
    "trend_ema_macd": {
        "id": "trend_ema_macd",
        "regime_type": "TREND",
        "name": "雙均線順勢回踩脈衝策略",
        "short_name": "EMA+MACD 脈衝",
        "style": "趨勢盤 · 均線共振",
        "color": "#10b981",
        "description": "【趨勢盤專用】在快慢 EMA 多空發散結構中，等待價格回踩快線支撐/壓力並伴隨 MACD 柱狀體動能二次放大時順勢加碼。",
        "default_params": {
            "fast_ema": 14,
            "slow_ema": 42,
            "macd_sig": 9,
            "sl_atr": 2.0,
            "tp_atr": 4.8,
            "trail_atr": 2.3,
        },
        "param_grid": [
            {
                "fast_ema": fe,
                "slow_ema": se,
                "macd_sig": ms,
                "sl_atr": sl,
                "tp_atr": tp,
                "trail_atr": round(sl * 1.1, 2),
            }
            for fe, se in ((10, 30), (14, 42), (20, 56))
            for ms in (7, 10)
            for sl, tp in ((1.9, 4.4), (2.5, 6.0))
        ],
    },
    "trend_orderflow": {
        "id": "trend_orderflow",
        "regime_type": "TREND",
        "name": "主動訂單流擠壓推進策略",
        "short_name": "OrderFlow 推進",
        "style": "趨勢盤 · 主力吃單",
        "color": "#fb7185",
        "description": "【趨勢盤專用】結合幣安真實主動買盤吃單佔比（Taker Buy Ratio）失衡、波動率壓縮突破與滾動 VWAP，追蹤主力資金單邊點火。",
        "default_params": {
            "sq_len": 20,
            "vwap_len": 24,
            "taker_thr": 0.54,
            "sl_atr": 2.0,
            "tp_atr": 5.0,
            "trail_atr": 2.3,
        },
        "param_grid": [
            {
                "sq_len": slen,
                "vwap_len": vw,
                "taker_thr": tk,
                "sl_atr": sl,
                "tp_atr": tp,
                "trail_atr": round(sl * 1.1, 2),
            }
            for slen in (16, 24)
            for vw in (24, 48)
            for tk in (0.53, 0.57)
            for sl, tp in ((1.9, 4.4), (2.5, 5.8))
        ],
    },

    # ===================== ⚖️ 盤整盤競爭賽區 (RANGE REGIME ARENA) =====================
    "range_bollinger_rsi": {
        "id": "range_bollinger_rsi",
        "regime_type": "RANGE",
        "name": "布林極值均值回歸策略",
        "short_name": "Bollinger+RSI 回歸",
        "style": "盤整盤 · 軌道高拋低吸",
        "color": "#a78bfa",
        "description": "【盤整盤專用】於震盪盤整期偵測刺穿布林上下軌且 RSI 極端超買超賣後的反轉 K 棒，於箱體邊緣逆勢進場、回歸中軌停利。",
        "default_params": {
            "bb_period": 20,
            "bb_std": 2.0,
            "rsi_os": 33,
            "rsi_ob": 67,
            "sl_atr": 1.8,
            "tp_atr": 2.9,
            "trail_atr": 1.6,
        },
        "param_grid": [
            {
                "bb_period": bp,
                "bb_std": bs,
                "rsi_os": os_v,
                "rsi_ob": 100 - os_v,
                "sl_atr": sl,
                "tp_atr": tp,
                "trail_atr": 1.6,
            }
            for bp in (18, 24)
            for bs in (1.85, 2.15)
            for os_v in (29, 35)
            for sl, tp in ((1.6, 2.6), (2.1, 3.5))
        ],
    },
    "range_keltner_stoch": {
        "id": "range_keltner_stoch",
        "regime_type": "RANGE",
        "name": "肯特納通道鈍化反轉策略",
        "short_name": "Keltner+StochRSI",
        "style": "盤整盤 · 擺盪極值反手",
        "color": "#38bdf8",
        "description": "【盤整盤專用】當盤整期價格偏離肯特納通道外緣，且高靈敏度 StochRSI 出現低檔金叉（<20）或高檔死叉（>80）時精準抓轉折。",
        "default_params": {
            "kc_period": 20,
            "kc_mult": 1.65,
            "stoch_os": 20,
            "stoch_ob": 80,
            "sl_atr": 1.7,
            "tp_atr": 2.8,
            "trail_atr": 1.6,
        },
        "param_grid": [
            {
                "kc_period": kp,
                "kc_mult": km,
                "stoch_os": so,
                "stoch_ob": 100 - so,
                "sl_atr": sl,
                "tp_atr": tp,
                "trail_atr": 1.6,
            }
            for kp in (16, 22)
            for km in (1.45, 1.8)
            for so in (18, 25)
            for sl, tp in ((1.6, 2.6), (2.0, 3.4))
        ],
    },
    "range_vwap_zscore": {
        "id": "range_vwap_zscore",
        "regime_type": "RANGE",
        "name": "VWAP 統計套利均值回歸策略",
        "short_name": "VWAP Z-Score 套利",
        "style": "盤整盤 · 量化統計回歸",
        "color": "#2dd4bf",
        "description": "【盤整盤專用】計算價格偏離機構滾動成本線（VWAP）的標準分數 Z-Score，當 |Z| 超過極端門檻後動能收斂時反向狙擊回歸 VWAP。",
        "default_params": {
            "vwap_win": 24,
            "z_entry": 1.85,
            "z_exit": 0.25,
            "sl_atr": 1.8,
            "tp_atr": 2.8,
            "trail_atr": 1.6,
        },
        "param_grid": [
            {
                "vwap_win": vw,
                "z_entry": ze,
                "z_exit": 0.25,
                "sl_atr": sl,
                "tp_atr": tp,
                "trail_atr": 1.6,
            }
            for vw in (20, 36)
            for ze in (1.65, 1.95, 2.25)
            for sl, tp in ((1.6, 2.6), (2.1, 3.4))
        ],
    },
    "range_box_sweep": {
        "id": "range_box_sweep",
        "regime_type": "RANGE",
        "name": "威科夫箱體假突破獵殺策略",
        "short_name": "Wyckoff 假突破獵殺",
        "style": "盤整盤 · 流動性掃損反手",
        "color": "#e879f9",
        "description": "【盤整盤專用】專抓幣圈盤整盤常見的「插針掃損假突破（Spring / Upthrust）」：當影線刺破箱體高低點掃光停損但收盤縮回箱體內時立即反手！",
        "default_params": {
            "box_len": 16,
            "sl_atr": 1.7,
            "tp_atr": 3.0,
            "trail_atr": 1.7,
        },
        "param_grid": [
            {
                "box_len": bl,
                "sl_atr": sl,
                "tp_atr": tp,
                "trail_atr": round(sl * 0.95, 2),
            }
            for bl in (12, 18, 26)
            for sl in (1.5, 2.0)
            for tp in (2.6, 3.6)
        ],
    },
}

TREND_STRATEGY_IDS = [k for k, v in STRATEGY_CATALOG.items() if v["regime_type"] == "TREND"]
RANGE_STRATEGY_IDS = [k for k, v in STRATEGY_CATALOG.items() if v["regime_type"] == "RANGE"]


def generate_signals(
    df: pd.DataFrame,
    strategy_id: str,
    params: Dict[str, Any],
    enforce_regime_gate: bool = True,
) -> pd.DataFrame:
    """
    根據指定策略與參數計算進出場訊號（嚴格無未來函數），並依據「趨勢盤 vs 盤整盤」狀態閘門控管出擊時機
    """
    work_df = attach_regime_features(df)
    out = pd.DataFrame(index=work_df.index)

    close = work_df["close"]
    high = work_df["high"]
    low = work_df["low"]
    open_p = work_df["open"]
    volume = work_df["volume"]

    atr_s = work_df["_atr14"]
    regime = work_df["_regime"]  # 1 = TREND, 0 = RANGE
    regime_score = work_df["_regime_score"]
    adx_val = work_df["_adx"]
    plus_di = work_df["_plus_di"]
    minus_di = work_df["_minus_di"]
    chop_val = work_df["_chop"]
    candle_range = high - low

    out["atr"] = atr_s
    out["regime"] = regime
    out["regime_score"] = regime_score
    out["entry_signal"] = 0
    out["exit_long"] = False
    out["exit_short"] = False
    out["entry_tag"] = ""
    out["exit_tag"] = ""

    # 趨勢盤准入條件：處於趨勢狀態，或趨勢分數剛突破啟動區 (>47.5)
    in_trend_gate = (regime == 1) | (regime_score >= 47.5)
    # 盤整盤准入條件：處於盤整狀態（或趨勢分數偏低 <=53 且 ADX 未失控 <33）
    in_range_gate = ((regime == 0) | (regime_score <= 53.0)) & (adx_val < 34.0)

    # --------------------- 趨勢盤 4 大策略 ---------------------
    if strategy_id == "trend_supertrend":
        st_period = int(params.get("st_period", 10))
        st_mult = float(params.get("st_mult", 2.8))
        adx_min = float(params.get("adx_min", 20))

        _, direction = supertrend(work_df, period=st_period, multiplier=st_mult)
        ema20 = ema(close, 20)
        rsi_val = rsi(close, 14)
        prev_dir = direction.shift(1).fillna(0)

        flip_long = (direction == 1) & (prev_dir == -1) & (adx_val >= adx_min - 2)
        retest_long = (
            (direction == 1)
            & (low.shift(1) <= ema20.shift(1) * 1.004)
            & (close > ema20)
            & (close > open_p)
            & (adx_val >= adx_min)
            & (plus_di > minus_di)
        )
        long_cond = (flip_long | retest_long) & (rsi_val < 74) & (candle_range < 2.8 * atr_s)

        flip_short = (direction == -1) & (prev_dir == 1) & (adx_val >= adx_min - 2)
        retest_short = (
            (direction == -1)
            & (high.shift(1) >= ema20.shift(1) * 0.996)
            & (close < ema20)
            & (close < open_p)
            & (adx_val >= adx_min)
            & (minus_di > plus_di)
        )
        short_cond = (flip_short | retest_short) & (rsi_val > 26) & (candle_range < 2.8 * atr_s)

        if enforce_regime_gate:
            long_cond = long_cond & in_trend_gate
            short_cond = short_cond & in_trend_gate

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = direction == -1
        out["exit_short"] = direction == 1
        out["entry_tag"] = np.where(
            long_cond,
            "[趨勢盤] Supertrend多頭啟動/回踩轉強",
            np.where(short_cond, "[趨勢盤] Supertrend空頭啟動/反抽受阻", ""),
        )
        out["exit_tag"] = "Supertrend趨勢反轉平倉"

    elif strategy_id == "trend_donchian":
        entry_len = int(params.get("entry_len", 24))
        exit_len = int(params.get("exit_len", 12))
        vol_mult = float(params.get("vol_mult", 1.15))
        trend_ema_len = int(params.get("trend_ema", 80))

        upper_ch = high.shift(1).rolling(window=entry_len, min_periods=entry_len).max()
        lower_ch = low.shift(1).rolling(window=entry_len, min_periods=entry_len).min()
        exit_low = low.shift(1).rolling(window=exit_len, min_periods=exit_len).min()
        exit_high = high.shift(1).rolling(window=exit_len, min_periods=exit_len).max()

        vol_ma = sma(volume, 20).bfill()
        trend_line = ema(close, trend_ema_len)
        rsi_val = rsi(close, 14)

        healthy_bar = candle_range <= 2.6 * atr_s
        adx_rising = adx_val >= adx_val.shift(2)
        strong_up = (close - low) >= 0.58 * candle_range.replace(0.0, 1e-9)
        strong_dn = (high - close) >= 0.58 * candle_range.replace(0.0, 1e-9)

        long_cond = (
            (close > upper_ch)
            & (close.shift(1) <= upper_ch.shift(1))
            & (volume >= vol_ma * vol_mult)
            & (close > trend_line)
            & healthy_bar
            & adx_rising
            & strong_up
            & (rsi_val < 75)
        )
        short_cond = (
            (close < lower_ch)
            & (close.shift(1) >= lower_ch.shift(1))
            & (volume >= vol_ma * vol_mult)
            & (close < trend_line)
            & healthy_bar
            & adx_rising
            & strong_dn
            & (rsi_val > 25)
        )

        if enforce_regime_gate:
            # 突破策略允許在趨勢盤或剛從盤整突破轉趨勢時進場
            breakout_gate = in_trend_gate | (adx_val > adx_val.shift(1) + 1.2)
            long_cond = long_cond & breakout_gate
            short_cond = short_cond & breakout_gate

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = close < exit_low
        out["exit_short"] = close > exit_high
        out["entry_tag"] = np.where(
            long_cond,
            f"[趨勢盤] 突破{entry_len}根海龜高點+量能確認",
            np.where(short_cond, f"[趨勢盤] 跌破{entry_len}根海龜低點+量能確認", ""),
        )
        out["exit_tag"] = f"觸及{exit_len}根海龜防守通道"

    elif strategy_id == "trend_ema_macd":
        fast_len = int(params.get("fast_ema", 14))
        slow_len = int(params.get("slow_ema", 42))
        sig_len = int(params.get("macd_sig", 9))

        fast_e = ema(close, fast_len)
        slow_e = ema(close, slow_len)
        _, _, hist = macd(close, fast=fast_len, slow=slow_len, signal=sig_len)
        rsi_val = rsi(close, 14)

        uptrend = (fast_e > slow_e) & (slow_e > slow_e.shift(3))
        touch_up = (low <= fast_e * 1.004) | (low.shift(1) <= fast_e.shift(1) * 1.004)
        hook_up = (close > fast_e) & (close > open_p) & (hist > hist.shift(1)) & (rsi_val >= 46) & (rsi_val <= 69)
        cross_up = (fast_e > slow_e) & (fast_e.shift(1) <= slow_e.shift(1)) & (hist > 0) & (rsi_val <= 70)
        long_cond = (uptrend & touch_up & hook_up) | cross_up

        downtrend = (fast_e < slow_e) & (slow_e < slow_e.shift(3))
        touch_dn = (high >= fast_e * 0.996) | (high.shift(1) >= fast_e.shift(1) * 0.996)
        hook_dn = (close < fast_e) & (close < open_p) & (hist < hist.shift(1)) & (rsi_val <= 54) & (rsi_val >= 31)
        cross_dn = (fast_e < slow_e) & (fast_e.shift(1) >= slow_e.shift(1)) & (hist < 0) & (rsi_val >= 30)
        short_cond = (downtrend & touch_dn & hook_dn) | cross_dn

        if enforce_regime_gate:
            long_cond = long_cond & in_trend_gate
            short_cond = short_cond & in_trend_gate

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = (fast_e < slow_e) | ((close < slow_e) & (hist < 0))
        out["exit_short"] = (fast_e > slow_e) | ((close > slow_e) & (hist > 0))
        out["entry_tag"] = np.where(
            long_cond,
            f"[趨勢盤] EMA({fast_len}/{slow_len})順勢回踩+MACD勾頭",
            np.where(short_cond, f"[趨勢盤] EMA({fast_len}/{slow_len})空頭反抽+MACD轉弱", ""),
        )
        out["exit_tag"] = "均線趨勢結構轉弱平倉"

    elif strategy_id == "trend_orderflow":
        sq_len = int(params.get("sq_len", 20))
        vwap_len = int(params.get("vwap_len", 24))
        taker_thr = float(params.get("taker_thr", 0.54))

        bb_mid, bb_up, bb_low = bollinger_bands(close, period=sq_len, std_mult=2.0)
        _, kc_up, kc_low = keltner_channels(work_df, period=sq_len, atr_mult=1.6)
        vwap_line = rolling_vwap(work_df, window=vwap_len)
        vol_ma = sma(volume, 20).bfill()
        rsi_val = rsi(close, 14)

        if "taker_buy_base" in work_df.columns:
            taker_ratio = (work_df["taker_buy_base"] / volume.replace(0.0, np.nan)).fillna(0.5)
        else:
            taker_ratio = pd.Series(0.5, index=work_df.index)
        taker_smooth = ema(taker_ratio, 3)

        bw = (bb_up - bb_low) / bb_mid.replace(0.0, np.nan)
        compressed = (
            ((bb_up < kc_up) & (bb_low > kc_low)).rolling(6, min_periods=1).max().shift(1).fillna(0) > 0
        ) | (bw.shift(1) <= bw.rolling(48, min_periods=12).quantile(0.50).shift(1))

        recent_hi = high.shift(1).rolling(6, min_periods=3).max()
        recent_lo = low.shift(1).rolling(6, min_periods=3).min()

        long_cond = (
            (compressed | in_trend_gate)
            & (close > vwap_line)
            & (close > recent_hi)
            & ((taker_ratio >= taker_thr) | (taker_smooth >= taker_thr - 0.01))
            & (volume >= vol_ma * 1.05)
            & (rsi_val < 73)
            & (candle_range < 2.6 * atr_s)
        )
        short_cond = (
            (compressed | in_trend_gate)
            & (close < vwap_line)
            & (close < recent_lo)
            & ((taker_ratio <= (1.0 - taker_thr)) | (taker_smooth <= (1.0 - taker_thr + 0.01)))
            & (volume >= vol_ma * 1.05)
            & (rsi_val > 27)
            & (candle_range < 2.6 * atr_s)
        )

        if enforce_regime_gate:
            flow_gate = in_trend_gate | (taker_ratio >= taker_thr + 0.03) | (taker_ratio <= 1.0 - taker_thr - 0.03)
            long_cond = long_cond & flow_gate
            short_cond = short_cond & flow_gate

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = (close < vwap_line) & (taker_smooth < 0.48)
        out["exit_short"] = (close > vwap_line) & (taker_smooth > 0.52)
        out["entry_tag"] = np.where(
            long_cond,
            f"[趨勢盤] 訂單流主動買盤>{int(taker_thr*100)}%+突破VWAP",
            np.where(short_cond, f"[趨勢盤] 訂單流主動賣盤>{int(taker_thr*100)}%+跌破VWAP", ""),
        )
        out["exit_tag"] = "VWAP失守且訂單流轉弱平倉"

    # --------------------- 盤整盤 4 大策略 ---------------------
    elif strategy_id == "range_bollinger_rsi":
        bb_period = int(params.get("bb_period", 20))
        bb_std = float(params.get("bb_std", 2.0))
        rsi_os = float(params.get("rsi_os", 33))
        rsi_ob = float(params.get("rsi_ob", 67))

        mid, upper, lower = bollinger_bands(close, period=bb_period, std_mult=bb_std)
        rsi_val = rsi(close, period=14)

        touched_lower = (low <= lower) | (low.shift(1) <= lower.shift(1))
        oversold = (rsi_val <= rsi_os + 4) & ((rsi_val.shift(1) <= rsi_os) | (rsi_val <= rsi_os))
        bull_rev = (close > open_p) & (close > close.shift(1))
        long_cond = touched_lower & oversold & bull_rev

        touched_upper = (high >= upper) | (high.shift(1) >= upper.shift(1))
        overbought = (rsi_val >= rsi_ob - 4) & ((rsi_val.shift(1) >= rsi_ob) | (rsi_val >= rsi_ob))
        bear_rev = (close < open_p) & (close < close.shift(1))
        short_cond = touched_upper & overbought & bear_rev

        if enforce_regime_gate:
            long_cond = long_cond & in_range_gate
            short_cond = short_cond & in_range_gate

        # 若盤整單持有期間突然爆發反向強單邊趨勢，立即保護出場不硬扛
        runaway_bear = (regime_score >= 64.0) & (close < lower - 0.5 * atr_s)
        runaway_bull = (regime_score >= 64.0) & (close > upper + 0.5 * atr_s)

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = (close >= mid) | (rsi_val >= 58) | runaway_bear
        out["exit_short"] = (close <= mid) | (rsi_val <= 42) | runaway_bull
        out["entry_tag"] = np.where(
            long_cond,
            "[盤整盤] 布林下軌超跌+RSI拐頭低吸",
            np.where(short_cond, "[盤整盤] 布林上軌超漲+RSI回落高拋", ""),
        )
        out["exit_tag"] = "回歸布林中軌均值停利"

    elif strategy_id == "range_keltner_stoch":
        kc_period = int(params.get("kc_period", 20))
        kc_mult = float(params.get("kc_mult", 1.65))
        stoch_os = float(params.get("stoch_os", 20))
        stoch_ob = float(params.get("stoch_ob", 80))

        kc_mid, kc_up, kc_low = keltner_channels(work_df, period=kc_period, atr_mult=kc_mult)
        s_k = stoch_rsi(close, rsi_period=14, stoch_period=14, smooth_k=3)
        s_d = s_k.rolling(3, min_periods=1).mean()

        dip_below = (low <= kc_low) | (low.shift(1) <= kc_low.shift(1))
        stoch_turn_up = (s_k.shift(1) <= stoch_os + 5) & (s_k > s_d) & (close > open_p)
        long_cond = dip_below & stoch_turn_up

        spike_above = (high >= kc_up) | (high.shift(1) >= kc_up.shift(1))
        stoch_turn_dn = (s_k.shift(1) >= stoch_ob - 5) & (s_k < s_d) & (close < open_p)
        short_cond = spike_above & stoch_turn_dn

        if enforce_regime_gate:
            long_cond = long_cond & in_range_gate
            short_cond = short_cond & in_range_gate

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = (close >= kc_mid) | (s_k >= 78)
        out["exit_short"] = (close <= kc_mid) | (s_k <= 22)
        out["entry_tag"] = np.where(
            long_cond,
            "[盤整盤] 偏離肯特納下軌+StochRSI低檔金叉",
            np.where(short_cond, "[盤整盤] 偏離肯特納上軌+StochRSI高檔死叉", ""),
        )
        out["exit_tag"] = "回歸肯特納EMA中軸停利"

    elif strategy_id == "range_vwap_zscore":
        vwap_win = int(params.get("vwap_win", 24))
        z_entry = float(params.get("z_entry", 1.85))
        z_exit = float(params.get("z_exit", 0.25))

        vwap_line, z_val = vwap_zscore(work_df, window=vwap_win)

        # 當 Z-Score 跌破 -z_entry 後開始向上收斂勾頭時做多回歸 VWAP
        z_oversold_hook = ((z_val.shift(1) <= -z_entry) | (z_val <= -z_entry)) & (z_val > z_val.shift(1)) & (close > open_p)
        z_overbought_hook = ((z_val.shift(1) >= z_entry) | (z_val >= z_entry)) & (z_val < z_val.shift(1)) & (close < open_p)

        long_cond = z_oversold_hook
        short_cond = z_overbought_hook

        if enforce_regime_gate:
            long_cond = long_cond & in_range_gate
            short_cond = short_cond & in_range_gate

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = (z_val >= -z_exit) | (close >= vwap_line)
        out["exit_short"] = (z_val <= z_exit) | (close <= vwap_line)
        out["entry_tag"] = np.where(
            long_cond,
            f"[盤整盤] VWAP負乖離(Z<-{z_entry:.1f})統計回歸做多",
            np.where(short_cond, f"[盤整盤] VWAP正乖離(Z>+{z_entry:.1f})統計回歸做空", ""),
        )
        out["exit_tag"] = "收斂回歸VWAP機構均價平倉"

    elif strategy_id == "range_box_sweep":
        box_len = int(params.get("box_len", 16))

        box_high = high.shift(1).rolling(window=box_len, min_periods=box_len).max()
        box_low = low.shift(1).rolling(window=box_len, min_periods=box_len).min()
        box_mid = (box_high + box_low) * 0.5

        # 威科夫破底翻 (Spring)：下影線刺穿前 N 根箱體低點掃停損，但當根收盤強勢縮回箱體低點之上
        lower_wick = np.minimum(open_p, close) - low
        spring_long = (
            (low < box_low)
            & (close > box_low)
            & (lower_wick >= candle_range * 0.32)
            & (candle_range <= 2.8 * atr_s)
        )

        # 威科夫假突破 (Upthrust)：上影線刺穿前 N 根箱體高點誘多，但當根收盤跌回箱體高點之下
        upper_wick = high - np.maximum(open_p, close)
        upthrust_short = (
            (high > box_high)
            & (close < box_high)
            & (upper_wick >= candle_range * 0.32)
            & (candle_range <= 2.8 * atr_s)
        )

        long_cond = spring_long
        short_cond = upthrust_short

        if enforce_regime_gate:
            # 箱體盤整指數偏高或處於盤整閘門時獵殺假突破勝率最高
            sweep_gate = in_range_gate | (chop_val >= 50.0)
            long_cond = long_cond & sweep_gate
            short_cond = short_cond & sweep_gate

        out["entry_signal"] = np.where(long_cond, 1, np.where(short_cond, -1, 0))
        out["exit_long"] = close >= box_mid + (box_high - box_mid) * 0.45
        out["exit_short"] = close <= box_mid - (box_mid - box_low) * 0.45
        out["entry_tag"] = np.where(
            long_cond,
            f"[盤整盤] 刺破{box_len}根箱體低點收回(破底翻Spring)",
            np.where(short_cond, f"[盤整盤] 刺破{box_len}根箱體高點拉回(假突破Upthrust)", ""),
        )
        out["exit_tag"] = "抵達箱體對側目標區停利"

    else:
        raise ValueError(f"未知的策略代碼: {strategy_id}")

    warmup = min(55, max(20, len(out) // 5))
    if len(out) > warmup:
        out.iloc[:warmup, out.columns.get_loc("entry_signal")] = 0

    return out


def generate_dual_regime_signals(
    df: pd.DataFrame,
    trend_strategy_id: str,
    trend_params: Dict[str, Any],
    range_strategy_id: str,
    range_params: Dict[str, Any],
) -> pd.DataFrame:
    """
    雙盤自適應雙冠軍訊號合成引擎：
    - 當 K 棒處於「趨勢盤 (regime == 1)」時，採用該幣種勝出的「趨勢盤冠軍策略」訊號與風控參數
    - 當 K 棒處於「盤整盤 (regime == 0)」時，採用該幣種勝出的「盤整盤冠軍策略」訊號與風控參數
    """
    work_df = attach_regime_features(df)
    t_sig = generate_signals(work_df, trend_strategy_id, trend_params, enforce_regime_gate=True)
    r_sig = generate_signals(work_df, range_strategy_id, range_params, enforce_regime_gate=True)

    is_trend = work_df["_regime"].to_numpy(dtype=int) == 1
    out = pd.DataFrame(index=work_df.index)
    out["atr"] = work_df["_atr14"]
    out["regime"] = work_df["_regime"]
    out["regime_score"] = work_df["_regime_score"]

    out["entry_signal"] = np.where(is_trend, t_sig["entry_signal"], r_sig["entry_signal"])
    out["exit_long"] = np.where(is_trend, t_sig["exit_long"], r_sig["exit_long"])
    out["exit_short"] = np.where(is_trend, t_sig["exit_short"], r_sig["exit_short"])
    out["entry_tag"] = np.where(is_trend, t_sig["entry_tag"], r_sig["entry_tag"])
    out["exit_tag"] = np.where(is_trend, t_sig["exit_tag"], r_sig["exit_tag"])

    # 每根 K 棒對應當下盤勢策略的專屬動態停損/停利倍數
    out["sl_atr"] = np.where(
        is_trend,
        float(trend_params.get("sl_atr", 2.2)),
        float(range_params.get("sl_atr", 1.8)),
    )
    out["tp_atr"] = np.where(
        is_trend,
        float(trend_params.get("tp_atr", 5.0)),
        float(range_params.get("tp_atr", 2.9)),
    )
    out["trail_atr"] = np.where(
        is_trend,
        float(trend_params.get("trail_atr", 2.4)),
        float(range_params.get("trail_atr", 1.6)),
    )
    out["sub_strategy"] = np.where(
        is_trend,
        STRATEGY_CATALOG[trend_strategy_id]["short_name"],
        STRATEGY_CATALOG[range_strategy_id]["short_name"],
    )
    return out


def list_strategies_meta() -> List[Dict[str, Any]]:
    """取得所有八大策略的描述與所屬盤勢分類"""
    return [
        {
            "id": meta["id"],
            "regime_type": meta["regime_type"],
            "name": meta["name"],
            "short_name": meta["short_name"],
            "style": meta["style"],
            "color": meta["color"],
            "description": meta["description"],
            "default_params": meta["default_params"],
            "grid_size": len(meta["param_grid"]),
        }
        for meta in STRATEGY_CATALOG.values()
    ]
