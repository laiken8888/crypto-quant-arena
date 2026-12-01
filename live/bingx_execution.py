from __future__ import annotations

import time
from typing import Any, Dict, Optional

from .bingx_client import BingXAccountClient, map_swap_order_side_params, normalize_bingx_symbol
from .precision_filter import floor_to_precision
from .state_db import StateDatabase


class BingXExecutionEngine:
    """
    BingX 智慧追單狀態機與止損單管理引擎 (live/bingx_execution.py)：
    1. 永續合約 (Swap V2)：優先掛 `PostOnly` 限價單（費率 0.02%）於盤口買一/賣一，
       每 15 秒檢查並重掛最新盤口，逾 3 分鐘 (180s) 未成交自動轉 `IOC` / `MARKET` 市價補齊！
    2. 現貨端 (Spot V1)：優先掛買一/賣一限價單控制滑價，每 30 秒追單，逾 10 分鐘 (600s) 轉市價補齊！
    3. 支援 `DRY_RUN`（連接 BingX 正式盤即時盤口虛擬撮合）、`VST_DEMO`（模擬盤）與 `LIVE`（實盤）。
    """

    def __init__(self, exec_cfg: Dict[str, Any], db: StateDatabase) -> None:
        self.swap_maker_fee = float(exec_cfg.get("swap_maker_fee", 0.0002))
        self.swap_taker_fee = float(exec_cfg.get("swap_taker_fee", 0.0005))
        self.spot_fee = float(exec_cfg.get("spot_fee", 0.0010))
        self.swap_chase_sec = int(exec_cfg.get("swap_chase_interval_sec", 15))
        self.swap_timeout_sec = int(exec_cfg.get("swap_chase_timeout_sec", 180))
        self.spot_chase_sec = int(exec_cfg.get("spot_chase_interval_sec", 30))
        self.spot_timeout_sec = int(exec_cfg.get("spot_chase_timeout_sec", 600))
        self.db = db

    def execute_swap_delta(
        self,
        client: BingXAccountClient,
        account_id: str,
        symbol: str,
        delta_qty: float,
        current_qty: float = 0.0,
        sub_engine: str = "NETTED",
        note: str = "",
    ) -> Dict[str, Any]:
        """執行永續合約淨差額調倉（含 Post-Only 15s 追單 -> 3m IOC/市價補齊狀態機）"""
        sym = normalize_bingx_symbol(symbol)
        meta = client.get_swap_meta(sym)
        q_prec = int(meta.get("quantityPrecision", 3))
        p_prec = int(meta.get("pricePrecision", 2))

        qty_to_trade = floor_to_precision(delta_qty, q_prec)
        if abs(qty_to_trade) < float(meta.get("tradeMinQuantity", 0.001)):
            return {"ok": False, "skipped": True, "reason": "低於最小合約單位"}

        is_reducing = (current_qty != 0.0) and (current_qty * qty_to_trade < 0) and (abs(qty_to_trade) <= abs(current_qty) + 1e-9)
        side_params = map_swap_order_side_params(
            delta_qty=qty_to_trade,
            is_reduce_only=is_reducing,
            hedge_mode=client.hedge_mode,
        )

        bid1, ask1 = client.fetch_book_ticker(sym, market="swap")
        ref_mid = 0.5 * (bid1 + ask1)
        maker_px = floor_to_precision(bid1 if qty_to_trade > 0 else ask1, p_prec)

        # 影子模式 (DRY_RUN)：使用真實 BingX 盤口買一/賣一價模擬 Post-Only 成交
        if client.run_mode == "DRY_RUN":
            exec_px = maker_px if maker_px > 0 else ref_mid
            fee = abs(qty_to_trade) * exec_px * self.swap_maker_fee
            new_qty = round(current_qty + qty_to_trade, q_prec)
            pnl_realized = 0.0
            existing = next(
                (p for p in self.db.get_positions(account_id) if p["market_type"] == "SWAP" and p["symbol"] == sym),
                None,
            )
            old_entry = float(existing["entry_price"]) if existing else exec_px
            if existing and (current_qty * qty_to_trade < 0):
                closed_q = min(abs(current_qty), abs(qty_to_trade))
                sign = 1.0 if current_qty > 0 else -1.0
                pnl_realized = (exec_px - old_entry) * closed_q * sign - fee

            new_entry = exec_px if (not existing or current_qty * new_qty <= 0) else (
                (abs(current_qty) * old_entry + abs(qty_to_trade) * exec_px) / max(abs(new_qty), 1e-9)
                if current_qty * qty_to_trade > 0
                else old_entry
            )

            self.db.upsert_position(
                account_id=account_id,
                market_type="SWAP",
                symbol=sym,
                qty=new_qty,
                entry_price=new_entry,
                mark_price=ref_mid,
                sub_engine=sub_engine,
            )
            self.db.record_execution(
                account_id=account_id,
                market_type="SWAP",
                symbol=sym,
                side=side_params["side"],
                exec_type="DRY_POST_ONLY",
                qty=abs(qty_to_trade),
                price=exec_px,
                fee_usd=fee,
                slippage_bps=0.0,
                pnl_usd=pnl_realized,
                note=note or f"{sub_engine} PostOnly@{exec_px}",
            )
            return {
                "ok": True,
                "mode": "DRY_RUN",
                "symbol": sym,
                "filled_qty": qty_to_trade,
                "avg_price": exec_px,
                "fee_usd": round(fee, 4),
                "pnl_usd": round(pnl_realized, 4),
                "exec_type": "DRY_POST_ONLY",
            }

        # VST_DEMO / LIVE 真實 Post-Only 15秒追單狀態機 (逾 3 分鐘轉 IOC/MARKET)
        remaining = abs(qty_to_trade)
        sign = 1.0 if qty_to_trade > 0 else -1.0
        t_start = time.time()
        filled_notional = 0.0
        filled_total = 0.0
        used_ioc = False

        while remaining >= float(meta.get("tradeMinQuantity", 0.001)) and (time.time() - t_start) < self.swap_timeout_sec:
            b1, a1 = client.fetch_book_ticker(sym, market="swap")
            limit_px = floor_to_precision(b1 if sign > 0 else a1, p_prec)
            order_req = {
                "symbol": sym,
                **side_params,
                "type": "LIMIT",
                "timeInForce": "PostOnly",
                "quantity": floor_to_precision(remaining, q_prec),
                "price": limit_px,
            }
            placed = client.place_swap_order(order_req)
            order_obj = (placed.get("data") or {}).get("order") or {}
            oid = str(order_obj.get("orderId", ""))
            if not oid:
                # PostOnly 若瞬間穿價被拒，等 2 秒重取最新盤口重掛
                time.sleep(2.0)
                continue

            time.sleep(self.swap_chase_sec)
            q_res = client.query_swap_order(sym, oid)
            q_ord = (q_res.get("data") or {}).get("order") or {}
            status = str(q_ord.get("status", "")).upper()
            exec_q = float(q_ord.get("executedQty") or 0.0)
            avg_p = float(q_ord.get("avgPrice") or limit_px)

            if status == "FILLED" or exec_q >= remaining * 0.995:
                filled_total += exec_q
                filled_notional += exec_q * avg_p
                remaining = 0.0
                break

            # 撤銷未完全成交之舊單，下一輪重掛最新買一/賣一
            try:
                client.cancel_swap_order(sym, oid)
            except Exception:
                pass
            if exec_q > 0:
                filled_total += exec_q
                filled_notional += exec_q * avg_p
                remaining = max(0.0, remaining - exec_q)

        # 逾 3 分鐘仍未成交殘單 -> 轉 MARKET / IOC 補齊以維持 Beta-Neutral 不跛腳
        if remaining >= float(meta.get("tradeMinQuantity", 0.001)):
            used_ioc = True
            mkt_req = {
                "symbol": sym,
                **side_params,
                "type": "MARKET",
                "quantity": floor_to_precision(remaining, q_prec),
            }
            m_res = client.place_swap_order(mkt_req)
            m_ord = (m_res.get("data") or {}).get("order") or {}
            m_avg = float(m_ord.get("avgPrice") or ref_mid)
            filled_total += remaining
            filled_notional += remaining * m_avg

        final_avg = filled_notional / max(filled_total, 1e-9)
        slip_bps = ((final_avg - ref_mid) / ref_mid * 10000.0 * sign) if ref_mid > 0 else 0.0
        fee_rate = self.swap_taker_fee if used_ioc else self.swap_maker_fee
        fee_usd = filled_notional * fee_rate
        exec_tag = "IOC_MARKET_FALLBACK" if used_ioc else "POST_ONLY_MAKER"

        self.db.record_execution(
            account_id=account_id,
            market_type="SWAP",
            symbol=sym,
            side=side_params["side"],
            exec_type=exec_tag,
            qty=filled_total,
            price=final_avg,
            fee_usd=fee_usd,
            slippage_bps=slip_bps,
            note=note,
        )
        return {
            "ok": True,
            "mode": client.run_mode,
            "symbol": sym,
            "filled_qty": sign * filled_total,
            "avg_price": round(final_avg, 6),
            "fee_usd": round(fee_usd, 4),
            "slippage_bps": round(slip_bps, 2),
            "exec_type": exec_tag,
        }

    def sync_chandelier_stop_order(
        self,
        client: BingXAccountClient,
        account_id: str,
        symbol: str,
        position_qty: float,
        stop_price: float,
    ) -> Optional[str]:
        """為帳號一引擎一 (4H 突破) 同步掛載真實 BingX `STOP_MARKET` 4.5x ATR 減倉止損單"""
        if abs(position_qty) <= 0 or stop_price <= 0:
            return None

        sym = normalize_bingx_symbol(symbol)
        meta = client.get_swap_meta(sym)
        p_prec = int(meta.get("pricePrecision", 2))
        q_prec = int(meta.get("quantityPrecision", 3))
        clean_stop = abs(floor_to_precision(stop_price, p_prec))
        close_delta = -position_qty  # 多單止損為賣出，空單止損為買回

        side_params = map_swap_order_side_params(
            delta_qty=close_delta,
            is_reduce_only=True,
            hedge_mode=client.hedge_mode,
        )

        if client.run_mode == "DRY_RUN":
            oid = f"DRY_STOP_{sym}_{int(time.time())}"
            existing = next(
                (p for p in self.db.get_positions(account_id) if p["market_type"] == "SWAP" and p["symbol"] == sym),
                None,
            )
            if existing:
                self.db.upsert_position(
                    account_id=account_id,
                    market_type="SWAP",
                    symbol=sym,
                    qty=float(existing["qty"]),
                    entry_price=float(existing["entry_price"]),
                    mark_price=float(existing["mark_price"]),
                    chandelier_stop=clean_stop,
                    stop_order_id=oid,
                    sub_engine=existing.get("sub_engine", ""),
                )
            return oid

        stop_req = {
            "symbol": sym,
            **side_params,
            "type": "STOP_MARKET",
            "stopPrice": clean_stop,
            "workingType": "MARK_PRICE",
            "quantity": abs(floor_to_precision(position_qty, q_prec)),
        }
        res = client.place_swap_order(stop_req)
        oid = str(((res.get("data") or {}).get("order") or {}).get("orderId", ""))
        return oid or None

    def execute_spot_delta(
        self,
        client: BingXAccountClient,
        account_id: str,
        symbol: str,
        delta_qty: float,
        current_qty: float,
        available_spot_usdt: float,
        note: str = "",
    ) -> Dict[str, Any]:
        """執行帳號二 (Pod B2-Spot) 現貨買一/賣一限價追單（逾 10 分鐘轉市價補齊 + 100% 現金拘束檢查）"""
        sym = normalize_bingx_symbol(symbol)
        meta = client.get_spot_meta(sym)
        q_prec = int(meta.get("quantityPrecision", 4))
        p_prec = int(meta.get("pricePrecision", 2))

        bid1, ask1 = client.fetch_book_ticker(sym, market="spot")
        ref_mid = 0.5 * (bid1 + ask1)
        limit_px = floor_to_precision(bid1 if delta_qty > 0 else ask1, p_prec)

        # 嚴格現金拘束：若為現貨買單，所需本金+手續費絕不可超過現貨錢包可用 USDT
        if delta_qty > 0:
            max_affordable_qty = (available_spot_usdt * (1.0 - self.spot_fee * 1.5)) / max(ask1, 1e-9)
            delta_qty = min(delta_qty, max_affordable_qty)

        qty_to_trade = floor_to_precision(delta_qty, q_prec)
        if abs(qty_to_trade) < float(meta.get("tradeMinQuantity", 0.0001)):
            return {"ok": False, "skipped": True, "reason": "低於現貨最小單位"}

        if client.run_mode == "DRY_RUN":
            fee_usd = abs(qty_to_trade) * limit_px * self.spot_fee
            new_qty = max(0.0, round(current_qty + qty_to_trade, q_prec))
            existing = next(
                (p for p in self.db.get_positions(account_id) if p["market_type"] == "SPOT" and p["symbol"] == sym),
                None,
            )
            old_entry = float(existing["entry_price"]) if existing else limit_px
            pnl_realized = 0.0
            if qty_to_trade < 0 and existing:
                pnl_realized = (limit_px - old_entry) * min(current_qty, abs(qty_to_trade)) - fee_usd
            new_entry = (
                (current_qty * old_entry + qty_to_trade * limit_px) / max(new_qty, 1e-9)
                if qty_to_trade > 0 and new_qty > 0
                else old_entry
            )
            self.db.upsert_position(
                account_id=account_id,
                market_type="SPOT",
                symbol=sym,
                qty=new_qty,
                entry_price=new_entry,
                mark_price=ref_mid,
                sub_engine="POD_B2_SPOT",
            )
            self.db.record_execution(
                account_id=account_id,
                market_type="SPOT",
                symbol=sym,
                side="BUY" if qty_to_trade > 0 else "SELL",
                exec_type="DRY_SPOT_LIMIT",
                qty=abs(qty_to_trade),
                price=limit_px,
                fee_usd=fee_usd,
                slippage_bps=0.0,
                pnl_usd=pnl_realized,
                note=note or "Pod B2 現貨優先調倉",
            )
            return {
                "ok": True,
                "mode": "DRY_RUN",
                "symbol": sym,
                "filled_qty": qty_to_trade,
                "avg_price": limit_px,
                "fee_usd": round(fee_usd, 4),
                "pnl_usd": round(pnl_realized, 4),
                "exec_type": "DRY_SPOT_LIMIT",
            }

        # 實盤 / 模擬盤現貨 10 分鐘追單狀態機
        side_str = "BUY" if qty_to_trade > 0 else "SELL"
        remaining = abs(qty_to_trade)
        t_start = time.time()
        filled_total = 0.0
        filled_notional = 0.0
        used_mkt = False

        while remaining >= float(meta.get("tradeMinQuantity", 0.0001)) and (time.time() - t_start) < self.spot_timeout_sec:
            b1, a1 = client.fetch_book_ticker(sym, market="spot")
            px = floor_to_precision(b1 if side_str == "BUY" else a1, p_prec)
            res = client.place_spot_order({
                "symbol": sym,
                "side": side_str,
                "type": "LIMIT",
                "quantity": floor_to_precision(remaining, q_prec),
                "price": px,
            })
            oid = str((res.get("data") or {}).get("orderId", ""))
            if not oid:
                break
            time.sleep(self.spot_chase_sec)
            q_res = client.query_spot_order(sym, oid)
            q_data = q_res.get("data") or {}
            st = str(q_data.get("status", "")).upper()
            ex_q = float(q_data.get("executedQty") or 0.0)
            c_quote = float(q_data.get("cummulativeQuoteQty") or (ex_q * px))
            if st == "FILLED" or ex_q >= remaining * 0.995:
                filled_total += ex_q
                filled_notional += c_quote
                remaining = 0.0
                break
            try:
                client.cancel_spot_order(sym, oid)
            except Exception:
                pass
            if ex_q > 0:
                filled_total += ex_q
                filled_notional += c_quote
                remaining = max(0.0, remaining - ex_q)

        if remaining >= float(meta.get("tradeMinQuantity", 0.0001)):
            used_mkt = True
            m_res = client.place_spot_order({
                "symbol": sym,
                "side": side_str,
                "type": "MARKET",
                "quantity": floor_to_precision(remaining, q_prec),
            })
            m_data = m_res.get("data") or {}
            c_quote = float(m_data.get("cummulativeQuoteQty") or (remaining * ref_mid))
            filled_total += remaining
            filled_notional += c_quote

        avg_p = filled_notional / max(filled_total, 1e-9)
        fee_usd = filled_notional * self.spot_fee
        self.db.record_execution(
            account_id=account_id,
            market_type="SPOT",
            symbol=sym,
            side=side_str,
            exec_type="SPOT_MARKET_FALLBACK" if used_mkt else "SPOT_LIMIT_MAKER",
            qty=filled_total,
            price=avg_p,
            fee_usd=fee_usd,
            note=note,
        )
        return {
            "ok": True,
            "mode": client.run_mode,
            "symbol": sym,
            "filled_qty": filled_total if side_str == "BUY" else -filled_total,
            "avg_price": round(avg_p, 6),
            "fee_usd": round(fee_usd, 4),
            "exec_type": "SPOT_MARKET_FALLBACK" if used_mkt else "SPOT_LIMIT_MAKER",
        }
