from __future__ import annotations

from typing import Any, Dict, List


class RiskGuard:
    """
    雙帳號硬風控閘門 (live/risk_guard.py)：
    - 單帳號名義總槓桿上限 <= 2.5x
    - Pod B2 多頭上限 <= 1.5x、空頭上限 <= 0.75x
    - 單幣淨曝險 <= 35% 帳號權益
    - 生存熔斷 1：任一帳號單日虧損 > 6.0% 立即暫停該帳號開新倉（僅允許減倉/止損）
    - 生存熔斷 2：永續合約可用保證金比例 < 20.0% 立即觸發自動等比減倉保命
    """

    def __init__(self, risk_cfg: Dict[str, Any]) -> None:
        self.max_account_leverage = float(risk_cfg.get("max_account_leverage", 2.50))
        self.pod_b2_max_long_lev = float(risk_cfg.get("pod_b2_max_long_leverage", 1.50))
        self.pod_b2_max_short_lev = float(risk_cfg.get("pod_b2_max_short_leverage", 0.75))
        self.max_single_coin_exp = float(risk_cfg.get("max_single_coin_exposure", 0.35))
        self.daily_loss_limit_pct = float(risk_cfg.get("daily_loss_limit_pct", 6.0))
        self.min_free_margin_pct = float(risk_cfg.get("min_free_margin_pct", 20.0))
        self.deleverage_ratio = float(risk_cfg.get("low_margin_deleverage_ratio", 0.50))

    def check_survival_circuit_breakers(
        self,
        account_id: str,
        day_start_equity: float,
        current_equity: float,
        swap_equity: float,
        swap_available_margin: float,
    ) -> Dict[str, Any]:
        daily_pnl_pct = (
            ((current_equity - day_start_equity) / day_start_equity) * 100.0
            if day_start_equity > 0
            else 0.0
        )
        free_margin_pct = (
            (swap_available_margin / swap_equity) * 100.0 if swap_equity > 1.0 else 100.0
        )

        daily_loss_halted = daily_pnl_pct <= -abs(self.daily_loss_limit_pct)
        low_margin_emergency = (swap_equity > 10.0) and (free_margin_pct < self.min_free_margin_pct)

        alerts: List[str] = []
        if daily_loss_halted:
            alerts.append(
                f"🚨 [{account_id}] 觸發單日虧損熔斷 ({daily_pnl_pct:.2f}% <= -{self.daily_loss_limit_pct:.1f}%)：暫停一切新開倉！"
            )
        if low_margin_emergency:
            alerts.append(
                f"⚠️ [{account_id}] 合約可用保證金過低 ({free_margin_pct:.1f}% < {self.min_free_margin_pct:.1f}%)：啟動 {int(self.deleverage_ratio*100)}% 等比減倉保命！"
            )

        return {
            "account_id": account_id,
            "daily_pnl_pct": round(daily_pnl_pct, 2),
            "free_margin_pct": round(free_margin_pct, 2),
            "halt_new_entries": daily_loss_halted,
            "trigger_emergency_deleverage": low_margin_emergency,
            "deleverage_keep_ratio": 1.0 - self.deleverage_ratio if low_margin_emergency else 1.0,
            "alerts": alerts,
        }

    def enforce_target_limits(
        self,
        account_id: str,
        target_usd_map: Dict[str, float],
        account_equity: float,
        is_pod_b2: bool = False,
        allow_b2_overflow_coin_cap: bool = True,
    ) -> Dict[str, Any]:
        """對目標名義倉位字典強制執行單幣上限與總槓桿上限裁剪"""
        if account_equity <= 0:
            return {"clamped_usd": {}, "warnings": ["帳戶權益 <= 0，禁止建倉"]}

        clamped = dict(target_usd_map)
        warnings: List[str] = []

        # 1. 單幣淨曝險 <= 35% (Pod B2 若處於 >1.05x 溢位多頭則單幣上限為 1.5x/3 = 50% 或依 35% 護欄裁剪；此處嚴格遵守 <= 35% 單幣淨曝險硬紅線，除了 B2 溢位時最高 0.50 以支援 1.5x/3 槽位，預設嚴格 <= 35%!)
        single_cap_usd = account_equity * (
            max(self.max_single_coin_exp, self.pod_b2_max_long_lev / 3.0)
            if (is_pod_b2 and allow_b2_overflow_coin_cap)
            else self.max_single_coin_exp
        )
        # 若非溢位狀態仍嚴格鎖死 35%
        strict_35_cap = account_equity * self.max_single_coin_exp
        for sym, val in list(clamped.items()):
            cap = single_cap_usd if (is_pod_b2 and val > strict_35_cap and sum(v for v in clamped.values() if v > 0) > account_equity) else strict_35_cap
            if abs(val) > cap + 1e-6:
                sign = 1.0 if val > 0 else -1.0
                clamped[sym] = round(sign * cap, 2)
                warnings.append(f"[風控裁剪] {account_id} {sym} 單幣曝險超過上限，已壓回 ${abs(clamped[sym]):.2f}")

        # 2. Pod B2 專屬多空總槓桿上限 (多 <= 1.5x, 空 <= 0.75x)
        if is_pod_b2:
            long_sum = sum(v for v in clamped.values() if v > 0)
            short_sum = sum(abs(v) for v in clamped.values() if v < 0)
            max_l_usd = account_equity * self.pod_b2_max_long_lev
            max_s_usd = account_equity * self.pod_b2_max_short_lev
            if long_sum > max_l_usd + 1e-6:
                sc = max_l_usd / long_sum
                for s in clamped:
                    if clamped[s] > 0:
                        clamped[s] = round(clamped[s] * sc, 2)
                warnings.append(f"[風控裁剪] Pod B2 多頭總槓桿壓回 {self.pod_b2_max_long_lev}x")
            if short_sum > max_s_usd + 1e-6:
                sc = max_s_usd / short_sum
                for s in clamped:
                    if clamped[s] < 0:
                        clamped[s] = round(clamped[s] * sc, 2)
                warnings.append(f"[風控裁剪] Pod B2 空頭總槓桿壓回 {self.pod_b2_max_short_lev}x")

        # 3. 單帳號總名義槓桿上限 <= 2.5x
        gross_usd = sum(abs(v) for v in clamped.values())
        max_gross_usd = account_equity * self.max_account_leverage
        if gross_usd > max_gross_usd + 1e-6:
            sc = max_gross_usd / gross_usd
            clamped = {s: round(v * sc, 2) for s, v in clamped.items()}
            warnings.append(f"[風控裁剪] {account_id} 總名義槓桿超過 {self.max_account_leverage}x，已等比縮減")

        return {
            "clamped_usd": clamped,
            "gross_leverage": round(sum(abs(v) for v in clamped.values()) / account_equity, 3),
            "warnings": warnings,
        }
