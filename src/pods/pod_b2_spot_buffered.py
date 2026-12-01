from __future__ import annotations

from typing import Any, Dict

import numpy as np
import pandas as pd


def compute_1d_trend_score(df_1d: pd.DataFrame) -> Dict[str, float]:
    """
    計算主流幣 (BTC / ETH / SOL) 1D 多重均線與唐奇安動能趨勢評分：
    回傳範圍 [-0.50, +1.50]：
    - 強多頭結構 (Close > EMA20 > EMA60 且突破 50 日高點動能強)：最高可達 +1.35x ~ +1.50x
    - 標準多頭 (Close > EMA60)：0.40x ~ 1.00x
    - 盤整震盪區：0.0x ~ 0.30x
    - 確認熊市空頭 (Close < EMA60 < EMA120 且 30d 報酬為負)：-0.50x
    """
    if len(df_1d) < 30:
        return {"trend_score": 0.0, "raw_target_mult": 0.0, "vol_ann": 0.55, "regime": "NEUTRAL"}

    close = df_1d["close"].astype(float)
    rets = close.pct_change().fillna(0.0)
    vol_ann = float(rets.iloc[-30:].std(ddof=1) * np.sqrt(365.0))
    vol_ann = max(vol_ann, 0.25)

    ema20 = float(close.ewm(span=20, adjust=False).mean().iloc[-1])
    ema60 = float(close.ewm(span=60, adjust=False).mean().iloc[-1])
    ema120 = float(close.ewm(span=min(120, len(close)), adjust=False).mean().iloc[-1])
    last_c = float(close.iloc[-1])

    lookback_50 = min(50, len(close) - 1)
    hi_50 = float(close.iloc[-lookback_50 - 1 : -1].max())
    ret_30d = float(last_c / max(float(close.iloc[-min(30, len(close) - 1)]), 1e-9) - 1.0)

    # 確認熊市結構：空頭排列且月動能顯著為負 -> 配置 -0.50x 做空
    if last_c < ema20 < ema60 and last_c < ema120 and ret_30d < -0.06:
        return {"trend_score": -0.5, "raw_target_mult": -0.50, "vol_ann": round(vol_ann, 4), "regime": "BEAR_SHORT"}

    if last_c <= ema60:
        return {"trend_score": 0.0, "raw_target_mult": 0.0, "vol_ann": round(vol_ann, 4), "regime": "DEFENSIVE_CASH"}

    # 多頭結構分級 (標準離散趨勢檔位: +1.0 / +0.5 / 0.0 / -0.5，強突破溢位可達 +1.35)
    if last_c > ema20 > ema60 and last_c >= hi_50 and ret_30d > 0.08:
        discrete_score = 1.0
        base_mult = 1.25
    elif last_c > ema20 > ema60:
        discrete_score = 1.0
        base_mult = 1.00
    else:
        discrete_score = 0.5
        base_mult = 0.50

    # 波動率目標縮放 (目標年化波動率 ~48%)
    vol_scalar = float(np.clip(0.48 / vol_ann, 0.75, 1.20))
    target_mult = float(np.clip(base_mult * vol_scalar, 0.0, 1.50))

    regime = "OVERFLOW_BULL" if target_mult > 1.0 else "SPOT_BULL"
    return {
        "trend_score": discrete_score,
        "raw_target_mult": round(target_mult, 4),
        "vol_ann": round(vol_ann, 4),
        "regime": regime,
    }


def evaluate_pod_b2_spot_buffered(
    daily_dfs: Dict[str, pd.DataFrame],
    current_weights: Dict[str, float],
    funding_3d_ann_pct: Dict[str, float],
    effective_budget_usdt: float,
    rebalance_buffer_band: float = 0.15,
    spot_cash_buffer_ratio: float = 0.02,
    max_overflow_funding_pct: float = 25.0,
    max_total_long_leverage: float = 1.50,
    max_total_short_leverage: float = 0.75,
    bear_short_leverage: float = -0.50,
) -> Dict[str, Any]:
    """
    帳號二 (Pod B2-Spot) 日線主流幣現貨優先混合執行邏輯：
    1. 對 BTC-USDT, ETH-USDT, SOL-USDT 等權分配風險籃子 (各佔 1/3 基準槽位)
    2. 15% 偏離鎖倉緩衝帶：若 |新目標總權重 - 當前總權重| < 15% 且多空方向未翻轉，直接鎖倉不交易！
    3. 現貨優先與嚴格現金拘束：
       - 0 ~ 1.0x 總曝險由 BingX 現貨錢包承接（上限 1.0 - spot_cash_buffer_ratio = 98% 現金，確保 0.10% 手續費絕不透支）
       - 超過 1.0x 的溢位多單，僅當該幣近 3 日年化資金費率 < 25% 時轉由永續合約做多；否則截斷於現貨上限
       - 確認熊市空單（總空頭上限 <= 0.75x，單槽位 -0.5x/3）轉由永續合約執行，現貨歸零
    """
    symbols = list(daily_dfs.keys())
    n_syms = max(1, len(symbols))
    slot_share = 1.0 / n_syms

    raw_sym_weights: Dict[str, float] = {}
    sym_diagnostics: Dict[str, Dict[str, Any]] = {}

    for sym in symbols:
        sig = compute_1d_trend_score(daily_dfs[sym])
        mult = float(sig["raw_target_mult"])
        if mult < 0:
            mult = bear_short_leverage  # 標準熊市做空倍數 (-0.50)

        slot_target_w = mult * slot_share
        cur_w = float(current_weights.get(sym, 0.0))
        deviation = abs(slot_target_w - cur_w)

        # 檢查是否跨越多空零軸（如多翻空或空翻平倉不應被緩衝帶卡住）
        regime_flipped = (slot_target_w * cur_w < 0) or (slot_target_w == 0.0 and abs(cur_w) >= 0.08)

        # 單幣層級緩衝判斷：槽位權重偏離換算回單槽位比例 (< 0.15 * slot_share) 或整體偏離 < 15%
        locked_by_buffer = (not regime_flipped) and (abs(slot_target_w - cur_w) < rebalance_buffer_band * slot_share)
        adopted_w = cur_w if locked_by_buffer else slot_target_w
        raw_sym_weights[sym] = adopted_w

        sym_diagnostics[sym] = {
            "symbol": sym,
            "regime": sig["regime"],
            "trend_score": float(sig.get("trend_score", 0.0)),
            "raw_mult": round(mult, 3),
            "raw_weight": round(slot_target_w, 4),
            "current_weight": round(cur_w, 4),
            "deviation": round(deviation, 4),
            "locked_by_15pct_buffer": locked_by_buffer,
            "funding_3d_ann_pct": round(float(funding_3d_ann_pct.get(sym, 0.0)), 2),
            "funding_ceiling_hit": float(funding_3d_ann_pct.get(sym, 0.0)) >= max_overflow_funding_pct,
        }

    # 投組層級 15% 總偏離鎖倉緩衝檢查
    total_cur_w = sum(float(current_weights.get(s, 0.0)) for s in symbols)
    total_new_w = sum(raw_sym_weights.values())
    any_sign_flip = any(
        raw_sym_weights[s] * float(current_weights.get(s, 0.0)) < 0 for s in symbols
    )
    portfolio_buffer_locked = (not any_sign_flip) and (abs(total_new_w - total_cur_w) < rebalance_buffer_band) and (abs(total_cur_w) > 1e-6 or abs(total_new_w) < rebalance_buffer_band)

    if portfolio_buffer_locked:
        final_total_weights = {s: float(current_weights.get(s, 0.0)) for s in symbols}
        for s in symbols:
            sym_diagnostics[s]["locked_by_15pct_buffer"] = True
    else:
        final_total_weights = dict(raw_sym_weights)

    # 限制 Pod B2 總多頭 <= 1.50x、總空頭 <= 0.75x
    pos_sum = sum(v for v in final_total_weights.values() if v > 0)
    neg_sum = sum(abs(v) for v in final_total_weights.values() if v < 0)
    if pos_sum > max_total_long_leverage:
        sc = max_total_long_leverage / pos_sum
        for s in final_total_weights:
            if final_total_weights[s] > 0:
                final_total_weights[s] *= sc
    if neg_sum > max_total_short_leverage:
        sc = max_total_short_leverage / neg_sum
        for s in final_total_weights:
            if final_total_weights[s] < 0:
                final_total_weights[s] *= sc

    # 拆解「現貨優先 (0 ~ 1.0x，受 98% 現金拘束)」與「永續合約溢位/空單」
    max_spot_total_w = max(0.0, 1.0 - spot_cash_buffer_ratio)
    spot_targets_usd: Dict[str, float] = {}
    swap_targets_usd: Dict[str, float] = {}

    long_syms = [s for s, w in final_total_weights.items() if w > 1e-5]
    short_syms = [s for s, w in final_total_weights.items() if w < -1e-5]

    total_long_w = sum(final_total_weights[s] for s in long_syms)

    for sym in symbols:
        w = final_total_weights[sym]
        if w <= 1e-5 and w >= -1e-5:
            spot_targets_usd[sym] = 0.0
            swap_targets_usd[sym] = 0.0
        elif w < 0:
            # 熊市空單：現貨為 0，由永續合約做空
            spot_targets_usd[sym] = 0.0
            swap_targets_usd[sym] = round(w * effective_budget_usdt, 2)
        else:
            # 多頭：若總多頭 <= max_spot_total_w (例如 <=0.98x)，100% 買進現貨 (0 資金費率)
            if total_long_w <= max_spot_total_w:
                spot_w = w
                overflow_w = 0.0
            else:
                # 等比分配現貨額度至上限 98%，超出部分為溢位多單
                spot_share_ratio = max_spot_total_w / total_long_w
                spot_w = w * spot_share_ratio
                overflow_w = w - spot_w

            # 檢查溢位多單之近 3 日年化資金費率是否 < 25%
            f_ann = float(funding_3d_ann_pct.get(sym, 0.0))
            if overflow_w > 1e-5 and f_ann >= max_overflow_funding_pct:
                sym_diagnostics[sym]["overflow_blocked_by_funding"] = True
                overflow_w = 0.0
            else:
                sym_diagnostics[sym]["overflow_blocked_by_funding"] = False

            spot_targets_usd[sym] = round(spot_w * effective_budget_usdt, 2)
            swap_targets_usd[sym] = round(overflow_w * effective_budget_usdt, 2)

        sym_diagnostics[sym]["spot_target_usd"] = spot_targets_usd[sym]
        sym_diagnostics[sym]["swap_target_usd"] = swap_targets_usd[sym]
        sym_diagnostics[sym]["final_weight"] = round(
            (spot_targets_usd[sym] + swap_targets_usd[sym]) / max(effective_budget_usdt, 1.0), 4
        )

    required_spot_cash = sum(spot_targets_usd.values())
    required_swap_margin = sum(abs(v) for v in swap_targets_usd.values()) * 0.65

    return {
        "effective_budget_usdt": round(effective_budget_usdt, 2),
        "portfolio_buffer_locked": portfolio_buffer_locked,
        "total_deviation": round(abs(total_new_w - total_cur_w), 4),
        "final_weights": {s: sym_diagnostics[s]["final_weight"] for s in symbols},
        "spot_targets_usd": spot_targets_usd,
        "swap_targets_usd": swap_targets_usd,
        "required_spot_usdt": round(required_spot_cash, 2),
        "required_swap_usdt": round(required_swap_margin, 2),
        "diagnostics": sym_diagnostics,
    }
