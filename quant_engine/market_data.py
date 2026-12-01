from __future__ import annotations

import json, os, threading, time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Optional
import pandas as pd
import requests

BINANCE_BASE_URLS = [
    "https://data-api.binance.vision",
    "https://api.binance.com",
    "https://api1.binance.com",
    "https://api2.binance.com",
]

EXCLUDED_BASE_ASSETS = {
    "USDC", "FDUSD", "TUSD", "USDP", "DAI", "BUSD", "USD1", "USDE",
    "RLUSD", "PYUSD", "EUR", "EURI", "AEUR", "GBP", "AUD", "TRY",
    "BRL", "JPY", "USTC", "PAXG", "XAUT", "XUSD", "BFUSD", "USDX", "VAI",
    "SUSD", "FRAX", "LUSD", "GUSD", "WBTC", "WBETH", "BNSOL", "USDT",
    "USDS", "USDTB", "U", "USD0", "RWUSD", "USYC",
}

TOKENIZED_STOCK_PREFIXES = (
    "NVDA", "SOXL", "SOXS", "TSLA", "AAPL", "MSFT", "AMZN", "GOOG", "META",
    "MSTR", "COIN", "SPYB", "QQQB", "SKHY", "KORU", "SPCX", "PLTR", "AMD",
)
LEVERAGED_SUFFIXES = ("UP", "DOWN", "BULL", "BEAR")
SUPPORTED_INTERVALS = ["1m", "5m", "15m", "30m", "1h", "4h", "1d"]


class BinanceMarketData:
    def __init__(self, cache_dir: str) -> None:
        self.cache_dir = cache_dir
        os.makedirs(self.cache_dir, exist_ok=True)
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "CryptoQuantArena/2.0"})
        self._lock = threading.Lock()
        self._top10_cache: List[Dict[str, Any]] = []
        self._top10_ts: float = 0.0
        self._base_url = BINANCE_BASE_URLS[0]

    def _request_json(self, path: str, params: Optional[Dict[str, Any]] = None, timeout: int = 12) -> Any:
        last_err: Optional[Exception] = None
        for idx in range(len(BINANCE_BASE_URLS)):
            base = BINANCE_BASE_URLS[(BINANCE_BASE_URLS.index(self._base_url) + idx) % len(BINANCE_BASE_URLS)]
            try:
                resp = self._session.get(f"{base}{path}", params=params, timeout=timeout)
                if resp.status_code == 200:
                    self._base_url = base
                    return resp.json()
                last_err = RuntimeError(f"HTTP {resp.status_code}")
            except Exception as exc:
                last_err = exc
        raise RuntimeError(f"無法連線至幣安行情伺服器: {last_err}")

    def get_top10_volume_symbols(self, force_refresh: bool = False, ttl_sec: float = 20.0) -> List[Dict[str, Any]]:
        now = time.time()
        with self._lock:
            if not force_refresh and self._top10_cache and (now - self._top10_ts) < ttl_sec:
                return list(self._top10_cache)

        tickers = self._request_json("/api/v3/ticker/24hr", timeout=15)
        candidates: List[Dict[str, Any]] = []
        for item in tickers:
            symbol = item.get("symbol", "")
            if not symbol.endswith("USDT"):
                continue
            base = symbol[:-4]
            if not base or base in EXCLUDED_BASE_ASSETS or "USD" in base:
                continue
            if any(base.startswith(stk) for stk in TOKENIZED_STOCK_PREFIXES):
                continue
            if len(base) >= 5 and base.endswith("B") and base[:-1] in {"SPY", "QQQ", "IWM", "TLT", "GLD", "NVD", "AMZ"}:
                continue
            if any(base.endswith(suf) and len(base) > len(suf) + 1 for suf in LEVERAGED_SUFFIXES):
                continue
            try:
                last_price, bid_price, ask_price = float(item.get("lastPrice", 0.0)), float(item.get("bidPrice", 0.0)), float(item.get("askPrice", 0.0))
                quote_vol, base_vol, trade_count = float(item.get("quoteVolume", 0.0)), float(item.get("volume", 0.0)), int(item.get("count", 0))
                price_change_pct = float(item.get("priceChangePercent", 0.0))
            except (TypeError, ValueError):
                continue
            if last_price <= 0 or bid_price <= 0 or ask_price <= 0 or trade_count < 3000:
                continue
            candidates.append({
                "symbol": symbol, "base_asset": base, "quote_asset": "USDT", "last_price": last_price,
                "bid_price": bid_price, "ask_price": ask_price, "price_change_pct": round(price_change_pct, 3),
                "high_24h": float(item.get("highPrice", 0.0)), "low_24h": float(item.get("lowPrice", 0.0)),
                "quote_volume_24h": round(quote_vol, 2), "base_volume_24h": round(base_vol, 4), "trade_count_24h": trade_count,
            })

        candidates.sort(key=lambda x: x["quote_volume_24h"], reverse=True)
        verified_top10: List[Dict[str, Any]] = []
        for cand in candidates[:22]:
            if len(verified_top10) >= 10:
                break
            try:
                probe = self._request_json("/api/v3/klines", params={"symbol": cand["symbol"], "interval": "1d", "limit": 35}, timeout=8)
                if isinstance(probe, list) and len(probe) >= 30:
                    verified_top10.append(cand)
            except Exception:
                continue

        top10 = verified_top10 if len(verified_top10) == 10 else candidates[:10]
        for rank, row in enumerate(top10, start=1):
            row["rank"] = rank
        with self._lock:
            self._top10_cache, self._top10_ts = top10, now
        return list(top10)

    def fetch_klines_df(self, symbol: str, interval: str = "1h", limit: int = 1500, use_cache: bool = True, cache_ttl_sec: float = 45.0) -> pd.DataFrame:
        if interval not in SUPPORTED_INTERVALS:
            raise ValueError(f"不支援的週期: {interval}")
        cache_file = os.path.join(self.cache_dir, f"{symbol}_{interval}_{limit}.json")
        if use_cache and os.path.exists(cache_file) and (time.time() - os.path.getmtime(cache_file)) < cache_ttl_sec:
            try:
                with open(cache_file, "r", encoding="utf-8") as f:
                    raw_rows = json.load(f)
                if raw_rows:
                    return self._rows_to_df(raw_rows)
            except Exception:
                pass

        remaining = max(50, min(limit, 3000))
        end_time: Optional[int] = None
        collected: List[List[Any]] = []
        while remaining > 0:
            batch_size = min(1000, remaining)
            params: Dict[str, Any] = {"symbol": symbol, "interval": interval, "limit": batch_size}
            if end_time is not None:
                params["endTime"] = end_time
            batch = self._request_json("/api/v3/klines", params=params, timeout=15)
            if not batch:
                break
            collected = batch + collected
            remaining -= len(batch)
            end_time = int(batch[0][0]) - 1
            if len(batch) < batch_size:
                break

        dedup = {int(r[0]): r for r in collected}
        ordered_rows = [dedup[k] for k in sorted(dedup.keys())][-limit:]
        try:
            with open(cache_file, "w", encoding="utf-8") as f:
                json.dump(ordered_rows, f)
        except Exception:
            pass
        return self._rows_to_df(ordered_rows)

    @staticmethod
    def _rows_to_df(rows: List[List[Any]]) -> pd.DataFrame:
        if not rows:
            return pd.DataFrame(columns=["open_time", "time_sec", "open", "high", "low", "close", "volume", "close_time", "quote_volume", "trades", "taker_buy_base", "taker_buy_quote"])
        df = pd.DataFrame([{
            "open_time": int(r[0]), "time_sec": int(r[0]) // 1000, "open": float(r[1]), "high": float(r[2]),
            "low": float(r[3]), "close": float(r[4]), "volume": float(r[5]), "close_time": int(r[6]),
            "quote_volume": float(r[7]), "trades": int(r[8]), "taker_buy_base": float(r[9]), "taker_buy_quote": float(r[10]),
        } for r in rows])
        df.sort_values("time_sec", inplace=True)
        df.reset_index(drop=True, inplace=True)
        return df

    def fetch_bulk_klines(self, symbols: List[str], interval: str = "1h", limit: int = 1500, use_cache: bool = True, cache_ttl_sec: float = 120.0) -> Dict[str, pd.DataFrame]:
        results: Dict[str, pd.DataFrame] = {}
        with ThreadPoolExecutor(max_workers=5) as pool:
            fmap = {pool.submit(self.fetch_klines_df, sym, interval, limit, use_cache, cache_ttl_sec): sym for sym in symbols}
            for fut in as_completed(fmap):
                results[fmap[fut]] = fut.result()
        return results
