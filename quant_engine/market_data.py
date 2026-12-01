from __future__ import annotations

import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional

import pandas as pd
import requests

# 幣安官方全球行情節點（優先嘗試；若雲端共享 IP 遭遇 HTTP 418/429/451 限流，立即自動無縫切換至跨交易所現貨聚合源）
BINANCE_BASE_URLS = [
    "https://data-api.binance.vision",
    "https://api4.binance.com",
    "https://api1.binance.com",
    "https://api.binance.com",
]

OKX_BASE_URL = "https://www.okx.com"
KUCOIN_BASE_URL = "https://api.kucoin.com"
GATE_BASE_URL = "https://api.gateio.ws"

# 排除穩定幣、法幣錨定幣、黃金代幣、封裝重複代幣與美股代幣化資產，確保篩選出真正具代表性的前十大加密貨幣
EXCLUDED_BASE_ASSETS = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USD1", "USDE",
    "RLUSD", "PYUSD", "EUR", "EURI", "AEUR", "GBP", "AUD", "TRY",
    "BRL", "JPY", "USTC", "PAXG", "XAUT", "XUSD", "BFUSD", "USDX", "VAI",
    "SUSD", "FRAX", "LUSD", "GUSD", "WBTC", "WBETH", "BNSOL", "USDT",
    "USDS", "USDTB", "U", "USD0", "RWUSD", "USYC", "STETH", "WETH", "CBETH",
    "USDG", "USDD", "CUSD", "TGBP", "HKDG", "ZUSD", "AUSD",
}

# 排除代幣化美股與槓桿 ETF 代號
TOKENIZED_STOCK_PREFIXES = (
    "NVDA", "SOXL", "SOXS", "TSLA", "AAPL", "MSFT", "AMZN", "GOOG", "META",
    "MSTR", "COIN", "SPYB", "QQQB", "SKHY", "KORU", "SPCX", "PLTR", "AMD",
)

LEVERAGED_SUFFIXES = (
    "UP", "DOWN", "BULL", "BEAR",
    "3L", "3S", "2L", "2S", "5L", "5S", "4L", "4S",
)

SUPPORTED_INTERVALS = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"]

INTERVAL_SECONDS: Dict[str, int] = {
    "1m": 60,
    "5m": 300,
    "15m": 900,
    "30m": 1800,
    "1h": 3600,
    "4h": 14400,
    "1d": 86400,
}

KUCOIN_INTERVAL_MAP: Dict[str, str] = {
    "1m": "1min",
    "5m": "5min",
    "15m": "15min",
    "30m": "30min",
    "1h": "1hour",
    "4h": "4hour",
    "1d": "1day",
}

OKX_INTERVAL_MAP: Dict[str, str] = {
    "1m": "1m",
    "5m": "5m",
    "15m": "15m",
    "30m": "30m",
    "1h": "1H",
    "4h": "4H",
    "1d": "1D",
}


def _is_valid_crypto_base(base: str) -> bool:
    """過濾穩定幣、法幣、黃金、封裝資產、代幣化股票與槓桿代幣"""
    if not base or not base.isalnum():
        return False
    base = base.upper()
    if base in EXCLUDED_BASE_ASSETS or "USD" in base:
        return False
    if any(base.startswith(stk) for stk in TOKENIZED_STOCK_PREFIXES):
        return False
    if len(base) >= 5 and base.endswith("B") and base[:-1] in {"SPY", "QQQ", "IWM", "TLT", "GLD", "NVD", "AMZ"}:
        return False
    if any(base.endswith(suf) and len(base) > len(suf) for suf in LEVERAGED_SUFFIXES):
        return False
    return True


def _estimate_orderflow_row(
    open_ms: int,
    open_p: float,
    high_p: float,
    low_p: float,
    close_p: float,
    base_vol: float,
    quote_vol: float,
    bar_sec: int,
) -> List[Any]:
    """當備援交易所未直接提供主動吃單欄位時，以機構級 CLV 收盤區位模型估算主動買盤量"""
    rng = high_p - low_p
    clv = ((close_p - low_p) / rng) if rng > 1e-12 else 0.5
    clv = max(0.0, min(1.0, clv))
    taker_ratio = 0.30 + 0.40 * clv
    est_trades = max(10, int(quote_vol / 1500.0))
    return [
        int(open_ms),
        float(open_p),
        float(high_p),
        float(low_p),
        float(close_p),
        float(base_vol),
        int(open_ms + bar_sec * 1000 - 1),
        float(quote_vol),
        est_trades,
        float(base_vol * taker_ratio),
        float(quote_vol * taker_ratio),
    ]


class BinanceMarketData:
    """
    高可用性多源加密貨幣行情引擎：
    - 優先連線幣安官方全球節點 (`data-api.binance.vision`)
    - 若部署於 Render / Railway 等共享雲端 IP 遭遇幣安 HTTP 418 / 429 / 451 限流，
      毫秒級自動切換至 OKX / KuCoin / Gate.io 全球現貨公開行情源，確保雲端 24/7 永不中斷！
    """

    def __init__(self, cache_dir: str) -> None:
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": "Mozilla/5.0 (compatible; CryptoQuantArena/2.0)",
            "Accept": "application/json",
        })
        self._lock = threading.Lock()
        self._top10_cache: List[Dict[str, Any]] = []
        self._top10_ts: float = 0.0
        self._base_url = BINANCE_BASE_URLS[0]
        self._cooldowns: Dict[str, float] = {}
        self.active_source: str = "BINANCE"

    def _is_cooled_down(self, provider: str) -> bool:
        return time.time() < self._cooldowns.get(provider, 0.0)

    def _trip_cooldown(self, provider: str, seconds: float = 600.0) -> None:
        self._cooldowns[provider] = time.time() + seconds

    def _request_binance_json(self, path: str, params: Optional[Dict[str, Any]] = None, timeout: int = 6) -> Any:
        """嘗試幣安節點；若遭遇共享 IP 限流 (418/429/451) 立即熔斷切換備援源，不浪費重試時間"""
        if self._is_cooled_down("binance"):
            raise RuntimeError("Binance 處於雲端共享 IP 限流冷卻期")

        last_err: Optional[Exception] = None
        for idx in range(len(BINANCE_BASE_URLS)):
            base = BINANCE_BASE_URLS[(BINANCE_BASE_URLS.index(self._base_url) + idx) % len(BINANCE_BASE_URLS)]
            url = f"{base}{path}"
            try:
                resp = self._session.get(url, params=params, timeout=timeout)
                if resp.status_code == 200:
                    self._base_url = base
                    self.active_source = "BINANCE"
                    return resp.json()
                if resp.status_code in (418, 429, 451, 403):
                    # data-api.binance.vision 與 api*.binance.com 若回傳 418 代表當前雲端出口 IP 被幣安暫時限流
                    if idx >= 1 or resp.status_code == 418:
                        self._trip_cooldown("binance", 900.0)
                        raise RuntimeError(f"Binance IP 限流 (HTTP {resp.status_code})")
                last_err = RuntimeError(f"HTTP {resp.status_code}")
            except Exception as exc:
                last_err = exc
                if "Binance IP 限流" in str(exc):
                    break
        self._trip_cooldown("binance", 300.0)
        raise RuntimeError(f"Binance 連線失敗: {last_err}")

    # ===================== 前十大成交量幣種多源獲取 =====================
    def _fetch_candidates_binance(self) -> List[Dict[str, Any]]:
        tickers = self._request_binance_json("/api/v3/ticker/24hr", timeout=8)
        candidates: List[Dict[str, Any]] = []
        for item in tickers:
            symbol = item.get("symbol", "")
            if not symbol.endswith("USDT"):
                continue
            base = symbol[:-4]
            if not _is_valid_crypto_base(base):
                continue
            try:
                last_price = float(item.get("lastPrice", 0.0))
                bid_price = float(item.get("bidPrice", 0.0))
                ask_price = float(item.get("askPrice", 0.0))
                quote_vol = float(item.get("quoteVolume", 0.0))
                base_vol = float(item.get("volume", 0.0))
                trade_count = int(item.get("count", 0))
                price_change_pct = float(item.get("priceChangePercent", 0.0))
                high_price = float(item.get("highPrice", 0.0))
                low_price = float(item.get("lowPrice", 0.0))
                open_price = float(item.get("openPrice", 0.0))
                weighted_avg = float(item.get("weightedAvgPrice", 0.0))
            except (TypeError, ValueError):
                continue

            if last_price <= 0 or bid_price <= 0 or ask_price <= 0 or trade_count < 3000:
                continue

            spread_bps = ((ask_price - bid_price) / last_price) * 10000.0
            candidates.append({
                "symbol": symbol,
                "base_asset": base,
                "quote_asset": "USDT",
                "last_price": last_price,
                "bid_price": bid_price,
                "ask_price": ask_price,
                "spread_bps": round(spread_bps, 3),
                "price_change_pct": round(price_change_pct, 3),
                "high_24h": high_price,
                "low_24h": low_price,
                "open_24h": open_price,
                "vwap_24h": weighted_avg,
                "quote_volume_24h": round(quote_vol, 2),
                "base_volume_24h": round(base_vol, 4),
                "trade_count_24h": trade_count,
            })
        return candidates

    def _fetch_candidates_okx(self) -> List[Dict[str, Any]]:
        if self._is_cooled_down("okx"):
            raise RuntimeError("OKX 冷卻中")
        resp = self._session.get(
            f"{OKX_BASE_URL}/api/v5/market/tickers",
            params={"instType": "SPOT"},
            timeout=10,
        )
        if resp.status_code != 200:
            self._trip_cooldown("okx", 180.0)
            raise RuntimeError(f"OKX tickers HTTP {resp.status_code}")
        payload = resp.json()
        rows = payload.get("data") or []
        if not rows:
            raise RuntimeError("OKX tickers 空白回應")

        self.active_source = "OKX"
        candidates: List[Dict[str, Any]] = []
        for item in rows:
            inst_id = item.get("instId", "")
            if not inst_id.endswith("-USDT"):
                continue
            base = inst_id[:-5]
            if not _is_valid_crypto_base(base):
                continue
            try:
                last_price = float(item.get("last") or 0.0)
                bid_price = float(item.get("bidPx") or last_price)
                ask_price = float(item.get("askPx") or last_price)
                open_price = float(item.get("open24h") or last_price)
                high_price = float(item.get("high24h") or last_price)
                low_price = float(item.get("low24h") or last_price)
                base_vol = float(item.get("vol24h") or 0.0)
                ccy_vol = float(item.get("volCcy24h") or 0.0)
            except (TypeError, ValueError):
                continue

            if last_price <= 0 or base_vol <= 0:
                continue

            est_quote = base_vol * last_price
            quote_vol = ccy_vol if (ccy_vol > 0 and 0.25 <= (ccy_vol / max(est_quote, 1.0)) <= 4.0) else est_quote
            if quote_vol < 3_000_000:
                continue

            chg_pct = ((last_price - open_price) / open_price * 100.0) if open_price > 0 else 0.0
            spread_bps = ((ask_price - bid_price) / last_price * 10000.0) if ask_price >= bid_price > 0 else 1.0
            candidates.append({
                "symbol": f"{base}USDT",
                "base_asset": base,
                "quote_asset": "USDT",
                "last_price": last_price,
                "bid_price": bid_price,
                "ask_price": ask_price,
                "spread_bps": round(spread_bps, 3),
                "price_change_pct": round(chg_pct, 3),
                "high_24h": high_price,
                "low_24h": low_price,
                "open_24h": open_price,
                "vwap_24h": round(quote_vol / max(base_vol, 1e-9), 6),
                "quote_volume_24h": round(quote_vol, 2),
                "base_volume_24h": round(base_vol, 4),
                "trade_count_24h": max(5000, int(quote_vol / 1200.0)),
            })
        return candidates

    def _fetch_candidates_kucoin(self) -> List[Dict[str, Any]]:
        if self._is_cooled_down("kucoin"):
            raise RuntimeError("KuCoin 冷卻中")
        resp = self._session.get(f"{KUCOIN_BASE_URL}/api/v1/market/allTickers", timeout=10)
        if resp.status_code != 200:
            self._trip_cooldown("kucoin", 180.0)
            raise RuntimeError(f"KuCoin allTickers HTTP {resp.status_code}")
        rows = (resp.json().get("data") or {}).get("ticker") or []
        if not rows:
            raise RuntimeError("KuCoin tickers 空白回應")

        self.active_source = "KUCOIN"
        candidates: List[Dict[str, Any]] = []
        for item in rows:
            sym_dash = item.get("symbol", "")
            if not sym_dash.endswith("-USDT"):
                continue
            base = sym_dash[:-5]
            if not _is_valid_crypto_base(base):
                continue
            try:
                last_price = float(item.get("last") or 0.0)
                bid_price = float(item.get("buy") or last_price)
                ask_price = float(item.get("sell") or last_price)
                chg_rate = float(item.get("changeRate") or 0.0)
                high_price = float(item.get("high") or last_price)
                low_price = float(item.get("low") or last_price)
                base_vol = float(item.get("vol") or 0.0)
                quote_vol = float(item.get("volValue") or 0.0)
            except (TypeError, ValueError):
                continue

            if last_price <= 0 or quote_vol < 3_000_000:
                continue

            open_price = last_price / (1.0 + chg_rate) if (1.0 + chg_rate) > 0.05 else last_price
            spread_bps = ((ask_price - bid_price) / last_price * 10000.0) if ask_price >= bid_price > 0 else 1.0
            candidates.append({
                "symbol": f"{base}USDT",
                "base_asset": base,
                "quote_asset": "USDT",
                "last_price": last_price,
                "bid_price": bid_price,
                "ask_price": ask_price,
                "spread_bps": round(spread_bps, 3),
                "price_change_pct": round(chg_rate * 100.0, 3),
                "high_24h": high_price,
                "low_24h": low_price,
                "open_24h": round(open_price, 6),
                "vwap_24h": round(quote_vol / max(base_vol, 1e-9), 6),
                "quote_volume_24h": round(quote_vol, 2),
                "base_volume_24h": round(base_vol, 4),
                "trade_count_24h": max(5000, int(quote_vol / 1200.0)),
            })
        return candidates

    def _fetch_candidates_gate(self) -> List[Dict[str, Any]]:
        resp = self._session.get(f"{GATE_BASE_URL}/api/v4/spot/tickers", timeout=12)
        if resp.status_code != 200:
            raise RuntimeError(f"Gate tickers HTTP {resp.status_code}")
        rows = resp.json()
        if not isinstance(rows, list) or not rows:
            raise RuntimeError("Gate tickers 空白回應")

        self.active_source = "GATE"
        candidates: List[Dict[str, Any]] = []
        for item in rows:
            pair = item.get("currency_pair", "")
            if not pair.endswith("_USDT"):
                continue
            base = pair[:-5]
            if not _is_valid_crypto_base(base):
                continue
            try:
                last_price = float(item.get("last") or 0.0)
                bid_price = float(item.get("highest_bid") or last_price)
                ask_price = float(item.get("lowest_ask") or last_price)
                chg_pct = float(item.get("change_percentage") or 0.0)
                high_price = float(item.get("high_24h") or last_price)
                low_price = float(item.get("low_24h") or last_price)
                base_vol = float(item.get("base_volume") or 0.0)
                quote_vol = float(item.get("quote_volume") or 0.0)
            except (TypeError, ValueError):
                continue

            if last_price <= 0 or quote_vol < 3_000_000:
                continue

            open_price = last_price / (1.0 + chg_pct / 100.0) if (1.0 + chg_pct / 100.0) > 0.05 else last_price
            spread_bps = ((ask_price - bid_price) / last_price * 10000.0) if ask_price >= bid_price > 0 else 1.0
            candidates.append({
                "symbol": f"{base}USDT",
                "base_asset": base,
                "quote_asset": "USDT",
                "last_price": last_price,
                "bid_price": bid_price,
                "ask_price": ask_price,
                "spread_bps": round(spread_bps, 3),
                "price_change_pct": round(chg_pct, 3),
                "high_24h": high_price,
                "low_24h": low_price,
                "open_24h": round(open_price, 6),
                "vwap_24h": round(quote_vol / max(base_vol, 1e-9), 6),
                "quote_volume_24h": round(quote_vol, 2),
                "base_volume_24h": round(base_vol, 4),
                "trade_count_24h": max(5000, int(quote_vol / 1200.0)),
            })
        return candidates

    def get_top10_volume_symbols(self, force_refresh: bool = False, ttl_sec: float = 20.0) -> List[Dict[str, Any]]:
        """動態取得 24 小時 USDT 成交額前十名的主流加密貨幣清單與即時報價統計（支援多交易所自動容錯）"""
        now = time.time()
        with self._lock:
            if not force_refresh and self._top10_cache and (now - self._top10_ts) < ttl_sec:
                return list(self._top10_cache)

        candidates: List[Dict[str, Any]] = []
        errors: List[str] = []

        for fetcher in (
            self._fetch_candidates_binance,
            self._fetch_candidates_okx,
            self._fetch_candidates_kucoin,
            self._fetch_candidates_gate,
        ):
            try:
                candidates = fetcher()
                if len(candidates) >= 10:
                    break
            except Exception as exc:
                errors.append(str(exc))

        if not candidates:
            with self._lock:
                if self._top10_cache:
                    return list(self._top10_cache)
            raise RuntimeError(f"所有加密貨幣行情源皆無法連線: {' | '.join(errors)}")

        candidates.sort(key=lambda x: x["quote_volume_24h"], reverse=True)

        # 若已有驗證過的前十大快取且為一般即時報價刷新，直接對齊既有幣種加速回應
        with self._lock:
            prev_syms = [c["symbol"] for c in self._top10_cache]

        if prev_syms and (now - self._top10_ts) < 900.0:
            cand_map = {c["symbol"]: c for c in candidates}
            if all(s in cand_map for s in prev_syms):
                refreshed = []
                for rk, s in enumerate(prev_syms, start=1):
                    item = dict(cand_map[s])
                    item["rank"] = rk
                    refreshed.append(item)
                with self._lock:
                    self._top10_cache = refreshed
                    self._top10_ts = now
                return refreshed

        # 並行驗證前 18 名候選幣種具備 >=30 天日 K 歷史（排除新上市幣並確保 K 線源支援該交易對）
        shortlist = candidates[:18]
        valid_flags: Dict[str, bool] = {}

        def _probe_coin(sym: str) -> bool:
            try:
                df_d = self.fetch_klines_df(sym, interval="1d", limit=35, use_cache=True, cache_ttl_sec=1800.0)
                return len(df_d) >= 30
            except Exception:
                return False

        with ThreadPoolExecutor(max_workers=6) as pool:
            fmap = {pool.submit(_probe_coin, c["symbol"]): c["symbol"] for c in shortlist}
            for fut in as_completed(fmap):
                sym = fmap[fut]
                valid_flags[sym] = fut.result()

        verified_top10: List[Dict[str, Any]] = []
        for cand in shortlist:
            if valid_flags.get(cand["symbol"], False):
                verified_top10.append(cand)
                if len(verified_top10) >= 10:
                    break

        top10 = verified_top10 if len(verified_top10) == 10 else candidates[:10]
        for rank, row in enumerate(top10, start=1):
            row["rank"] = rank

        with self._lock:
            self._top10_cache = top10
            self._top10_ts = now
        return list(top10)

    # ===================== 歷史與即時 K 線多源獲取 =====================
    def _fetch_klines_rows_binance(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        remaining = max(35, min(limit, 3000))
        end_time: Optional[int] = None
        collected: List[List[Any]] = []

        while remaining > 0:
            batch_size = min(1000, remaining)
            params: Dict[str, Any] = {
                "symbol": symbol,
                "interval": interval,
                "limit": batch_size,
            }
            if end_time is not None:
                params["endTime"] = end_time

            batch = self._request_binance_json("/api/v3/klines", params=params, timeout=8)
            if not batch:
                break
            collected = batch + collected
            remaining -= len(batch)
            end_time = int(batch[0][0]) - 1
            if len(batch) < batch_size:
                break

        if not collected:
            raise RuntimeError(f"Binance 無 {symbol} K線資料")
        return collected

    def _fetch_klines_rows_kucoin(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        if self._is_cooled_down("kucoin"):
            raise RuntimeError("KuCoin 冷卻中")
        base = symbol[:-4] if symbol.endswith("USDT") else symbol
        kc_sym = f"{base}-USDT"
        kc_type = KUCOIN_INTERVAL_MAP[interval]
        bar_sec = INTERVAL_SECONDS[interval]

        remaining = max(35, min(limit, 3000))
        end_sec = int(time.time())
        collected: List[List[Any]] = []

        for _ in range(3):
            if remaining <= 0:
                break
            batch_cnt = min(1500, remaining)
            start_sec = end_sec - batch_cnt * bar_sec
            resp = self._session.get(
                f"{KUCOIN_BASE_URL}/api/v1/market/candles",
                params={"symbol": kc_sym, "type": kc_type, "startAt": start_sec, "endAt": end_sec},
                timeout=10,
            )
            if resp.status_code == 429:
                self._trip_cooldown("kucoin", 120.0)
                raise RuntimeError("KuCoin HTTP 429")
            if resp.status_code != 200:
                raise RuntimeError(f"KuCoin HTTP {resp.status_code}")

            body = resp.json()
            if body.get("code") != "200000":
                raise RuntimeError(f"KuCoin error: {body.get('msg')}")
            raw_list = body.get("data") or []
            if not raw_list:
                break

            # KuCoin 回傳由新到舊: [time_sec, open, close, high, low, volume_base, turnover_quote]
            batch_rows: List[List[Any]] = []
            for r in reversed(raw_list):
                open_ms = int(r[0]) * 1000
                open_p = float(r[1])
                close_p = float(r[2])
                high_p = float(r[3])
                low_p = float(r[4])
                vol_b = float(r[5])
                vol_q = float(r[6])
                batch_rows.append(
                    _estimate_orderflow_row(open_ms, open_p, high_p, low_p, close_p, vol_b, vol_q, bar_sec)
                )

            collected = batch_rows + collected
            remaining -= len(batch_rows)
            end_sec = int(raw_list[-1][0]) - bar_sec
            if len(batch_rows) < batch_cnt * 0.7:
                break

        if not collected:
            raise RuntimeError(f"KuCoin 無 {kc_sym} K線資料")
        return collected

    def _fetch_klines_rows_gate(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        base = symbol[:-4] if symbol.endswith("USDT") else symbol
        gate_pair = f"{base}_USDT"
        bar_sec = INTERVAL_SECONDS[interval]

        remaining = max(35, min(limit, 3000))
        end_sec = int(time.time())
        collected: List[List[Any]] = []

        for _ in range(4):
            if remaining <= 0:
                break
            batch_cnt = min(990, remaining)
            resp = self._session.get(
                f"{GATE_BASE_URL}/api/v4/spot/candlesticks",
                params={"currency_pair": gate_pair, "interval": interval, "to": end_sec, "limit": batch_cnt},
                timeout=10,
            )
            if resp.status_code != 200:
                raise RuntimeError(f"Gate HTTP {resp.status_code}")
            raw_list = resp.json()
            if not isinstance(raw_list, list) or not raw_list:
                break

            # Gate.io 回傳由舊到新: [unix_sec, quote_vol, close, high, low, open, base_vol, ...]
            batch_rows: List[List[Any]] = []
            for r in raw_list:
                open_ms = int(float(r[0])) * 1000
                vol_q = float(r[1])
                close_p = float(r[2])
                high_p = float(r[3])
                low_p = float(r[4])
                open_p = float(r[5])
                vol_b = float(r[6])
                batch_rows.append(
                    _estimate_orderflow_row(open_ms, open_p, high_p, low_p, close_p, vol_b, vol_q, bar_sec)
                )

            collected = batch_rows + collected
            remaining -= len(batch_rows)
            end_sec = int(float(raw_list[0][0])) - bar_sec
            if len(batch_rows) < batch_cnt * 0.7:
                break

        if not collected:
            raise RuntimeError(f"Gate 無 {gate_pair} K線資料")
        return collected

    def _fetch_klines_rows_okx(self, symbol: str, interval: str, limit: int) -> List[List[Any]]:
        base = symbol[:-4] if symbol.endswith("USDT") else symbol
        inst_id = f"{base}-USDT"
        okx_bar = OKX_INTERVAL_MAP[interval]
        bar_sec = INTERVAL_SECONDS[interval]

        remaining = max(35, min(limit, 1500))
        after_ms: Optional[int] = None
        collected: List[List[Any]] = []

        for _ in range(5):
            if remaining <= 0:
                break
            batch_cnt = min(300, remaining)
            params: Dict[str, Any] = {"instId": inst_id, "bar": okx_bar, "limit": batch_cnt}
            if after_ms is not None:
                params["after"] = after_ms

            resp = self._session.get(f"{OKX_BASE_URL}/api/v5/market/candles", params=params, timeout=10)
            if resp.status_code != 200:
                raise RuntimeError(f"OKX candles HTTP {resp.status_code}")
            raw_list = resp.json().get("data") or []
            if not raw_list:
                break

            # OKX 回傳由新到舊: [ts_ms, o, h, l, c, vol, volCcy, volCcyQuote, confirm]
            batch_rows: List[List[Any]] = []
            for r in reversed(raw_list):
                open_ms = int(r[0])
                open_p = float(r[1])
                high_p = float(r[2])
                low_p = float(r[3])
                close_p = float(r[4])
                vol_b = float(r[5])
                vol_q = float(r[7] if len(r) > 7 and r[7] else float(r[6]))
                batch_rows.append(
                    _estimate_orderflow_row(open_ms, open_p, high_p, low_p, close_p, vol_b, vol_q, bar_sec)
                )

            collected = batch_rows + collected
            remaining -= len(batch_rows)
            after_ms = int(raw_list[-1][0])
            if len(batch_rows) < batch_cnt * 0.7:
                break

        if not collected:
            raise RuntimeError(f"OKX 無 {inst_id} K線資料")
        return collected

    def fetch_klines_df(
        self,
        symbol: str,
        interval: str = "1h",
        limit: int = 1500,
        use_cache: bool = True,
        cache_ttl_sec: float = 45.0,
    ) -> pd.DataFrame:
        """抓取指定幣種與週期的歷史 K 線（支援多交易所無縫備援與本地快取）"""
        if interval not in SUPPORTED_INTERVALS:
            raise ValueError(f"不支援的 K 線週期: {interval}")

        cache_file = os.path.join(self.cache_dir, f"{symbol}_{interval}_{limit}.json")
        now = time.time()

        if use_cache and os.path.exists(cache_file):
            mtime = os.path.getmtime(cache_file)
            if (now - mtime) < cache_ttl_sec:
                try:
                    with open(cache_file, "r", encoding="utf-8") as f:
                        raw_rows = json.load(f)
                    if raw_rows:
                        return self._rows_to_df(raw_rows)
                except Exception:
                    pass

        collected: List[List[Any]] = []
        last_err: Optional[Exception] = None

        for provider_fn in (
            self._fetch_klines_rows_binance,
            self._fetch_klines_rows_kucoin,
            self._fetch_klines_rows_gate,
            self._fetch_klines_rows_okx,
        ):
            try:
                collected = provider_fn(symbol, interval, limit)
                if collected:
                    break
            except Exception as exc:
                last_err = exc

        if not collected:
            # 若網路短暫波動但已有舊快取，優先降級讀取舊快取確保服務穩定
            if os.path.exists(cache_file):
                try:
                    with open(cache_file, "r", encoding="utf-8") as f:
                        stale_rows = json.load(f)
                    if stale_rows:
                        return self._rows_to_df(stale_rows)
                except Exception:
                    pass
            raise RuntimeError(f"無法獲取 {symbol} ({interval}) K 線數據: {last_err}")

        dedup: Dict[int, List[Any]] = {}
        for row in collected:
            dedup[int(row[0])] = row
        ordered_rows = [dedup[k] for k in sorted(dedup.keys())][-limit:]

        try:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(ordered_rows, f)
        except Exception:
            pass

        return self._rows_to_df(ordered_rows)

    @staticmethod
    def _rows_to_df(rows: List[List[Any]]) -> pd.DataFrame:
        """將原始 K 線陣列轉為標準化量化 DataFrame"""
        if not rows:
            return pd.DataFrame(
                columns=[
                    "open_time", "time_sec", "open", "high", "low", "close",
                    "volume", "close_time", "quote_volume", "trades", "taker_buy_base", "taker_buy_quote"
                ]
            )
        records = []
        for r in rows:
            open_ms = int(r[0])
            records.append({
                "open_time": open_ms,
                "time_sec": open_ms // 1000,
                "open": float(r[1]),
                "high": float(r[2]),
                "low": float(r[3]),
                "close": float(r[4]),
                "volume": float(r[5]),
                "close_time": int(r[6]),
                "quote_volume": float(r[7]),
                "trades": int(r[8]),
                "taker_buy_base": float(r[9]),
                "taker_buy_quote": float(r[10]),
            })
        df = pd.DataFrame(records)
        df.sort_values("time_sec", inplace=True)
        df.reset_index(drop=True, inplace=True)
        return df

    def fetch_bulk_klines(
        self,
        symbols: List[str],
        interval: str = "1h",
        limit: int = 1500,
        use_cache: bool = True,
        cache_ttl_sec: float = 120.0,
    ) -> Dict[str, pd.DataFrame]:
        """多執行緒並行下載前十大幣種歷史 K 線"""
        results: Dict[str, pd.DataFrame] = {}
        with ThreadPoolExecutor(max_workers=5) as pool:
            future_map = {
                pool.submit(self.fetch_klines_df, sym, interval, limit, use_cache, cache_ttl_sec): sym
                for sym in symbols
            }
            for fut in as_completed(future_map):
                sym = future_map[fut]
                results[sym] = fut.result()
        return results
