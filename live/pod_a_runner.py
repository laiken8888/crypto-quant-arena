from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List

import pandas as pd

from src.portfolio import combine_pod_a_portfolio
from src.strategies.momentum import compute_momentum_rankings, select_beta_neutral_basket
from src.strategies.trend import compute_trend_breakout_state

from .bingx_client import BingXAccountClient, normalize_bingx_symbol
from .bingx_execution import BingXExecutionEngine
from .precision_filter import filter_and_balance_momentum_3v3, quantize_order_leg
from .risk_guard import RiskGuard
from .state_db import StateDatabase


class PodARunner:
    """
    帳號一 (500 USDT)：Pod A 微資金全天候永續合約引擎 (live/pod_a_runner.py)：
    - 當帳號權益 < 3,000 USDT 自動啟用 `MICRO_ACCOUNT_MODE=True`（3 多 vs 3 空，Rank Buffer=5，72H 調倉）
    - 引擎二 (70%)：前 20 大純加密貨幣多週期動能對沖 + 單腿過小自動等比微調對側籃子維持 Beta-Neutral
    - 引擎一 (30%)：BTC / ETH / SOL / BNB 4H 120 期通道突破 + 真實 BingX `STOP_MARKET` 4.5x ATR 吊燈止損單
    - Position Netting：合併帳號一內引擎一與引擎二目標倉位，僅對淨差額下單！
    """

    def __init__(
        self,
        pod_cfg: Dict[str, Any],
        client: BingXAccountClient,
        exec_engine: BingXExecutionEngine,
        risk_guard: RiskGuard,
        db: StateDatabase,
    ) -> None:
        self.cfg = pod_cfg
        self.client = client
        self.exec_engine = exec_engine
        self.risk_guard = risk_guard
        self.db = db
        self.account_id = "ACCOUNT_A"

        self.current_long_basket: List[str] = []
        self.current_short_basket: List[str] = []
        self.last_momentum_result: Dict[str, Any] = {}
        self.last_trend_states: Dict[str, Dict[str, Any]] = {}
        self.last_combined_plan: Dict[str, Any] = {}
        self.universe_cache: List[Dict[str, Any]] = []

    def is_micro_mode(self, current_equity: float) -> bool:
        threshold = float(self.cfg.get("micro_mode_equity_threshold", 3000.0))
        cfg_flag = bool(self.cfg.get("MICRO_ACCOUNT_MODE", True))
        return True if current_equity < threshold else cfg_flag

    def run_rebalance_cycle(
        self,
        effective_budget_usdt: float,
        account_equity: float,
        rebalance_momentum: bool = True,
        halt_new_entries: bool = False,
    ) -> Dict[str, Any]:
        self.client.sync_instruments_metadata()
        mom_cfg = self.cfg.get("engine2_momentum", {})
        trd_cfg = self.cfg.get("engine1_trend", {})

        micro_active = self.is_micro_mode(account_equity)
        n_long = int(mom_cfg.get("micro_long_count", 3) if micro_active else mom_cfg.get("full_long_count", 5))
        n_short = int(mom_cfg.get("micro_short_count", 3) if micro_active else mom_cfg.get("full_short_count", 5))
        rank_buffer = int(mom_cfg.get("rank_buffer", 5))
        top_n = int(mom_cfg.get("universe_top_n", 20))
        min_days = int(mom_cfg.get("min_listing_days", 30))

        # 1. 拉取前 20 大純加密永續合約池
        universe = self.client.get_top_pure_crypto_universe(top_n=top_n, min_listing_days=min_days)
        self.universe_cache = universe
        trend_syms = [normalize_bingx_symbol(s) for s in trd_cfg.get("symbols", ["BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT"])]
        all_needed_syms = sorted({u["symbol"] for u in universe} | set(trend_syms))

        # 2. 並行拉取 4H 歷史 K 線 (供 120 期突破與 60 日動能共用，單一真實來源)
        klines_4h: Dict[str, pd.DataFrame] = {}
        with ThreadPoolExecutor(max_workers=6) as pool:
            fmap = {
                pool.submit(self.client.fetch_swap_klines_df, sym, "4h", 370): sym
                for sym in all_needed_syms
            }
            for fut in as_completed(fmap):
                sym = fmap[fut]
                try:
                    df = fut.result()
                    if len(df) >= 90:
                        klines_4h[sym] = df
                except Exception:
                    pass

        price_map: Dict[str, float] = {u["symbol"]: float(u["last_price"]) for u in universe}
        for sym, df in klines_4h.items():
            if sym not in price_map and len(df) > 0:
                price_map[sym] = float(df["close"].iloc[-1])

        # 3. 計算引擎一 (30% 預算)：4 大主流幣 4H 120 期突破 + 4.5x ATR Chandelier Exit
        trend_states: Dict[str, Dict[str, Any]] = {}
        for sym in trend_syms:
            if sym in klines_4h:
                trend_states[sym] = compute_trend_breakout_state(
                    df_4h=klines_4h[sym],
                    symbol=sym,
                    breakout_period=int(trd_cfg.get("breakout_period", 120)),
                    atr_period=int(trd_cfg.get("atr_period", 14)),
                    chandelier_mult=float(trd_cfg.get("chandelier_atr_mult", 4.5)),
                )
        self.last_trend_states = trend_states

        # 4. 計算引擎二 (70% 預算)：前 20 大多週期橫截面動能 3v3 對沖 (每 72H 更新籃子)
        if rebalance_momentum or not self.last_momentum_result:
            close_cols = {
                u["symbol"]: klines_4h[u["symbol"]].set_index("time_sec")["close"]
                for u in universe
                if u["symbol"] in klines_4h
            }
            close_panel = pd.DataFrame(close_cols).sort_index().ffill().dropna(how="all")
            rankings = compute_momentum_rankings(close_panel, benchmark_symbol="BTC-USDT", bars_per_day=6)
            raw_basket = select_beta_neutral_basket(
                rankings=rankings,
                current_longs=self.current_long_basket,
                current_shorts=self.current_short_basket,
                n_long=n_long,
                n_short=n_short,
                rank_buffer=rank_buffer,
                gross_exposure=float(mom_cfg.get("gross_exposure_mult", 1.45)),
            )

            mom_budget = effective_budget_usdt * float(mom_cfg.get("budget_weight", 0.70))
            meta_map = {s: self.client.get_swap_meta(s) for s in all_needed_syms}
            filtered_3v3 = filter_and_balance_momentum_3v3(
                long_legs=raw_basket["long_basket"],
                short_legs=raw_basket["short_basket"],
                mom_budget_usdt=mom_budget,
                price_map=price_map,
                meta_map=meta_map,
            )
            # 將通過最小門檻與對側 Beta-Neutral 微調後的金額回寫為有效權重
            adj_weights = {
                s: (usd / max(mom_budget, 1e-9))
                for s, usd in filtered_3v3["approved_usd"].items()
            }
            self.current_long_basket = [x["symbol"] for x in filtered_3v3["long_legs"]]
            self.current_short_basket = [x["symbol"] for x in filtered_3v3["short_legs"]]
            self.last_momentum_result = {
                "rankings": rankings.to_dict(orient="records") if not rankings.empty else [],
                "weights": adj_weights,
                "long_legs": filtered_3v3["long_legs"],
                "short_legs": filtered_3v3["short_legs"],
                "net_beta_usd": filtered_3v3["net_beta_usd"],
                "warnings": filtered_3v3["warnings"],
            }

        # 5. 動態資金費率 Carry 開關檢查 (微資金預設 ENABLE_DYNAMIC_CARRY=false)
        enable_carry = bool(self.cfg.get("ENABLE_DYNAMIC_CARRY", False)) and (not micro_active)
        funding_map = {}
        if enable_carry:
            for sym in trend_syms:
                funding_map[sym] = self.client.fetch_3d_annualized_funding_pct(sym)

        # 6. Position Netting 合併引擎一與引擎二目標倉位
        combined = combine_pod_a_portfolio(
            trend_states=trend_states,
            momentum_basket={"weights": self.last_momentum_result.get("weights", {})},
            effective_budget_usdt=effective_budget_usdt,
            w_trend=float(trd_cfg.get("budget_weight", 0.30)),
            w_momentum=float(mom_cfg.get("budget_weight", 0.70)),
            trend_gross_mult=float(trd_cfg.get("gross_exposure_mult", 1.00)),
            enable_dynamic_carry=enable_carry,
            funding_ann_pct_map=funding_map,
        )

        # 7. 通過硬風控閘門裁剪
        guarded = self.risk_guard.enforce_target_limits(
            account_id=self.account_id,
            target_usd_map=combined["netted_target_usd"],
            account_equity=account_equity,
            is_pod_b2=False,
        )
        target_usd_final = guarded["clamped_usd"]

        # 8. 比對當前持倉計算淨差額 Delta_Qty 並送入 Post-Only 追單狀態機
        cur_positions = {
            p["symbol"]: float(p["qty"])
            for p in self.db.get_positions(self.account_id)
            if p["market_type"] == "SWAP"
        }
        all_trade_syms = sorted(set(cur_positions.keys()) | set(target_usd_final.keys()))
        executions: List[Dict[str, Any]] = []
        warnings = list(self.last_momentum_result.get("warnings", [])) + list(guarded["warnings"])

        for sym in all_trade_syms:
            px = price_map.get(sym, 0.0)
            if px <= 0:
                continue
            cur_q = cur_positions.get(sym, 0.0)
            tgt_usd = target_usd_final.get(sym, 0.0)
            meta = self.client.get_swap_meta(sym)

            if abs(tgt_usd) < 1.0:
                tgt_q = 0.0
            else:
                tgt_q, q_warn = quantize_order_leg(sym, tgt_usd, px, meta)
                if q_warn and abs(cur_q) <= 1e-9:
                    warnings.append(q_warn)

            delta_q = tgt_q - cur_q
            if abs(delta_q) * px < float(meta.get("tradeMinUSDT", 5.0)):
                continue

            # 若觸發單日虧損熔斷，僅允許減倉平倉，禁止開新倉或加倉
            is_increasing = (abs(tgt_q) > abs(cur_q)) and (cur_q == 0 or tgt_q * cur_q > 0)
            if halt_new_entries and is_increasing:
                warnings.append(f"[日虧熔斷攔截] 跳過 {sym} 新開倉/加倉")
                continue

            attrib = combined["attribution"].get(sym, {})
            sub_tag = (
                "NETTED(趨勢+動能)"
                if (attrib.get("engine1_trend_usd") and attrib.get("engine2_momentum_usd"))
                else ("4H趨勢突破" if attrib.get("engine1_trend_usd") else "3v3動能對沖")
            )
            res = self.exec_engine.execute_swap_delta(
                client=self.client,
                account_id=self.account_id,
                symbol=sym,
                delta_qty=delta_q,
                current_qty=cur_q,
                sub_engine=sub_tag,
                note=f"PodA Netting ({sub_tag})",
            )
            if res.get("ok"):
                executions.append(res)
                final_pos_q = cur_q + float(res.get("filled_qty", 0.0))
                # 若該標的包含引擎一 4H 突破部位，同步掛上 4.5x ATR STOP_MARKET 減倉止損單
                stop_px = combined["chandelier_stops"].get(sym, 0.0)
                if stop_px > 0 and abs(final_pos_q) > 0 and bool(trd_cfg.get("place_stop_market_order", True)):
                    self.exec_engine.sync_chandelier_stop_order(
                        client=self.client,
                        account_id=self.account_id,
                        symbol=sym,
                        position_qty=final_pos_q,
                        stop_price=stop_px,
                    )

        self.last_combined_plan = {
            "micro_account_mode": micro_active,
            "basket_spec": f"{n_long} Long vs {n_short} Short (Rank Buffer={rank_buffer})",
            "effective_budget_usdt": round(effective_budget_usdt, 2),
            "netting_saved_usdt": combined["netting_saved_usdt"],
            "gross_leverage": guarded["gross_leverage"],
            "target_usd": target_usd_final,
            "attribution": combined["attribution"],
            "chandelier_stops": combined["chandelier_stops"],
            "long_legs": self.last_momentum_result.get("long_legs", []),
            "short_legs": self.last_momentum_result.get("short_legs", []),
            "net_beta_usd": self.last_momentum_result.get("net_beta_usd", 0.0),
            "executions": executions,
            "warnings": warnings,
        }
        return self.last_combined_plan
