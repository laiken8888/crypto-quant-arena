from __future__ import annotations

import functools
import hmac
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

import pandas as pd
import requests
from flask import Flask, jsonify, request, send_from_directory

from live.bingx_client import normalize_bingx_symbol, to_compact_symbol
from live.engine_orchestrator import SnowballAOrchestrator

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

orchestrator = SnowballAOrchestrator(base_dir=BASE_DIR)

_boot_lock = threading.Lock()
_booted = False
_warming_up = False
_ticks_lock = threading.Lock()
_ticks_cache: Dict[str, Any] = {"ts": 0.0, "ticks": {}}

ALLOWED_KLINE_INTERVALS = {
    "1s", "1m", "3m", "5m", "15m", "30m",
    "1h", "2h", "4h", "6h", "8h", "12h",
    "1d", "3d", "1w",
}
_bn_symbols_cache: Dict[str, Any] = {"ts": 0.0, "symbols": []}


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ===================== 公開網址操作密碼鎖 (DASHBOARD_ADMIN_PIN) =====================
def _get_configured_pin() -> str:
    return os.environ.get("DASHBOARD_ADMIN_PIN", "").strip()


def _is_read_locked() -> bool:
    return os.environ.get("DASHBOARD_LOCK_READ", "false").strip().lower() in ("1", "true", "yes")


def _extract_request_pin() -> str:
    pin_hdr = request.headers.get("X-Admin-Pin", "").strip()
    if pin_hdr:
        return pin_hdr
    auth_hdr = request.headers.get("Authorization", "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    payload = request.get_json(silent=True) or {}
    return str(payload.get("admin_pin", "")).strip()


def verify_admin_pin_or_reject() -> Optional[Tuple[Any, int]]:
    admin_pin = _get_configured_pin()
    if not admin_pin:
        return (
            jsonify({
                "ok": False,
                "code": "PIN_NOT_CONFIGURED",
                "error": "伺服器尚未設定 DASHBOARD_ADMIN_PIN 環境變數，預設禁止實盤下單、API 寫入、重置模擬倉與緊急全平！",
            }),
            403,
        )
    provided = _extract_request_pin()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), admin_pin.encode("utf-8")):
        return (
            jsonify({
                "ok": False,
                "code": "INVALID_PIN",
                "error": "管理員 PIN 碼驗證失敗，請輸入正確的授權密碼！",
            }),
            401,
        )
    return None


def require_admin_pin(fn: Callable[..., Any]) -> Callable[..., Any]:
    @functools.wraps(fn)
    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        err_resp = verify_admin_pin_or_reject()
        if err_resp is not None:
            return err_resp
        return fn(*args, **kwargs)

    return _wrapped


def _check_optional_read_lock() -> Optional[Tuple[Any, int]]:
    if not _is_read_locked():
        return None
    return verify_admin_pin_or_reject()


# ===================== 冷啟動與基礎路由 =====================
def _background_cold_warmup() -> None:
    global _warming_up
    try:
        orchestrator.bootstrap()
        orchestrator.start_background_loop()
    except Exception as exc:
        print(f"[Snowball A 啟動異常] {exc}")
    _warming_up = False


def ensure_system_started() -> None:
    global _booted, _warming_up
    with _boot_lock:
        if _booted:
            return
        _booted = True
        _warming_up = True
        threading.Thread(target=_background_cold_warmup, name="SnowballAColdBoot", daemon=True).start()


@app.after_request
def disable_static_cache(response: Any) -> Any:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/healthz")
def healthz() -> Any:
    ensure_system_started()
    return jsonify({"ok": True, "system": "SNOWBALL_A", "run_mode": orchestrator.run_mode, "warming_up": _warming_up})


@app.route("/")
def index() -> Any:
    ensure_system_started()
    return send_from_directory(STATIC_DIR, "index.html")


@app.route("/manifest.json")
def pwa_manifest() -> Any:
    return send_from_directory(STATIC_DIR, "manifest.json", mimetype="application/manifest+json")


@app.route("/sw.js")
def pwa_sw() -> Any:
    return send_from_directory(STATIC_DIR, "sw.js", mimetype="application/javascript")


# ===================== 唯讀查詢 API =====================
@app.route("/api/overview")
def api_overview() -> Any:
    ensure_system_started()
    read_err = _check_optional_read_lock()
    if read_err is not None:
        return read_err
    port = int(os.environ.get("PORT", "8588"))
    return jsonify({
        "ok": True,
        "warming_up": _warming_up,
        "lan_url": f"http://{get_lan_ip()}:{port}",
        "security": {"pin_configured": bool(_get_configured_pin()), "lock_read": _is_read_locked()},
        "overview": orchestrator.get_overview(),
        "bingx_settings": orchestrator.get_bingx_public_settings(),
        "telegram": orchestrator.telegram.get_public_status(),
    })


def _fetch_binance_klines_df(compact_sym: str, interval: str, limit: int) -> pd.DataFrame:
    """從 Binance 拉取 K 線：1s 使用 Spot API (/api/v3/klines)，1m~1w 使用 Futures API (/fapi/v1/klines)"""
    if interval == "1s":
        url = "https://api.binance.com/api/v3/klines"
    else:
        url = "https://fapi.binance.com/fapi/v1/klines"
    resp = requests.get(url, params={"symbol": compact_sym, "interval": interval, "limit": limit}, timeout=8)
    if resp.status_code != 200:
        return pd.DataFrame()
    raw = resp.json()
    if not isinstance(raw, list) or not raw:
        return pd.DataFrame()
    rows = [
        {
            "open_time": int(k[0]),
            "time_sec": int(k[0]) // 1000,
            "open": float(k[1]),
            "high": float(k[2]),
            "low": float(k[3]),
            "close": float(k[4]),
            "volume": float(k[5]),
        }
        for k in raw
    ]
    df = pd.DataFrame(rows)
    df.drop_duplicates(subset=["time_sec"], keep="last", inplace=True)
    df.sort_values("time_sec", inplace=True)
    df.reset_index(drop=True, inplace=True)
    return df


@app.route("/api/binance/symbols")
def api_binance_symbols() -> Any:
    """回傳幣安所有 USDT 永續合約幣種清單，供首頁與回測室搜尋框即時搜尋"""
    now = time.time()
    if (now - float(_bn_symbols_cache["ts"])) < 600.0 and _bn_symbols_cache["symbols"]:
        return jsonify({"ok": True, "symbols": _bn_symbols_cache["symbols"]})
    try:
        r = requests.get("https://fapi.binance.com/fapi/v1/exchangeInfo", timeout=8)
        syms = []
        if r.status_code == 200:
            for s in r.json().get("symbols", []):
                if s.get("quoteAsset") == "USDT" and s.get("status") == "TRADING":
                    syms.append(s["symbol"])
        syms.sort()
        if syms:
            _bn_symbols_cache["ts"] = now
            _bn_symbols_cache["symbols"] = syms
        return jsonify({"ok": True, "symbols": syms})
    except Exception:
        return jsonify({"ok": True, "symbols": _bn_symbols_cache.get("symbols") or ["BTCUSDT", "ETHUSDT", "SOLUSDT", "BNBUSDT"]})


@app.route("/api/klines")
def api_klines() -> Any:
    read_err = _check_optional_read_lock()
    if read_err is not None:
        return read_err

    symbol = request.args.get("symbol", "BTC-USDT").upper()
    interval = request.args.get("interval", "4h").lower()
    if interval not in ALLOWED_KLINE_INTERVALS:
        return jsonify({"ok": False, "error": f"不支援的週期: {interval}"}), 400

    limit = max(100, min(int(request.args.get("limit", 360)), 1000))
    try:
        bx_sym = normalize_bingx_symbol(symbol)
        compact_sym = to_compact_symbol(bx_sym)
        df = _fetch_binance_klines_df(compact_sym, interval=interval, limit=limit)
        source = "BINANCE"
        if df.empty and interval != "1s":
            df = orchestrator.client.fetch_swap_klines_df(bx_sym, interval=interval, limit=limit)
            source = "BINGX"
        if df.empty:
            return jsonify({"ok": False, "error": f"查無 {compact_sym} ({interval}) K 線資料"}), 404

        close_s = df["close"].astype(float)
        ema20 = close_s.ewm(span=20, adjust=False).mean()
        ema60 = close_s.ewm(span=60, adjust=False).mean()
        candles = []
        ema20_list = []
        ema60_list = []
        for idx, row in df.iterrows():
            t = int(row["time_sec"])
            candles.append({"time": t, "open": float(row["open"]), "high": float(row["high"]), "low": float(row["low"]), "close": float(row["close"]), "volume": float(row["volume"])})
            if pd.notna(ema20.iloc[idx]):
                ema20_list.append({"time": t, "value": float(ema20.iloc[idx])})
            if pd.notna(ema60.iloc[idx]):
                ema60_list.append({"time": t, "value": float(ema60.iloc[idx])})

        return jsonify({
            "ok": True,
            "source": source,
            "symbol": compact_sym,
            "bingx_symbol": bx_sym,
            "interval": interval,
            "candles": candles,
            "indicators": {"ema20": ema20_list, "ema60": ema60_list},
            "overlay": orchestrator.get_symbol_kline_overlay(bx_sym, interval, df_override=df),
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/live_ticks")
def api_live_ticks() -> Any:
    now = time.time()
    with _ticks_lock:
        if (now - float(_ticks_cache["ts"])) < 2.5 and _ticks_cache["ticks"]:
            return jsonify({"ok": True, "ts": int(_ticks_cache["ts"]), "ticks": _ticks_cache["ticks"]})
    try:
        raw = orchestrator.client.fetch_swap_tickers()
        tmap = {}
        for item in raw:
            sym = item.get("symbol")
            if sym and item.get("lastPrice"):
                tmap[sym] = {"last_price": float(item["lastPrice"]), "change_24h_pct": round(float(item.get("priceChangePercent") or 0.0), 2)}
        with _ticks_lock:
            _ticks_cache["ts"] = now
            _ticks_cache["ticks"] = tmap
        return jsonify({"ok": True, "ts": int(now), "ticks": tmap})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "ticks": _ticks_cache.get("ticks", {})}), 200


@app.route("/api/backtest/snowball_a")
def api_backtest_snowball_a() -> Any:
    return jsonify({"ok": True, "backtest": orchestrator.get_snowball_5y_backtest_summary()})


@app.route("/api/radar/pod_c")
def api_radar_pod_c() -> Any:
    force = request.args.get("force", "0") == "1"
    radar_res = orchestrator.scan_pod_c_radar(force=force)
    return jsonify({
        "ok": True,
        "btc_traffic": orchestrator.latest_btc_traffic,
        "pod_c_entry_mode": orchestrator.pod_c_entry_mode,
        "radar": radar_res,
    })


@app.route("/api/settings/status")
def api_settings_status() -> Any:
    return jsonify({
        "ok": True,
        "pin_configured": bool(_get_configured_pin()),
        "bingx": orchestrator.get_bingx_public_settings(),
        "telegram": orchestrator.telegram.get_public_status(),
    })


# ===================== 受 X-Admin-Pin 強制保護之寫入與下單路由 =====================
@app.route("/api/auth/verify", methods=["POST"])
@require_admin_pin
def api_auth_verify() -> Any:
    return jsonify({"ok": True, "verified": True, "message": "管理員 PIN 驗證通過"})


@app.route("/api/settings/bingx", methods=["POST"])
@require_admin_pin
def api_settings_bingx() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    res = orchestrator.save_bingx_settings(
        api_key=payload.get("api_key"),
        api_secret=payload.get("api_secret"),
        run_mode=payload.get("run_mode"),
        max_capital_usdt=payload.get("max_capital_usdt"),
    )
    return jsonify({"ok": True, "bingx": res})


@app.route("/api/settings/bingx/test", methods=["POST"])
@require_admin_pin
def api_settings_bingx_test() -> Any:
    res = orchestrator.test_bingx_connection()
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/paper/reset", methods=["POST"])
@require_admin_pin
def api_paper_reset() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    cap = float(payload.get("initial_capital_usdt", 1000.0))
    ov = orchestrator.reset_paper_account(cap)
    return jsonify({"ok": True, "overview": ov})


@app.route("/api/radar/mode", methods=["POST"])
@require_admin_pin
def api_radar_mode() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    return jsonify(orchestrator.set_pod_c_entry_mode(str(payload.get("mode", "AUTO"))))


@app.route("/api/radar/manual_enter", methods=["POST"])
@require_admin_pin
def api_radar_manual_enter() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    sym = str(payload.get("symbol", "")).upper()
    if not sym:
        return jsonify({"ok": False, "error": "請指定進場幣種"}), 400
    res = orchestrator.manual_enter_pod_c(sym)
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/bot/kill_all", methods=["POST"])
@require_admin_pin
def api_bot_kill_all() -> Any:
    return jsonify(orchestrator.kill_all_positions())


@app.route("/api/telegram/config", methods=["POST"])
@require_admin_pin
def api_telegram_config() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    st = orchestrator.telegram.save_config(
        bot_token=payload.get("bot_token"),
        chat_id=payload.get("chat_id"),
        enabled=payload.get("enabled"),
        notify_on_open=payload.get("notify_on_open"),
        notify_on_close=payload.get("notify_on_close"),
    )
    return jsonify({"ok": True, "telegram": st})


@app.route("/api/telegram/detect_chat_id", methods=["POST"])
@require_admin_pin
def api_telegram_detect_chat_id() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    token = str(payload.get("bot_token", "")).strip()
    ok, msg, info = orchestrator.telegram.detect_chat_id(token)
    if ok and info.get("chat_id"):
        orchestrator.telegram.save_config(bot_token=token if token else None, chat_id=info["chat_id"], enabled=True)
    return jsonify({"ok": ok, "message": msg, "info": info, "telegram": orchestrator.telegram.get_public_status()})


@app.route("/api/telegram/test", methods=["POST"])
@require_admin_pin
def api_telegram_test() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    if payload.get("bot_token") or payload.get("chat_id"):
        orchestrator.telegram.save_config(bot_token=payload.get("bot_token"), chat_id=payload.get("chat_id"), enabled=True)
    ok, msg = orchestrator.telegram.send_test_alert()
    return jsonify({"ok": ok, "message": msg, "telegram": orchestrator.telegram.get_public_status()})


if os.environ.get("WERKZEUG_RUN_MAIN") != "false":
    ensure_system_started()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8588"))
    print(f"\n❄️ Snowball A 量化戰情室 ({orchestrator.run_mode}) 已啟動: http://127.0.0.1:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
