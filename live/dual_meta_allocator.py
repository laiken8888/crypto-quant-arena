from __future__ import annotations

from typing import Any, Dict, Sequence

from src.meta_allocator_final import compute_meta_allocation


class DualAccountMetaAllocator:
    """
    跨雙帳號無提現賽馬調度器 (live/dual_meta_allocator.py)：
    - 每 14 天 (UTC 00:10:00) 抓取帳號一與帳號二真實淨值，呼叫終版 `meta_allocator_final.py` 計算權重
    - 有效資金縮放機制 (Effective Budget Scaling)：
      `Effective_Budget = min(帳號實際餘額, Target_Budget, 安全硬上限)`
      絕不呼叫跨帳號提現 API！若某帳號進入 20% 觀察期，自動壓縮有效預算，剩餘資金留在原帳號空倉避險。
    - 當實際餘額與目標預算偏離 > 15% 且差額 > 50 USDT（且非觀察期刻意減倉）時，
      生成精確之「建議手動執行 BingX 內部 UID 零手續費劃轉」通知。
    """

    def __init__(self, meta_cfg: Dict[str, Any], max_cap_a: float = 500.0, max_cap_b: float = 500.0) -> None:
        self.cfg = meta_cfg
        self.max_cap_a = max_cap_a
        self.max_cap_b = max_cap_b

        guard = meta_cfg.get("guardrails", {})
        self.pod_a_min = float(guard.get("pod_a_min", 0.40))
        self.pod_a_max = float(guard.get("pod_a_max", 0.85))
        self.pod_b2_min = float(guard.get("pod_b2_min", 0.10))
        self.pod_b2_max = float(guard.get("pod_b2_max", 0.50))

        dd_cfg = meta_cfg.get("drawdown_controls", {})
        self.alert_dd_pct = float(dd_cfg.get("alert_dd_pct", 12.0))
        self.probation_dd_pct = float(dd_cfg.get("probation_dd_pct", 20.0))
        self.probation_scale = float(dd_cfg.get("probation_scale", 0.20))

        notice_cfg = meta_cfg.get("manual_transfer_notice", {})
        self.dev_threshold_pct = float(notice_cfg.get("deviation_threshold_pct", 15.0))
        self.min_transfer_usdt = float(notice_cfg.get("min_transfer_usdt", 50.0))

    def evaluate_budgets(
        self,
        actual_equity_a: float,
        actual_equity_b: float,
        equity_curve_a: Sequence[float],
        equity_curve_b: Sequence[float],
        enforce_live_cap: bool = True,
    ) -> Dict[str, Any]:
        total_equity = max(0.0, actual_equity_a + actual_equity_b)

        meta_res = compute_meta_allocation(
            equity_curve_a=equity_curve_a,
            equity_curve_b=equity_curve_b,
            pod_a_min=self.pod_a_min,
            pod_a_max=self.pod_a_max,
            pod_b2_min=self.pod_b2_min,
            pod_b2_max=self.pod_b2_max,
            alert_dd_pct=self.alert_dd_pct,
            probation_dd_pct=self.probation_dd_pct,
            probation_scale=self.probation_scale,
        )

        target_budget_a = round(total_equity * float(meta_res["weight_pod_a"]), 2)
        target_budget_b = round(total_equity * float(meta_res["weight_pod_b2"]), 2)

        eff_a = min(actual_equity_a, target_budget_a)
        eff_b = min(actual_equity_b, target_budget_b)
        if enforce_live_cap:
            eff_a = min(eff_a, self.max_cap_a)
            eff_b = min(eff_b, self.max_cap_b)

        idle_safe_cash_a = round(max(0.0, actual_equity_a - eff_a), 2)
        idle_safe_cash_b = round(max(0.0, actual_equity_b - eff_b), 2)

        # 檢查是否需發送「BingX 內部 UID 零手續費手動劃轉」建議
        # 若某帳號因觸發警戒/觀察期被主動縮減預算，無需把錢轉走，直接留原地避險；
        # 唯有某正常狀態帳號之 Target_Budget 高於其實際餘額超過 15% 總權益且 > 50U 時，建議從另一帳號手動內轉支援！
        transfer_advice = None
        shortfall_a = target_budget_a - actual_equity_a
        shortfall_b = target_budget_b - actual_equity_b

        if (
            meta_res["pod_a_status"] == "NORMAL"
            and shortfall_a > self.min_transfer_usdt
            and (shortfall_a / max(total_equity, 1.0) * 100.0) > self.dev_threshold_pct
        ):
            amt = round(min(shortfall_a, max(0.0, actual_equity_b - target_budget_b)), 2)
            if amt >= self.min_transfer_usdt:
                transfer_advice = {
                    "direction": "ACCOUNT_B_TO_A",
                    "from_account": "帳號二 (Pod B2)",
                    "to_account": "帳號一 (Pod A)",
                    "amount_usdt": amt,
                    "deviation_pct": round(shortfall_a / max(total_equity, 1.0) * 100.0, 1),
                    "message": (
                        f"💡【14天賽馬資金調度建議】帳號一 (Pod A) 目標預算 ${target_budget_a:.1f} 高於實際餘額 "
                        f"${actual_equity_a:.1f}（偏離 {shortfall_a/max(total_equity,1)*100:.1f}%）。\n"
                        f"👉 建議手動執行 **BingX 內部 UID 零手續費劃轉**：由 **帳號二 ➔ 帳號一** 轉入 **{amt:.2f} USDT**。"
                    ),
                }
        elif (
            meta_res["pod_b2_status"] == "NORMAL"
            and shortfall_b > self.min_transfer_usdt
            and (shortfall_b / max(total_equity, 1.0) * 100.0) > self.dev_threshold_pct
        ):
            amt = round(min(shortfall_b, max(0.0, actual_equity_a - target_budget_a)), 2)
            if amt >= self.min_transfer_usdt:
                transfer_advice = {
                    "direction": "ACCOUNT_A_TO_B",
                    "from_account": "帳號一 (Pod A)",
                    "to_account": "帳號二 (Pod B2)",
                    "amount_usdt": amt,
                    "deviation_pct": round(shortfall_b / max(total_equity, 1.0) * 100.0, 1),
                    "message": (
                        f"💡【14天賽馬資金調度建議】帳號二 (Pod B2) 目標預算 ${target_budget_b:.1f} 高於實際餘額 "
                        f"${actual_equity_b:.1f}（偏離 {shortfall_b/max(total_equity,1)*100:.1f}%）。\n"
                        f"👉 建議手動執行 **BingX 內部 UID 零手續費劃轉**：由 **帳號一 ➔ 帳號二** 轉入 **{amt:.2f} USDT**。"
                    ),
                }

        return {
            **meta_res,
            "total_equity_usdt": round(total_equity, 2),
            "actual_equity_a": round(actual_equity_a, 2),
            "actual_equity_b": round(actual_equity_b, 2),
            "target_budget_a": target_budget_a,
            "target_budget_b": target_budget_b,
            "effective_budget_a": round(eff_a, 2),
            "effective_budget_b": round(eff_b, 2),
            "idle_safe_cash_a": idle_safe_cash_a,
            "idle_safe_cash_b": idle_safe_cash_b,
            "manual_uid_transfer_advice": transfer_advice,
        }
