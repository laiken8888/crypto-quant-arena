from __future__ import annotations

from decimal import Decimal, ROUND_DOWN
from typing import Any, Dict, List, Tuple


def floor_to_precision(value: float, precision: int) -> float:
    """嚴格向下取整 (ROUND_DOWN) 至交易所允許的小數位數，杜絕浮點數進位導致餘額或精度報錯"""
    if value == 0.0:
        return 0.0
    sign = -1.0 if value < 0 else 1.0
    abs_dec = Decimal(str(abs(value)))
    quant = Decimal("1") if precision <= 0 else Decimal("1." + ("0" * precision))
    floored = abs_dec.quantize(quant, rounding=ROUND_DOWN)
    return float(floored) * sign


def quantize_order_leg(
    symbol: str,
    target_delta_usd: float,
    mark_price: float,
    instrument_meta: Dict[str, Any],
    safety_buffer: float = 1.02,
) -> Tuple[float, str]:
    """
    檢查單腿下單金額與數量是否符合 BingX `tradeMinQuantity`、`tradeMinUSDT` 與 `quantityPrecision`：
    - 回傳 `(signed_floored_qty, warning_message)`；若不達最小限制則回傳 `(0.0, warning_reason)`。
    """
    if mark_price <= 0 or abs(target_delta_usd) <= 0:
        return 0.0, ""

    q_prec = int(instrument_meta.get("quantityPrecision", 3))
    min_qty = float(instrument_meta.get("tradeMinQuantity", 0.001))
    # 微資金硬防線：取交易所 tradeMinUSDT 與 10.0 USDT 門檻之較高者（若測試傳入更高門檻如 120U 亦照常攔截）
    raw_min_usdt = float(instrument_meta.get("tradeMinUSDT", 5.0))
    min_usdt = max(raw_min_usdt, 10.0) if abs(target_delta_usd) < 10.0 else raw_min_usdt

    raw_qty = target_delta_usd / mark_price
    floored_qty = floor_to_precision(raw_qty, q_prec)
    abs_qty = abs(floored_qty)
    notional = abs_qty * mark_price

    effective_min_usdt = max(min_usdt, min_qty * mark_price) * safety_buffer
    if abs_qty < min_qty or notional < effective_min_usdt or notional < 10.0:
        warn = (
            f"[<10U/最小門檻跳單] {symbol}: 目標 ${abs(target_delta_usd):.2f} 取整後數量 {abs_qty} "
            f"(名義值 ${notional:.2f}) 低於最小限制 (minUSDT=${max(effective_min_usdt, 10.0):.2f})"
        )
        return 0.0, warn

    return floored_qty, ""


def filter_and_balance_momentum_3v3(
    long_legs: List[Dict[str, Any]],
    short_legs: List[Dict[str, Any]],
    mom_budget_usdt: float,
    price_map: Dict[str, float],
    meta_map: Dict[str, Dict[str, Any]],
    safety_buffer: float = 1.02,
) -> Dict[str, Any]:
    """
    微資金 (500U) 動能 3v3 籃子精度過濾與 Beta-Neutral 對側等比微調引擎：
    1. 先對多頭 3 檔與空頭 3 檔分別計算向下取整數量並過濾低於 `tradeMinUSDT`/`tradeMinQuantity` 之單腿
    2. 若任一側有單腿因交易所最小門檻被跳過（例如某高單價幣種最小下單單位過大），
       立即計算兩側實際存活之 Beta 加權美元曝險 `∑(Notional_i * Beta_i)`，
       將較大一側等比向下微調並重新向下取整，確保最終多空嚴格維持 Beta-Neutral！
    """
    warnings: List[str] = []
    valid_longs: List[Dict[str, Any]] = []
    valid_shorts: List[Dict[str, Any]] = []

    for leg in long_legs:
        sym = leg["symbol"]
        px = float(price_map.get(sym, 0.0))
        meta = meta_map.get(sym, {})
        target_usd = float(leg["weight"]) * mom_budget_usdt
        qty, warn = quantize_order_leg(sym, target_usd, px, meta, safety_buffer=safety_buffer)
        if qty > 0:
            valid_longs.append({
                **leg,
                "price": px,
                "qty": qty,
                "notional_usd": round(qty * px, 2),
                "beta_usd": qty * px * float(leg.get("beta", 1.0)),
            })
        elif warn:
            warnings.append(warn)

    for leg in short_legs:
        sym = leg["symbol"]
        px = float(price_map.get(sym, 0.0))
        meta = meta_map.get(sym, {})
        target_usd = float(leg["weight"]) * mom_budget_usdt  # 負值
        qty, warn = quantize_order_leg(sym, target_usd, px, meta, safety_buffer=safety_buffer)
        if qty < 0:
            valid_shorts.append({
                **leg,
                "price": px,
                "qty": qty,
                "notional_usd": round(qty * px, 2),
                "beta_usd": abs(qty * px) * float(leg.get("beta", 1.0)),
            })
        elif warn:
            warnings.append(warn)

    if not valid_longs or not valid_shorts:
        warnings.append("[Beta-Neutral 保護] 多空其中一側全部低於最小下單門檻，整組動能籃子暫停建倉避免單邊裸露！")
        return {
            "approved_qty": {},
            "approved_usd": {},
            "long_legs": [],
            "short_legs": [],
            "net_beta_usd": 0.0,
            "rebalanced_opposite": True,
            "warnings": warnings,
        }

    sum_long_beta_usd = sum(x["beta_usd"] for x in valid_longs)
    sum_short_beta_usd = sum(x["beta_usd"] for x in valid_shorts)
    rebalanced = False

    # 若因單腿跳過或精度截斷導致多空 Beta 曝險失衡超過 4%，同步等比縮減較大一側以維持 Beta-Neutral
    imbalance_ratio = abs(sum_long_beta_usd - sum_short_beta_usd) / max(sum_long_beta_usd, sum_short_beta_usd, 1e-9)
    if imbalance_ratio > 0.04:
        rebalanced = True
        if sum_long_beta_usd > sum_short_beta_usd:
            scale = sum_short_beta_usd / sum_long_beta_usd
            rescaled_longs = []
            for item in valid_longs:
                sym = item["symbol"]
                scaled_usd = abs(item["notional_usd"]) * scale
                q_new, w_msg = quantize_order_leg(sym, scaled_usd, item["price"], meta_map.get(sym, {}), safety_buffer)
                if q_new > 0:
                    item["qty"] = q_new
                    item["notional_usd"] = round(q_new * item["price"], 2)
                    item["beta_usd"] = q_new * item["price"] * float(item.get("beta", 1.0))
                    rescaled_longs.append(item)
                elif w_msg:
                    warnings.append(w_msg)
            valid_longs = rescaled_longs
            warnings.append(f"[Beta-Neutral 對側微調] 因空頭單腿過濾，已將多頭籃子等比縮放 {scale:.3f}x 維持市場中性")
        else:
            scale = sum_long_beta_usd / sum_short_beta_usd
            rescaled_shorts = []
            for item in valid_shorts:
                sym = item["symbol"]
                scaled_usd = -abs(item["notional_usd"]) * scale
                q_new, w_msg = quantize_order_leg(sym, scaled_usd, item["price"], meta_map.get(sym, {}), safety_buffer)
                if q_new < 0:
                    item["qty"] = q_new
                    item["notional_usd"] = round(q_new * item["price"], 2)
                    item["beta_usd"] = abs(q_new * item["price"]) * float(item.get("beta", 1.0))
                    rescaled_shorts.append(item)
                elif w_msg:
                    warnings.append(w_msg)
            valid_shorts = rescaled_shorts
            warnings.append(f"[Beta-Neutral 對側微調] 因多頭單腿過濾，已將空頭籃子等比縮放 {scale:.3f}x 維持市場中性")

    if not valid_longs or not valid_shorts:
        return {
            "approved_qty": {},
            "approved_usd": {},
            "long_legs": [],
            "short_legs": [],
            "net_beta_usd": 0.0,
            "rebalanced_opposite": True,
            "warnings": warnings,
        }

    approved_qty = {x["symbol"]: x["qty"] for x in (valid_longs + valid_shorts)}
    approved_usd = {x["symbol"]: x["notional_usd"] for x in (valid_longs + valid_shorts)}
    net_beta_usd = sum(x["beta_usd"] for x in valid_longs) - sum(x["beta_usd"] for x in valid_shorts)

    return {
        "approved_qty": approved_qty,
        "approved_usd": approved_usd,
        "long_legs": valid_longs,
        "short_legs": valid_shorts,
        "net_beta_usd": round(net_beta_usd, 3),
        "rebalanced_opposite": rebalanced,
        "warnings": warnings,
    }
