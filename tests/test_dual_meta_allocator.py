from __future__ import annotations

import unittest

from live.dual_meta_allocator import DualAccountMetaAllocator


class TestDualAccountMetaAllocator(unittest.TestCase):
    """涵蓋：14天賽馬非對稱護欄、20% 觀察期有效預算縮放 min(實際餘額, Target) 與手動 UID 零手續費內轉提醒"""

    def setUp(self) -> None:
        self.cfg = {
            "guardrails": {"pod_a_min": 0.40, "pod_a_max": 0.85, "pod_b2_min": 0.10, "pod_b2_max": 0.50},
            "drawdown_controls": {"alert_dd_pct": 12.0, "probation_dd_pct": 20.0, "probation_scale": 0.20},
            "manual_transfer_notice": {"deviation_threshold_pct": 15.0, "min_transfer_usdt": 50.0},
        }
        self.allocator = DualAccountMetaAllocator(self.cfg, max_cap_a=500.0, max_cap_b=500.0)

    def test_probation_shrinks_effective_budget_without_withdrawal(self) -> None:
        # 帳號一穩健成長至 500U，帳號二從高點 640U 回撤超過 20% 跌至 500U 觸發觀察期
        curve_a = [460 + i * 0.8 for i in range(50)]
        curve_b = [640.0] * 25 + [500.0] * 25  # 回撤 21.875% >= 20% -> PROBATION_20PCT

        res = self.allocator.evaluate_budgets(
            actual_equity_a=500.0,
            actual_equity_b=500.0,
            equity_curve_a=curve_a,
            equity_curve_b=curve_b,
            enforce_live_cap=True,
        )
        self.assertEqual(res["pod_b2_status"], "PROBATION_20PCT")
        # 觀察期下帳號二有效預算立即壓縮 (<= 200 USDT)，剩餘資金自動留在帳號二空倉避險
        self.assertLessEqual(res["effective_budget_b"], 200.0)
        self.assertGreaterEqual(res["idle_safe_cash_b"], 300.0)

    def test_manual_uid_transfer_recommendation_when_deviation_exceeds_15pct(self) -> None:
        allocator_uncapped = DualAccountMetaAllocator(self.cfg, max_cap_a=2000.0, max_cap_b=2000.0)
        # 總資金 1,000U (帳號一僅有 350U、帳號二有 650U)，但 Pod A 表現極強獲得 >60% 目標權重 (>600U)
        curve_a = [300 + i * 2.5 for i in range(60)]
        curve_b = [650 + ((-1) ** i) * 8.0 for i in range(60)]

        res = allocator_uncapped.evaluate_budgets(
            actual_equity_a=350.0,
            actual_equity_b=650.0,
            equity_curve_a=curve_a,
            equity_curve_b=curve_b,
            enforce_live_cap=False,
        )
        # 帳號一有效預算受限於實際餘額 min(350, Target_A) = 350U，並產生手動 UID 零手續費內轉建議
        self.assertEqual(res["effective_budget_a"], 350.0)
        self.assertIsNotNone(res["manual_uid_transfer_advice"])
        self.assertEqual(res["manual_uid_transfer_advice"]["direction"], "ACCOUNT_B_TO_A")
        self.assertGreater(res["manual_uid_transfer_advice"]["amount_usdt"], 50.0)


if __name__ == "__main__":
    unittest.main()
