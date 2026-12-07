from __future__ import annotations

import hashlib
import hmac
import math
import time
import urllib.parse
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd
import requests

# 剔除穩定幣、包裝幣、法幣、黃金/大宗商品/美股/指數等 TradFi 合約，確保純加密貨幣池
EXCLUDED_BASES = {
    "USDC", "USDT", "FDUSD", "TUSD", "DAI", "USDE", "USDD", "PYUSD", "RLUSD",
    "USD1", "BUSD", "FRAX", "LUSD", "USDP", "WBTC", "WBETH", "STETH", "WETH",
    "CBETH", "BNSOL", "PAXG", "XAUT", "EUR", "GBP", "JPY", "AUD", "CAD", "CHF",
    "GOLD", "SILVER", "XAU", "XAG", "WTI", "BRENT", "NATGAS",
}

TRADFI_PREFIXES = (
    "NVDA", "TSLA", "AAPL", "MSFT", "AMZN", "GOOG", "META", "COIN", "MSTR",
    "AMD", "PLTR", "NFLX", "SPY", "QQQ", "NAS", "SPX", "DJI", "NDX", "SOXL",
)

LEVERAGED_SUFFIXES = ("3L", "3S", "2L", "2S", "5L", "5S", "UP", "DOWN", "BULL", "BEAR")

BINGX_INTERVAL_MS: Dict[str, int] = {
    "1m": 60_000,
    "3m": 180_000,
    "5m": 300_000,
    "15m": 900_000,
    "30m": 1_800_000,
    "1h": 3_600_000,
    "2h": 7_200_000,
    "4h": 14_400_000,
    "6h": 21_600_000,
    "8h": 28_800_000,
    "12h": 43_200_000,
    "1d": 86_400_000,
    "3d": 259_200_000,
    "1w": 604_800_000,
}


def normalize_bingx_symbol(symbol: str) -> str:
    """統一將 BTCUSDT 或 BTC/USDT 轉為 BingX Swap V2 / Spot 標準格式 `BTC-USDT`"""
    s = symbol.upper().strip().replace("/", "-").replace("_", "-")
    if "-" in s:
        return s
    if s.endswith("USDT") and len(s) > 4:
        return f"{s[:-4]}-USDT"
    return s


def to_compact_symbol(symbol: str) -> str:
    """轉為無連字號 `BTCUSDT` 供前端圖表相容使用"""
    return symbol.upper().replace("-", "").replace("/", "")


def is_pure_crypto_symbol(bingx_symbol: str) -> bool:
    if not bingx_symbol.endswith("-USDT"):
        return False
    base = bingx_symbol[:-5].upper()
    if not base or not base.isalnum():
        return False
    if base in EXCLUDED_BASES or "USD" in base:
        return False
    if any(base.startswith(p) for p in TRADFI_PREFIXES):
        return False
    if any(base.endswith(suf) and len(base) > len(suf) for suf in LEVERAGED_SUFFIXES):
        return False
    return True


def map_swap_order_side_params(
    delta_qty: float,
    is_reduce_only: bool,
    hedge_mode: bool,
    target_leg_side: Optional[str] = None,
) -> Dict[str, Any]:
    """
    BingX 永續合約 (Swap V2) 單向持倉 vs 雙向持倉 (Hedge Mode) 參數防呆映射器：
    - 單向持倉 (`hedge_mode=False`)：`positionSide="BOTH"`，平倉/止損附帶 `reduceOnly="true"`
    - 雙向持倉 (`hedge_mode=True`)：因帳號尚有未平倉部位無法切換為單向時，明確映射 `LONG` / `SHORT`：
      * 開多: side=BUY, positionSide=LONG
      * 平多: side=SELL, positionSide=LONG (雙向持倉下 BingX 不接受額外 reduceOnly=true 以免報錯)
      * 開空: side=SELL, positionSide=SHORT
      * 平空: side=BUY, positionSide=SHORT
    """
    if abs(delta_qty) <= 0:
        raise ValueError("delta_qty 不可為 0")

    raw_side = "BUY" if delta_qty > 0 else "SELL"

    if not hedge_mode:
        params: Dict[str, Any] = {
            "side": raw_side,
            "positionSide": "BOTH",
        }
        if is_reduce_only:
            params["reduceOnly"] = "true"
        return params

    # Hedge Mode (雙向持倉映射)
    if target_leg_side in ("LONG", "SHORT"):
        pos_side = target_leg_side
    elif is_reduce_only:
        # 若為減倉且 delta_qty < 0 (賣出)，代表平多單 (LONG)；反之買回代表平空單 (SHORT)
        pos_side = "LONG" if delta_qty < 0 else "SHORT"
    else:
        pos_side = "LONG" if delta_qty > 0 else "SHORT"

    return {
        "side": raw_side,
        "positionSide": pos_side,
    }


class BingXAccountClient:
    """
    BingX 單一獨立帳號底層 API 客戶端（支援 Swap V2 永續合約 + Spot V1 現貨 + 同帳號內部劃轉）：
    - 嚴禁呼叫 Standard Futures (`/openApi/contract/`) 與任何提現 (`withdraw`) 端點
    - 內建速率限制指數退避重試 (Exponential Backoff)
    """

    def __init__(
        self,
        account_label: str,
        api_key: str = "",
        api_secret: str = "",
        run_mode: str = "DRY_RUN",
        live_base_url: str = "https://open-api.bingx.com",
        vst_base_url: str = "https://open-api-vst.bingx.com",
        allow_intra_transfer: bool = False,
        max_retries: int = 4,
        base_backoff_sec: float = 1.0,
    ) -> None:
        self.account_label = account_label
        self.api_key = api_key
        self.api_secret = api_secret
        self.run_mode = run_mode.upper()
        self.live_base_url = live_base_url.rstrip("/")
        self.vst_base_url = vst_base_url.rstrip("/")
        self.allow_intra_transfer = allow_intra_transfer
        self.max_retries = max_retries
        self.base_backoff_sec = base_backoff_sec

        self._session = requests.Session()
        self._session.headers.update({
            "User-Agent": "BingX-DualPod-Quant/2.0",
            "Accept": "application/json",
        })
        if self.api_key:
            self._session.headers["X-BX-APIKEY"] = self.api_key

        self.hedge_mode: bool = False
        self.swap_contracts_meta: Dict[str, Dict[str, Any]] = {}
        self.spot_symbols_meta: Dict[str, Dict[str, Any]] = {}
        self._meta_synced_at: float = 0.0

    @property
    def trade_base_url(self) -> str:
        return self.vst_base_url if self.run_mode == "VST_DEMO" else self.live_base_url

    @staticmethod
    def _assert_endpoint_allowed(path: str) -> None:
        low = path.lower()
        if "/contract/" in low or "standard" in low:
            raise PermissionError(f"安全阻擋：嚴禁呼叫 BingX Standard Futures 標準合約介面 ({path})")
        if "withdraw" in low:
            raise PermissionError(f"安全紅線阻擋：嚴禁呼叫任何提現 API ({path})")

    def _sign_query(self, params: Dict[str, Any]) -> str:
        clean = {k: v for k, v in params.items() if v is not None}
        clean["timestamp"] = int(time.time() * 1000)
        clean.setdefault("recvWindow", 10000)
        sorted_items = sorted(clean.items(), key=lambda x: x[0])
        query_str = urllib.parse.urlencode(sorted_items)
        signature = hmac.new(
            self.api_secret.encode("utf-8"),
            query_str.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"{query_str}&signature={signature}"

    def _request(
        self,
        method: str,
        path: str,
        params: Optional[Dict[str, Any]] = None,
        signed: bool = False,
        use_public_live: bool = False,
        timeout: int = 10,
    ) -> Dict[str, Any]:
        self._assert_endpoint_allowed(path)
        base = self.live_base_url if use_public_live else self.trade_base_url
        params = dict(params or {})

        last_err: Optional[Exception] = None
        for attempt in range(self.max_retries + 1):
            try:
                if signed:
                    if not self.api_key or not self.api_secret:
                        raise RuntimeError(f"[{self.account_label}] 尚未設定 API Key/Secret")
                    qs = self._sign_query(params)
                    url = f"{base}{path}?{qs}"
                    resp = self._session.request(method.upper(), url, timeout=timeout)
                else:
                    url = f"{base}{path}"
                    resp = self._session.request(method.upper(), url, params=params, timeout=timeout)

                if resp.status_code == 429:
                    sleep_s = self.base_backoff_sec * (2 ** attempt)
                    time.sleep(sleep_s)
                    continue

                if resp.status_code != 200:
                    raise RuntimeError(f"BingX HTTP {resp.status_code}: {resp.text[:200]}")

                body = resp.json()
                code = int(body.get("code", 0))
                # BingX 速率限制錯誤碼自動指數退避
                if code in (100410, 109400, 80014):
                    sleep_s = self.base_backoff_sec * (2 ** attempt)
                    time.sleep(sleep_s)
                    continue
                return body
            except Exception as exc:
                last_err = exc
                if attempt < self.max_retries:
                    time.sleep(self.base_backoff_sec * (2 ** attempt) * 0.5)
        raise RuntimeError(f"[{self.account_label}] BingX API 請求失敗 ({path}): {last_err}")

    # ===================== 1. 持倉模式檢查與強制單向持倉防呆 =====================
    def ensure_one_way_position_mode(self) -> Dict[str, Any]:
        """
        啟動時檢查 BingX 永續合約持倉模式：
        - 優先強制切換為單向持倉 (`dualSidePosition=false` -> `BOTH`)
        - 若因帳號存在未平倉部位無法切換，保留 `self.hedge_mode = True` 並啟用 `LONG`/`SHORT` 參數映射防呆
        """
        if self.run_mode == "DRY_RUN" or not self.api_key:
            self.hedge_mode = False
            return {"mode": "ONE_WAY", "hedge_mode": False, "note": "DRY_RUN 預設單向持倉 (BOTH)"}

        q = self._request("GET", "/openApi/swap/v1/positionSide/dual", signed=True)
        data = q.get("data") or {}
        is_dual = str(data.get("dualSidePosition", "false")).lower() == "true"

        if not is_dual:
            self.hedge_mode = False
            return {"mode": "ONE_WAY", "hedge_mode": False, "note": "帳號已處於單向持倉模式 (BOTH)"}

        # 嘗試強制設為單向持倉
        sw = self._request(
            "POST",
            "/openApi/swap/v1/positionSide/dual",
            params={"dualSidePosition": "false"},
            signed=True,
        )
        if int(sw.get("code", -1)) == 0:
            self.hedge_mode = False
            return {"mode": "ONE_WAY", "hedge_mode": False, "note": "已成功透過 API 切換為單向持倉模式"}

        # 切換被拒（通常因尚有未平倉部位），啟動雙向參數防呆映射
        self.hedge_mode = True
        return {
            "mode": "HEDGE_FALLBACK",
            "hedge_mode": True,
            "note": f"帳號有既有持倉無法切換單向 ({sw.get('msg')})，已自動啟用 LONG/SHORT 雙向持倉參數映射防呆",
        }

    # ===================== 2. 合約與現貨精度動態同步 =====================
    def sync_instruments_metadata(self, force: bool = False) -> Tuple[int, int]:
        """動態拉取 BingX Swap V2 contracts 與 Spot V1 symbols 最小下單量與精度"""
        now = time.time()
        if not force and self.swap_contracts_meta and (now - self._meta_synced_at) < 900.0:
            return len(self.swap_contracts_meta), len(self.spot_symbols_meta)

        # 1. 永續合約 Swap V2 規格
        try:
            res_swap = self._request("GET", "/openApi/swap/v2/quote/contracts", use_public_live=True)
            for item in res_swap.get("data") or []:
                sym = item.get("symbol", "")
                if not sym:
                    continue
                self.swap_contracts_meta[sym] = {
                    "symbol": sym,
                    "quantityPrecision": int(item.get("quantityPrecision", 3)),
                    "pricePrecision": int(item.get("pricePrecision", 2)),
                    "tradeMinQuantity": float(item.get("tradeMinQuantity") or item.get("size") or 0.001),
                    "tradeMinUSDT": float(item.get("tradeMinUSDT") or 5.0),
                    "launchTime": int(item.get("launchTime") or item.get("openTime") or 0),
                    "status": int(item.get("status", 1)),
                }
        except Exception:
            pass

        # 2. 現貨 Spot V1 規格
        try:
            res_spot = self._request("GET", "/openApi/spot/v1/common/symbols", use_public_live=True)
            symbols_list = (res_spot.get("data") or {}).get("symbols") or []
            for item in symbols_list:
                sym = item.get("symbol", "")
                if not sym:
                    continue
                step_size = float(item.get("stepSize") or 0.0001)
                tick_size = float(item.get("tickSize") or 0.01)
                q_prec = max(0, int(round(-math.log10(step_size)))) if step_size > 0 else 4
                p_prec = max(0, int(round(-math.log10(tick_size)))) if tick_size > 0 else 2
                self.spot_symbols_meta[sym] = {
                    "symbol": sym,
                    "stepSize": step_size,
                    "tickSize": tick_size,
                    "quantityPrecision": q_prec,
                    "pricePrecision": p_prec,
                    "tradeMinQuantity": float(item.get("minQty") or step_size),
                    "tradeMinUSDT": float(item.get("minNotional") or 5.0),
                    "status": int(item.get("status", 1)),
                }
        except Exception:
            pass

        self._meta_synced_at = now
        return len(self.swap_contracts_meta), len(self.spot_symbols_meta)

    def get_swap_meta(self, symbol: str) -> Dict[str, Any]:
        sym = normalize_bingx_symbol(symbol)
        if not self.swap_contracts_meta:
            self.sync_instruments_metadata()
        return self.swap_contracts_meta.get(
            sym,
            {
                "symbol": sym,
                "quantityPrecision": 3,
                "pricePrecision": 2,
                "tradeMinQuantity": 0.001,
                "tradeMinUSDT": 5.0,
                "launchTime": 0,
                "status": 1,
            },
        )

    def get_spot_meta(self, symbol: str) -> Dict[str, Any]:
        sym = normalize_bingx_symbol(symbol)
        if not self.spot_symbols_meta:
            self.sync_instruments_metadata()
        return self.spot_symbols_meta.get(
            sym,
            {
                "symbol": sym,
                "quantityPrecision": 4,
                "pricePrecision": 2,
                "tradeMinQuantity": 0.0001,
                "tradeMinUSDT": 5.0,
                "status": 1,
            },
        )

    # ===================== 3. 公開行情、Top 20 純加密池與資金費率 =====================
    def fetch_swap_tickers(self) -> List[Dict[str, Any]]:
        body = self._request("GET", "/openApi/swap/v2/quote/ticker", use_public_live=True)
        data = body.get("data") or []
        return data if isinstance(data, list) else [data]

    def get_top_pure_crypto_universe(self, top_n: int = 20, min_listing_days: int = 30) -> List[Dict[str, Any]]:
        """篩選 BingX 永續合約前 20 大純加密貨幣（剔除穩定幣、包裝幣、TradFi 美股/黃金與上市未滿 30 天新幣）"""
        self.sync_instruments_metadata()
        raw_tickers = self.fetch_swap_tickers()
        now_ms = int(time.time() * 1000)
        min_age_ms = min_listing_days * 86400 * 1000

        cands: List[Dict[str, Any]] = []
        for t in raw_tickers:
            sym = t.get("symbol", "")
            if not is_pure_crypto_symbol(sym):
                continue
            meta = self.swap_contracts_meta.get(sym, {})
            launch_ms = int(meta.get("launchTime") or 0)
            if launch_ms > 0 and (now_ms - launch_ms) < min_age_ms:
                continue

            try:
                last_p = float(t.get("lastPrice") or 0.0)
                quote_vol = float(t.get("quoteVolume") or 0.0)
                chg_pct = float(t.get("priceChangePercent") or 0.0)
                bid_p = float(t.get("bidPrice") or last_p)
                ask_p = float(t.get("askPrice") or last_p)
                hi_p = float(t.get("highPrice") or last_p)
                lo_p = float(t.get("lowPrice") or last_p)
            except (TypeError, ValueError):
                continue

            if last_p <= 0 or quote_vol <= 0:
                continue

            cands.append({
                "symbol": sym,
                "compact_symbol": to_compact_symbol(sym),
                "base_asset": sym[:-5],
                "last_price": last_p,
                "bid_price": bid_p if bid_p > 0 else last_p,
                "ask_price": ask_p if ask_p > 0 else last_p,
                "high_24h": hi_p,
                "low_24h": lo_p,
                "price_change_pct": round(chg_pct, 2),
                "quote_volume_24h": round(quote_vol, 2),
            })

        cands.sort(key=lambda x: x["quote_volume_24h"], reverse=True)

        # 對沒有 launchTime 欄位的候選幣用日 K 驗證上市滿 30 根
        verified: List[Dict[str, Any]] = []
        for item in cands[: top_n + 10]:
            if len(verified) >= top_n:
                break
            meta = self.swap_contracts_meta.get(item["symbol"], {})
            if int(meta.get("launchTime") or 0) > 0:
                item["rank"] = len(verified) + 1
                verified.append(item)
                continue
            try:
                df_1d = self.fetch_swap_klines_df(item["symbol"], interval="1d", limit=min_listing_days + 5)
                if len(df_1d) >= min_listing_days:
                    item["rank"] = len(verified) + 1
                    verified.append(item)
            except Exception:
                continue

        return verified

    def fetch_swap_klines_df(self, symbol: str, interval: str = "4h", limit: int = 300) -> pd.DataFrame:
        """拉取 BingX Swap V3/V2 歷史 K 線（支援分批向前回溯抓取最高 2,500 根）並標準化為升冪 DataFrame"""
        sym = normalize_bingx_symbol(symbol)
        step_ms = BINGX_INTERVAL_MS.get(interval, 14_400_000)
        target_lim = max(50, min(int(limit), 2500))
        end_ms = int(time.time() * 1000)
        records: List[Dict[str, Any]] = []
        remaining = target_lim

        for _ in range(3):
            if remaining <= 0:
                break
            batch_lim = min(1400, remaining + 10)
            start_ms = end_ms - int(batch_lim + 5) * step_ms
            body = self._request(
                "GET",
                "/openApi/swap/v3/quote/klines",
                params={
                    "symbol": sym,
                    "interval": interval,
                    "startTime": start_ms,
                    "endTime": end_ms,
                    "limit": min(1440, batch_lim),
                },
                use_public_live=True,
            )
            rows = body.get("data") or []
            if not rows:
                break

            batch_min_ts: Optional[int] = None
            for r in rows:
                if isinstance(r, dict):
                    t_ms = int(r.get("time", 0))
                    rec = {
                        "open_time": t_ms,
                        "time_sec": t_ms // 1000,
                        "open": float(r["open"]),
                        "high": float(r["high"]),
                        "low": float(r["low"]),
                        "close": float(r["close"]),
                        "volume": float(r.get("volume", 0.0)),
                    }
                elif isinstance(r, list) and len(r) >= 6:
                    t_ms = int(r[0])
                    rec = {
                        "open_time": t_ms,
                        "time_sec": t_ms // 1000,
                        "open": float(r[1]),
                        "high": float(r[2]),
                        "low": float(r[3]),
                        "close": float(r[4]),
                        "volume": float(r[5]),
                    }
                else:
                    continue
                records.append(rec)
                if batch_min_ts is None or t_ms < batch_min_ts:
                    batch_min_ts = t_ms

            if batch_min_ts is None or len(rows) < 200 or batch_min_ts >= end_ms:
                break
            end_ms = batch_min_ts - 1
            remaining -= len(rows)

        df = pd.DataFrame(records)
        if df.empty:
            return pd.DataFrame(columns=["open_time", "time_sec", "open", "high", "low", "close", "volume"])
        df.drop_duplicates(subset=["time_sec"], keep="last", inplace=True)
        df.sort_values("time_sec", inplace=True)
        df.reset_index(drop=True, inplace=True)
        return df.iloc[-target_lim:].reset_index(drop=True)

    def fetch_3d_annualized_funding_pct(self, symbol: str) -> float:
        """拉取 BingX 永續合約近 3 日 (9 次結算) 平均資金費率並換算為年化百分比 (%)"""
        sym = normalize_bingx_symbol(symbol)
        try:
            body = self._request(
                "GET",
                "/openApi/swap/v2/quote/fundingRate",
                params={"symbol": sym, "limit": 9},
                use_public_live=True,
            )
            rows = body.get("data") or []
            if not rows:
                return 10.95  # 預設基準 0.01% * 3 * 365
            rates = [float(x.get("fundingRate", 0.0001)) for x in rows[:9]]
            avg_8h = sum(rates) / len(rates)
            return round(avg_8h * 3.0 * 365.0 * 100.0, 2)
        except Exception:
            return 10.95

    def fetch_book_ticker(self, symbol: str, market: str = "swap") -> Tuple[float, float]:
        """取得最新買一價 (Bid1) 與賣一價 (Ask1) 供 Post-Only 追單掛價"""
        sym = normalize_bingx_symbol(symbol)
        if market == "swap":
            body = self._request(
                "GET",
                "/openApi/swap/v2/quote/bookTicker",
                params={"symbol": sym},
                use_public_live=True,
            )
            d = body.get("data") or {}
            if isinstance(d, dict) and "book_ticker" in d:
                d = d["book_ticker"]
            bid = float(d.get("bidPrice") or d.get("bid_price") or 0.0)
            ask = float(d.get("askPrice") or d.get("ask_price") or 0.0)
            if bid > 0 and ask > 0:
                return bid, ask

        tickers = self.fetch_swap_tickers()
        for t in tickers:
            if t.get("symbol") == sym:
                lp = float(t.get("lastPrice") or 0.0)
                bp = float(t.get("bidPrice") or lp * 0.9999)
                ap = float(t.get("askPrice") or lp * 1.0001)
                return bp, ap
        raise RuntimeError(f"無法取得 {sym} 盤口買賣價")

    # ===================== 4. 帳戶權益、持倉與交易 API =====================
    def fetch_swap_balance_and_positions(self) -> Dict[str, Any]:
        bal_resp = self._request("GET", "/openApi/swap/v2/user/balance", signed=True)
        pos_resp = self._request("GET", "/openApi/swap/v2/user/positions", signed=True)

        b_data = (bal_resp.get("data") or {}).get("balance") or (bal_resp.get("data") or {})
        equity = float(b_data.get("equity") or b_data.get("balance") or 0.0)
        avail = float(b_data.get("availableMargin") or b_data.get("free") or equity)
        unrealized = float(b_data.get("unrealizedProfit") or 0.0)

        positions: Dict[str, Dict[str, Any]] = {}
        for p in pos_resp.get("data") or []:
            sym = p.get("symbol", "")
            amt = float(p.get("positionAmt") or p.get("availableAmt") or 0.0)
            p_side = str(p.get("positionSide", "BOTH")).upper()
            if p_side == "SHORT" and amt > 0:
                amt = -amt
            if abs(amt) > 0:
                positions[sym] = {
                    "symbol": sym,
                    "qty": amt,
                    "entry_price": float(p.get("avgPrice") or 0.0),
                    "mark_price": float(p.get("markPrice") or p.get("avgPrice") or 0.0),
                    "unrealized_pnl": float(p.get("unrealizedProfit") or 0.0),
                    "position_side": p_side,
                }
        return {"equity": equity, "available_margin": avail, "unrealized_pnl": unrealized, "positions": positions}

    def fetch_spot_balances(self) -> Dict[str, float]:
        resp = self._request("GET", "/openApi/spot/v1/account/balance", signed=True)
        balances: Dict[str, float] = {}
        for b in (resp.get("data") or {}).get("balances") or []:
            asset = str(b.get("asset", "")).upper()
            free = float(b.get("free") or 0.0)
            locked = float(b.get("locked") or 0.0)
            if (free + locked) > 0:
                balances[asset] = free + locked
        return balances

    def place_swap_order(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/openApi/swap/v2/trade/order", params=params, signed=True)

    def query_swap_order(self, symbol: str, order_id: str) -> Dict[str, Any]:
        return self._request(
            "GET",
            "/openApi/swap/v2/trade/order",
            params={"symbol": normalize_bingx_symbol(symbol), "orderId": order_id},
            signed=True,
        )

    def cancel_swap_order(self, symbol: str, order_id: str) -> Dict[str, Any]:
        return self._request(
            "DELETE",
            "/openApi/swap/v2/trade/order",
            params={"symbol": normalize_bingx_symbol(symbol), "orderId": order_id},
            signed=True,
        )

    def place_spot_order(self, params: Dict[str, Any]) -> Dict[str, Any]:
        return self._request("POST", "/openApi/spot/v1/trade/order", params=params, signed=True)

    def query_spot_order(self, symbol: str, order_id: str) -> Dict[str, Any]:
        return self._request(
            "GET",
            "/openApi/spot/v1/trade/query",
            params={"symbol": normalize_bingx_symbol(symbol), "orderId": order_id},
            signed=True,
        )

    def cancel_spot_order(self, symbol: str, order_id: str) -> Dict[str, Any]:
        return self._request(
            "POST",
            "/openApi/spot/v1/trade/cancel",
            params={"symbol": normalize_bingx_symbol(symbol), "orderId": order_id},
            signed=True,
        )

    def transfer_intra_account_usdt(self, amount_usdt: float, direction: str) -> Dict[str, Any]:
        """
        僅限帳號二 (Pod B2) 內部「現貨錢包 ↔ 永續合約錢包」USDT 劃轉：
        - `direction = "SPOT_TO_SWAP"` -> `FUND_SFUTURES`
        - `direction = "SWAP_TO_SPOT"` -> `SFUTURES_FUND`
        """
        if not self.allow_intra_transfer:
            raise PermissionError(f"[{self.account_label}] 禁止呼叫內部劃轉 API（僅帳號二 Pod B2 啟用）")
        if amount_usdt <= 0.5:
            return {"ok": True, "skipped": True, "amount": 0.0}

        transfer_type = "FUND_SFUTURES" if direction == "SPOT_TO_SWAP" else "SFUTURES_FUND"
        if self.run_mode == "DRY_RUN":
            return {"ok": True, "dry_run": True, "type": transfer_type, "amount": round(amount_usdt, 2)}

        return self._request(
            "POST",
            "/openApi/api/v3/asset/transfer",
            params={"type": transfer_type, "asset": "USDT", "amount": round(amount_usdt, 2)},
            signed=True,
        )
