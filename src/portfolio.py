from __future__ import annotations

from typing import Any, Dict, Optional


def combine_pod_a_portfolio(
    trend_states: Dict[str, Dict[str, Any]],
    momentum_basket: Dict[str, Any],
    effective_budget_usdt: float,
    w_trend: float = 0.30,
    w_momentum: float = 0.70,
    trend_gross_mult: float = 1.00,
    enable_dynamic_carry: bool = False,
    funding_ann_pct_map: Optional[Dict[str, float]] = None,
) -> Dict[str, Any]:
    """
    合成帳號一 (Pod A) 內部「引擎一 (30% 4H 主流突破)」與「引擎二 (70% 動能對沖)」之目標永續合約名義金額：
    - 支援帳號內 Position Netting（同一幣種多空折抵，僅輸出淨目標倉位，大幅節省雙向磨損）
    - 保留完整 Dynamic Carry 模組（微資金預設 ENABLE_DYNAMIC_CARRY=false，待權益 >= 3,000U 可一鍵啟用）
    """
    trend_budget = effective_budget_usdt * w_trend * trend_gross_mult
    mom_budget = effective_budget_usdt * w_momentum

    n_trend_universe = max(1, len(trend_states))
    per_trend_slot_usdt = trend_budget / n_trend_universe

    engine1_usd: Dict[str, float] = {}
    chandelier_stops: Dict[str, float] = {}

    for sym, st in trend_states.items():
        side = int(st.get("side", 0))
        if side != 0:
            engine1_usd[sym] = round(side * per_trend_slot_usdt, 4)
            if st.get("chandelier_stop", 0.0) > 0:
                chandelier_stops[sym] = float(st["chandelier_stop"])

    mom_weights: Dict[str, float] = momentum_basket.get("weights", {})
    engine2_usd: Dict[str, float] = {
        sym: round(float(weight) * mom_budget, 4)
        for sym, weight in mom_weights.items()
        if abs(float(weight)) > 1e-6
    }

    # 選配動態資金費率 Carry 疊加模組 (預設微資金關閉)
    carry_usd: Dict[str, float] = {}
    if enable_dynamic_carry and funding_ann_pct_map:
        carry_cap = effective_budget_usdt * 0.15
        high_pos_funding = [
            (s, r) for s, r in funding_ann_pct_map.items() if r >= 18.0
        ]
        high_pos_funding.sort(key=lambda x: x[1], reverse=True)
        top_carry = high_pos_funding[:2]
        if top_carry:
            slot = carry_cap / len(top_carry)
            for sym, _ in top_carry:
                carry_usd[sym] = -round(slot, 4)

    # Position Netting：合併同一標的於各子引擎之多空名義部位
    all_syms = sorted(set(engine1_usd.keys()) | set(engine2_usd.keys()) | set(carry_usd.keys()))
    netted_usd: Dict[str, float] = {}
    leg_attribution: Dict[str, Dict[str, float]] = {}

    for sym in all_syms:
        u1 = engine1_usd.get(sym, 0.0)
        u2 = engine2_usd.get(sym, 0.0)
        uc = carry_usd.get(sym, 0.0)
        net_val = round(u1 + u2 + uc, 4)
        leg_attribution[sym] = {
            "engine1_trend_usd": round(u1, 2),
            "engine2_momentum_usd": round(u2, 2),
            "carry_usd": round(uc, 2),
            "net_target_usd": round(net_val, 2),
        }
        if abs(net_val) >= 1.0:
            netted_usd[sym] = net_val

    gross_before_netting = (
        sum(abs(v) for v in engine1_usd.values())
        + sum(abs(v) for v in engine2_usd.values())
        + sum(abs(v) for v in carry_usd.values())
    )
    gross_after_netting = sum(abs(v) for v in netted_usd.values())

    return {
        "effective_budget_usdt": round(effective_budget_usdt, 2),
        "engine1_usd": engine1_usd,
        "engine2_usd": engine2_usd,
        "carry_usd": carry_usd,
        "netted_target_usd": netted_usd,
        "chandelier_stops": chandelier_stops,
        "attribution": leg_attribution,
        "netting_saved_usdt": round(max(0.0, gross_before_netting - gross_after_netting), 2),
    }
