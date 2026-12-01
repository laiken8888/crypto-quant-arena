from __future__ import annotations

import unittest

from live.bingx_client import BingXAccountClient, is_pure_crypto_symbol, map_swap_order_side_params


class TestBingXPositionModeAndRedlines(unittest.TestCase):
    """涵蓋：BingX 單向 (One-Way) / 雙向 (Hedge Mode) 持倉映射、禁呼 Standard Futures 與提現紅線"""

    def test_one_way_mode_mapping(self) -> None:
        # 單向持倉開多 / 開空
        open_long = map_swap_order_side_params(delta_qty=0.05, is_reduce_only=False, hedge_mode=False)
        self.assertEqual(open_long, {"side": "BUY", "positionSide": "BOTH"})

        open_short = map_swap_order_side_params(delta_qty=-1.2, is_reduce_only=False, hedge_mode=False)
        self.assertEqual(open_short, {"side": "SELL", "positionSide": "BOTH"})

        # 單向持倉減倉止損必須帶 reduceOnly="true"
        close_long = map_swap_order_side_params(delta_qty=-0.05, is_reduce_only=True, hedge_mode=False)
        self.assertEqual(close_long, {"side": "SELL", "positionSide": "BOTH", "reduceOnly": "true"})

    def test_hedge_mode_fallback_mapping(self) -> None:
        # 當帳號有未平倉部位無法切換單向持倉時，必須正確映射 LONG / SHORT 且不帶衝突之 reduceOnly
        open_long = map_swap_order_side_params(delta_qty=0.1, is_reduce_only=False, hedge_mode=True)
        self.assertEqual(open_long, {"side": "BUY", "positionSide": "LONG"})

        close_long = map_swap_order_side_params(delta_qty=-0.1, is_reduce_only=True, hedge_mode=True)
        self.assertEqual(close_long, {"side": "SELL", "positionSide": "LONG"})
        self.assertNotIn("reduceOnly", close_long)

        open_short = map_swap_order_side_params(delta_qty=-2.0, is_reduce_only=False, hedge_mode=True)
        self.assertEqual(open_short, {"side": "SELL", "positionSide": "SHORT"})

        close_short = map_swap_order_side_params(delta_qty=2.0, is_reduce_only=True, hedge_mode=True)
        self.assertEqual(close_short, {"side": "BUY", "positionSide": "SHORT"})

    def test_forbid_standard_futures_and_withdraw(self) -> None:
        client = BingXAccountClient(account_label="TEST_A", allow_intra_transfer=False)
        with self.assertRaises(PermissionError):
            client._assert_endpoint_allowed("/openApi/contract/v1/allOrders")
        with self.assertRaises(PermissionError):
            client._assert_endpoint_allowed("/openApi/wallets/v1/capital/withdraw/apply")
        with self.assertRaises(PermissionError):
            client.transfer_intra_account_usdt(50.0, "SPOT_TO_SWAP")

    def test_pure_crypto_universe_filter(self) -> None:
        self.assertTrue(is_pure_crypto_symbol("BTC-USDT"))
        self.assertTrue(is_pure_crypto_symbol("SOL-USDT"))
        self.assertFalse(is_pure_crypto_symbol("USDC-USDT"))
        self.assertFalse(is_pure_crypto_symbol("WBTC-USDT"))
        self.assertFalse(is_pure_crypto_symbol("PAXG-USDT"))
        self.assertFalse(is_pure_crypto_symbol("NVDA-USDT"))
        self.assertFalse(is_pure_crypto_symbol("BTC3L-USDT"))


if __name__ == "__main__":
    unittest.main()
