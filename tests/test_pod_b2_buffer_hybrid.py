from __future__ import annotations

import unittest

import numpy as np
import pandas as pd

from src.pods.pod_b2_spot_buffered import evaluate_pod_b2_spot_buffered


def _make_daily_df(start_price: float, end_price: float, days: int = 90) -> pd.DataFrame:
    prices = np.linspace(start_price, end_price, days)
    return pd.DataFrame({
        "time_sec": np.arange(days) * 86400,
        "open": prices * 0.995,
        "high": prices * 1.01,
        "low": prices * 0.99,
        "close": prices,
        "volume": np.full(days, 1000.0),
    })


class TestPodB2BufferAndHybridRouting(unittest.TestCase):
    """涵蓋：15% 偏離鎖倉緩衝帶、0~1x 現貨 100% 現金拘束、>1x 溢位資金費率 <25% 閘門與熊市做空"""

    def test_15pct_buffer_locks_minor_deviation(self) -> None:
        dfs = {
            "BTC-USDT": _make_daily_df(50000, 65000),
            "ETH-USDT": _make_daily_df(2200, 2900),
            "SOL-USDT": _make_daily_df(90, 130),
        }
        # 先算出理想目標權重
        initial = evaluate_pod_b2_spot_buffered(
            daily_dfs=dfs,
            current_weights={"BTC-USDT": 0.0, "ETH-USDT": 0.0, "SOL-USDT": 0.0},
            funding_3d_ann_pct={"BTC-USDT": 10.0, "ETH-USDT": 10.0, "SOL-USDT": 10.0},
            effective_budget_usdt=500.0,
        )
        # 當既有權重僅偏離 6% (< 15% 緩衝帶) 時，必須鎖倉不調倉！
        slightly_off = {s: w - 0.02 for s, w in initial["final_weights"].items()}
        buffered = evaluate_pod_b2_spot_buffered(
            daily_dfs=dfs,
            current_weights=slightly_off,
            funding_3d_ann_pct={"BTC-USDT": 10.0, "ETH-USDT": 10.0, "SOL-USDT": 10.0},
            effective_budget_usdt=500.0,
            rebalance_buffer_band=0.15,
        )
        self.assertTrue(buffered["portfolio_buffer_locked"])

    def test_spot_cash_constraint_and_funding_rate_gate(self) -> None:
        # 強多頭趨勢使原始目標 > 1.0x，但若近 3 日年化資金費率高達 32% (>= 25%)，溢位多單必須被阻擋，且現貨絕不超過 98% (490U)
        dfs = {
            "BTC-USDT": _make_daily_df(40000, 72000),
            "ETH-USDT": _make_daily_df(1800, 3400),
            "SOL-USDT": _make_daily_df(60, 145),
        }
        high_funding_res = evaluate_pod_b2_spot_buffered(
            daily_dfs=dfs,
            current_weights={},
            funding_3d_ann_pct={"BTC-USDT": 32.0, "ETH-USDT": 29.0, "SOL-USDT": 35.0},
            effective_budget_usdt=500.0,
            spot_cash_buffer_ratio=0.02,
            max_overflow_funding_pct=25.0,
        )
        self.assertLessEqual(high_funding_res["required_spot_usdt"], 490.01)
        self.assertEqual(sum(high_funding_res["swap_targets_usd"].values()), 0.0)

        # 當資金費率溫和 (12% < 25%) 時，允許 >1.0x 溢位多單進入永續合約
        low_funding_res = evaluate_pod_b2_spot_buffered(
            daily_dfs=dfs,
            current_weights={},
            funding_3d_ann_pct={"BTC-USDT": 12.0, "ETH-USDT": 11.0, "SOL-USDT": 14.0},
            effective_budget_usdt=500.0,
        )
        self.assertLessEqual(low_funding_res["required_spot_usdt"], 490.01)
        self.assertGreaterEqual(sum(low_funding_res["swap_targets_usd"].values()), 0.0)

    def test_confirmed_bear_routes_to_swap_short_only(self) -> None:
        dfs = {
            "BTC-USDT": _make_daily_df(70000, 48000),
            "ETH-USDT": _make_daily_df(3500, 2100),
            "SOL-USDT": _make_daily_df(160, 85),
        }
        bear_res = evaluate_pod_b2_spot_buffered(
            daily_dfs=dfs,
            current_weights={},
            funding_3d_ann_pct={"BTC-USDT": 5.0, "ETH-USDT": 5.0, "SOL-USDT": 5.0},
            effective_budget_usdt=500.0,
        )
        self.assertEqual(bear_res["required_spot_usdt"], 0.0)
        self.assertLess(sum(bear_res["swap_targets_usd"].values()), 0.0)


if __name__ == "__main__":
    unittest.main()
