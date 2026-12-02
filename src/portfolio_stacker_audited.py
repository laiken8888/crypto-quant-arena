from __future__ import annotations

from typing import Any, Dict, List


def apply_cross_margin_portfolio_gate(
    pod_a_targets: Dict[str, float],
    pod_c_targets: Dict[str, float],
    account_equity_usdt: float,
    available_margin_usdt: float,
    max_gross_leverage: float = 3.5,
    max_net_long_leverage: float = 1.0,
    max_net_short_leverage: float = -0.6,
    max_single_coin_pct: float = 0.45,
    min_avail_margin_ratio: float = 0.25,
    deleverage_cut_ratio: float = 0.35,
    min_order_usdt: float = 10.0,
) -> Dict[str, Any]:
    """
    雪球 A 單一 BingX 全倉總閘門 (Cross Margin 5x)：
    1. 跨策略同幣種淨倉抵銷 (Position Netting)
    2. 單幣上限 <= 45% 權益
    3. 槓桿硬上限：Gross <= 3.5x, Net Long <= +1.0x, Net Short >= -0.6x
    4. 全倉可用保證金 < 25% 時，強制等比減倉 35%
    5. 單筆調倉 < 10 USDT 標記跳過（止損平倉不受此限）
    """
    eq = max(float(account_equity_usdt), 1.0)
    merged: Dict[str, float] = {}
    all_syms = set(pod_a_targets.keys()) | set(pod_c_targets.keys())

    netting_saved = 0.0
    for sym in all_syms:
        va = float(pod_a_targets.get(sym, 0.0))
        vc = float(pod_c_targets.get(sym, 0.0))
        if va * vc < 0:
            netting_saved += min(abs(va), abs(vc)) * 2.0
        net_v = va + vc
        if abs(net_v) >= 0.01:
            merged[sym] = net_v

    # 單幣上限 <= 45%
    max_coin_usd = eq * max_single_coin_pct
    for sym in list(merged.keys()):
        if abs(merged[sym]) > max_coin_usd:
            merged[sym] = max_coin_usd if merged[sym] > 0 else -max_coin_usd

    # Gross / Net 槓桿檢查
    gross_usd = sum(abs(v) for v in merged.values())
    gross_lev = gross_usd / eq
    if gross_lev > max_gross_leverage and gross_usd > 0:
        scale = (max_gross_leverage * eq) / gross_usd
        merged = {s: v * scale for s, v in merged.items()}

    net_usd = sum(merged.values())
    net_lev = net_usd / eq
    if net_lev > max_net_long_leverage and net_usd > 0:
        excess = net_usd - max_net_long_leverage * eq
        long_sum = sum(v for v in merged.values() if v > 0)
        if long_sum > 0:
            l_scale = max(0.0, (long_sum - excess) / long_sum)
            merged = {s: (v * l_scale if v > 0 else v) for s, v in merged.items()}
    elif net_lev < max_net_short_leverage and net_usd < 0:
        excess = abs(net_usd) - abs(max_net_short_leverage) * eq
        short_sum = sum(abs(v) for v in merged.values() if v < 0)
        if short_sum > 0:
            s_scale = max(0.0, (short_sum - excess) / short_sum)
            merged = {s: (v * s_scale if v < 0 else v) for s, v in merged.items()}

    # 可用保證金 < 25% 安全墊 -> 自動等比減倉 35%
    avail_ratio = float(available_margin_usdt) / eq
    deleverage_triggered = avail_ratio < min_avail_margin_ratio
    if deleverage_triggered:
        keep = 1.0 - deleverage_cut_ratio
        merged = {s: v * keep for s, v in merged.items()}

    final_targets: Dict[str, float] = {}
    skipped_under_10u: List[Dict[str, Any]] = []
    for sym, val in merged.items():
        if abs(val) < min_order_usdt:
            skipped_under_10u.append({"symbol": sym, "target_usd": round(val, 2), "reason": "低於 10 USDT 最小調倉門檻"})
        else:
            final_targets[sym] = round(val, 2)

    final_gross = sum(abs(v) for v in final_targets.values()) / eq
    final_net = sum(final_targets.values()) / eq

    return {
        "final_targets": final_targets,
        "skipped_under_10u": skipped_under_10u,
        "netting_saved_usdt": round(netting_saved, 2),
        "gross_leverage": round(final_gross, 3),
        "net_leverage": round(final_net, 3),
        "avail_margin_ratio_pct": round(avail_ratio * 100.0, 1),
        "deleverage_triggered": deleverage_triggered,
    }
