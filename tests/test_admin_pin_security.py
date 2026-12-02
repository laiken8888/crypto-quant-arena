from __future__ import annotations

import os
import unittest
from unittest.mock import patch

os.environ["WERKZEUG_RUN_MAIN"] = "false"
import server  # noqa: E402
from live.crypto_vault import decrypt_secret, encrypt_secret, mask_secret  # noqa: E402
from src.pods.pod_a_micro import evaluate_snowball_upgrade_state  # noqa: E402
from src.portfolio_stacker_audited import apply_cross_margin_portfolio_gate  # noqa: E402


class TestSnowballASecurityAndCore(unittest.TestCase):
    def setUp(self) -> None:
        server._booted = True
        self.client = server.app.test_client()

    def test_fernet_encryption_and_never_return_plaintext_secret(self) -> None:
        """驗證 Fernet AES 加密與遮罩機制，且 API 永不回傳明文 Secret"""
        with patch.dict(os.environ, {"APP_ENCRYPTION_KEY": "test-snowball-key", "DASHBOARD_ADMIN_PIN": "SNOW-PIN-88"}, clear=False):
            cipher = encrypt_secret("my-secret-bingx-value")
            self.assertNotIn("my-secret-bingx-value", cipher)
            self.assertEqual(decrypt_secret(cipher), "my-secret-bingx-value")
            self.assertEqual(mask_secret("my-secret-bingx-value"), "****alue")

            r_save = self.client.post(
                "/api/settings/bingx",
                headers={"X-Admin-Pin": "SNOW-PIN-88"},
                json={"api_key": "BXKEY12345678", "api_secret": "BXSECRET9999", "run_mode": "DRY_RUN", "max_capital_usdt": 1000},
            )
            self.assertEqual(r_save.status_code, 200)
            body = r_save.get_json()
            self.assertEqual(body["bingx"]["api_key_masked"], "****5678")
            self.assertNotIn("BXSECRET9999", str(body))

    def test_unset_pin_allows_dashboard_operations(self) -> None:
        """未設定 DASHBOARD_ADMIN_PIN 時，允許前端直接進行各項設定、重置模擬倉與切換模式"""
        with patch.dict(os.environ, {"DASHBOARD_ADMIN_PIN": ""}, clear=False):
            r_mode = self.client.post("/api/radar/mode", json={"mode": "MANUAL"})
            self.assertEqual(r_mode.status_code, 200)
            self.assertEqual(r_mode.get_json().get("pod_c_entry_mode"), "MANUAL")

    def test_snowball_upgrade_and_cross_margin_gate(self) -> None:
        """驗證雪球 A $3,000 站穩 7 天自動升艙與單帳號全倉總閘門硬上限"""
        st_low = evaluate_snowball_upgrade_state(1200.0, streak_days=0)
        self.assertFalse(st_low["upgraded"])
        self.assertEqual(st_low["cross_margin_cushion_pct"], 25.0)

        st_up = evaluate_snowball_upgrade_state(3200.0, streak_days=6)
        self.assertTrue(st_up["upgraded"])
        self.assertTrue(st_up["earn_module_active"])
        self.assertEqual(st_up["cross_margin_cushion_pct"], 35.0)

        gate = apply_cross_margin_portfolio_gate(
            pod_a_targets={"BTC-USDT": 600.0, "ETH-USDT": -5.0},
            pod_c_targets={"BTC-USDT": -200.0},
            account_equity_usdt=1000.0,
            available_margin_usdt=200.0,  # < 25% 觸發減倉 35%
        )
        self.assertTrue(gate["deleverage_triggered"])
        self.assertEqual(gate["netting_saved_usdt"], 400.0)
        self.assertTrue(len(gate["skipped_under_10u"]) >= 1)


if __name__ == "__main__":
    unittest.main()
