from __future__ import annotations

import datetime
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .arena import QuantStrategyArena
from .market_data import BinanceMarketData
from .strategies import (
    RANGE_STRATEGY_IDS,
    STRATEGY_CATALOG,
    TREND_STRATEGY_IDS,
    attach_regime_features,
    generate_dual_regime_signals,
    generate_signals,
)
from .telegram_notifier import TelegramNotifier


class AutoTradingBot:
    """
    雙盤自適應自動化交易引擎：
    - 自動採用覆盤挑出的「最佳黃金時區」巡檢前十大成交量幣種
    - 即時判定每檔幣種當下處於「趨勢盤 (TREND)」或「盤整盤 (RANGE)」：
      趨勢盤自動切換至該幣種勝出的趨勢冠軍策略，盤整盤自動切換至盤整冠軍策略！
    """

    def __init__(
        self,
        market_data: BinanceMarketData,
        arena: QuantStrategyArena,
        state_dir: str,
        initial_balance: float = 100000.0,
        notifier: Optional[TelegramNotifier] = None,
    ) -> None:
        self.market_data = market_data
        self.arena = arena
        self.state_dir = state_dir
        self.notifier = notifier
        os.makedirs(self.state_dir, exist_ok=True)

        self._lock = threading.Lock()
        self.is_running: bool = True
        self.mode: str = "PAPER"
        self.scan_interval_sec: int = 20
        self.initial_balance: float = initial_balance
        self.cash_balance: float = initial_balance
        self.realized_pnl: float = 0.0
        self.positions: Dict[str, Dict[str, Any]] = {}
        self.closed_orders: List[Dict[str, Any]] = []
        self.signal_radar: List[Dict[str, Any]] = []
        self.logs: List[Dict[str, Any]] = []
        self.last_scan_ts: int = 0
        self.scan_count: int = 0

        self._stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def _log(self, level: str, message: str, symbol: str = "SYSTEM") -> None:
        now_str = datetime.datetime.now().strftime("%H:%M:%S")
        self.logs.insert(0, {
            "time": now_str,
            "timestamp": int(time.time()),
            "level": level,
            "symbol": symbol,
            "message": message,
        })
        if len(self.logs) > 120:
            self.logs = self.logs[:120]

    def bootstrap_from_arena(self) -> None:
        """根據多時區與雙盤錦標賽結果，掛載最佳時區與各幣種趨勢/盤整雙冠軍策略"""
        report = self.arena.get_report()
        if not report:
            return

        active_tf = report.get("optimal_interval") or report.get("interval", "1h")
        with self._lock:
            self.positions.clear()
            self.cash_balance = self.initial_balance
            self._log(
                "INFO",
                f"載入多時區覆盤結論：鎖定最佳黃金時區【{active_tf}】，啟動「趨勢盤 ⇄ 盤整盤」雙冠軍自動切換引擎...",
            )

        champions = {c["symbol"]: c for c in report.get("coin_champions", [])}
        top10 = self.market_data.get_top10_volume_symbols(force_refresh=False)
        price_map = {item["symbol"]: float(item["last_price"]) for item in top10}

        radar_rows: List[Dict[str, Any]] = []
        for sym, champ_info in champions.items():
            live_price = price_map.get(sym, float(champ_info.get("last_price", 0.0)))
            t_sid = champ_info["trend_champion_id"]
            r_sid = champ_info["range_champion_id"]
            t_params = champ_info["trend_params"]
            r_params = champ_info["range_params"]

            coin_tf = champ_info.get("optimal_coin_tf") or active_tf
            try:
                raw_df = self.market_data.fetch_klines_df(sym, interval=coin_tf, limit=180, use_cache=True)
                if len(raw_df) < 55:
                    continue
                df = attach_regime_features(raw_df)
                cur_regime_int = int(df["_regime"].iloc[-1])
                cur_regime = "TREND" if cur_regime_int == 1 else "RANGE"
                cur_score = float(df["_regime_score"].iloc[-1])
                cur_chop = float(df["_chop"].iloc[-1])
                cur_adx = float(df["_adx"].iloc[-1])

                dual_sig = generate_dual_regime_signals(df, t_sid, t_params, r_sid, r_params)

                # 計算當下盤勢對應賽區 4 大策略的即時投票態度
                candidate_pool = TREND_STRATEGY_IDS if cur_regime == "TREND" else RANGE_STRATEGY_IDS
                votes: Dict[str, str] = {}
                bull_v = 0
                bear_v = 0
                for sid in candidate_pool:
                    s_bt = self.arena.get_coin_strategy_backtest(sym, sid, coin_tf)
                    s_p = s_bt.get("params") or STRATEGY_CATALOG[sid]["default_params"]
                    s_sig = generate_signals(df, sid, s_p, enforce_regime_gate=False)
                    v_code = int(s_sig["entry_signal"].iloc[-1]) or int(s_sig["entry_signal"].iloc[-2])
                    if v_code > 0:
                        votes[sid] = "LONG"
                        bull_v += 1
                    elif v_code < 0:
                        votes[sid] = "SHORT"
                        bear_v += 1
                    else:
                        votes[sid] = "WAIT"

                active_sid = t_sid if cur_regime == "TREND" else r_sid
                active_name = STRATEGY_CATALOG[active_sid]["short_name"]
                active_color = STRATEGY_CATALOG[active_sid]["color"]

                radar_rows.append({
                    "symbol": sym,
                    "rank": champ_info["rank"],
                    "last_price": live_price,
                    "price_change_pct": champ_info["price_change_pct"],
                    "optimal_tf": champ_info["optimal_coin_tf"],
                    "regime": cur_regime,
                    "regime_label": "🔥 趨勢盤" if cur_regime == "TREND" else "⚖️ 盤整盤",
                    "regime_score": round(cur_score, 1),
                    "adx": round(cur_adx, 1),
                    "chop": round(cur_chop, 1),
                    "active_strategy_id": active_sid,
                    "active_strategy_name": active_name,
                    "active_color": active_color,
                    "trend_champion_name": STRATEGY_CATALOG[t_sid]["short_name"],
                    "range_champion_name": STRATEGY_CATALOG[r_sid]["short_name"],
                    "votes": votes,
                    "consensus": (
                        "多頭共振" if bull_v >= 2 and bull_v > bear_v
                        else "空頭共振" if bear_v >= 2 and bear_v > bull_v
                        else "偏多訊號" if bull_v > bear_v
                        else "偏空訊號" if bear_v > bull_v
                        else "蓄勢待發"
                    ),
                })

                with self._lock:
                    if sym not in self.positions and len(self.positions) < 5:
                        self._check_recent_active_entry(sym, df, dual_sig, live_price, coin_tf)
            except Exception as exc:
                with self._lock:
                    self._log("WARN", f"初始化掃描 {sym} 例外: {exc}", sym)

        with self._lock:
            self.signal_radar = sorted(radar_rows, key=lambda x: x["rank"])
            self.last_scan_ts = int(time.time())
            self.scan_count += 1
            trend_cnt = sum(1 for r in self.signal_radar if r["regime"] == "TREND")
            range_cnt = len(self.signal_radar) - trend_cnt
            self._log(
                "SUCCESS",
                f"前十大幣種即時盤勢診斷：{trend_cnt} 檔處於【趨勢盤】、{range_cnt} 檔處於【盤整盤】；已建立 {len(self.positions)} 檔自適應模擬持倉。",
            )

    def _check_recent_active_entry(
        self,
        symbol: str,
        df: Any,
        dual_sig: Any,
        live_price: float,
        interval: str,
    ) -> None:
        start_i = max(50, len(df) - 16)
        active_side = 0
        entry_p = 0.0
        entry_t = 0
        sl_p = 0.0
        tp_p = 0.0
        reason = ""
        sub_name = ""
        reg_mode = "TREND"

        for i in range(start_i, len(df)):
            lo = float(df["low"].iloc[i])
            hi = float(df["high"].iloc[i])
            cl = float(df["close"].iloc[i])
            ts = int(df["time_sec"].iloc[i])
            atr_v = max(float(dual_sig["atr"].iloc[i]), cl * 0.002)
            sig = int(dual_sig["entry_signal"].iloc[i])

            if active_side == 1:
                if lo <= sl_p or hi >= tp_p or bool(dual_sig["exit_long"].iloc[i]) or sig == -1:
                    active_side = 0
            elif active_side == -1:
                if hi >= sl_p or lo <= tp_p or bool(dual_sig["exit_short"].iloc[i]) or sig == 1:
                    active_side = 0

            if active_side == 0 and sig != 0:
                active_side = sig
                entry_p = cl
                entry_t = ts
                sl_m = float(dual_sig["sl_atr"].iloc[i])
                tp_m = float(dual_sig["tp_atr"].iloc[i])
                reason = str(dual_sig["entry_tag"].iloc[i] or "雙盤冠軍訊號")
                sub_name = str(dual_sig["sub_strategy"].iloc[i])
                reg_mode = "趨勢盤" if int(dual_sig["regime"].iloc[i]) == 1 else "盤整盤"
                if sig == 1:
                    sl_p = entry_p - sl_m * atr_v
                    tp_p = entry_p + tp_m * atr_v
                else:
                    sl_p = entry_p + sl_m * atr_v
                    tp_p = entry_p - tp_m * atr_v

        if active_side != 0 and entry_p > 0:
            if active_side == 1 and (live_price <= sl_p or live_price >= tp_p):
                return
            if active_side == -1 and (live_price >= sl_p or live_price <= tp_p):
                return
            notional = round(self.initial_balance * 0.10, 2)
            self._open_position_locked(
                symbol=symbol,
                side="LONG" if active_side == 1 else "SHORT",
                regime_mode=reg_mode,
                strategy_name=sub_name,
                interval=interval,
                entry_price=entry_p,
                live_price=live_price,
                notional_usd=notional,
                qty=notional / entry_p,
                stop_loss=sl_p,
                take_profit=tp_p,
                entry_time=entry_t,
                reason=reason,
            )

    def _open_position_locked(
        self,
        symbol: str,
        side: str,
        regime_mode: str,
        strategy_name: str,
        interval: str,
        entry_price: float,
        live_price: float,
        notional_usd: float,
        qty: float,
        stop_loss: float,
        take_profit: float,
        entry_time: int,
        reason: str,
        send_alert: bool = False,
    ) -> None:
        if self.cash_balance < notional_usd:
            return
        self.cash_balance -= notional_usd
        sign = 1.0 if side == "LONG" else -1.0
        unrealized_usd = (live_price - entry_price) * qty * sign
        unrealized_pct = (unrealized_usd / notional_usd) * 100.0 if notional_usd > 0 else 0.0

        pos_obj = {
            "symbol": symbol,
            "side": side,
            "regime_mode": regime_mode,
            "strategy_name": strategy_name,
            "interval": interval,
            "entry_price": round(entry_price, 6),
            "mark_price": round(live_price, 6),
            "qty": round(qty, 6),
            "margin_usd": round(notional_usd, 2),
            "stop_loss": round(stop_loss, 6),
            "take_profit": round(take_profit, 6),
            "unrealized_pnl_usd": round(unrealized_usd, 2),
            "unrealized_pnl_pct": round(unrealized_pct, 2),
            "entry_time": entry_time,
            "reason": reason,
        }
        self.positions[symbol] = pos_obj
        self._log(
            "TRADE",
            f"[{regime_mode}·{strategy_name}@{interval}] 開倉 {side} @ {entry_price:.4g} | 停損 {stop_loss:.4g} / 停利 {take_profit:.4g} ({reason})",
            symbol,
        )
        if send_alert and self.notifier:
            self.notifier.notify_open_position(pos_obj)

    def start_background_loop(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._loop, name="AutoTraderThread", daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            time.sleep(self.scan_interval_sec)
            if self.is_running:
                try:
                    self.scan_once()
                except Exception as exc:
                    with self._lock:
                        self._log("WARN", f"背景巡檢異常: {exc}")

    def scan_once(self) -> Dict[str, Any]:
        top10 = self.market_data.get_top10_volume_symbols(force_refresh=True, ttl_sec=5.0)
        price_map = {item["symbol"]: float(item["last_price"]) for item in top10}
        chg_map = {item["symbol"]: float(item["price_change_pct"]) for item in top10}

        with self._lock:
            to_close: List[Tuple[str, float, str]] = []
            for sym, pos in self.positions.items():
                if sym not in price_map:
                    continue
                mp = price_map[sym]
                pos["mark_price"] = round(mp, 6)
                sign = 1.0 if pos["side"] == "LONG" else -1.0
                upnl = (mp - pos["entry_price"]) * pos["qty"] * sign
                pos["unrealized_pnl_usd"] = round(upnl, 2)
                pos["unrealized_pnl_pct"] = round((upnl / max(pos["margin_usd"], 1.0)) * 100.0, 2)

                if pos["side"] == "LONG":
                    if mp <= pos["stop_loss"]:
                        to_close.append((sym, mp, "即時盯盤觸及停損 (SL)"))
                    elif mp >= pos["take_profit"]:
                        to_close.append((sym, mp, "即時盯盤觸及停利 (TP)"))
                else:
                    if mp >= pos["stop_loss"]:
                        to_close.append((sym, mp, "即時盯盤觸及停損 (SL)"))
                    elif mp <= pos["take_profit"]:
                        to_close.append((sym, mp, "即時盯盤觸及停利 (TP)"))

            for sym, exit_p, exit_reason in to_close:
                self._close_position_locked(sym, exit_p, exit_reason)

            for row in self.signal_radar:
                s = row["symbol"]
                if s in price_map:
                    row["last_price"] = price_map[s]
                    row["price_change_pct"] = chg_map.get(s, row["price_change_pct"])

            self.last_scan_ts = int(time.time())
            self.scan_count += 1
            cur_scan = self.scan_count

        # 每 3 次巡檢（約 60 秒）拉取最新 K 線重算雙盤狀態與新進場訊號，若觸發新單立即推播 Telegram
        report = self.arena.get_report()
        if self.is_running and cur_scan % 3 == 0 and report:
            champions = {c["symbol"]: c for c in report.get("coin_champions", [])}
            for sym, champ_info in champions.items():
                if sym not in price_map:
                    continue
                coin_tf = champ_info.get("optimal_coin_tf") or report.get("optimal_interval", "1h")
                try:
                    raw_df = self.market_data.fetch_klines_df(sym, interval=coin_tf, limit=140, use_cache=False)
                    if len(raw_df) < 55:
                        continue
                    df = attach_regime_features(raw_df)
                    t_sid = champ_info["trend_champion_id"]
                    r_sid = champ_info["range_champion_id"]
                    dual_sig = generate_dual_regime_signals(
                        df, t_sid, champ_info["trend_params"], r_sid, champ_info["range_params"]
                    )
                    latest_sig = int(dual_sig["entry_signal"].iloc[-1])
                    cur_reg_int = int(df["_regime"].iloc[-1])
                    mp = price_map[sym]
                    atr_v = max(float(dual_sig["atr"].iloc[-1]), mp * 0.002)

                    with self._lock:
                        for row in self.signal_radar:
                            if row["symbol"] == sym:
                                row["regime"] = "TREND" if cur_reg_int == 1 else "RANGE"
                                row["regime_label"] = "🔥 趨勢盤" if cur_reg_int == 1 else "⚖️ 盤整盤"
                                active_sid = t_sid if cur_reg_int == 1 else r_sid
                                row["active_strategy_name"] = STRATEGY_CATALOG[active_sid]["short_name"]
                                row["active_color"] = STRATEGY_CATALOG[active_sid]["color"]

                        if sym not in self.positions and latest_sig != 0 and len(self.positions) < 6:
                            sl_m = float(dual_sig["sl_atr"].iloc[-1])
                            tp_m = float(dual_sig["tp_atr"].iloc[-1])
                            sl_p = mp - sl_m * atr_v if latest_sig == 1 else mp + sl_m * atr_v
                            tp_p = mp + tp_m * atr_v if latest_sig == 1 else mp - tp_m * atr_v
                            notional = round(self.initial_balance * 0.10, 2)
                            self._open_position_locked(
                                symbol=sym,
                                side="LONG" if latest_sig == 1 else "SHORT",
                                regime_mode="趨勢盤" if cur_reg_int == 1 else "盤整盤",
                                strategy_name=str(dual_sig["sub_strategy"].iloc[-1]),
                                interval=coin_tf,
                                entry_price=mp,
                                live_price=mp,
                                notional_usd=notional,
                                qty=notional / mp,
                                stop_loss=sl_p,
                                take_profit=tp_p,
                                entry_time=int(time.time()),
                                reason=str(dual_sig["entry_tag"].iloc[-1] or "即時K棒雙盤訊號"),
                                send_alert=True,
                            )
                except Exception:
                    pass

        return self.get_status()

    def _close_position_locked(self, symbol: str, exit_price: float, reason: str) -> Optional[Dict[str, Any]]:
        pos = self.positions.pop(symbol, None)
        if not pos:
            return None
        sign = 1.0 if pos["side"] == "LONG" else -1.0
        fee = pos["margin_usd"] * 0.0008
        net_pnl = (exit_price - pos["entry_price"]) * pos["qty"] * sign - fee
        pnl_pct = (net_pnl / max(pos["margin_usd"], 1.0)) * 100.0

        self.cash_balance += pos["margin_usd"] + net_pnl
        self.realized_pnl += net_pnl

        closed_rec = {
            **pos,
            "exit_price": round(exit_price, 6),
            "exit_time": int(time.time()),
            "realized_pnl_usd": round(net_pnl, 2),
            "realized_pnl_pct": round(pnl_pct, 2),
            "exit_reason": reason,
        }
        self.closed_orders.insert(0, closed_rec)
        self._log(
            "CLOSE",
            f"平倉 {pos['side']} @ {exit_price:.4g} | 已實現損益 ${net_pnl:+.2f} ({pnl_pct:+.2f}%) | 原因: {reason}",
            symbol,
        )
        if self.notifier:
            margin_used = sum(p["margin_usd"] for p in self.positions.values())
            upnl = sum(p["unrealized_pnl_usd"] for p in self.positions.values())
            self.notifier.notify_close_position(closed_rec, self.cash_balance + margin_used + upnl)
        return closed_rec

    def manual_close(self, symbol: str) -> Dict[str, Any]:
        top10 = self.market_data.get_top10_volume_symbols(force_refresh=False)
        pmap = {c["symbol"]: float(c["last_price"]) for c in top10}
        with self._lock:
            pos = self.positions.get(symbol)
            if not pos:
                return {"ok": False, "message": f"目前無 {symbol} 持倉部位"}
            exit_p = pmap.get(symbol, pos["mark_price"])
            self._close_position_locked(symbol, exit_p, "交易員手動市價平倉")
        return {"ok": True, "status": self.get_status()}

    def toggle_running(self) -> Dict[str, Any]:
        with self._lock:
            self.is_running = not self.is_running
            state_txt = "已恢復雙盤自動盯盤與下單" if self.is_running else "已暫停自動開倉"
            self._log("INFO", f"切換引擎狀態：{state_txt}")
        return self.get_status()

    def get_status(self) -> Dict[str, Any]:
        with self._lock:
            pos_list = list(self.positions.values())
            margin_used = sum(p["margin_usd"] for p in pos_list)
            unrealized_total = sum(p["unrealized_pnl_usd"] for p in pos_list)
            total_equity = self.cash_balance + margin_used + unrealized_total
            total_return_pct = ((total_equity - self.initial_balance) / self.initial_balance) * 100.0

            return {
                "is_running": self.is_running,
                "mode": self.mode,
                "scan_interval_sec": self.scan_interval_sec,
                "last_scan_ts": self.last_scan_ts,
                "scan_count": self.scan_count,
                "initial_balance": round(self.initial_balance, 2),
                "cash_balance": round(self.cash_balance, 2),
                "margin_used": round(margin_used, 2),
                "unrealized_pnl": round(unrealized_total, 2),
                "realized_pnl": round(self.realized_pnl, 2),
                "total_equity": round(total_equity, 2),
                "total_return_pct": round(total_return_pct, 2),
                "open_positions": pos_list,
                "closed_orders": self.closed_orders[:30],
                "signal_radar": self.signal_radar,
                "logs": self.logs[:50],
            }
