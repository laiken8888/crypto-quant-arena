from __future__ import annotations

import unittest

from live.precision_filter import filter_and_balance_momentum_3v3, floor_to_precision
from src.portfolio import combine_pod_a_portfolio


class TestMicroPrecision3v3AndNetting(unittest.TestCase):
    """涵蓋：向下取整精度、微資金 500U 3v3 最小下單過濾與對側 Beta-Neutral 等比微調、Position Netting"""

    def test_floor_to_precision(self) -> None:
        self.assertEqual(floor_to_precision(0.1299, 2), 0.12)
        self.assertEqual(floor_to_precision(-15.999, 1), -15.9)
        self.assertEqual(floor_to_precision(123.8, 0), 123.0)

    def test_3v3_min_notional_drop_triggers_opposite_beta_neutral_rescale(self) -> None:
        # 模擬 500U 帳號之 70% 動能預算 = 350U，多頭 3 檔全部合法 (各 ~80U)，
        # 但空頭第 3 檔因交易所 tradeMinUSDT 設為 120U 而被過濾跳過 -> 多頭必須自動等比縮減以維持 Beta-Neutral！
        mom_budget = 350.0
        long_legs = [
            {"symbol": "SOL-USDT", "weight": 0.24, "beta": 1.0, "rank": 1},
            {"symbol": "SUI-USDT", "weight": 0.24, "beta": 1.0, "rank": 2},
            {"symbol": "AVAX-USDT", "weight": 0.24, "beta": 1.0, "rank": 3},
        ]
        short_legs = [
            {"symbol": "ADA-USDT", "weight": -0.24, "beta": 1.0, "rank": 18},
            {"symbol": "DOT-USDT", "weight": -0.24, "beta": 1.0, "rank": 19},
            {"symbol": "HIGHMIN-USDT", "weight": -0.24, "beta": 1.0, "rank": 20},
        ]
        price_map = {
            "SOL-USDT": 100.0,
            "SUI-USDT": 2.0,
            "AVAX-USDT": 25.0,
            "ADA-USDT": 0.5,
            "DOT-USDT": 5.0,
            "HIGHMIN-USDT": 50.0,
        }
        meta_map = {
            "SOL-USDT": {"quantityPrecision": 2, "tradeMinQuantity": 0.01, "tradeMinUSDT": 5.0},
            "SUI-USDT": {"quantityPrecision": 1, "tradeMinQuantity": 1.0, "tradeMinUSDT": 5.0},
            "AVAX-USDT": {"quantityPrecision": 2, "tradeMinQuantity": 0.1, "tradeMinUSDT": 5.0},
            "ADA-USDT": {"quantityPrecision": 0, "tradeMinQuantity": 10.0, "tradeMinUSDT": 5.0},
            "DOT-USDT": {"quantityPrecision": 1, "tradeMinQuantity": 0.5, "tradeMinUSDT": 5.0},
            # 故意讓 HIGHMIN-USDT 最小下單額高達 120 USDT，導致 ~84 USDT 空單被跳過
            "HIGHMIN-USDT": {"quantityPrecision": 1, "tradeMinQuantity": 3.0, "tradeMinUSDT": 120.0},
        }

        res = filter_and_balance_momentum_3v3(
            long_legs=long_legs,
            short_legs=short_legs,
            mom_budget_usdt=mom_budget,
            price_map=price_map,
            meta_map=meta_map,
        )

        self.assertEqual(len(res["short_legs"]), 2)
        self.assertEqual(len(res["long_legs"]), 3)
        self.assertTrue(res["rebalanced_opposite"])
        # 對側微調後，淨 Beta 美元曝險必須貼近 0 (< $5 USDT)
        self.assertLess(abs(res["net_beta_usd"]), 5.0)
        self.assertTrue(any("Beta-Neutral" in w for w in res["warnings"]))

    def test_pod_a_position_netting(self) -> None:
        # 若引擎一做多 SOL (+$37.5)，而引擎二做空 SOL (-$80.0)，合併後僅需淨做空 -$42.5！
        trend_states = {
            "BTC-USDT": {"side": 1, "chandelier_stop": 58000.0},
            "ETH-USDT": {"side": 0, "chandelier_stop": 0.0},
            "SOL-USDT": {"side": 1, "chandelier_stop": 65.0},
            "BNB-USDT": {"side": 0, "chandelier_stop": 0.0},
        }
        mom_basket = {"weights": {"SOL-USDT": -0.228571, "ADA-USDT": 0.228571}}
        comb = combine_pod_a_portfolio(
            trend_states=trend_states,
            momentum_basket=mom_basket,
            effective_budget_usdt=500.0,
            w_trend=0.30,
            w_momentum=0.70,
        )
        self.assertAlmostEqual(comb["netted_target_usd"]["SOL-USDT"], 37.5 - 80.0, places=1)
        self.assertGreater(comb["netting_saved_usdt"], 70.0)


if __name__ == "__main__":
    unittest.main()
