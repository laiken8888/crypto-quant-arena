from __future__ import annotations

from typing import Any, Dict, List

import pandas as pd

from src.pods.pod_b2_spot_buffered import evaluate_pod_b2_spot_buffered

from .bingx_client import BingXAccountClient, normalize_bingx_symbol
from .bingx_execution import BingXExecutionEngine
from .precision_filter import quantize_order_leg
from .risk_guard import RiskGuard
from .state_db import StateDatabase


class PodB2SpotRunner:
    """
    帳號二 (500 USDT)：Pod B2-Spot 日線主流幣混合引擎 (live/pod_b2_runner.py)：
    - 每日 UTC 00:00:15 評估 BTC-USDT / ETH-USDT / SOL-USDT 1D 趨勢評分與 15% 偏離鎖倉緩衝帶
    - 現貨優先執行：0 ~ 1.0x 自動劃轉 USDT 至現貨錢包買入現貨（0 資金費率，嚴格 100% 現金拘束）
    - 溢位與空頭混合執行：> 1.0x 溢位多單（僅當近 3 日年化費率 < 25%）或確認熊市空單 (-0.5x)
      自動將保證金劃轉至永續合約錢包執行 Swap V2 倉位！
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
        self.account_id = "ACCOUNT_B"
        self.last_eval_plan: Dict[str, Any] = {}

    def run_daily_cycle(
        self,
        effective_budget_usdt: float,
        account_equity: float,
        spot_free_usdt: float,
        swap_free_usdt: float,
        halt_new_entries: bool = False,
    ) -> Dict[str, Any]:
        self.client.sync_instruments_metadata()
        symbols = [normalize_bingx_symbol(s) for s in self.cfg.get("symbols", ["BTC-USDT", "ETH-USDT", "SOL-USDT"])]

        daily_dfs: Dict[str, pd.DataFrame] = {}
        funding_3d_map: Dict[str, float] = {}
        price_map: Dict[str, float] = {}

        for sym in symbols:
            df_1d = self.client.fetch_swap_klines_df(sym, interval="1d", limit=140)
            if not df_1d.empty:
                daily_dfs[sym] = df_1d
                price_map[sym] = float(df_1d["close"].iloc[-1])
            funding_3d_map[sym] = self.client.fetch_3d_annualized_funding_pct(sym)

        # 計算當前實際持倉折合權重 (Spot + Swap)
        cur_positions = self.db.get_positions(self.account_id)
        cur_spot_qty: Dict[str, float] = {}
        cur_swap_qty: Dict[str, float] = {}
        current_weights: Dict[str, float] = {}

        for p in cur_positions:
            sym = p["symbol"]
            q = float(p["qty"])
            if p["market_type"] == "SPOT":
                cur_spot_qty[sym] = q
            else:
                cur_swap_qty[sym] = q

        for sym in symbols:
            px = price_map.get(sym, 0.0)
            net_usd = (cur_spot_qty.get(sym, 0.0) + cur_swap_qty.get(sym, 0.0)) * px
            current_weights[sym] = net_usd / max(effective_budget_usdt, 1.0)

        # 呼叫凍結核心 `pod_b2_spot_buffered.py` (Single Source of Truth)
        eval_res = evaluate_pod_b2_spot_buffered(
            daily_dfs=daily_dfs,
            current_weights=current_weights,
            funding_3d_ann_pct=funding_3d_map,
            effective_budget_usdt=effective_budget_usdt,
            rebalance_buffer_band=float(self.cfg.get("rebalance_buffer_band", 0.15)),
            spot_cash_buffer_ratio=float(self.cfg.get("spot_cash_buffer_ratio", 0.02)),
            max_overflow_funding_pct=float(self.cfg.get("overflow_max_3d_funding_ann_pct", 25.0)),
            max_total_long_leverage=self.risk_guard.pod_b2_max_long_lev,
            max_total_short_leverage=self.risk_guard.pod_b2_max_short_lev,
            bear_short_leverage=float(self.cfg.get("bear_short_leverage", -0.50)),
        )

        executions: List[Dict[str, Any]] = []
        transfers: List[Dict[str, Any]] = []
        warnings: List[str] = []

        if eval_res["portfolio_buffer_locked"]:
            self.last_eval_plan = {
                **eval_res,
                "executions": [],
                "transfers": [],
                "warnings": ["[15% 偏離緩衝帶鎖倉] 目標總權重偏離未達 15%，跳過交易節省 0.10% 現貨費率"],
            }
            return self.last_eval_plan

        # 先執行減倉/賣出以釋放現金，再執行同帳號 Spot ⇄ Swap 內部劃轉，最後執行買進/建倉
        spot_targets = eval_res["spot_targets_usd"]
        swap_targets = eval_res["swap_targets_usd"]

        # 步驟 A：先處理需賣出的現貨或需減倉的合約
        for sym in symbols:
            px = price_map.get(sym, 0.0)
            if px <= 0:
                continue
            # 現貨減倉
            cur_sq = cur_spot_qty.get(sym, 0.0)
            tgt_sq, _ = quantize_order_leg(sym, spot_targets.get(sym, 0.0), px, self.client.get_spot_meta(sym))
            tgt_sq = max(0.0, tgt_sq)
            if tgt_sq < cur_sq - 1e-8:
                sell_delta = tgt_sq - cur_sq
                if abs(sell_delta) * px >= float(self.client.get_spot_meta(sym).get("tradeMinUSDT", 5.0)):
                    r = self.exec_engine.execute_spot_delta(
                        self.client, self.account_id, sym, sell_delta, cur_sq, spot_free_usdt, "PodB2 現貨減倉釋放現金"
                    )
                    if r.get("ok"):
                        executions.append(r)
                        spot_free_usdt += abs(float(r["filled_qty"])) * float(r["avg_price"]) * 0.999
                        cur_spot_qty[sym] = max(0.0, cur_sq + float(r["filled_qty"]))

            # 合約平倉/反向減倉
            cur_wq = cur_swap_qty.get(sym, 0.0)
            tgt_wq, _ = quantize_order_leg(sym, swap_targets.get(sym, 0.0), px, self.client.get_swap_meta(sym))
            if abs(cur_wq) > 1e-8 and (abs(tgt_wq) < abs(cur_wq) or cur_wq * tgt_wq <= 0):
                reduce_delta = (0.0 - cur_wq) if (cur_wq * tgt_wq < 0) else (tgt_wq - cur_wq)
                if abs(reduce_delta) * px >= float(self.client.get_swap_meta(sym).get("tradeMinUSDT", 5.0)):
                    r = self.exec_engine.execute_swap_delta(
                        self.client, self.account_id, sym, reduce_delta, cur_wq, "POD_B2_SWAP", "PodB2 合約減倉"
                    )
                    if r.get("ok"):
                        executions.append(r)
                        cur_swap_qty[sym] = cur_wq + float(r["filled_qty"])

        # 步驟 B：精算同帳號 Spot ⇄ Swap 所需 USDT 劃轉金額（嚴格檢查可用餘額與緩衝）
        needed_spot_buy_usd = 0.0
        for sym in symbols:
            px = price_map.get(sym, 0.0)
            cur_val = cur_spot_qty.get(sym, 0.0) * px
            needed_spot_buy_usd += max(0.0, spot_targets.get(sym, 0.0) - cur_val)

        needed_swap_margin = eval_res["required_swap_usdt"]
        if needed_spot_buy_usd > spot_free_usdt + 1.0 and swap_free_usdt > 5.0:
            xfer_amt = min(needed_spot_buy_usd - spot_free_usdt + 2.0, swap_free_usdt * 0.96)
            if xfer_amt >= 2.0:
                xr = self.client.transfer_intra_account_usdt(xfer_amt, "SWAP_TO_SPOT")
                transfers.append(xr)
                spot_free_usdt += xfer_amt
                swap_free_usdt -= xfer_amt
        elif needed_swap_margin > swap_free_usdt + 1.0 and (spot_free_usdt - needed_spot_buy_usd) > 5.0:
            avail_excess_spot = max(0.0, (spot_free_usdt - needed_spot_buy_usd) * 0.96)
            xfer_amt = min(needed_swap_margin - swap_free_usdt + 2.0, avail_excess_spot)
            if xfer_amt >= 2.0:
                xr = self.client.transfer_intra_account_usdt(xfer_amt, "SPOT_TO_SWAP")
                transfers.append(xr)
                spot_free_usdt -= xfer_amt
                swap_free_usdt += xfer_amt

        # 步驟 C：若未觸發 6% 單日虧損熔斷，執行現貨買入與溢位/熊市合約建倉
        if halt_new_entries:
            warnings.append("[日虧熔斷攔截] 帳號二暫停新買入現貨與新開合約倉位")
        else:
            for sym in symbols:
                px = price_map.get(sym, 0.0)
                if px <= 0:
                    continue
                # 現貨買入 (受 100% 現貨可用現金拘束)
                cur_sq = cur_spot_qty.get(sym, 0.0)
                tgt_sq, s_warn = quantize_order_leg(sym, spot_targets.get(sym, 0.0), px, self.client.get_spot_meta(sym))
                if s_warn and spot_targets.get(sym, 0.0) > 0:
                    warnings.append(s_warn)
                buy_delta = max(0.0, tgt_sq) - cur_sq
                if buy_delta > 0 and buy_delta * px >= float(self.client.get_spot_meta(sym).get("tradeMinUSDT", 5.0)):
                    r = self.exec_engine.execute_spot_delta(
                        self.client, self.account_id, sym, buy_delta, cur_sq, spot_free_usdt, "PodB2 0~1x 現貨優先建倉"
                    )
                    if r.get("ok"):
                        executions.append(r)
                        spot_free_usdt = max(0.0, spot_free_usdt - float(r["filled_qty"]) * float(r["avg_price"]) * 1.001)

                # 合約溢位多單 (>1.0x) 或熊市空單 (-0.5x)
                cur_wq = cur_swap_qty.get(sym, 0.0)
                tgt_wq, w_warn = quantize_order_leg(sym, swap_targets.get(sym, 0.0), px, self.client.get_swap_meta(sym))
                if w_warn and abs(swap_targets.get(sym, 0.0)) > 0:
                    warnings.append(w_warn)
                w_delta = tgt_wq - cur_wq
                if abs(w_delta) * px >= float(self.client.get_swap_meta(sym).get("tradeMinUSDT", 5.0)):
                    sub_lbl = "POD_B2_OVERFLOW_LONG" if tgt_wq > 0 else "POD_B2_BEAR_SHORT"
                    r = self.exec_engine.execute_swap_delta(
                        self.client, self.account_id, sym, w_delta, cur_wq, sub_lbl, f"PodB2 {sub_lbl}"
                    )
                    if r.get("ok"):
                        executions.append(r)

        self.last_eval_plan = {
            **eval_res,
            "executions": executions,
            "transfers": transfers,
            "warnings": warnings,
        }
        return self.last_eval_plan
