from __future__ import annotations

import time
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd
import requests

from live.bingx_client import is_pure_crypto_symbol, normalize_bingx_symbol
from src.strategies.trend import wilder_atr

BINANCE_FAPI_BASE = "https://fapi.binance.com"


class PodCV2SniperRadar:
    """
    雪球 A 狙擊層 (Pod C V2)：小幣軋空快刀與雙所分離雷達
    - 輪詢 Binance 公開合約 API（免費免 Key）：
      openInterestHist, globalLongShortAccountRatio, topLongShortPositionRatio, fundingRate
    - 掃描 Rank 26–250、24H 成交額 >= 1,000 萬美元純加密貨幣
    - 進場四維共振 + 大盤紅綠燈 (BTC 1D Close > EMA60) + BingX 永續合約上架與點差 < 0.25% 檢核
    - 快刀四層風控出場：硬止損 (-5% / 1.5 ATR)、+15% 移保本 (+0.7%)、12H 時間止損 (OI 續增豁免至 24H)、籌碼衰竭逃頂 + 1.2~2.0 ATR 追蹤
    """

    def __init__(self, timeout: int = 8) -> None:
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "SnowballA-PodCV2-Radar/1.0"})

    @staticmethod
    def evaluate_btc_traffic_light(df_btc_1d: pd.DataFrame) -> Dict[str, Any]:
        """大盤紅綠燈：BTC 1D Close > EMA(60) 為綠燈允許 Pod C 進場"""
        if df_btc_1d.empty or len(df_btc_1d) < 20:
            return {"green_light": False, "btc_close": 0.0, "btc_ema60": 0.0, "status": "DATA_WAIT"}
        closes = df_btc_1d["close"].astype(float)
        ema60 = float(closes.ewm(span=60, adjust=False).mean().iloc[-1])
        last_c = float(closes.iloc[-1])
        green = last_c > ema60
        return {
            "green_light": green,
            "btc_close": round(last_c, 2),
            "btc_ema60": round(ema60, 2),
            "diff_pct": round((last_c - ema60) / max(ema60, 1e-9) * 100.0, 2),
            "status": "GREEN" if green else "RED",
        }

    def _get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Any:
        resp = self._session.get(f"{BINANCE_FAPI_BASE}{path}", params=params or {}, timeout=self.timeout)
        if resp.status_code != 200:
            raise RuntimeError(f"Binance FAPI {resp.status_code}")
        return resp.json()

    def scan_candidates(
        self,
        btc_traffic: Dict[str, Any],
        bingx_swap_meta: Dict[str, Dict[str, Any]],
        bingx_tickers_map: Dict[str, Dict[str, Any]],
        max_scan: int = 35,
    ) -> Dict[str, Any]:
        """
        執行一次 Binance 公開籌碼雷達掃描並與 BingX 盤口點差交叉檢核：
        回傳 triggered（滿足 4 維共振）與 watchlist（接近點火：滿足 2-3 項條件）
        """
        triggered: List[Dict[str, Any]] = []
        watchlist: List[Dict[str, Any]] = []

        try:
            tickers = self._get_json("/fapi/v1/ticker/24hr")
            prem_list = self._get_json("/fapi/v1/premiumIndex")
            funding_map = {
                x["symbol"]: float(x.get("lastFundingRate") or 0.0) * 100.0  # 轉為 %，例如 -0.02%
                for x in prem_list if isinstance(x, dict) and x.get("symbol")
            }
        except Exception as exc:
            return {"ok": False, "error": str(exc), "triggered": [], "watchlist": [], "scanned_at": int(time.time())}

        pure = []
        for t in tickers:
            sym = str(t.get("symbol", ""))
            if not sym.endswith("USDT"):
                continue
            bx_sym = normalize_bingx_symbol(sym)
            if not is_pure_crypto_symbol(bx_sym):
                continue
            q_vol = float(t.get("quoteVolume") or 0.0)
            if q_vol < 10_000_000.0:  # >= 1,000 萬美元
                continue
            pure.append({
                "bn_symbol": sym,
                "bingx_symbol": bx_sym,
                "last_price": float(t.get("lastPrice") or 0.0),
                "quote_vol_24h": q_vol,
                "chg_24h_pct": float(t.get("priceChangePercent") or 0.0),
            })

        pure.sort(key=lambda x: x["quote_vol_24h"], reverse=True)
        # Rank 26–250 小幣池
        rank_pool = pure[25:250]

        for idx, item in enumerate(rank_pool[:max_scan], start=26):
            bn_sym = item["bn_symbol"]
            bx_sym = item["bingx_symbol"]

            # 1. BingX 上架與盤口點差 < 0.25% 檢核
            bx_listed = bx_sym in bingx_swap_meta
            bx_tk = bingx_tickers_map.get(bx_sym, {})
            bid_p = float(bx_tk.get("bidPrice") or 0.0)
            ask_p = float(bx_tk.get("askPrice") or 0.0)
            spread_pct = ((ask_p - bid_p) / max(bid_p, 1e-9) * 100.0) if (bid_p > 0 and ask_p > 0) else 0.0
            bingx_ok = bx_listed and (spread_pct == 0.0 or spread_pct < 0.25)

            # 2. Binance 4H K 線：突破 20 天高點 (120 根 4H)、放量 > 2.5x MA20、48H 漲幅 < +50%
            try:
                kl = self._get_json("/fapi/v1/klines", {"symbol": bn_sym, "interval": "4h", "limit": 130})
                if not kl or len(kl) < 40:
                    continue
                closes = np.array([float(k[4]) for k in kl], dtype=float)
                highs = np.array([float(k[2]) for k in kl], dtype=float)
                vols = np.array([float(k[5]) for k in kl], dtype=float)

                cur_c = closes[-1]
                prev_c = closes[-2]
                chg_4h_pct = (cur_c - prev_c) / max(prev_c, 1e-9) * 100.0
                chg_48h_pct = (cur_c / max(closes[-min(13, len(closes))], 1e-9) - 1.0) * 100.0
                hi_20d = float(np.max(highs[:-1]))
                vol_ma20 = float(np.mean(vols[-21:-1])) if len(vols) >= 22 else float(np.mean(vols[:-1]))
                vol_mult = float(vols[-1] / max(vol_ma20, 1e-9))

                cond_breakout = (cur_c > hi_20d) and (vol_mult > 2.5) and (chg_48h_pct < 50.0)
            except Exception:
                continue

            # 3. Binance OI 24H 增幅 >= +30%
            oi_24h_pct = 0.0
            try:
                oi_hist = self._get_json("/futures/data/openInterestHist", {"symbol": bn_sym, "period": "4h", "limit": 8})
                if len(oi_hist) >= 6:
                    oi_now = float(oi_hist[-1]["sumOpenInterestValue"])
                    oi_24h_ago = float(oi_hist[-6]["sumOpenInterestValue"])
                    oi_24h_pct = (oi_now - oi_24h_ago) / max(oi_24h_ago, 1e-9) * 100.0
            except Exception:
                pass
            cond_oi = oi_24h_pct >= 30.0

            # 4. 全網人數多空比 < 0.90 (或降幅 >= 10%) 且大戶持倉偏多 (> 1.0)
            global_ls = 1.0
            top_ls = 1.0
            ls_drop_pct = 0.0
            try:
                gl = self._get_json("/futures/data/globalLongShortAccountRatio", {"symbol": bn_sym, "period": "4h", "limit": 4})
                if gl:
                    global_ls = float(gl[-1]["longShortRatio"])
                    if len(gl) >= 2:
                        prev_ls = float(gl[0]["longShortRatio"])
                        ls_drop_pct = (prev_ls - global_ls) / max(prev_ls, 1e-9) * 100.0
                tp = self._get_json("/futures/data/topLongShortPositionRatio", {"symbol": bn_sym, "period": "4h", "limit": 2})
                if tp:
                    top_ls = float(tp[-1]["longShortRatio"])
            except Exception:
                pass
            cond_crowd = (global_ls < 0.90 or ls_drop_pct >= 10.0) and (top_ls >= 1.0)

            # 5. 8H 資金費率 <= -0.02%
            f_8h_pct = float(funding_map.get(bn_sym, 0.0))
            cond_funding = f_8h_pct <= -0.02

            score = int(cond_breakout) + int(cond_oi) + int(cond_crowd) + int(cond_funding)
            if score < 2:
                continue

            entry_px = cur_c
            hard_stop_px = round(entry_px * 0.95, 6)  # -5% 硬止損

            row = {
                "rank": idx,
                "symbol": bx_sym,
                "bn_symbol": bn_sym,
                "last_price": round(entry_px, 6),
                "chg_4h_pct": round(chg_4h_pct, 2),
                "vol_mult": round(vol_mult, 2),
                "oi_24h_pct": round(oi_24h_pct, 2),
                "global_ls_ratio": round(global_ls, 3),
                "top_ls_ratio": round(top_ls, 3),
                "funding_8h_pct": round(f_8h_pct, 4),
                "bingx_listed": bx_listed,
                "bingx_spread_pct": round(spread_pct, 3),
                "bingx_ok": bingx_ok,
                "score": score,
                "cond_breakout": cond_breakout,
                "cond_oi": cond_oi,
                "cond_crowd": cond_crowd,
                "cond_funding": cond_funding,
                "suggested_stop_px": hard_stop_px,
            }

            if score == 4 and btc_traffic.get("green_light") and bingx_ok:
                triggered.append(row)
            else:
                watchlist.append(row)

        watchlist.sort(key=lambda x: (-x["score"], -x["oi_24h_pct"]))
        return {
            "ok": True,
            "scanned_at": int(time.time()),
            "triggered": triggered,
            "watchlist": watchlist[:25],
        }

    @staticmethod
    def evaluate_fast_knife_exit(
        pos: Dict[str, Any],
        current_price: float,
        current_atr: float,
        oi_8h_change_pct: float = 0.0,
        oi_4h_change_pct: float = 0.0,
        funding_8h_pct: float = 0.0,
        now_ts: Optional[int] = None,
    ) -> Dict[str, Any]:
        """
        Pod C V2 四層快刀風控出場檢查：
        1. 硬止損：-5% 或 1.5 ATR
        2. 浮盈 +15% 移保本 (+0.7%，不減倉)
        3. 12H 未達 +6% 時間止損（若站穩成本且近 4H OI 增幅 > +3%，豁免延長至 24H 複檢）
        4. 籌碼衰竭逃頂（OI 8H 驟降 >= 15% 或 費率翻正 >= +0.02%）+ 中段 2.0 ATR / 浮盈 > +40% 縮緊 1.2 ATR 追蹤
        """
        t_now = now_ts or int(time.time())
        ep = float(pos["entry_price"])
        peak_p = max(float(pos.get("peak_price", ep)), current_price)
        stop_p = float(pos.get("stop_price") or (ep * 0.95))
        pnl_pct = (current_price - ep) / max(ep, 1e-9) * 100.0
        hours_held = (t_now - int(pos.get("entry_ts", t_now))) / 3600.0

        # 1. 硬止損與追蹤止損更新
        if current_price <= stop_p:
            return {"action": "EXIT", "reason": "觸及 Pod C 硬止損 / 追蹤止損", "new_stop": stop_p, "peak_price": peak_p}

        # 2. 浮盈 +15% 移保本 (+0.7%)
        if pnl_pct >= 15.0:
            be_stop = ep * 1.007
            if be_stop > stop_p:
                stop_p = be_stop

        # 3. 12H 時間止損（近 4H OI > +3% 且站穩成本則豁免至 24H）
        if hours_held >= 12.0 and pnl_pct < 6.0:
            if hours_held < 24.0 and current_price >= ep and oi_4h_change_pct > 3.0:
                pass  # 豁免延長至 24H 複檢
            else:
                return {"action": "EXIT", "reason": f"Pod C {int(hours_held)}H 時間止損 (未達+6%)", "new_stop": stop_p, "peak_price": peak_p}

        # 4. 籌碼衰竭逃頂
        if oi_8h_change_pct <= -15.0:
            return {"action": "EXIT", "reason": f"OI 8H 驟降 {oi_8h_change_pct:.1f}% 籌碼衰竭逃頂", "new_stop": stop_p, "peak_price": peak_p}
        if funding_8h_pct >= 0.02 and pnl_pct > 0:
            return {"action": "EXIT", "reason": f"費率翻正 +{funding_8h_pct:.3f}% 多空反轉逃頂", "new_stop": stop_p, "peak_price": peak_p}

        # 5. 中段 2.0 ATR / 浮盈 > +40% 縮緊 1.2 ATR 追蹤
        if current_atr > 0 and pnl_pct >= 15.0:
            mult = 1.2 if pnl_pct > 40.0 else 2.0
            trail_stop = peak_p - mult * current_atr
            if trail_stop > stop_p:
                stop_p = trail_stop

        return {"action": "HOLD", "reason": "續抱追蹤中", "new_stop": round(stop_p, 6), "peak_price": round(peak_p, 6)}
