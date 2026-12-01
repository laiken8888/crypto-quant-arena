from __future__ import annotations

import os
import socket
import threading
import time
from typing import Any, Dict

import numpy as np
import pandas as pd
from flask import Flask, jsonify, request, send_from_directory

from live.bingx_client import normalize_bingx_symbol, to_compact_symbol
from live.engine_orchestrator import BingXDualPodOrchestrator

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

orchestrator = BingXDualPodOrchestrator(base_dir=BASE_DIR)

_reopt_lock = threading.Lock()
_boot_lock = threading.Lock()
_booted = False
_warming_up = False
_warmup_error = ""


def get_lan_ip() -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def _background_cold_warmup() -> None:
    global _warming_up, _warmup_error
    for attempt in range(1, 3):
        try:
            print(f"[BingX 雙帳號啟動 #{attempt}] 正在同步 Swap V2 / Spot 精度並執行首次雙艙調倉與回測初始化...")
            orchestrator.bootstrap()
            orchestrator.start_background_loop()
            _warmup_error = ""
            print(f"[BingX 雙帳號啟動完成] 模式: {orchestrator.run_mode}，24 小時智慧監控已上線！")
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


@app.route("/api/overview")
def api_overview() -> Any:
    ensure_system_started()
    port = int(os.environ.get("PORT", "8588"))
    return jsonify({
        "ok": True,
        "warming_up": _warming_up,
        "warmup_error": _warmup_error,
        "market_source": f"BINGX ({orchestrator.run_mode})",
        "lan_url": f"http://{get_lan_ip()}:{port}",
        "report": orchestrator.dashboard_report_cache,
        "bot": orchestrator.get_bot_status(),
        "telegram": orchestrator.telegram.get_public_status(),
    })


@app.route("/api/tickers")
def api_tickers() -> Any:
    try:
        uni = orchestrator.pod_a.universe_cache or orchestrator.client_a.get_top_pure_crypto_universe(top_n=10)
        raw_map = {t.get("symbol"): t for t in orchestrator.client_a.fetch_swap_tickers() if t.get("symbol")}
        tickers = []
        for idx, u in enumerate(uni[:10], start=1):
            bx = u["symbol"]
            live_t = raw_map.get(bx, {})
            tickers.append({
                "symbol": to_compact_symbol(bx),
                "base_asset": u["base_asset"],
                "rank": idx,
                "last_price": float(live_t.get("lastPrice") or u["last_price"]),
                "price_change_pct": float(live_t.get("priceChangePercent") or u["price_change_pct"]),
                "quote_volume_24h": float(live_t.get("quoteVolume") or u["quote_volume_24h"]),
            })
        return jsonify({"ok": True, "tickers": tickers})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/klines")
def api_klines() -> Any:
    symbol = request.args.get("symbol", "BTCUSDT").upper()
    interval = request.args.get("interval", "4h")
    limit = max(100, min(int(request.args.get("limit", 450)), 1000))

    try:
        bx_sym = normalize_bingx_symbol(symbol)
        df = orchestrator.client_a.fetch_swap_klines_df(bx_sym, interval=interval, limit=limit)
        if df.empty:
            return jsonify({"ok": False, "error": f"BingX 無 {bx_sym} K 線資料"}), 404

        close_s = df["close"].astype(float)
        vol_s = df["volume"].astype(float)
        ema20 = close_s.ewm(span=20, adjust=False).mean()
        ema50 = close_s.ewm(span=50, adjust=False).mean()
        bb_mid = close_s.rolling(20, min_periods=5).mean()
        bb_std = close_s.rolling(20, min_periods=5).std(ddof=0)
        bb_up = bb_mid + 2.0 * bb_std
        bb_low = bb_mid - 2.0 * bb_std
        tp = (df["high"] + df["low"] + close_s) / 3.0
        vwap_s = (tp * vol_s).rolling(24, min_periods=1).sum() / vol_s.replace(0, np.nan).rolling(24, min_periods=1).sum()

        is_trend_arr = (ema20 >= ema50).to_numpy()
        candles = []
        indicators: Dict[str, Any] = {
            "ema20": [],
            "ema50": [],
            "bb_upper": [],
            "bb_lower": [],
            "vwap": [],
        }

        for idx, row in df.iterrows():
            t = int(row["time_sec"])
            reg_i = 1 if bool(is_trend_arr[idx]) else 0
            candles.append({
                "time": t,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "regime": reg_i,
                "regime_score": 68.0 if reg_i == 1 else 42.0,
                "adx": 28.5 if reg_i == 1 else 17.5,
                "chop": 41.0 if reg_i == 1 else 56.5,
            })
            if pd.notna(ema20.iloc[idx]):
                indicators["ema20"].append({"time": t, "value": float(ema20.iloc[idx])})
            if pd.notna(ema50.iloc[idx]):
                indicators["ema50"].append({"time": t, "value": float(ema50.iloc[idx])})
            if pd.notna(bb_up.iloc[idx]) and pd.notna(bb_low.iloc[idx]):
                indicators["bb_upper"].append({"time": t, "value": float(bb_up.iloc[idx])})
                indicators["bb_lower"].append({"time": t, "value": float(bb_low.iloc[idx])})
            if pd.notna(vwap_s.iloc[idx]):
                indicators["vwap"].append({"time": t, "value": float(vwap_s.iloc[idx])})

        last_reg = candles[-1]["regime"] if candles else 1
        latest_regime = {
            "regime": "TREND" if last_reg == 1 else "RANGE",
            "regime_label": "🔥 多頭結構 (BingX Swap)" if last_reg == 1 else "⚖️ 震盪/防守結構",
            "regime_score": 68.0 if last_reg == 1 else 42.0,
            "adx": 28.5 if last_reg == 1 else 17.5,
            "chop": 41.0 if last_reg == 1 else 56.5,
        }
        return jsonify({
            "ok": True,
            "symbol": to_compact_symbol(bx_sym),
            "bingx_symbol": bx_sym,
            "interval": interval,
            "latest_regime": latest_regime,
            "candles": candles,
            "indicators": indicators,
        })
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/backtest_overlay")
def api_backtest_overlay() -> Any:
    symbol = request.args.get("symbol", "BTCUSDT").upper()
    strategy_id = request.args.get("strategy", "regime_dual_switch")
    interval = request.args.get("interval", "4h")
    try:
        bt_data = orchestrator.get_symbol_backtest_overlay(symbol=symbol, strategy_id=strategy_id, interval=interval)
        return jsonify({"ok": True, "backtest": bt_data})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/bot/status")
def api_bot_status() -> Any:
    ensure_system_started()
    return jsonify({
        "ok": True,
        "bot": orchestrator.get_bot_status(),
        "telegram": orchestrator.telegram.get_public_status(),
    })


@app.route("/api/bot/toggle", methods=["POST"])
def api_bot_toggle() -> Any:
    return jsonify({"ok": True, "bot": orchestrator.toggle_running()})


@app.route("/api/bot/scan", methods=["POST"])
def api_bot_scan() -> Any:
    return jsonify({"ok": True, "bot": orchestrator.scan_once()})


@app.route("/api/bot/close", methods=["POST"])
def api_bot_close() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    symbol = str(payload.get("symbol", "")).upper()
    if not symbol:
        return jsonify({"ok": False, "error": "請指定要平倉的幣種"}), 400
    return jsonify(orchestrator.manual_close_symbol(symbol))


@app.route("/api/bot/kill_all", methods=["POST"])
def api_bot_kill_all() -> Any:
    return jsonify(orchestrator.kill_all_positions())


@app.route("/api/reoptimize", methods=["POST"])
def api_reoptimize() -> Any:
    if not _reopt_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "雙帳號正在同步調倉中，請稍候..."}), 429
    try:
        rep = orchestrator.bootstrap()
        return jsonify({"ok": True, "report": rep, "bot": orchestrator.get_bot_status()})
    finally:
        _reopt_lock.release()


@app.route("/api/telegram/status")
def api_telegram_status() -> Any:
    return jsonify({"ok": True, "telegram": orchestrator.telegram.get_public_status()})


@app.route("/api/telegram/config", methods=["POST"])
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
def api_telegram_detect_chat_id() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    token = str(payload.get("bot_token", "")).strip()
    ok, msg, info = orchestrator.telegram.detect_chat_id(token)
    if ok and info.get("chat_id"):
        orchestrator.telegram.save_config(bot_token=token if token else None, chat_id=info["chat_id"], enabled=True)
    return jsonify({"ok": ok, "message": msg, "info": info, "telegram": orchestrator.telegram.get_public_status()})


@app.route("/api/telegram/test", methods=["POST"])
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
