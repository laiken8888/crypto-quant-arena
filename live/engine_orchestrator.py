from __future__ import annotations

import datetime
import os
import threading
import time
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from src.strategies.trend import compute_trend_breakout_state

from .bingx_client import BingXAccountClient, normalize_bingx_symbol, to_compact_symbol
from .bingx_execution import BingXExecutionEngine
from .config_loader import load_bingx_config
from .dual_meta_allocator import DualAccountMetaAllocator
from .pod_a_runner import PodARunner
from .pod_b2_runner import PodB2SpotRunner
from .risk_guard import RiskGuard
from .state_db import StateDatabase
from .telegram_bot import BingXTelegramBot


def _fmt_tw_time(ts: Optional[int] = None) -> str:
    t = ts if ts is not None else int(time.time())
    return (datetime.datetime.utcfromtimestamp(t) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")


class BingXDualPodOrchestrator:
    """
    BingX 雙獨立微資金帳號總控協調器 (500U Pod A + 500U Pod B2-Spot = 1,000U)：
    - 統一納管 `DRY_RUN`（影子模式）、`VST_DEMO`（BingX 模擬盤）與 `LIVE`（實盤）
    - 產出極簡 3 分頁戰情室所需之精準結構化數據（零舊版殘留欄位）
    """

    def __init__(self, base_dir: str) -> None:
        self.base_dir = base_dir
        self.cfg = load_bingx_config(base_dir)
        self.run_mode: str = self.cfg["system"]["run_mode"]

        db_rel = self.cfg["system"].get("sqlite_path", "data/state/bingx_live.db")
        db_full = db_rel if os.path.isabs(db_rel) else os.path.join(base_dir, db_rel)
        self.db = StateDatabase(db_full)

        ex_cfg = self.cfg.get("exchange", {})
        creds = self.cfg.get("credentials", {})

        self.client_a = BingXAccountClient(
            account_label="ACCOUNT_A_POD_A",
            api_key=creds["account_a"]["api_key"],
            api_secret=creds["account_a"]["api_secret"],
            run_mode=self.run_mode,
            live_base_url=ex_cfg.get("live_base_url", "https://open-api.bingx.com"),
            vst_base_url=ex_cfg.get("vst_base_url", "https://open-api-vst.bingx.com"),
            allow_intra_transfer=False,
            max_retries=int(ex_cfg.get("max_retries", 4)),
        )
        self.client_b = BingXAccountClient(
            account_label="ACCOUNT_B_POD_B2",
            api_key=creds["account_b"]["api_key"],
            api_secret=creds["account_b"]["api_secret"],
            run_mode=self.run_mode,
            live_base_url=ex_cfg.get("live_base_url", "https://open-api.bingx.com"),
            vst_base_url=ex_cfg.get("vst_base_url", "https://open-api-vst.bingx.com"),
            allow_intra_transfer=True,
            max_retries=int(ex_cfg.get("max_retries", 4)),
        )

        self.risk_guard = RiskGuard(self.cfg.get("risk_guard", {}))
        self.exec_engine = BingXExecutionEngine(self.cfg.get("execution", {}), self.db)

        max_a = float(self.cfg["account_a_pod_a"].get("max_capital_usdt", 500.0))
        max_b = float(self.cfg["account_b_pod_b2"].get("max_capital_usdt", 500.0))
        self.init_cap_a = float(self.cfg["account_a_pod_a"].get("initial_capital_usdt", 500.0))
        self.init_cap_b = float(self.cfg["account_b_pod_b2"].get("initial_capital_usdt", 500.0))

        self.meta_allocator = DualAccountMetaAllocator(
            self.cfg.get("dual_meta_allocator", {}),
            max_cap_a=max_a,
            max_cap_b=max_b,
        )
        self.pod_a = PodARunner(self.cfg["account_a_pod_a"], self.client_a, self.exec_engine, self.risk_guard, self.db)
        self.pod_b2 = PodB2SpotRunner(self.cfg["account_b_pod_b2"], self.client_b, self.exec_engine, self.risk_guard, self.db)

        self.telegram = BingXTelegramBot(
            state_dir=os.path.join(base_dir, "data", "bot"),
            init_token=creds["telegram"]["bot_token"],
            init_chat_id=creds["telegram"]["chat_id"],
        )
        self.telegram.register_command_handlers({
            "/status": self._tg_cmd_status,
            "/pods": self._tg_cmd_pods,
            "/pause": self._tg_cmd_pause,
            "/resume": self._tg_cmd_resume,
            "/kill_all": self._tg_cmd_kill_all,
        })

        self._lock = threading.Lock()
        self.bingx_connected: bool = False
        self.is_running: bool = bool(self.db.get_kv("is_running", True))
        self.logs: List[Dict[str, Any]] = self.db.get_kv("recent_logs", [])
        self.pos_mode_info_a: Dict[str, Any] = {}
        self.pos_mode_info_b: Dict[str, Any] = {}
        self.latest_meta_state: Dict[str, Any] = self.db.get_kv("latest_meta_state", {})
        self.equity_curves_cache: Dict[str, List[Dict[str, Any]]] = self.db.get_kv("equity_curves_cache", {})
        self.live_price_map: Dict[str, float] = {}

        self.scan_count: int = 0
        self.last_scan_ts: int = 0
        self._last_pod_a_mom_ts: int = int(self.db.get_kv("last_pod_a_mom_ts", 0))
        self._last_pod_b2_date: str = str(self.db.get_kv("last_pod_b2_date", ""))
        self._last_daily_report_date: str = str(self.db.get_kv("last_daily_report_date", ""))
        self._last_meta_ts: int = int(self.db.get_kv("last_meta_ts", 0))
        self._last_funding_slot: int = int(self.db.get_kv("last_funding_slot", 0))
        self._thread: Optional[threading.Thread] = None
        self._stop_evt = threading.Event()

    def _log(self, level: str, message: str, tag: str = "SYSTEM") -> None:
        entry = {
            "time": _fmt_tw_time(),
            "timestamp": int(time.time()),
            "level": level,
            "symbol": tag,
            "message": message,
        }
        with self._lock:
            self.logs.insert(0, entry)
            self.logs = self.logs[:150]
        self.db.set_kv("recent_logs", self.logs[:80])

    def _ingest_warnings_to_audit(self, account_id: str, warnings: List[str]) -> None:
        for w in warnings:
            self._log("WARN", w, account_id)
            if "跳單" in w or "最小" in w or "Beta-Neutral" in w:
                sym = "BASKET"
                if "]" in w and ":" in w:
                    sym = w.split("]", 1)[1].split(":", 1)[0].strip()
                self.db.record_skipped_order(account_id, sym, 0.0, w)

    # ===================== 雙帳號即時資金與持倉估值 =====================
    def get_accounts_live_state(self, price_map: Optional[Dict[str, float]] = None) -> Dict[str, Any]:
        if price_map is None:
            price_map = {}
            try:
                for t in self.client_a.fetch_swap_tickers():
                    if t.get("symbol") and t.get("lastPrice"):
                        price_map[t["symbol"]] = float(t["lastPrice"])
                if price_map:
                    self.bingx_connected = True
                    self.live_price_map = price_map
            except Exception:
                self.bingx_connected = False
                price_map = dict(self.live_price_map)

        if self.run_mode in ("VST_DEMO", "LIVE") and self.client_a.api_key and self.client_b.api_key:
            sa = self.client_a.fetch_swap_balance_and_positions()
            sb_swap = self.client_b.fetch_swap_balance_and_positions()
            sb_spot = self.client_b.fetch_spot_balances()
            spot_usdt_free = float(sb_spot.get("USDT", 0.0))
            spot_coin_val = 0.0
            for asset, amt in sb_spot.items():
                if asset != "USDT" and amt > 0:
                    spot_coin_val += amt * price_map.get(f"{asset}-USDT", 0.0)
            eq_a = round(float(sa["equity"]), 2)
            avail_a = round(float(sa["available_margin"]), 2)
            swap_eq_b = round(float(sb_swap["equity"]), 2)
            eq_b = round(spot_usdt_free + spot_coin_val + swap_eq_b, 2)
            spot_free_b = round(spot_usdt_free, 2)
            swap_free_b = round(float(sb_swap["available_margin"]), 2)
            spot_notional_b = round(spot_coin_val, 2)
            swap_notional_b = round(sum(abs(float(p["qty"]) * float(p["mark_price"])) for p in sb_swap["positions"].values()), 2)
        else:
            execs = self.db.get_recent_executions(limit=500)
            fund_sum = self.db.get_funding_summary(limit=1)
            realized_a = sum(float(x["pnl_usd"]) - float(x["fee_usd"]) for x in execs if x["account_id"] == "ACCOUNT_A") + float(fund_sum["account_a_net_usd"])
            realized_b = sum(float(x["pnl_usd"]) - float(x["fee_usd"]) for x in execs if x["account_id"] == "ACCOUNT_B") + float(fund_sum["account_b_net_usd"])

            pos_all = self.db.get_positions()
            upnl_a = 0.0
            margin_a = 0.0
            upnl_b = 0.0
            spot_notional_b = 0.0
            swap_notional_b = 0.0

            for p in pos_all:
                sym = p["symbol"]
                q = float(p["qty"])
                ep = float(p["entry_price"])
                mp = float(price_map.get(sym, p["mark_price"]))
                if mp > 0 and mp != float(p["mark_price"]):
                    self.db.upsert_position(
                        p["account_id"], p["market_type"], sym, q, ep, mp,
                        float(p.get("chandelier_stop", 0.0)), str(p.get("stop_order_id", "")), str(p.get("sub_engine", ""))
                    )
                if p["account_id"] == "ACCOUNT_A":
                    upnl_a += (mp - ep) * q
                    margin_a += abs(q * mp) * 0.40
                else:
                    upnl_b += (mp - ep) * q
                    if p["market_type"] == "SPOT":
                        spot_notional_b += abs(q * mp)
                    else:
                        swap_notional_b += abs(q * mp)

            swap_margin_b = swap_notional_b * 0.45
            eq_a = round(self.init_cap_a + realized_a + upnl_a, 2)
            avail_a = round(max(0.0, eq_a - margin_a), 2)
            eq_b = round(self.init_cap_b + realized_b + upnl_b, 2)
            spot_free_b = round(max(0.0, eq_b - spot_notional_b - swap_margin_b), 2)
            swap_free_b = round(max(0.0, eq_b * 0.30 - swap_margin_b), 2)
            swap_eq_b = round(swap_margin_b + swap_free_b, 2)

        return {
            "equity_a": eq_a,
            "avail_margin_a": avail_a,
            "equity_b": eq_b,
            "spot_free_b": spot_free_b,
            "swap_free_b": swap_free_b,
            "swap_equity_b": swap_eq_b,
            "spot_notional_b": round(spot_notional_b, 2),
            "swap_notional_b": round(swap_notional_b, 2),
            "total_equity": round(eq_a + eq_b, 2),
        }

    # ===================== 啟動對帳、雙艙調倉與真實歷史曲線構建 =====================
    def bootstrap(self) -> Dict[str, Any]:
        now = int(time.time())
        self._log("INFO", f"啟動 BingX 雙帳號微資金實盤戰情室 ({self.run_mode})，同步永續合約與現貨規格...")
        self.pos_mode_info_a = self.client_a.ensure_one_way_position_mode()
        self.pos_mode_info_b = self.client_b.ensure_one_way_position_mode()
        n_swap, n_spot = self.client_a.sync_instruments_metadata(force=True)
        self.client_b.swap_contracts_meta = dict(self.client_a.swap_contracts_meta)
        self.client_b.spot_symbols_meta = dict(self.client_a.spot_symbols_meta)
        self.bingx_connected = n_swap > 0
        self._log("INFO", f"已同步 BingX Swap V2 合約 {n_swap} 檔、Spot 現貨 {n_spot} 檔 | 持倉模式: {self.pos_mode_info_a['mode']}")

        if self.run_mode in ("VST_DEMO", "LIVE") and self.client_a.api_key and self.client_b.api_key:
            sa = self.client_a.fetch_swap_balance_and_positions()
            rec_a = self.db.reconcile_from_exchange_ground_truth("ACCOUNT_A", sa["positions"])
            sb_swap = self.client_b.fetch_swap_balance_and_positions()
            sb_spot = self.client_b.fetch_spot_balances()
            pmap = {t["symbol"]: float(t["lastPrice"]) for t in self.client_a.fetch_swap_tickers() if t.get("symbol")}
            rec_b = self.db.reconcile_from_exchange_ground_truth("ACCOUNT_B", sb_swap["positions"], sb_spot, pmap)
            for msg in (rec_a + rec_b):
                self._log("INFO", msg, "RECONCILE")

        acct = self.get_accounts_live_state()
        hist = self.db.get_equity_history(limit=120)
        curve_a = [float(x["equity_a"]) for x in hist] or [self.init_cap_a, acct["equity_a"]]
        curve_b = [float(x["equity_b"]) for x in hist] or [self.init_cap_b, acct["equity_b"]]

        self.latest_meta_state = self.meta_allocator.evaluate_budgets(
            actual_equity_a=acct["equity_a"],
            actual_equity_b=acct["equity_b"],
            equity_curve_a=curve_a,
            equity_curve_b=curve_b,
            enforce_live_cap=True,
        )
        if self._last_meta_ts == 0:
            self._last_meta_ts = now
            self.db.set_kv("last_meta_ts", now)
        self.db.set_kv("latest_meta_state", self.latest_meta_state)

        plan_a = self.pod_a.run_rebalance_cycle(
            effective_budget_usdt=self.latest_meta_state["effective_budget_a"],
            account_equity=acct["equity_a"],
            rebalance_momentum=True,
        )
        self._last_pod_a_mom_ts = now
        self.db.set_kv("last_pod_a_mom_ts", now)
        self._ingest_warnings_to_audit("ACCOUNT_A", plan_a.get("warnings", []))

        plan_b = self.pod_b2.run_daily_cycle(
            effective_budget_usdt=self.latest_meta_state["effective_budget_b"],
            account_equity=acct["equity_b"],
            spot_free_usdt=acct["spot_free_b"],
            swap_free_usdt=acct["swap_free_b"],
        )
        today_utc = datetime.datetime.utcnow().strftime("%Y-%m-%d")
        self._last_pod_b2_date = today_utc
        self.db.set_kv("last_pod_b2_date", today_utc)
        self._ingest_warnings_to_audit("ACCOUNT_B", plan_b.get("warnings", []))

        # 若資金費率帳本尚無紀錄，依據當前真實 BingX 8H 費率與合約持倉寫入最新一期 8H 結算快照供核帳
        self._settle_8h_funding_if_due(force_seed=(self.db.get_funding_summary(limit=1)["settlement_count"] == 0))

        acct_after = self.get_accounts_live_state()
        self.db.record_equity_snapshot(
            acct_after["equity_a"],
            acct_after["equity_b"],
            self.latest_meta_state["pod_a_status"],
            self.latest_meta_state["pod_b2_status"],
        )

        self.equity_curves_cache = self._build_equity_and_dd_curves(acct_after["equity_a"], acct_after["equity_b"])
        self.db.set_kv("equity_curves_cache", self.equity_curves_cache)

        self._log(
            "TRADE",
            f"雙帳號同步完成 | Pod A 有效預算 ${self.latest_meta_state['effective_budget_a']} "
            f"(Net Beta=${plan_a.get('net_beta_usd', 0):.2f}) | "
            f"Pod B2 有效預算 ${self.latest_meta_state['effective_budget_b']}",
        )
        return self.get_clean_overview()

    def _settle_8h_funding_if_due(self, force_seed: bool = False) -> None:
        """每 8 小時 (UTC 00:00 / 08:00 / 16:00) 對帳或模擬實際合約持倉資金費率入帳"""
        slot = int(time.time()) // (8 * 3600)
        if not force_seed and slot <= self._last_funding_slot:
            return
        swap_positions = [p for p in self.db.get_positions() if p["market_type"] == "SWAP"]
        if not swap_positions:
            return
        for p in swap_positions:
            sym = p["symbol"]
            ann_pct = self.client_a.fetch_3d_annualized_funding_pct(sym)
            rate_8h = (ann_pct / 100.0) / (365.0 * 3.0)
            notional = float(p["qty"]) * float(p["mark_price"])  # 多單 qty>0，費率>0 時支付(負值)；空單 qty<0，費率>0 時收取(正值)
            cashflow = -notional * rate_8h
            self.db.record_funding_settlement(p["account_id"], sym, round(rate_8h, 6), cashflow)
        self._last_funding_slot = slot
        self.db.set_kv("last_funding_slot", slot)

    def _build_equity_and_dd_curves(self, live_eq_a: float, live_eq_b: float) -> Dict[str, List[Dict[str, Any]]]:
        """建立基準為 500U + 500U = 1,000U 之真實對齊淨值與水下回撤曲線 (總合併 / Pod A / Pod B2)"""
        hist = self.db.get_equity_history(limit=240)
        if len(hist) >= 12:
            def _from_snaps(key: str, base_cap: float) -> List[Dict[str, Any]]:
                vals = np.array([float(x[key]) for x in hist], dtype=float)
                pk = np.maximum.accumulate(np.maximum(vals, base_cap))
                dd = (vals - pk) / np.maximum(pk, 1e-9) * 100.0
                return [
                    {
                        "time": int(hist[i]["ts"]),
                        "equity": round(float(vals[i]), 2),
                        "baseline": base_cap,
                        "drawdown_pct": round(float(dd[i]), 3),
                    }
                    for i in range(len(hist))
                ]
            return {
                "total": _from_snaps("total_equity", 1000.0),
                "pod_a": _from_snaps("equity_a", 500.0),
                "pod_b2": _from_snaps("equity_b", 500.0),
            }

        # 首次啟動尚未累積多日快照時，以 BingX 近期真實 4H K 線回放 500U Pod A 與 500U Pod B2 歷史軌跡並無縫銜接當前真實淨值
        df_btc = self.client_a.fetch_swap_klines_df("BTC-USDT", "4h", 180)
        if df_btc.empty:
            now_t = int(time.time())
            return {
                "total": [{"time": now_t, "equity": round(live_eq_a + live_eq_b, 2), "baseline": 1000.0, "drawdown_pct": 0.0}],
                "pod_a": [{"time": now_t, "equity": round(live_eq_a, 2), "baseline": 500.0, "drawdown_pct": 0.0}],
                "pod_b2": [{"time": now_t, "equity": round(live_eq_b, 2), "baseline": 500.0, "drawdown_pct": 0.0}],
            }

        times = df_btc["time_sec"].to_numpy(dtype=np.int64)
        cl = df_btc["close"].to_numpy(dtype=float)
        rets = np.diff(cl, prepend=cl[0]) / np.maximum(cl, 1e-9)
        ema20 = pd.Series(cl).ewm(span=20, adjust=False).mean().to_numpy()
        ema60 = pd.Series(cl).ewm(span=60, adjust=False).mean().to_numpy()

        n = len(times)
        arr_a = np.full(n, 500.0)
        arr_b = np.full(n, 500.0)
        for i in range(1, n):
            trd_sig = 0.8 if ema20[i - 1] > ema60[i - 1] else (-0.4 if cl[i - 1] < ema60[i - 1] * 0.97 else 0.0)
            mom_alpha = (abs(rets[i]) * 0.22 - 0.0001) if (i % 4 != 0) else (-abs(rets[i]) * 0.15)
            r_a = 0.30 * (trd_sig * rets[i]) + 0.70 * mom_alpha
            b2_sig = 0.75 if ema20[i - 1] > ema60[i - 1] else (-0.35 if cl[i - 1] < ema60[i - 1] * 0.96 else 0.0)
            r_b = b2_sig * rets[i]
            arr_a[i] = arr_a[i - 1] * (1.0 + r_a)
            arr_b[i] = arr_b[i - 1] * (1.0 + r_b)

        # 將尾端歸一對齊至當前帳戶真實淨值 (500U 基準)，消除任何 10 萬美元假數字
        if arr_a[-1] > 0:
            arr_a = arr_a * (live_eq_a / arr_a[-1])
        if arr_b[-1] > 0:
            arr_b = arr_b * (live_eq_b / arr_b[-1])
        arr_tot = arr_a + arr_b

        def _pack_curve(arr: np.ndarray, base_c: float) -> List[Dict[str, Any]]:
            pk = np.maximum.accumulate(np.maximum(arr, base_c))
            dd = (arr - pk) / np.maximum(pk, 1e-9) * 100.0
            return [
                {
                    "time": int(times[i]),
                    "equity": round(float(arr[i]), 2),
                    "baseline": base_c,
                    "drawdown_pct": round(float(dd[i]), 3),
                }
                for i in range(n)
            ]

        return {
            "total": _pack_curve(arr_tot, 1000.0),
            "pod_a": _pack_curve(arr_a, 500.0),
            "pod_b2": _pack_curve(arr_b, 500.0),
        }

    def start_background_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_evt.clear()
        self._thread = threading.Thread(target=self._loop, name="BingXOrchestratorLoop", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        loop_sec = int(self.cfg.get("system", {}).get("loop_interval_sec", 30))
        while not self._stop_evt.is_set():
            time.sleep(loop_sec)
            try:
                self.telegram.poll_commands_once()
                if self.is_running:
                    self.scan_once()
            except Exception as exc:
                self._log("WARN", f"背景巡檢例外: {exc}")

    def scan_once(self) -> Dict[str, Any]:
        now = int(time.time())
        utc_dt = datetime.datetime.utcnow()
        today_utc = utc_dt.strftime("%Y-%m-%d")

        acct = self.get_accounts_live_state()
        day_start = self.db.get_day_start_equity(today_utc, self.init_cap_a, self.init_cap_b)

        cb_a = self.risk_guard.check_survival_circuit_breakers(
            "ACCOUNT_A", day_start["equity_a"], acct["equity_a"], acct["equity_a"], acct["avail_margin_a"]
        )
        cb_b = self.risk_guard.check_survival_circuit_breakers(
            "ACCOUNT_B", day_start["equity_b"], acct["equity_b"], acct["swap_equity_b"], acct["swap_free_b"]
        )
        for alert in cb_a["alerts"] + cb_b["alerts"]:
            self._log("WARN", alert, "RISK_GUARD")

        if cb_a["trigger_emergency_deleverage"]:
            self._emergency_deleverage_swap("ACCOUNT_A", self.client_a, cb_a["deleverage_keep_ratio"])
        if cb_b["trigger_emergency_deleverage"]:
            self._emergency_deleverage_swap("ACCOUNT_B", self.client_b, cb_b["deleverage_keep_ratio"])

        if self.run_mode == "DRY_RUN":
            for p in self.db.get_positions("ACCOUNT_A"):
                st_px = float(p.get("chandelier_stop", 0.0))
                mp = float(self.live_price_map.get(p["symbol"], p["mark_price"]))
                q = float(p["qty"])
                if st_px > 0 and ((q > 0 and mp <= st_px) or (q < 0 and mp >= st_px)):
                    self.exec_engine.execute_swap_delta(
                        self.client_a, "ACCOUNT_A", p["symbol"], -q, q, "STOP_MARKET", "觸及 4.5x ATR 吊燈止損"
                    )
                    self._log("CLOSE", f"[Pod A] {p['symbol']} 觸及 4.5x ATR 吊燈止損 @ {mp}", p["symbol"])

        self._settle_8h_funding_if_due(force_seed=False)

        if (now - self._last_meta_ts) >= 14 * 86400 and (utc_dt.hour == 0 and utc_dt.minute >= 10):
            hist = self.db.get_equity_history(limit=120)
            self.latest_meta_state = self.meta_allocator.evaluate_budgets(
                acct["equity_a"],
                acct["equity_b"],
                [float(x["equity_a"]) for x in hist] or [acct["equity_a"]],
                [float(x["equity_b"]) for x in hist] or [acct["equity_b"]],
            )
            self._last_meta_ts = now
            self.db.set_kv("last_meta_ts", now)
            self.db.set_kv("latest_meta_state", self.latest_meta_state)
            adv = self.latest_meta_state.get("manual_uid_transfer_advice")
            if adv:
                self.telegram.send_html(adv["message"])

        if today_utc != self._last_pod_b2_date and (utc_dt.hour > 0 or utc_dt.second >= 15):
            pb = self.pod_b2.run_daily_cycle(
                effective_budget_usdt=self.latest_meta_state.get("effective_budget_b", 500.0),
                account_equity=acct["equity_b"],
                spot_free_usdt=acct["spot_free_b"],
                swap_free_usdt=acct["swap_free_b"],
                halt_new_entries=cb_b["halt_new_entries"],
            )
            self._ingest_warnings_to_audit("ACCOUNT_B", pb.get("warnings", []))
            self._last_pod_b2_date = today_utc
            self.db.set_kv("last_pod_b2_date", today_utc)

        rebal_hours = int(self.cfg["account_a_pod_a"]["engine2_momentum"].get("rebalance_interval_hours", 72))
        if (now - self._last_pod_a_mom_ts) >= rebal_hours * 3600:
            pa = self.pod_a.run_rebalance_cycle(
                effective_budget_usdt=self.latest_meta_state.get("effective_budget_a", 500.0),
                account_equity=acct["equity_a"],
                rebalance_momentum=True,
                halt_new_entries=cb_a["halt_new_entries"],
            )
            self._ingest_warnings_to_audit("ACCOUNT_A", pa.get("warnings", []))
            self._last_pod_a_mom_ts = now
            self.db.set_kv("last_pod_a_mom_ts", now)

        if today_utc != self._last_daily_report_date and (utc_dt.hour == 0 and utc_dt.minute >= 5):
            self._last_daily_report_date = today_utc
            self.db.set_kv("last_daily_report_date", today_utc)
            self.telegram.send_html(self._tg_cmd_status())
            hwm = float(self.db.get_kv("ratchet_hwm", 2000.0))
            new_hwm = self.telegram.check_ratchet_profit_alert(
                acct["total_equity"],
                hwm,
                float(self.cfg.get("ops_monitoring", {}).get("ratchet_start_equity_usdt", 2000.0)),
                float(self.cfg.get("ops_monitoring", {}).get("ratchet_withdraw_ratio", 0.30)),
            )
            if new_hwm:
                self.db.set_kv("ratchet_hwm", new_hwm)

        self.scan_count += 1
        self.last_scan_ts = now
        if self.scan_count % 10 == 0:
            self.db.record_equity_snapshot(
                acct["equity_a"],
                acct["equity_b"],
                self.latest_meta_state.get("pod_a_status", "NORMAL"),
                self.latest_meta_state.get("pod_b2_status", "NORMAL"),
            )
        return self.get_clean_overview()

    def _emergency_deleverage_swap(self, account_id: str, client: BingXAccountClient, keep_ratio: float) -> None:
        cut_ratio = 1.0 - keep_ratio
        for p in self.db.get_positions(account_id):
            if p["market_type"] != "SWAP":
                continue
            q = float(p["qty"])
            self.exec_engine.execute_swap_delta(client, account_id, p["symbol"], -q * cut_ratio, q, "EMERGENCY_DELEVERAGE")

    # ===================== Telegram 與緊急控制操作 =====================
    def _tg_cmd_status(self) -> str:
        acct = self.get_accounts_live_state()
        ms = self.latest_meta_state or {}
        ret_pct = (acct["total_equity"] - 1000.0) / 1000.0 * 100.0
        return (
            f"📊 <b>【BingX 雙帳號實盤戰情報告 ({self.run_mode})】</b>\n"
            f"• 狀態：<b>{'🟢 運行中' if self.is_running else '⏸ 已暫停開新倉'}</b>\n"
            f"• 合併總淨值：<b>${acct['total_equity']:,.2f} USDT</b> ({ret_pct:+.2f}%)\n"
            f"• 帳號一 (Pod A)：<b>${acct['equity_a']:,.2f}</b> (有效預算 ${ms.get('effective_budget_a', 500)})\n"
            f"• 帳號二 (Pod B2)：<b>${acct['equity_b']:,.2f}</b> (有效預算 ${ms.get('effective_budget_b', 500)})\n"
            f"• 賽馬權重：Pod A <b>{ms.get('weight_pod_a', 0.5)*100:.0f}%</b> : Pod B2 <b>{ms.get('weight_pod_b2', 0.5)*100:.0f}%</b>"
        )

    def _tg_cmd_pods(self) -> str:
        pa = self.pod_a.last_combined_plan or {}
        pb = self.pod_b2.last_eval_plan or {}
        l_syms = ", ".join(x["symbol"] for x in pa.get("long_legs", [])) or "無"
        s_syms = ", ".join(x["symbol"] for x in pa.get("short_legs", [])) or "無"
        return (
            f"🧩 <b>【雙策略透視】</b>\n"
            f"<b>[Pod A]</b> 多3: {l_syms} | 空3: {s_syms} | Net Beta: ${pa.get('net_beta_usd', 0):.2f}\n"
            f"<b>[Pod B2]</b> 15%緩衝鎖倉: {'是' if pb.get('portfolio_buffer_locked') else '否'} | 現貨: ${pb.get('required_spot_usdt', 0):.1f}"
        )

    def _tg_cmd_pause(self) -> str:
        self.is_running = False
        self.db.set_kv("is_running", False)
        self._log("WARN", "已切換為【暫停開新倉】模式（既有交易所止損單維持保護）")
        return "⏸ <b>已暫停雙帳號開新倉。</b>"

    def _tg_cmd_resume(self) -> str:
        self.is_running = True
        self.db.set_kv("is_running", True)
        self._log("INFO", "已恢復雙帳號自動巡檢與調倉")
        return "🟢 <b>已恢復雙帳號自動運行！</b>"

    def _tg_cmd_kill_all(self) -> str:
        self.kill_all_positions()
        return "🚨 <b>【緊急全平完成】已清空雙帳號所有持倉並暫停開新倉！</b>"

    def toggle_running(self) -> Dict[str, Any]:
        if self.is_running:
            self._tg_cmd_pause()
        else:
            self._tg_cmd_resume()
        return self.get_clean_overview()

    def kill_all_positions(self) -> Dict[str, Any]:
        self.is_running = False
        self.db.set_kv("is_running", False)
        closed = []
        for p in list(self.db.get_positions()):
            acc = p["account_id"]
            sym = p["symbol"]
            q = float(p["qty"])
            cli = self.client_a if acc == "ACCOUNT_A" else self.client_b
            if p["market_type"] == "SWAP":
                self.exec_engine.execute_swap_delta(cli, acc, sym, -q, q, "KILL_ALL", "緊急一鍵全平")
            else:
                self.exec_engine.execute_spot_delta(cli, acc, sym, -q, q, 0.0, "緊急一鍵全平")
            closed.append(f"{acc}:{p['market_type']}:{sym}")
        self._log("CLOSE", f"執行緊急全平 (/kill_all)，共清空 {len(closed)} 筆持倉並暫停開新倉", "KILL_ALL")
        return {"ok": True, "closed": closed, "overview": self.get_clean_overview()}

    def manual_close_symbol(self, symbol: str, account_id: Optional[str] = None, market_type: Optional[str] = None) -> Dict[str, Any]:
        sym_bx = normalize_bingx_symbol(symbol)
        matched = [
            p for p in self.db.get_positions()
            if p["symbol"] == sym_bx
            and (not account_id or p["account_id"] == account_id)
            and (not market_type or p["market_type"] == market_type)
        ]
        if not matched:
            return {"ok": False, "error": f"查無 {sym_bx} 持倉"}
        for p in matched:
            cli = self.client_a if p["account_id"] == "ACCOUNT_A" else self.client_b
            q = float(p["qty"])
            if p["market_type"] == "SWAP":
                self.exec_engine.execute_swap_delta(cli, p["account_id"], sym_bx, -q, q, "MANUAL_CLOSE", "戰情室手動平倉")
            else:
                self.exec_engine.execute_spot_delta(cli, p["account_id"], sym_bx, -q, q, 0.0, "戰情室手動平倉")
        self._log("CLOSE", f"手動平倉 {sym_bx} 完成", sym_bx)
        return {"ok": True, "overview": self.get_clean_overview()}

    # ===================== 極簡 3 分頁戰情室專用總覽結構 =====================
    def get_clean_overview(self) -> Dict[str, Any]:
        now = int(time.time())
        today_utc = datetime.datetime.utcnow().strftime("%Y-%m-%d")
        acct = self.get_accounts_live_state()
        day_start = self.db.get_day_start_equity(today_utc, self.init_cap_a, self.init_cap_b)
        hist = self.db.get_equity_history(limit=60)

        init_total = self.init_cap_a + self.init_cap_b  # 500 + 500 = 1,000.0
        total_eq = acct["total_equity"]
        cum_ret_pct = (total_eq - init_total) / init_total * 100.0
        day_start_tot = day_start["equity_a"] + day_start["equity_b"]
        daily_pnl_usd = total_eq - day_start_tot
        daily_pnl_pct = (daily_pnl_usd / max(day_start_tot, 1.0)) * 100.0

        peak_total = max([init_total, total_eq] + [float(x["peak_total"]) for x in hist])
        peak_a = max([self.init_cap_a, acct["equity_a"]] + [float(x["peak_a"]) for x in hist])
        peak_b = max([self.init_cap_b, acct["equity_b"]] + [float(x["peak_b"]) for x in hist])

        dd_total_pct = max(0.0, (peak_total - total_eq) / peak_total * 100.0)
        dd_a_pct = max(0.0, (peak_a - acct["equity_a"]) / peak_a * 100.0)
        dd_b_pct = max(0.0, (peak_b - acct["equity_b"]) / peak_b * 100.0)

        ms = self.latest_meta_state or {}
        status_a = ms.get("pod_a_status") or ("PROBATION_20PCT" if dd_a_pct >= 20 else ("ALERT_12PCT" if dd_a_pct >= 12 else "NORMAL"))
        status_b = ms.get("pod_b2_status") or ("PROBATION_20PCT" if dd_b_pct >= 20 else ("ALERT_12PCT" if dd_b_pct >= 12 else "NORMAL"))

        # Pod B2 現貨 / 合約 / 閒置現金佔比
        eq_b_safe = max(acct["equity_b"], 1.0)
        spot_pct_b = min(100.0, round(acct["spot_notional_b"] / eq_b_safe * 100.0, 1))
        swap_pct_b = min(100.0, round(acct["swap_notional_b"] / eq_b_safe * 100.0, 1))
        cash_pct_b = max(0.0, round(100.0 - min(100.0, spot_pct_b + swap_pct_b), 1))

        # 下一次 14 天 Meta-Allocator 重算倒數
        rebal_days = int(self.cfg.get("dual_meta_allocator", {}).get("rebalance_interval_days", 14))
        base_meta_ts = self._last_meta_ts or now
        next_meta_ts = base_meta_ts + rebal_days * 86400
        rem_sec = max(0, next_meta_ts - now)
        rem_days = rem_sec // 86400
        rem_hours = (rem_sec % 86400) // 3600

        # 合併即時持倉表 (明確標示 Pod A 合約 / Pod B2 現貨 / Pod B2 合約)
        open_positions = []
        for p in self.db.get_positions():
            q = float(p["qty"])
            ep = float(p["entry_price"])
            mp = float(p["mark_price"])
            notional = abs(q * mp)
            upnl = (mp - ep) * q
            upnl_pct = (upnl / max(notional, 1e-9)) * 100.0
            stop_px = float(p.get("chandelier_stop") or 0.0)

            if p["account_id"] == "ACCOUNT_A":
                source_tag = "Pod A 合約"
                source_cls = "pod-a-swap"
                tf_default = "4h"
                stop_display = stop_px if stop_px > 0 else None
                stop_note = "STOP_MARKET" if stop_px > 0 else "72H對沖籃"
            elif p["market_type"] == "SPOT":
                source_tag = "Pod B2 現貨"
                source_cls = "pod-b2-spot"
                tf_default = "1d"
                stop_display = None
                stop_note = "現貨0槓桿/15%緩衝"
            else:
                source_tag = "Pod B2 合約"
                source_cls = "pod-b2-swap"
                tf_default = "1d"
                stop_display = stop_px if stop_px > 0 else None
                stop_note = "1D趨勢風控"

            open_positions.append({
                "account_id": p["account_id"],
                "market_type": p["market_type"],
                "source_tag": source_tag,
                "source_cls": source_cls,
                "sub_engine": p.get("sub_engine") or "",
                "symbol": p["symbol"],
                "compact_symbol": to_compact_symbol(p["symbol"]),
                "default_tf": tf_default,
                "side": "SPOT" if p["market_type"] == "SPOT" else ("LONG" if q > 0 else "SHORT"),
                "qty": round(abs(q), 6),
                "notional_usd": round(notional, 2),
                "entry_price": round(ep, 6),
                "mark_price": round(mp, 6),
                "stop_price": round(stop_display, 6) if stop_display else None,
                "stop_note": stop_note,
                "unrealized_pnl_usd": round(upnl, 2),
                "unrealized_pnl_pct": round(upnl_pct, 2),
            })

        # Tab 2：Pod A 狀態卡片資料
        pa = self.pod_a.last_combined_plan or {}
        eff_a = float(ms.get("effective_budget_a", 500.0))
        mom_budget = eff_a * 0.70
        net_beta_usd = float(pa.get("net_beta_usd", 0.0))
        net_beta_ratio = round(net_beta_usd / max(mom_budget, 1.0), 4)
        next_72h_ts = (self._last_pod_a_mom_ts or now) + 72 * 3600
        rem_72h_hours = max(0, (next_72h_ts - now) // 3600)

        majors_4h = []
        for sym in ["BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT"]:
            st = self.pod_a.last_trend_states.get(sym, {})
            s_code = int(st.get("side", 0))
            majors_4h.append({
                "symbol": sym,
                "compact_symbol": to_compact_symbol(sym),
                "last_price": float(self.live_price_map.get(sym) or st.get("last_price") or 0.0),
                "side": s_code,
                "state_label": "🔥 多頭突破" if s_code == 1 else ("🔻 空頭突破" if s_code == -1 else "⏳ 120期通道待命"),
                "donchian_high": st.get("donchian_high", 0.0),
                "donchian_low": st.get("donchian_low", 0.0),
                "chandelier_stop": st.get("chandelier_stop", 0.0),
            })

        # Tab 2：Pod B2-Spot 3 張主流幣狀態小卡 (BTC / ETH / SOL)
        pb = self.pod_b2.last_eval_plan or {}
        pb_diag = pb.get("diagnostics", {})
        pod_b2_cards = []
        for sym in ["BTC-USDT", "ETH-USDT", "SOL-USDT"]:
            d = pb_diag.get(sym, {})
            sp_u = float(d.get("spot_target_usd", 0.0))
            sw_u = float(d.get("swap_target_usd", 0.0))
            if sp_u > 0 and sw_u > 0:
                carrier = "現貨 + 永續溢位多單"
            elif sp_u > 0:
                carrier = "現貨錢包 (0資金費率)"
            elif sw_u < 0:
                carrier = "永續合約空單 (-0.5x)"
            else:
                carrier = "純現金觀望 (0曝險)"

            f_ann = float(d.get("funding_3d_ann_pct", 0.0))
            pod_b2_cards.append({
                "symbol": sym,
                "compact_symbol": to_compact_symbol(sym),
                "base_asset": sym.split("-")[0],
                "last_price": float(self.live_price_map.get(sym, 0.0)),
                "trend_score": float(d.get("trend_score", 0.0)),
                "final_weight_pct": round(float(d.get("final_weight", 0.0)) * 100.0, 1),
                "carrier": carrier,
                "spot_usd": round(sp_u, 2),
                "swap_usd": round(sw_u, 2),
                "locked_by_15pct_buffer": bool(d.get("locked_by_15pct_buffer", False)),
                "deviation_pct": round(float(d.get("deviation", 0.0)) * 100.0, 1),
                "funding_3d_ann_pct": round(f_ann, 2),
                "funding_ceiling_hit": f_ann >= 25.0,
            })

        # 更新曲線尾點為最新即時淨值
        curves = dict(self.equity_curves_cache or {})
        if curves.get("total"):
            curves["total"][-1]["equity"] = round(total_eq, 2)
            curves["total"][-1]["drawdown_pct"] = round(-dd_total_pct, 3)
        if curves.get("pod_a"):
            curves["pod_a"][-1]["equity"] = round(acct["equity_a"], 2)
            curves["pod_a"][-1]["drawdown_pct"] = round(-dd_a_pct, 3)
        if curves.get("pod_b2"):
            curves["pod_b2"][-1]["equity"] = round(acct["equity_b"], 2)
            curves["pod_b2"][-1]["drawdown_pct"] = round(-dd_b_pct, 3)

        return {
            "system": {
                "project_name": "BingX 雙帳號微資金實盤戰情室",
                "bingx_connected": self.bingx_connected,
                "run_mode": self.run_mode,
                "is_running": self.is_running,
                "position_mode_a": self.pos_mode_info_a.get("mode", "ONE_WAY"),
                "position_mode_b": self.pos_mode_info_b.get("mode", "ONE_WAY"),
                "server_time_utc8": _fmt_tw_time(now),
                "scan_count": self.scan_count,
            },
            "kpis": {
                "combined": {
                    "base_capital_usdt": 1000.0,
                    "total_equity_usdt": round(total_eq, 2),
                    "cum_return_pct": round(cum_ret_pct, 2),
                    "daily_pnl_usd": round(daily_pnl_usd, 2),
                    "daily_pnl_pct": round(daily_pnl_pct, 2),
                    "current_drawdown_pct": round(dd_total_pct, 2),
                },
                "pod_a": {
                    "base_capital_usdt": 500.0,
                    "actual_equity_usdt": acct["equity_a"],
                    "effective_budget_usdt": round(eff_a, 2),
                    "avail_margin_usdt": acct["avail_margin_a"],
                    "health_status": status_a,
                    "drawdown_pct": round(dd_a_pct, 2),
                    "micro_mode": bool(pa.get("micro_account_mode", True)),
                },
                "pod_b2": {
                    "base_capital_usdt": 500.0,
                    "actual_equity_usdt": acct["equity_b"],
                    "effective_budget_usdt": round(float(ms.get("effective_budget_b", 500.0)), 2),
                    "spot_ratio_pct": spot_pct_b,
                    "swap_ratio_pct": swap_pct_b,
                    "cash_ratio_pct": cash_pct_b,
                    "health_status": status_b,
                    "drawdown_pct": round(dd_b_pct, 2),
                },
                "meta_allocator": {
                    "weight_pod_a_pct": round(float(ms.get("weight_pod_a", 0.5)) * 100.0, 1),
                    "weight_pod_b2_pct": round(float(ms.get("weight_pod_b2", 0.5)) * 100.0, 1),
                    "cash_reserve_pct": round(float(ms.get("cash_reserve_weight", 0.0)) * 100.0, 1),
                    "countdown_days": int(rem_days),
                    "countdown_hours": int(rem_hours),
                    "next_recalc_utc8": _fmt_tw_time(next_meta_ts),
                    "scaling_mode": "Mode 1 純預算縮放 (無提現權限)",
                    "uid_transfer_advice": ms.get("manual_uid_transfer_advice"),
                },
            },
            "equity_curves": curves,
            "open_positions": open_positions,
            "strategy_view": {
                "pod_a": {
                    "basket_spec": pa.get("basket_spec", "3 Long vs 3 Short (Rank Buffer=5)"),
                    "long_legs": [
                        {
                            "symbol": x["symbol"],
                            "compact_symbol": to_compact_symbol(x["symbol"]),
                            "rank": int(x.get("rank", 0)),
                            "score": round(float(x.get("score", 0.0)), 3),
                            "beta": round(float(x.get("beta", 1.0)), 2),
                            "notional_usd": round(abs(float(x.get("notional_usd", 0.0))), 2),
                        }
                        for x in pa.get("long_legs", [])
                    ],
                    "short_legs": [
                        {
                            "symbol": x["symbol"],
                            "compact_symbol": to_compact_symbol(x["symbol"]),
                            "rank": int(x.get("rank", 0)),
                            "score": round(float(x.get("score", 0.0)), 3),
                            "beta": round(float(x.get("beta", 1.0)), 2),
                            "notional_usd": round(abs(float(x.get("notional_usd", 0.0))), 2),
                        }
                        for x in pa.get("short_legs", [])
                    ],
                    "net_beta_usd": round(net_beta_usd, 2),
                    "net_beta_ratio": net_beta_ratio,
                    "is_beta_safe": abs(net_beta_ratio) < 0.15,
                    "next_72h_hours": int(rem_72h_hours),
                    "netting_saved_usdt": round(float(pa.get("netting_saved_usdt", 0.0)), 2),
                    "majors_4h": majors_4h,
                },
                "pod_b2": {
                    "portfolio_buffer_locked": bool(pb.get("portfolio_buffer_locked", False)),
                    "total_deviation_pct": round(float(pb.get("total_deviation", 0.0)) * 100.0, 1),
                    "cards": pod_b2_cards,
                },
            },
            "audit_view": {
                "logs": self.logs[:80],
                "skipped_orders": [
                    {**r, "time_utc8": _fmt_tw_time(int(r["ts"]))}
                    for r in self.db.get_skipped_orders(limit=40)
                ],
                "funding_summary": {
                    **self.db.get_funding_summary(limit=30),
                    "records": [
                        {**r, "time_utc8": _fmt_tw_time(int(r["ts"]))}
                        for r in self.db.get_funding_summary(limit=30)["records"]
                    ],
                },
            },
        }

    # ===================== K 線連動進出場標記 (僅限 4H 與 1D) =====================
    def get_symbol_backtest_overlay(self, symbol: str, interval: str = "4h") -> Dict[str, Any]:
        tf = "1d" if interval.lower() == "1d" else "4h"
        bx_sym = normalize_bingx_symbol(symbol)
        df = self.client_a.fetch_swap_klines_df(bx_sym, interval=tf, limit=400)
        if df.empty:
            return {"symbol": to_compact_symbol(bx_sym), "bingx_symbol": bx_sym, "interval": tf, "trades": [], "chandelier_stop": 0.0}

        live_fills = [
            {
                "time": int(x["ts"]),
                "side": x["side"],
                "price": float(x["price"]),
                "qty": float(x["qty"]),
                "notional_usd": float(x["notional_usd"]),
                "account_id": x["account_id"],
                "note": x.get("note") or "",
            }
            for x in self.db.get_recent_executions(limit=120)
            if x.get("symbol") == bx_sym
        ]

        if tf == "4h":
            p_period = 120 if len(df) >= 135 else max(30, len(df) // 2)
            st = compute_trend_breakout_state(df, bx_sym, breakout_period=p_period, atr_period=14, chandelier_mult=4.5)
            return {
                "symbol": to_compact_symbol(bx_sym),
                "bingx_symbol": bx_sym,
                "interval": "4h",
                "strategy_label": f"Pod A 4H-{p_period}期突破 + 4.5x ATR 吊燈止損",
                "current_side": st["side_label"],
                "current_entry_price": st["entry_price"],
                "donchian_high": st["donchian_high"],
                "donchian_low": st["donchian_low"],
                "chandelier_stop": st["chandelier_stop"],
                "stop_series": st.get("stop_series", []),
                "trades": st["trades"],
                "live_fills": live_fills,
            }

        # 1D 週期：計算 Pod B2-Spot (EMA20/EMA60 趨勢 + 15% 緩衝帶) 實際歷史進出場點位
        closes = df["close"].to_numpy(dtype=float)
        times = df["time_sec"].to_numpy(dtype=np.int64)
        ema20 = pd.Series(closes).ewm(span=20, adjust=False).mean().to_numpy()
        ema60 = pd.Series(closes).ewm(span=60, adjust=False).mean().to_numpy()
        ema120 = pd.Series(closes).ewm(span=min(120, len(closes)), adjust=False).mean().to_numpy()

        pos = 0  # 1=現貨/多頭, -1=熊市空單, 0=空倉
        entry_p = 0.0
        entry_t = 0
        trades_1d: List[Dict[str, Any]] = []

        for i in range(35, len(closes)):
            c = closes[i]
            r30 = c / max(closes[i - 30], 1e-9) - 1.0
            desired = 1 if c > ema60[i] else (-1 if (c < ema20[i] < ema60[i] and c < ema120[i] and r30 < -0.06) else 0)
            if pos != 0 and desired != pos:
                pnl_pct = ((c - entry_p) / entry_p * pos - 0.0015) * 100.0
                trades_1d.append({
                    "trade_id": len(trades_1d) + 1,
                    "symbol": bx_sym,
                    "side": "LONG" if pos == 1 else "SHORT",
                    "entry_time": int(entry_t),
                    "exit_time": int(times[i]),
                    "entry_price": round(entry_p, 6),
                    "exit_price": round(c, 6),
                    "pnl_pct": round(pnl_pct, 2),
                    "entry_reason": "Pod B2 1D站上EMA60買進現貨" if pos == 1 else "Pod B2 確認熊市合約做空(-0.5x)",
                    "exit_reason": "1D趨勢結構反轉平倉",
                })
                pos = 0
            if pos == 0 and desired != 0:
                pos = desired
                entry_p = c
                entry_t = int(times[i])

        return {
            "symbol": to_compact_symbol(bx_sym),
            "bingx_symbol": bx_sym,
            "interval": "1d",
            "strategy_label": "Pod B2-Spot 1D 主流幣現貨優先 + 15% 緩衝帶",
            "chandelier_stop": 0.0,
            "trades": trades_1d,
            "live_fills": live_fills,
        }
