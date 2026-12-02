from __future__ import annotations

import concurrent.futures
import datetime
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from src.meta_allocator_final import compute_meta_allocation
from src.pods.pod_b2_spot_buffered import evaluate_pod_b2_spot_buffered
from src.strategies.momentum import compute_momentum_rankings, select_beta_neutral_basket
from src.strategies.trend import wilder_atr

from .bingx_client import BingXAccountClient


def _fmt_utc8(ts: int) -> str:
    if not ts:
        return "持倉中"
    return (datetime.datetime.utcfromtimestamp(int(ts)) + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M")


class CustomCapitalBacktester:
    """
    獨立回測沙盒引擎（與目前模擬金／實盤帳本 100% 隔離）：
    - 直接呼叫封板策略核心 (`momentum.py`, `trend.py`, `pod_b2_spot_buffered.py`, `meta_allocator_final.py`)
    - 支援使用者自訂任意初始資金（自動依 Pod A 預算 < 3,000U 切換 3v3 微資金模式或 >= 3,000U 完整 5v5 模式）
    - 內建 5 分鐘記憶體 K 線快取與多執行緒並行拉取，確保雲端一鍵回測秒級完成
    """

    BACKTEST_UNIVERSE = [
        "BTC-USDT",
        "ETH-USDT",
        "SOL-USDT",
        "BNB-USDT",
        "XRP-USDT",
        "DOGE-USDT",
        "ADA-USDT",
        "AVAX-USDT",
        "LINK-USDT",
        "DOT-USDT",
        "SUI-USDT",
        "LTC-USDT",
        "NEAR-USDT",
        "UNI-USDT",
        "APT-USDT",
        "ARB-USDT",
    ]
    MAJORS_4H = ["BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT"]
    B2_MAJORS_1D = ["BTC-USDT", "ETH-USDT", "SOL-USDT"]

    def __init__(self, client: BingXAccountClient) -> None:
        self.client = client
        self._cache_lock = threading.Lock()
        self._cache_ts: float = 0.0
        self._cached_4h: Dict[str, pd.DataFrame] = {}
        self._cached_1d: Dict[str, pd.DataFrame] = {}

    def _ensure_market_data(self, need_4h_bars: int = 1260, need_1d_bars: int = 320) -> Tuple[Dict[str, pd.DataFrame], Dict[str, pd.DataFrame]]:
        now = time.time()
        with self._cache_lock:
            if (now - self._cache_ts) < 300.0 and len(self._cached_4h) >= 8 and len(self._cached_1d) >= 3:
                return self._cached_4h, self._cached_1d

        data_4h: Dict[str, pd.DataFrame] = {}
        data_1d: Dict[str, pd.DataFrame] = {}

        def _fetch_one_4h(sym: str) -> Tuple[str, pd.DataFrame]:
            try:
                return sym, self.client.fetch_swap_klines_df(sym, interval="4h", limit=need_4h_bars)
            except Exception:
                return sym, pd.DataFrame()

        def _fetch_one_1d(sym: str) -> Tuple[str, pd.DataFrame]:
            try:
                return sym, self.client.fetch_swap_klines_df(sym, interval="1d", limit=need_1d_bars)
            except Exception:
                return sym, pd.DataFrame()

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            futs_4h = [pool.submit(_fetch_one_4h, s) for s in self.BACKTEST_UNIVERSE]
            futs_1d = [pool.submit(_fetch_one_1d, s) for s in self.B2_MAJORS_1D]
            for f in concurrent.futures.as_completed(futs_4h):
                sym, df = f.result()
                if not df.empty and len(df) >= 160:
                    data_4h[sym] = df
            for f in concurrent.futures.as_completed(futs_1d):
                sym, df = f.result()
                if not df.empty and len(df) >= 60:
                    data_1d[sym] = df

        with self._cache_lock:
            if data_4h:
                self._cached_4h = data_4h
                self._cached_1d = data_1d
                self._cache_ts = now
            return self._cached_4h, self._cached_1d

    def run_backtest(
        self,
        initial_capital_usdt: float = 1000.0,
        lookback_days: int = 90,
        allocation_mode: str = "AUTO_META",
        pod_a_pct: float = 50.0,
        fee_bps: float = 5.0,
        slippage_bps: float = 3.0,
    ) -> Dict[str, Any]:
        init_cap = float(np.clip(initial_capital_usdt, 100.0, 10_000_000.0))
        days = int(np.clip(lookback_days, 30, 180))
        mode = str(allocation_mode or "AUTO_META").upper()
        a_share = 0.50 if mode == "AUTO_META" else float(np.clip(pod_a_pct / 100.0, 0.0, 1.0))
        b_share = 1.0 - a_share

        cost_rate_swap = max(0.0, (float(fee_bps) + float(slippage_bps)) / 10000.0)
        cost_rate_spot = max(0.0010, cost_rate_swap)  # 現貨最低 10 bps

        bars_eval = days * 6
        warmup_bars = 135
        data_4h, data_1d = self._ensure_market_data(need_4h_bars=min(1420, bars_eval + warmup_bars + 20), need_1d_bars=days + 140)
        if "BTC-USDT" not in data_4h:
            raise RuntimeError("無法自 BingX 取得歷史 K 線資料，請稍後再試")

        btc_df = data_4h["BTC-USDT"].copy()
        master_times = btc_df["time_sec"].to_numpy(dtype=np.int64)
        total_bars = len(master_times)
        start_idx = max(warmup_bars, total_bars - bars_eval)
        if start_idx >= total_bars - 6:
            start_idx = max(40, total_bars // 3)

        # 對齊所有 4H 收盤價矩陣
        close_dict: Dict[str, pd.Series] = {}
        high_dict: Dict[str, np.ndarray] = {}
        low_dict: Dict[str, np.ndarray] = {}
        open_dict: Dict[str, np.ndarray] = {}
        atr_dict: Dict[str, np.ndarray] = {}
        don_hi_dict: Dict[str, np.ndarray] = {}
        don_lo_dict: Dict[str, np.ndarray] = {}

        idx_index = pd.Index(master_times, name="time_sec")
        for sym, df in data_4h.items():
            s_df = df.set_index("time_sec").reindex(idx_index).ffill().bfill()
            close_dict[sym] = s_df["close"].astype(float)
            if sym in self.MAJORS_4H:
                h_arr = s_df["high"].to_numpy(dtype=float)
                l_arr = s_df["low"].to_numpy(dtype=float)
                o_arr = s_df["open"].to_numpy(dtype=float)
                c_arr = s_df["close"].to_numpy(dtype=float)
                high_dict[sym] = h_arr
                low_dict[sym] = l_arr
                open_dict[sym] = o_arr
                atr_dict[sym] = wilder_atr(s_df.reset_index(), period=14).to_numpy(dtype=float)
                p_len = 120 if start_idx >= 121 else max(30, start_idx - 2)
                don_hi_dict[sym] = pd.Series(h_arr).shift(1).rolling(p_len, min_periods=p_len).max().to_numpy(dtype=float)
                don_lo_dict[sym] = pd.Series(l_arr).shift(1).rolling(p_len, min_periods=p_len).min().to_numpy(dtype=float)

        close_panel = pd.DataFrame(close_dict, index=idx_index)
        ret_panel = close_panel.pct_change().fillna(0.0)

        # 初始化雙艙資金
        eq_a = init_cap * a_share
        eq_b = init_cap * b_share
        eff_budget_a = eq_a
        eff_budget_b = eq_b

        micro_mode_init = (eq_a < 3000.0) if a_share > 0 else (init_cap < 6000.0)

        # Pod A 引擎一 (4H 趨勢) 持倉狀態
        trd_pos: Dict[str, Dict[str, Any]] = {
            s: {"side": 0, "notional": 0.0, "entry_px": 0.0, "entry_ts": 0, "peak": 0.0, "trough": 0.0, "stop": 0.0}
            for s in self.MAJORS_4H if s in close_panel.columns
        }
        # Pod A 引擎二 (72H 動能籃) 持倉狀態: sym -> notional_signed
        mom_pos: Dict[str, Dict[str, Any]] = {}
        cur_longs: List[str] = []
        cur_shorts: List[str] = []

        # Pod B2-Spot (1D 現貨優先) 持倉狀態
        b2_weights: Dict[str, float] = {s: 0.0 for s in self.B2_MAJORS_1D}
        b2_pos: Dict[str, Dict[str, Any]] = {
            s: {"notional": 0.0, "entry_px": 0.0, "entry_ts": 0, "carrier": "CASH"}
            for s in self.B2_MAJORS_1D
        }

        trades_log: List[Dict[str, Any]] = []
        total_fees_usd = 0.0
        skipped_micro_legs = 0

        curve_points: List[Dict[str, Any]] = []
        daily_eq_a: List[float] = [eq_a]
        daily_eq_b: List[float] = [eq_b]

        btc_start_px = float(close_panel["BTC-USDT"].iloc[start_idx])
        peak_tot = init_cap
        peak_a = max(eq_a, 1e-9)
        peak_b = max(eq_b, 1e-9)
        max_dd_tot = 0.0
        max_dd_a = 0.0
        max_dd_b = 0.0

        for i in range(start_idx, total_bars):
            ts = int(master_times[i])
            step_idx = i - start_idx

            # 1. 先結算上一根 4H 到這一根 4H 的持倉損益 (嚴格無未來函數)
            if i > start_idx:
                if a_share > 0 and eq_a > 0:
                    bar_pnl_a = 0.0
                    # Engine 1 (4H 突破 + 盤中吊燈止損檢查)
                    for sym, st in trd_pos.items():
                        if st["side"] == 0 or abs(st["notional"]) <= 0:
                            continue
                        prev_c = float(close_panel[sym].iloc[i - 1])
                        hi = float(high_dict[sym][i])
                        lo = float(low_dict[sym][i])
                        op = float(open_dict[sym][i])
                        cl = float(close_panel[sym].iloc[i])
                        cur_atr = max(float(atr_dict[sym][i]), cl * 0.002)

                        stopped = False
                        exit_px = cl
                        if st["side"] == 1 and lo <= st["stop"]:
                            exit_px = min(op, st["stop"]) if op < st["stop"] else st["stop"]
                            stopped = True
                        elif st["side"] == -1 and hi >= st["stop"]:
                            exit_px = max(op, st["stop"]) if op > st["stop"] else st["stop"]
                            stopped = True

                        if stopped:
                            r_seg = (exit_px - prev_c) / max(prev_c, 1e-9) * st["side"]
                            fee = abs(st["notional"]) * cost_rate_swap
                            bar_pnl_a += abs(st["notional"]) * r_seg - fee
                            total_fees_usd += fee
                            tot_r = (exit_px - st["entry_px"]) / max(st["entry_px"], 1e-9) * st["side"]
                            net_u = abs(st["notional"]) * tot_r - abs(st["notional"]) * cost_rate_swap * 2.0
                            trades_log.append({
                                "trade_id": len(trades_log) + 1,
                                "pod": "Pod A",
                                "sub_engine": "4H-120突破",
                                "symbol": sym,
                                "side": "LONG" if st["side"] == 1 else "SHORT",
                                "notional_usd": round(abs(st["notional"]), 2),
                                "entry_time": st["entry_ts"],
                                "entry_time_utc8": _fmt_utc8(st["entry_ts"]),
                                "exit_time": ts,
                                "exit_time_utc8": _fmt_utc8(ts),
                                "entry_price": round(st["entry_px"], 6),
                                "exit_price": round(exit_px, 6),
                                "pnl_usd": round(net_u, 2),
                                "pnl_pct": round(tot_r * 100.0, 2),
                                "fee_usd": round(fee * 2.0, 2),
                                "reason": "觸及 4.5x ATR 吊燈止損出場",
                            })
                            st["side"] = 0
                            st["notional"] = 0.0
                        else:
                            r_bar = float(ret_panel[sym].iloc[i]) * st["side"]
                            bar_pnl_a += abs(st["notional"]) * r_bar
                            if st["side"] == 1:
                                st["peak"] = max(st["peak"], hi)
                                st["stop"] = max(st["stop"], st["peak"] - 4.5 * cur_atr)
                            else:
                                st["trough"] = min(st["trough"], lo)
                                st["stop"] = min(st["stop"], st["trough"] + 4.5 * cur_atr)

                    # Engine 2 (72H 動能對沖籃損益)
                    for sym, mp in mom_pos.items():
                        r_bar = float(ret_panel[sym].iloc[i])
                        bar_pnl_a += mp["notional"] * r_bar

                    eq_a = max(0.0, eq_a + bar_pnl_a)

                if b_share > 0 and eq_b > 0:
                    bar_pnl_b = 0.0
                    for sym, bp in b2_pos.items():
                        if abs(bp["notional"]) > 0 and sym in ret_panel.columns:
                            bar_pnl_b += bp["notional"] * float(ret_panel[sym].iloc[i])
                    eq_b = max(0.0, eq_b + bar_pnl_b)

            # 2. 每 24H (6 根 4H) 記錄日權益，每 14 天執行 Meta-Allocator 動態縮放
            if step_idx > 0 and step_idx % 6 == 0:
                daily_eq_a.append(eq_a)
                daily_eq_b.append(eq_b)

                if mode == "AUTO_META" and step_idx % 84 == 0 and a_share > 0 and b_share > 0:
                    meta = compute_meta_allocation(daily_eq_a, daily_eq_b)
                    tot_now = eq_a + eq_b
                    # Mode 1 純預算縮放：有效預算不超過各帳號實際權益之安全倍數
                    eff_budget_a = min(eq_a, tot_now * float(meta["weight_pod_a"]))
                    eff_budget_b = min(eq_b, tot_now * float(meta["weight_pod_b2"]))
                else:
                    eff_budget_a = eq_a
                    eff_budget_b = eq_b

            # 3. Pod A 引擎一：每根 4H 檢查主流幣 120 期突破進場 (佔 Pod A 有效預算 30%，4 幣等分)
            if a_share > 0 and eff_budget_a >= 20.0:
                slot_trd_usd = (eff_budget_a * 0.30) / max(1, len(trd_pos))
                for sym, st in trd_pos.items():
                    if st["side"] != 0:
                        continue
                    cl = float(close_panel[sym].iloc[i])
                    hi = float(high_dict[sym][i])
                    lo = float(low_dict[sym][i])
                    d_hi = float(don_hi_dict[sym][i])
                    d_lo = float(don_lo_dict[sym][i])
                    cur_atr = max(float(atr_dict[sym][i]), cl * 0.002)
                    if not (np.isfinite(d_hi) and np.isfinite(d_lo)):
                        continue
                    new_side = 1 if cl > d_hi else (-1 if cl < d_lo else 0)
                    if new_side != 0:
                        if slot_trd_usd < 10.0:
                            skipped_micro_legs += 1
                            continue
                        fee = slot_trd_usd * cost_rate_swap
                        eq_a = max(0.0, eq_a - fee)
                        total_fees_usd += fee
                        st["side"] = new_side
                        st["notional"] = slot_trd_usd * new_side
                        st["entry_px"] = cl
                        st["entry_ts"] = ts
                        st["peak"] = hi
                        st["trough"] = lo
                        st["stop"] = (hi - 4.5 * cur_atr) if new_side == 1 else (lo + 4.5 * cur_atr)

            # 4. Pod A 引擎二：每 72H (18 根 4H) 調倉動能配對籃 (佔 Pod A 有效預算 70%)
            if a_share > 0 and eff_budget_a >= 20.0 and (step_idx % 18 == 0):
                is_micro = eff_budget_a < 3000.0
                n_side = 3 if is_micro else 5
                sub_panel = close_panel.iloc[max(0, i - 370) : i + 1]
                ranks = compute_momentum_rankings(sub_panel, benchmark_symbol="BTC-USDT", bars_per_day=6)
                basket = select_beta_neutral_basket(
                    ranks,
                    current_longs=cur_longs,
                    current_shorts=cur_shorts,
                    n_long=n_side,
                    n_short=n_side,
                    rank_buffer=5,
                    gross_exposure=1.40,
                )
                mom_budget = eff_budget_a * 0.70
                raw_targets = {s: w * mom_budget for s, w in basket["weights"].items()}
                valid_targets: Dict[str, float] = {}
                for s, u_val in raw_targets.items():
                    if abs(u_val) < 10.0:
                        skipped_micro_legs += 1
                    else:
                        valid_targets[s] = u_val

                # 平倉移出籃子之標的並記錄交易覆盤
                for sym in list(mom_pos.keys()):
                    old_p = mom_pos[sym]
                    new_u = valid_targets.get(sym, 0.0)
                    if new_u == 0.0 or (new_u * old_p["notional"] < 0):
                        cl = float(close_panel[sym].iloc[i])
                        side_mult = 1.0 if old_p["notional"] > 0 else -1.0
                        r_tot = (cl - old_p["entry_px"]) / max(old_p["entry_px"], 1e-9) * side_mult
                        fee_close = abs(old_p["notional"]) * cost_rate_swap
                        eq_a = max(0.0, eq_a - fee_close)
                        total_fees_usd += fee_close
                        net_u = abs(old_p["notional"]) * r_tot - fee_close * 2.0
                        trades_log.append({
                            "trade_id": len(trades_log) + 1,
                            "pod": "Pod A",
                            "sub_engine": f"72H動能({'3v3' if is_micro else '5v5'})",
                            "symbol": sym,
                            "side": "LONG" if side_mult > 0 else "SHORT",
                            "notional_usd": round(abs(old_p["notional"]), 2),
                            "entry_time": old_p["entry_ts"],
                            "entry_time_utc8": _fmt_utc8(old_p["entry_ts"]),
                            "exit_time": ts,
                            "exit_time_utc8": _fmt_utc8(ts),
                            "entry_price": round(old_p["entry_px"], 6),
                            "exit_price": round(cl, 6),
                            "pnl_usd": round(net_u, 2),
                            "pnl_pct": round(r_tot * 100.0, 2),
                            "fee_usd": round(fee_close * 2.0, 2),
                            "reason": "72H 動能排名跌出緩衝區換倉",
                        })
                        del mom_pos[sym]

                # 建立或微調新籃子部位
                for sym, target_u in valid_targets.items():
                    cl = float(close_panel[sym].iloc[i])
                    if sym not in mom_pos:
                        fee_open = abs(target_u) * cost_rate_swap
                        eq_a = max(0.0, eq_a - fee_open)
                        total_fees_usd += fee_open
                        mom_pos[sym] = {"notional": target_u, "entry_px": cl, "entry_ts": ts}
                    else:
                        diff_u = abs(target_u - mom_pos[sym]["notional"])
                        if diff_u >= 10.0:
                            fee_adj = diff_u * cost_rate_swap
                            eq_a = max(0.0, eq_a - fee_adj)
                            total_fees_usd += fee_adj
                            mom_pos[sym]["notional"] = target_u

                cur_longs = [s for s, u in valid_targets.items() if u > 0]
                cur_shorts = [s for s, u in valid_targets.items() if u < 0]

            # 5. Pod B2-Spot：每 24H (6 根 4H) 執行主流幣 1D 現貨優先 + 15% 偏離緩衝評估
            if b_share > 0 and eff_budget_b >= 20.0 and (step_idx % 6 == 0):
                sliced_1d: Dict[str, pd.DataFrame] = {}
                for sym in self.B2_MAJORS_1D:
                    df1 = data_1d.get(sym)
                    if df1 is not None:
                        sub1 = df1[df1["time_sec"] <= ts]
                        if len(sub1) >= 30:
                            sliced_1d[sym] = sub1
                if sliced_1d:
                    b2_plan = evaluate_pod_b2_spot_buffered(
                        daily_dfs=sliced_1d,
                        current_weights=b2_weights,
                        funding_3d_ann_pct={s: 8.5 for s in sliced_1d},
                        effective_budget_usdt=eff_budget_b,
                    )
                    b2_weights = b2_plan["final_weights"]
                    for sym in sliced_1d:
                        sp_u = float(b2_plan["spot_targets_usd"].get(sym, 0.0))
                        sw_u = float(b2_plan["swap_targets_usd"].get(sym, 0.0))
                        new_tot_u = sp_u + sw_u
                        old_p = b2_pos[sym]
                        old_u = float(old_p["notional"])
                        cl = float(close_panel[sym].iloc[i])

                        # 方向翻轉或歸零時結算上一趟 Pod B2 交易紀錄
                        if abs(old_u) >= 10.0 and (abs(new_tot_u) < 10.0 or old_u * new_tot_u < 0):
                            side_m = 1.0 if old_u > 0 else -1.0
                            r_t = (cl - old_p["entry_px"]) / max(old_p["entry_px"], 1e-9) * side_m
                            c_rate = cost_rate_spot if old_p["carrier"] == "SPOT" else cost_rate_swap
                            fee_c = abs(old_u) * c_rate
                            eq_b = max(0.0, eq_b - fee_c)
                            total_fees_usd += fee_c
                            net_u = abs(old_u) * r_t - fee_c * 2.0
                            trades_log.append({
                                "trade_id": len(trades_log) + 1,
                                "pod": "Pod B2-Spot",
                                "sub_engine": "1D現貨優先" if old_p["carrier"] == "SPOT" else "1D熊市空單",
                                "symbol": sym,
                                "side": "SPOT_LONG" if old_p["carrier"] == "SPOT" else "SHORT",
                                "notional_usd": round(abs(old_u), 2),
                                "entry_time": old_p["entry_ts"],
                                "entry_time_utc8": _fmt_utc8(old_p["entry_ts"]),
                                "exit_time": ts,
                                "exit_time_utc8": _fmt_utc8(ts),
                                "entry_price": round(old_p["entry_px"], 6),
                                "exit_price": round(cl, 6),
                                "pnl_usd": round(net_u, 2),
                                "pnl_pct": round(r_t * 100.0, 2),
                                "fee_usd": round(fee_c * 2.0, 2),
                                "reason": "1D 趨勢分數跨越零軸／脫離 15% 緩衝帶調倉",
                            })
                            old_p["notional"] = 0.0

                        delta_u = new_tot_u - old_p["notional"]
                        if abs(delta_u) >= 10.0:
                            carrier = "SPOT" if new_tot_u > 0 else "SWAP_SHORT"
                            c_rate = cost_rate_spot if carrier == "SPOT" else cost_rate_swap
                            fee_d = abs(delta_u) * c_rate
                            eq_b = max(0.0, eq_b - fee_d)
                            total_fees_usd += fee_d
                            if abs(old_p["notional"]) < 10.0:
                                old_p["entry_px"] = cl
                                old_p["entry_ts"] = ts
                            old_p["notional"] = new_tot_u
                            old_p["carrier"] = carrier
                        elif 0 < abs(delta_u) < 10.0 and abs(old_p["notional"]) == 0:
                            skipped_micro_legs += 1

            # 6. 記錄曲線與回撤
            tot_eq = eq_a + eq_b
            peak_tot = max(peak_tot, tot_eq)
            dd_tot = (tot_eq - peak_tot) / max(peak_tot, 1e-9) * 100.0
            max_dd_tot = min(max_dd_tot, dd_tot)

            if a_share > 0:
                peak_a = max(peak_a, eq_a)
                max_dd_a = min(max_dd_a, (eq_a - peak_a) / peak_a * 100.0)
            if b_share > 0:
                peak_b = max(peak_b, eq_b)
                max_dd_b = min(max_dd_b, (eq_b - peak_b) / peak_b * 100.0)

            btc_bench = init_cap * (float(close_panel["BTC-USDT"].iloc[i]) / max(btc_start_px, 1e-9))
            curve_points.append({
                "time": ts,
                "total_equity": round(tot_eq, 2),
                "pod_a_equity": round(eq_a, 2),
                "pod_b2_equity": round(eq_b, 2),
                "btc_benchmark": round(btc_bench, 2),
                "drawdown_pct": round(dd_tot, 3),
            })

        # 將期末仍持有中的未平倉部位也以「持倉浮盈虧 (OPEN)」列入覆盤明細方便對照 K 線
        last_ts = int(master_times[-1])
        open_snapshots: List[Dict[str, Any]] = []
        for sym, st in trd_pos.items():
            if st["side"] != 0 and abs(st["notional"]) > 0:
                cl = float(close_panel[sym].iloc[-1])
                r_t = (cl - st["entry_px"]) / max(st["entry_px"], 1e-9) * st["side"]
                open_snapshots.append({
                    "trade_id": len(trades_log) + len(open_snapshots) + 1,
                    "pod": "Pod A",
                    "sub_engine": "4H-120突破 (持倉中)",
                    "symbol": sym,
                    "side": "LONG" if st["side"] == 1 else "SHORT",
                    "notional_usd": round(abs(st["notional"]), 2),
                    "entry_time": st["entry_ts"],
                    "entry_time_utc8": _fmt_utc8(st["entry_ts"]),
                    "exit_time": 0,
                    "exit_time_utc8": "持倉中",
                    "entry_price": round(st["entry_px"], 6),
                    "exit_price": round(cl, 6),
                    "pnl_usd": round(abs(st["notional"]) * r_t, 2),
                    "pnl_pct": round(r_t * 100.0, 2),
                    "fee_usd": round(abs(st["notional"]) * cost_rate_swap, 2),
                    "reason": f"突破持有中 (吊燈止損 {st['stop']:.4f})",
                })
        for sym, bp in b2_pos.items():
            if abs(bp["notional"]) >= 10.0:
                cl = float(close_panel[sym].iloc[-1])
                sm = 1.0 if bp["notional"] > 0 else -1.0
                r_t = (cl - bp["entry_px"]) / max(bp["entry_px"], 1e-9) * sm
                open_snapshots.append({
                    "trade_id": len(trades_log) + len(open_snapshots) + 1,
                    "pod": "Pod B2-Spot",
                    "sub_engine": "1D趨勢 (持倉中)",
                    "symbol": sym,
                    "side": "SPOT_LONG" if sm > 0 else "SHORT",
                    "notional_usd": round(abs(bp["notional"]), 2),
                    "entry_time": bp["entry_ts"],
                    "entry_time_utc8": _fmt_utc8(bp["entry_ts"]),
                    "exit_time": 0,
                    "exit_time_utc8": "持倉中",
                    "entry_price": round(bp["entry_px"], 6),
                    "exit_price": round(cl, 6),
                    "pnl_usd": round(abs(bp["notional"]) * r_t, 2),
                    "pnl_pct": round(r_t * 100.0, 2),
                    "fee_usd": round(abs(bp["notional"]) * cost_rate_spot, 2),
                    "reason": "1D 緩衝帶鎖倉持有中",
                })

        final_eq = eq_a + eq_b
        tot_ret_pct = (final_eq - init_cap) / init_cap * 100.0
        actual_days = max(1.0, (last_ts - int(master_times[start_idx])) / 86400.0)
        cagr_pct = ((max(final_eq, 1.0) / init_cap) ** (365.0 / actual_days) - 1.0) * 100.0

        eq_arr = np.array([p["total_equity"] for p in curve_points], dtype=float)
        bar_rets = np.diff(eq_arr) / np.maximum(eq_arr[:-1], 1e-9)
        sd = float(np.std(bar_rets, ddof=1)) if len(bar_rets) > 2 else 0.0
        sharpe = float((np.mean(bar_rets) / sd) * np.sqrt(365.0 * 6.0)) if sd > 1e-12 else 0.0

        wins = [t for t in trades_log if t["pnl_usd"] > 0]
        losses = [t for t in trades_log if t["pnl_usd"] <= 0]
        win_rate = (len(wins) / len(trades_log) * 100.0) if trades_log else 0.0
        gross_win = sum(t["pnl_usd"] for t in wins)
        gross_loss = abs(sum(t["pnl_usd"] for t in losses))
        profit_factor = round(gross_win / gross_loss, 2) if gross_loss > 1e-6 else (9.99 if gross_win > 0 else 1.0)

        btc_final = curve_points[-1]["btc_benchmark"] if curve_points else init_cap
        btc_ret_pct = (btc_final - init_cap) / init_cap * 100.0

        all_records = list(reversed(trades_log + open_snapshots))
        sym_counts: Dict[str, int] = {}
        for r in all_records:
            sym_counts[r["symbol"]] = sym_counts.get(r["symbol"], 0) + 1

        init_a = init_cap * a_share
        init_b = init_cap * b_share

        return {
            "params": {
                "initial_capital_usdt": round(init_cap, 2),
                "lookback_days": int(round(actual_days)),
                "allocation_mode": mode,
                "pod_a_pct": round(a_share * 100.0, 1),
                "pod_b2_pct": round(b_share * 100.0, 1),
                "fee_bps": fee_bps,
                "slippage_bps": slippage_bps,
                "basket_mode_label": "微資金 3v3 對沖模式 (<3,000U)" if micro_mode_init else "標準完整 5v5 對沖模式 (≥3,000U)",
                "start_utc8": _fmt_utc8(int(master_times[start_idx])),
                "end_utc8": _fmt_utc8(last_ts),
            },
            "summary": {
                "initial_capital_usdt": round(init_cap, 2),
                "final_equity_usdt": round(final_eq, 2),
                "net_profit_usd": round(final_eq - init_cap, 2),
                "total_return_pct": round(tot_ret_pct, 2),
                "cagr_pct": round(float(np.clip(cagr_pct, -99.9, 9999.0)), 2),
                "max_drawdown_pct": round(abs(max_dd_tot), 2),
                "sharpe_ratio": round(sharpe, 2),
                "win_rate_pct": round(win_rate, 1),
                "profit_factor": profit_factor,
                "closed_trades": len(trades_log),
                "open_trades": len(open_snapshots),
                "total_fees_usd": round(total_fees_usd, 2),
                "skipped_micro_legs": skipped_micro_legs,
                "btc_hold_final_usdt": round(btc_final, 2),
                "btc_hold_return_pct": round(btc_ret_pct, 2),
                "pod_a": {
                    "initial_usdt": round(init_a, 2),
                    "final_usdt": round(eq_a, 2),
                    "return_pct": round(((eq_a - init_a) / init_a * 100.0) if init_a > 0 else 0.0, 2),
                    "max_dd_pct": round(abs(max_dd_a), 2),
                },
                "pod_b2": {
                    "initial_usdt": round(init_b, 2),
                    "final_usdt": round(eq_b, 2),
                    "return_pct": round(((eq_b - init_b) / init_b * 100.0) if init_b > 0 else 0.0, 2),
                    "max_dd_pct": round(abs(max_dd_b), 2),
                },
            },
            "equity_curve": curve_points,
            "trades": all_records[:250],
            "symbols_summary": [
                {"symbol": s, "trades_count": c}
                for s, c in sorted(sym_counts.items(), key=lambda x: (-x[1], x[0]))
            ],
        }
