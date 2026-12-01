from __future__ import annotations

from typing import Any, Dict, Sequence

import numpy as np


def _calc_rolling_metrics(equity_curve: Sequence[float]) -> Dict[str, float]:
    arr = np.asarray(equity_curve, dtype=float)
    if len(arr) < 3:
        last_v = float(arr[-1]) if len(arr) else 500.0
        return {
            "vol": 0.25,
            "sharpe_60_120": 1.0,
            "above_ma30": 1.0,
            "drawdown_pct": 0.0,
            "peak_equity": last_v,
            "current_equity": last_v,
        }

    rets = np.diff(arr) / np.maximum(arr[:-1], 1e-9)
    w_vol = min(len(rets), 60)
    vol = float(np.std(rets[-w_vol:], ddof=1) * np.sqrt(365.0)) if w_vol > 1 else 0.25
    vol = max(vol, 0.08)

    def _sharpe_win(win: int) -> float:
        sub = rets[-min(len(rets), win) :]
        if len(sub) < 2:
            return 0.5
        sd = float(np.std(sub, ddof=1))
        return float((np.mean(sub) / sd) * np.sqrt(365.0)) if sd > 1e-12 else 0.5

    sh_60 = _sharpe_win(60)
    sh_120 = _sharpe_win(120)
    sh_blend = 0.5 * sh_60 + 0.5 * sh_120

    ma30 = float(np.mean(arr[-min(len(arr), 30) :]))
    above_ma30 = 1.0 if float(arr[-1]) >= ma30 * 0.995 else 0.25

    peak = float(np.max(arr))
    cur = float(arr[-1])
    dd_pct = max(0.0, (peak - cur) / max(peak, 1e-9) * 100.0)

    return {
        "vol": vol,
        "sharpe_60_120": sh_blend,
        "above_ma30": above_ma30,
        "drawdown_pct": round(dd_pct, 2),
        "peak_equity": round(peak, 2),
        "current_equity": round(cur, 2),
    }


def compute_meta_allocation(
    equity_curve_a: Sequence[float],
    equity_curve_b: Sequence[float],
    pod_a_min: float = 0.40,
    pod_a_max: float = 0.85,
    pod_b2_min: float = 0.10,
    pod_b2_max: float = 0.50,
    alert_dd_pct: float = 12.0,
    probation_dd_pct: float = 20.0,
    probation_scale: float = 0.20,
) -> Dict[str, Any]:
    """
    終版 14 天跨艙賽馬權重分配核心 (meta_allocator_final)：
    - 競爭分數 = 40% 風險平價 + 40% 60d/120d 滾動夏普 + 20% 30日權益均線過濾
    - 非對稱護欄：Pod A [40%, 85%]，Pod B2 [10%, 50%]（當觸發回撤警戒/觀察期時，總權重可小於 100%，保留現金避險！）
    - 12% 回撤警戒 (縮減該艙預算至 65%) / 20% 回撤進入觀察期 (強制壓縮該艙預算至 20% 規模)
    """
    ma = _calc_rolling_metrics(equity_curve_a)
    mb = _calc_rolling_metrics(equity_curve_b)

    # 1. 40% 風險平價權重 (1 / Vol)
    inv_va = 1.0 / ma["vol"]
    inv_vb = 1.0 / mb["vol"]
    rp_a = inv_va / (inv_va + inv_vb)
    rp_b = inv_vb / (inv_va + inv_vb)

    # 2. 40% 60d/120d 夏普競爭權重 (平移確保正值比較)
    sa = max(0.15, ma["sharpe_60_120"] + 1.0)
    sb = max(0.15, mb["sharpe_60_120"] + 1.0)
    sh_a = sa / (sa + sb)
    sh_b = sb / (sa + sb)

    # 3. 20% 30日權益均線強弱權重
    ea = ma["above_ma30"]
    eb = mb["above_ma30"]
    eq_a = ea / (ea + eb)
    eq_b = eb / (ea + eb)

    raw_a = 0.40 * rp_a + 0.40 * sh_a + 0.20 * eq_a
    raw_b = 0.40 * rp_b + 0.40 * sh_b + 0.20 * eq_b

    # 套用非對稱護欄：先對 Pod B2 夾限 [10%, 50%]，再對 Pod A 夾限 [40%, 85%] 且總和 <= 1.0
    w_b = float(np.clip(raw_b, pod_b2_min, pod_b2_max))
    w_a = float(np.clip(1.0 - w_b, pod_a_min, pod_a_max))
    if w_a + w_b > 1.0:
        w_b = round(1.0 - w_a, 4)

    # 套用 12% 警戒 / 20% 觀察期回撤懲罰（縮減之份額直接轉為空倉避險，不強加給另一艙）
    status_a = "NORMAL"
    if ma["drawdown_pct"] >= probation_dd_pct:
        status_a = "PROBATION_20PCT"
        w_a = round(w_a * probation_scale, 4)
    elif ma["drawdown_pct"] >= alert_dd_pct:
        status_a = "ALERT_12PCT"
        w_a = round(w_a * 0.65, 4)

    status_b = "NORMAL"
    if mb["drawdown_pct"] >= probation_dd_pct:
        status_b = "PROBATION_20PCT"
        w_b = round(min(w_b, probation_scale), 4)
    elif mb["drawdown_pct"] >= alert_dd_pct:
        status_b = "ALERT_12PCT"
        w_b = round(w_b * 0.65, 4)

    cash_reserve_weight = max(0.0, round(1.0 - (w_a + w_b), 4))

    return {
        "weight_pod_a": round(w_a, 4),
        "weight_pod_b2": round(w_b, 4),
        "cash_reserve_weight": cash_reserve_weight,
        "pod_a_status": status_a,
        "pod_b2_status": status_b,
        "pod_a_metrics": {
            "score": round(raw_a * 100.0, 2),
            "sharpe_60_120": round(ma["sharpe_60_120"], 2),
            "vol_ann": round(ma["vol"], 3),
            "drawdown_pct": ma["drawdown_pct"],
            "peak_equity": ma["peak_equity"],
        },
        "pod_b2_metrics": {
            "score": round(raw_b * 100.0, 2),
            "sharpe_60_120": round(mb["sharpe_60_120"], 2),
            "vol_ann": round(mb["vol"], 3),
            "drawdown_pct": mb["drawdown_pct"],
            "peak_equity": mb["peak_equity"],
        },
    }
