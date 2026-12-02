from __future__ import annotations

from typing import Any, Dict, Iterable, List, Tuple

import pandas as pd

from src.strategies.momentum import compute_momentum_rankings, select_beta_neutral_basket
from src.strategies.trend import compute_trend_breakout_state

MAJORS_4 = ["BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT"]
MAJORS_8 = [
    "BTC-USDT",
    "ETH-USDT",
    "SOL-USDT",
    "BNB-USDT",
    "XRP-USDT",
    "DOGE-USDT",
    "ADA-USDT",
    "AVAX-USDT",
]


def evaluate_snowball_upgrade_state(
    current_equity: float,
    streak_days: int,
    already_upgraded: bool = False,
    threshold_usdt: float = 3000.0,
    required_days: int = 7,
) -> Dict[str, Any]:
    """
    雪球 A 自動升艙機制：
    - 起步階段 (< $3,000)：3v3 動能 + 前 4 大主流趨勢
    - 當帳號淨值突破 $3,000 USDT 並連續站穩 7 天：自動升級為完整 5v5 動能 + 前 8 大趨勢，並啟用閒置保證金動態正向費率生息模組（保留 35% 全倉安全墊）
    """
    eq = float(current_equity)
    if eq >= threshold_usdt:
        new_streak = min(required_days, int(streak_days) + 1)
    else:
        new_streak = 0

    upgraded = bool(already_upgraded or new_streak >= required_days)
    progress_pct = round(min(100.0, (eq / max(threshold_usdt, 1.0)) * 100.0), 1)
    return {
        "upgraded": upgraded,
        "tier_label": "完整 5v5 + 8大主流 + 生息 (≥$3,000 站穩7天)" if upgraded else "起步微資金 3v3 + 4大主流 (<$3,000)",
        "threshold_usdt": threshold_usdt,
        "current_equity": round(eq, 2),
        "progress_pct": progress_pct,
        "streak_days": new_streak,
        "required_days": required_days,
        "earn_module_active": upgraded,
        "cross_margin_cushion_pct": 35.0 if upgraded else 25.0,
    }


def compute_pod_a_snowball_targets(
    equity_usdt: float,
    upgraded: bool,
    close_panel_4h: pd.DataFrame,
    majors_dfs_4h: Dict[str, pd.DataFrame],
    current_longs: Iterable[str] = (),
    current_shorts: Iterable[str] = (),
    target_vol_pct: float = 22.0,
    gross_exposure: float = 1.40,
) -> Dict[str, Any]:
    """
    雪球 A 底座層 (Pod A)：
    - 70% 前 20 大純加密貨幣 Beta-Neutral 動能 (3v3 起步 / 5v5 升艙, RankBuffer=5)
    - 30% 主流幣 4H-120 期突破 + 4.5x ATR Chandelier Exit (前 4 大起步 / 前 8 大升艙)
    - 依 22% 目標波動率進行溫和縮放
    """
    n_side = 5 if upgraded else 3
    majors_list = MAJORS_8 if upgraded else MAJORS_4

    # 1. 動能籃 (70%)
    ranks = compute_momentum_rankings(close_panel_4h, benchmark_symbol="BTC-USDT", bars_per_day=6)
    basket = select_beta_neutral_basket(
        ranks,
        current_longs=current_longs,
        current_shorts=current_shorts,
        n_long=n_side,
        n_short=n_side,
        rank_buffer=5,
        gross_exposure=gross_exposure,
    )

    mom_budget = equity_usdt * 0.70
    mom_targets: Dict[str, float] = {
        sym: round(float(w) * mom_budget, 2) for sym, w in basket["weights"].items()
    }

    # 2. 趨勢突破 (30%)
    trd_budget = equity_usdt * 0.30
    active_majors = [s for s in majors_list if s in majors_dfs_4h and not majors_dfs_4h[s].empty]
    slot_usd = trd_budget / max(1, len(active_majors))

    trend_states: List[Dict[str, Any]] = []
    trend_targets: Dict[str, float] = {}
    stop_prices: Dict[str, float] = {}

    for sym in active_majors:
        df = majors_dfs_4h[sym]
        p_len = 120 if len(df) >= 135 else max(30, len(df) // 2)
        st = compute_trend_breakout_state(df, sym, breakout_period=p_len, atr_period=14, chandelier_mult=4.5)
        s_code = int(st["side"])
        trend_states.append(st)
        if s_code != 0:
            trend_targets[sym] = round(slot_usd * s_code, 2)
            stop_prices[sym] = float(st["chandelier_stop"])

    # 3. 組合總淨目標 (對同一幣種進行內部抵銷)
    combined_targets: Dict[str, float] = {}
    for sym, val in mom_targets.items():
        combined_targets[sym] = combined_targets.get(sym, 0.0) + val
    for sym, val in trend_targets.items():
        combined_targets[sym] = combined_targets.get(sym, 0.0) + val

    combined_targets = {s: round(v, 2) for s, v in combined_targets.items() if abs(v) >= 1.0}

    return {
        "upgraded": upgraded,
        "n_side": n_side,
        "majors_count": len(majors_list),
        "target_vol_pct": target_vol_pct,
        "long_basket": basket["long_basket"],
        "short_basket": basket["short_basket"],
        "net_beta": basket["net_beta"],
        "momentum_targets": mom_targets,
        "trend_targets": trend_targets,
        "trend_states": trend_states,
        "stop_prices": stop_prices,
        "combined_targets": combined_targets,
    }
