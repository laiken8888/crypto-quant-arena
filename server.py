from __future__ import annotations

import functools
import hmac
import os
import socket
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

import pandas as pd
from flask import Flask, jsonify, request, send_from_directory

from live.bingx_client import normalize_bingx_symbol, to_compact_symbol
from live.custom_backtester import CustomCapitalBacktester
from live.engine_orchestrator import BingXDualPodOrchestrator

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

orchestrator = BingXDualPodOrchestrator(base_dir=BASE_DIR)
custom_backtester = CustomCapitalBacktester(client=orchestrator.client_a)

_ticks_lock = threading.Lock()
_ticks_cache: Dict[str, Any] = {"ts": 0.0, "ticks": {}}

_reopt_lock = threading.Lock()
_boot_lock = threading.Lock()
_booted = False
_warming_up = False
_warmup_error = ""

ALLOWED_KLINE_INTERVALS = {"4h", "1d"}


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


# ===================== 基礎資安鎖 (DASHBOARD_ADMIN_PIN) =====================
def _get_configured_pin() -> str:
    return os.environ.get("DASHBOARD_ADMIN_PIN", "").strip()


def _is_read_locked() -> bool:
    return os.environ.get("DASHBOARD_LOCK_READ", "false").strip().lower() in ("1", "true", "yes")


def _extract_request_pin() -> str:
    auth_hdr = request.headers.get("Authorization", "").strip()
    if auth_hdr.lower().startswith("bearer "):
        return auth_hdr[7:].strip()
    pin_hdr = request.headers.get("X-Admin-Pin", "").strip()
    if pin_hdr:
        return pin_hdr
    payload = request.get_json(silent=True) or {}
    return str(payload.get("admin_pin", "")).strip()


def verify_admin_pin_or_reject() -> Optional[Tuple[Any, int]]:
    """
    強制驗證後端寫入/平倉/調倉/修改 Token 權限：
    - 若未設定環境變數 `DASHBOARD_ADMIN_PIN`：預設硬阻擋一切寫入與平倉操作 (HTTP 403)！
    - 若已設定 `DASHBOARD_ADMIN_PIN`：使用常數時間比對驗證 `Bearer Token` 或 `X-Admin-Pin`，錯誤回傳 HTTP 401！
    """
    admin_pin = _get_configured_pin()
    if not admin_pin:
        return (
            jsonify({
                "ok": False,
                "code": "PIN_NOT_CONFIGURED",
                "error": "伺服器尚未設定 DASHBOARD_ADMIN_PIN 環境變數，預設禁止前端觸發平倉、調倉、暫停與修改 Token！",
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


# ===================== 冷啟動與系統路由 =====================
def _background_cold_warmup() -> None:
    global _warming_up, _warmup_error
    for attempt in range(1, 3):
        try:
            print(f"[BingX 雙帳號啟動 #{attempt}] 同步 Swap V2 / Spot 規格與初始化雙艙狀態...")
            orchestrator.bootstrap()
            orchestrator.start_background_loop()
            _warmup_error = ""
            print(f"[BingX 雙帳號啟動完成] 模式: {orchestrator.run_mode}")
            break
        except Exception as exc:
            _warmup_error = str(exc)
            print(f"[啟動異常 #{attempt}] {exc}")
            time.sleep(3)
    _warming_up = False


def ensure_system_started() -> None:
    global _booted, _warming_up
    with _boot_lock:
        if _booted:
            return
        _booted = True
        try:
            from generate_icons import generate_pwa_icons
            generate_pwa_icons()
        except Exception:
            pass
        _warming_up = True
        threading.Thread(target=_background_cold_warmup, name="BingXColdBoot", daemon=True).start()


@app.after_request
def disable_static_cache(response: Any) -> Any:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/healthz")
def healthz() -> Any:
    ensure_system_started()
    return jsonify({
        "ok": True,
        "exchange": "BINGX_SWAP_V2_SPOT",
        "run_mode": orchestrator.run_mode,
        "warming_up": _warming_up,
    })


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


@app.route("/api/auth/status")
def api_auth_status() -> Any:
    pin = _get_configured_pin()
    provided = _extract_request_pin()
    verified = bool(pin and provided and hmac.compare_digest(provided.encode("utf-8"), pin.encode("utf-8")))
    return jsonify({
        "ok": True,
        "pin_configured": bool(pin),
        "lock_read": _is_read_locked(),
        "verified": verified,
    })


@app.route("/api/auth/verify", methods=["POST"])
@require_admin_pin
def api_auth_verify() -> Any:
    return jsonify({"ok": True, "verified": True, "message": "管理員 PIN 驗證通過"})


@app.route("/api/overview")
def api_overview() -> Any:
    ensure_system_started()
    read_err = _check_optional_read_lock()
    if read_err is not None:
        return read_err

    port = int(os.environ.get("PORT", "8588"))
    pin_cfg = bool(_get_configured_pin())
    data = orchestrator.get_clean_overview()
    return jsonify({
        "ok": True,
        "warming_up": _warming_up,
        "warmup_error": _warmup_error,
        "lan_url": f"http://{get_lan_ip()}:{port}",
        "security": {
            "pin_configured": pin_cfg,
            "lock_read": _is_read_locked(),
        },
        "overview": data,
        "telegram": orchestrator.telegram.get_public_status(),
    })


@app.route("/api/klines")
def api_klines() -> Any:
    read_err = _check_optional_read_lock()
    if read_err is not None:
        return read_err

    symbol = request.args.get("symbol", "BTC-USDT").upper()
    interval = request.args.get("interval", "4h").lower()
    if interval not in ALLOWED_KLINE_INTERVALS:
        return jsonify({"ok": False, "error": "本戰情室僅支援策略對應之 4h 與 1d 週期"}), 400

    limit = max(100, min(int(request.args.get("limit", 360)), 800))
    try:
        bx_sym = normalize_bingx_symbol(symbol)
        df = orchestrator.client_a.fetch_swap_klines_df(bx_sym, interval=interval, limit=limit)
        if df.empty:
            return jsonify({"ok": False, "error": f"BingX 無 {bx_sym} K 線資料"}), 404

        close_s = df["close"].astype(float)
        ema20 = close_s.ewm(span=20, adjust=False).mean()
        ema60 = close_s.ewm(span=60, adjust=False).mean()

        candles = []
        ema20_list = []
        ema60_list = []

        for idx, row in df.iterrows():
            t = int(row["time_sec"])
            candles.append({
                "time": t,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
            })
            if pd.notna(ema20.iloc[idx]):
                ema20_list.append({"time": t, "value": float(ema20.iloc[idx])})
            if pd.notna(ema60.iloc[idx]):
                ema60_list.append({"time": t, "value": float(ema60.iloc[idx])})

        bt = orchestrator.get_symbol_backtest_overlay(symbol=bx_sym, interval=interval)
        return jsonify({
            "ok": True,
            "symbol": to_compact_symbol(bx_sym),
            "bingx_symbol": bx_sym,
            "interval": interval,
            "candles": candles,
            "indicators": {
                "ema20": ema20_list,
                "ema60": ema60_list,
            },
            "overlay": bt,
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/live_ticks")
def api_live_ticks() -> Any:
    """提供主畫面常駐即時 K 線預覽與策略卡片之秒級即時報價串流（2.5 秒快取防超頻）"""
    read_err = _check_optional_read_lock()
    if read_err is not None:
        return read_err

    now = time.time()
    with _ticks_lock:
        if (now - float(_ticks_cache["ts"])) < 2.5 and _ticks_cache["ticks"]:
            return jsonify({"ok": True, "ts": int(_ticks_cache["ts"]), "ticks": _ticks_cache["ticks"]})

    try:
        raw = orchestrator.client_a.fetch_swap_tickers()
        tmap: Dict[str, Dict[str, float]] = {}
        pmap: Dict[str, float] = {}
        for item in raw:
            sym = item.get("symbol")
            if not sym or not item.get("lastPrice"):
                continue
            lp = float(item["lastPrice"])
            pmap[sym] = lp
            tmap[sym] = {
                "last_price": lp,
                "change_24h_pct": round(float(item.get("priceChangePercent") or 0.0), 2),
                "high_24h": float(item.get("highPrice") or lp),
                "low_24h": float(item.get("lowPrice") or lp),
            }
        if pmap:
            orchestrator.live_price_map = pmap
            orchestrator.bingx_connected = True
        with _ticks_lock:
            _ticks_cache["ts"] = now
            _ticks_cache["ticks"] = tmap
        return jsonify({"ok": True, "ts": int(now), "ticks": tmap})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc), "ticks": _ticks_cache.get("ticks", {})}), 200


@app.route("/api/backtest/run", methods=["POST"])
def api_backtest_run() -> Any:
    """獨立回測沙盒 API：允許使用者輸入任意初始資金大小與天數一鍵回測，與目前模擬金實操完全隔離"""
    read_err = _check_optional_read_lock()
    if read_err is not None:
        return read_err

    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    try:
        res = custom_backtester.run_backtest(
            initial_capital_usdt=float(payload.get("initial_capital_usdt", 1000.0)),
            lookback_days=int(payload.get("lookback_days", 90)),
            allocation_mode=str(payload.get("allocation_mode", "AUTO_META")),
            pod_a_pct=float(payload.get("pod_a_pct", 50.0)),
            fee_bps=float(payload.get("fee_bps", 5.0)),
            slippage_bps=float(payload.get("slippage_bps", 3.0)),
        )
        return jsonify({"ok": True, "backtest": res})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


# ===================== 受 DASHBOARD_ADMIN_PIN 強制保護之寫入與下單路由 =====================
@app.route("/api/bot/toggle", methods=["POST"])
@require_admin_pin
def api_bot_toggle() -> Any:
    return jsonify({"ok": True, "overview": orchestrator.toggle_running()})


@app.route("/api/bot/rebalance", methods=["POST"])
@app.route("/api/reoptimize", methods=["POST"])
@require_admin_pin
def api_bot_rebalance() -> Any:
    if not _reopt_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "雙帳號正在同步調倉中，請稍候..."}), 429
    try:
        ov = orchestrator.bootstrap()
        return jsonify({"ok": True, "overview": ov})
    finally:
        _reopt_lock.release()


@app.route("/api/bot/close", methods=["POST"])
@require_admin_pin
def api_bot_close() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    symbol = str(payload.get("symbol", "")).upper()
    account_id = payload.get("account_id")
    market_type = payload.get("market_type")
    if not symbol:
        return jsonify({"ok": False, "error": "請指定要平倉的幣種"}), 400
    res = orchestrator.manual_close_symbol(symbol, account_id=account_id, market_type=market_type)
    return jsonify(res), (200 if res.get("ok") else 400)


@app.route("/api/bot/kill_all", methods=["POST"])
@require_admin_pin
def api_bot_kill_all() -> Any:
    return jsonify(orchestrator.kill_all_positions())


@app.route("/api/telegram/status")
def api_telegram_status() -> Any:
    read_err = _check_optional_read_lock()
    if read_err is not None:
        return read_err
    return jsonify({"ok": True, "telegram": orchestrator.telegram.get_public_status()})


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
        orchestrator.telegram.save_config(
            bot_token=payload.get("bot_token"),
            chat_id=payload.get("chat_id"),
            enabled=True,
        )
    ok, msg = orchestrator.telegram.send_test_alert()
    return jsonify({"ok": ok, "message": msg, "telegram": orchestrator.telegram.get_public_status()})


if os.environ.get("WERKZEUG_RUN_MAIN") != "false":
    ensure_system_started()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8588"))
    lan_ip = get_lan_ip()
    print(f"\n🚀 BingX 雙帳號微資金實盤戰情室 ({orchestrator.run_mode}) 已啟動:")
    print(f"   • 電腦本機開啟: http://127.0.0.1:{port}")
    print(f"   • 同 Wi-Fi 手機開啟: http://{lan_ip}:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
