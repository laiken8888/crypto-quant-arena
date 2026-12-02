from __future__ import annotations

import os
import unittest
from unittest.mock import patch

# 測試載入 server 前先阻擋自動背景冷啟動，避免測試過程等待網路請求
os.environ["WERKZEUG_RUN_MAIN"] = "false"
import server  # noqa: E402


class TestAdminPinSecurityAndCleanApi(unittest.TestCase):
    def setUp(self) -> None:
        server._booted = True  # 跳過背景執行緒啟動，聚焦路由與資安驗證
        self.client = server.app.test_client()

    def test_unset_pin_blocks_all_write_endpoints_with_403(self) -> None:
        """未設定 DASHBOARD_ADMIN_PIN 時，預設硬阻擋一切前端觸發之平倉、調倉、暫停與修改 Token (HTTP 403)"""
        with patch.dict(os.environ, {"DASHBOARD_ADMIN_PIN": "", "DASHBOARD_LOCK_READ": "false"}, clear=False):
            # 讀取預設開放
            r_ov = self.client.get("/api/overview")
            self.assertEqual(r_ov.status_code, 200)
            body_ov = r_ov.get_json()
            self.assertTrue(body_ov["ok"])
            self.assertFalse(body_ov["security"]["pin_configured"])
            # 驗證基準資金嚴格為 500 + 500 = 1,000U，無 100,000 殘留
            self.assertEqual(body_ov["overview"]["kpis"]["combined"]["base_capital_usdt"], 1000.0)
            self.assertEqual(body_ov["overview"]["kpis"]["pod_a"]["base_capital_usdt"], 500.0)
            self.assertEqual(body_ov["overview"]["kpis"]["pod_b2"]["base_capital_usdt"], 500.0)

            # 所有寫入與交易控制端點必須回傳 403 PIN_NOT_CONFIGURED
            for ep in [
                "/api/bot/toggle",
                "/api/bot/rebalance",
                "/api/bot/close",
                "/api/bot/kill_all",
                "/api/telegram/config",
                "/api/telegram/detect_chat_id",
                "/api/telegram/test",
            ]:
                resp = self.client.post(ep, json={"symbol": "BTC-USDT"})
                self.assertEqual(resp.status_code, 403, f"{ep} 未攔截！")
                self.assertEqual(resp.get_json().get("code"), "PIN_NOT_CONFIGURED")

    def test_configured_pin_enforces_401_and_allows_valid_bearer(self) -> None:
        """設定 DASHBOARD_ADMIN_PIN 後，錯誤或未帶密碼回傳 401，正確 Bearer Token 放行 200"""
        with patch.dict(os.environ, {"DASHBOARD_ADMIN_PIN": "BX-9527-PIN", "DASHBOARD_LOCK_READ": "false"}, clear=False):
            # 未帶密碼 -> 401
            r1 = self.client.post("/api/bot/toggle", json={})
            self.assertEqual(r1.status_code, 401)
            self.assertEqual(r1.get_json().get("code"), "INVALID_PIN")

            # 錯誤密碼 -> 401
            r2 = self.client.post("/api/bot/toggle", headers={"Authorization": "Bearer WRONG"}, json={})
            self.assertEqual(r2.status_code, 401)

            # 正確 Bearer Token -> 200
            r3 = self.client.post("/api/auth/verify", headers={"Authorization": "Bearer BX-9527-PIN"}, json={})
            self.assertEqual(r3.status_code, 200)
            self.assertTrue(r3.get_json()["verified"])

            r4 = self.client.post("/api/bot/toggle", headers={"X-Admin-Pin": "BX-9527-PIN"}, json={})
            self.assertEqual(r4.status_code, 200)
            self.assertTrue(r4.get_json()["ok"])

    def test_kline_rejects_legacy_short_timeframes(self) -> None:
        """K 線 API 僅允許 4h 與 1d，拒絕舊版 1m/5m/15m/30m/1h"""
        for bad_tf in ["1m", "5m", "15m", "30m", "1h"]:
            resp = self.client.get(f"/api/klines?symbol=BTC-USDT&interval={bad_tf}")
            self.assertEqual(resp.status_code, 400)

    def test_isolated_custom_capital_backtest_and_live_ticks(self) -> None:
        """驗證獨立自訂資金回測 API 支援不同本金規模 (1,000U 3v3 vs 10,000U 5v5) 且不污染實操持倉"""
        pos_before = server.orchestrator.db.get_positions()

        # 1,000U 微資金回測 -> 觸發 3v3
        r_1k = self.client.post(
            "/api/backtest/run",
            json={"initial_capital_usdt": 1000.0, "lookback_days": 45, "allocation_mode": "AUTO_META"},
        )
        self.assertEqual(r_1k.status_code, 200)
        bt_1k = r_1k.get_json()["backtest"]
        self.assertEqual(bt_1k["summary"]["initial_capital_usdt"], 1000.0)
        self.assertIn("3v3", bt_1k["params"]["basket_mode_label"])
        self.assertGreater(len(bt_1k["equity_curve"]), 20)

        # 10,000U 資金回測 (快取秒回) -> 觸發完整 5v5
        r_10k = self.client.post(
            "/api/backtest/run",
            json={"initial_capital_usdt": 10000.0, "lookback_days": 45, "allocation_mode": "AUTO_META"},
        )
        self.assertEqual(r_10k.status_code, 200)
        bt_10k = r_10k.get_json()["backtest"]
        self.assertEqual(bt_10k["summary"]["initial_capital_usdt"], 10000.0)
        self.assertIn("5v5", bt_10k["params"]["basket_mode_label"])

        # 實操 SQLite 持倉完全不受回測影響
        pos_after = server.orchestrator.db.get_positions()
        self.assertEqual(pos_before, pos_after)

        # 即時跳價串流端點
        r_ticks = self.client.get("/api/live_ticks")
        self.assertEqual(r_ticks.status_code, 200)
        self.assertIn("ticks", r_ticks.get_json())


if __name__ == "__main__":
    unittest.main()
