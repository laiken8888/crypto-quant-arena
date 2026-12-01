from __future__ import annotations

import os
import socket
import threading
from typing import Any, Dict

import pandas as pd
from flask import Flask, jsonify, request, send_from_directory

from quant_engine.arena import QuantStrategyArena
from quant_engine.auto_trader import AutoTradingBot
from quant_engine.indicators import bollinger_bands, ema, rolling_vwap
from quant_engine.market_data import SUPPORTED_INTERVALS, BinanceMarketData
from quant_engine.strategies import attach_regime_features
from quant_engine.telegram_notifier import TelegramNotifier

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
STATIC_DIR = os.path.join(BASE_DIR, "static")

app = Flask(__name__, static_folder=STATIC_DIR, static_url_path="/static")
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0

market_data = BinanceMarketData(cache_dir=os.path.join(DATA_DIR, "cache"))
arena = QuantStrategyArena(market_data=market_data, output_dir=os.path.join(DATA_DIR, "arena"))
notifier = TelegramNotifier(state_dir=os.path.join(DATA_DIR, "bot"))
bot = AutoTradingBot(
    market_data=market_data,
    arena=arena,
    state_dir=os.path.join(DATA_DIR, "bot"),
    initial_balance=100000.0,
    notifier=notifier,
)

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
            print(f"[雲端冷啟動 #{attempt}] 正在背景執行首次跨時區(15m/30m/1h/4h)與雙盤八策略全面覆盤優化...")
            arena.run_full_tournament(interval="auto", portfolio_capital=100000.0)
            bot.bootstrap_from_arena()
            bot.start_background_loop()
            _warmup_error = ""
            print(f"[雲端冷啟動] 雙盤覆盤完成（行情源: {market_data.active_source}），24 小時自動盯盤引擎已上線！")
            break
        except Exception as exc:
            _warmup_error = str(exc)
            print(f"[雲端冷啟動異常 #{attempt}] {exc}")
            import time as _t
            _t.sleep(4)
    _warming_up = False


def ensure_system_started() -> None:
    """相容本機 python server.py 與雲端 gunicorn server:app 啟動流程（非阻塞綁定 Port）"""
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
        if arena.load_cached_if_exists():
            bot.bootstrap_from_arena()
            bot.start_background_loop()
        else:
            _warming_up = True
            threading.Thread(target=_background_cold_warmup, name="ColdWarmupThread", daemon=True).start()


@app.after_request
def disable_static_cache(response: Any) -> Any:
    response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    response.headers["Pragma"] = "no-cache"
    return response


@app.route("/healthz")
def healthz() -> Any:
    ensure_system_started()
    return jsonify({"ok": True, "warming_up": _warming_up})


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
    report = arena.get_report()
    return jsonify({
        "ok": True,
        "warming_up": _warming_up,
        "warmup_error": _warmup_error,
        "market_source": market_data.active_source,
        "lan_url": f"http://{get_lan_ip()}:{port}",
        "report": report,
        "bot": bot.get_status(),
        "telegram": notifier.get_public_status(),
    })


@app.route("/api/tickers")
def api_tickers() -> Any:
    try:
        tickers = market_data.get_top10_volume_symbols(force_refresh=False, ttl_sec=5.0)
        return jsonify({"ok": True, "tickers": tickers})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/klines")
def api_klines() -> Any:
    symbol = request.args.get("symbol", "BTCUSDT").upper()
    interval = request.args.get("interval", "1h")
    limit = int(request.args.get("limit", 1000))
    limit = max(100, min(limit, 1800))

    if interval not in SUPPORTED_INTERVALS:
        return jsonify({"ok": False, "error": f"不支援的週期: {interval}"}), 400

    try:
        raw_df = market_data.fetch_klines_df(
            symbol=symbol,
            interval=interval,
            limit=limit,
            use_cache=True,
            cache_ttl_sec=6.0,
        )
        df = attach_regime_features(raw_df)
        close_s = df["close"]
        ema20 = ema(close_s, 20)
        ema50 = ema(close_s, 50)
        _, bb_up, bb_low = bollinger_bands(close_s, 20, 2.0)
        vwap_s = rolling_vwap(df, 24)

        candles = []
        indicators = {
            "ema20": [],
            "ema50": [],
            "bb_upper": [],
            "bb_lower": [],
            "vwap": [],
        }

        for idx, row in df.iterrows():
            t = int(row["time_sec"])
            candles.append({
                "time": t,
                "open": float(row["open"]),
                "high": float(row["high"]),
                "low": float(row["low"]),
                "close": float(row["close"]),
                "volume": float(row["volume"]),
                "regime": int(row["_regime"]),
                "regime_score": float(row["_regime_score"]),
                "adx": round(float(row["_adx"]), 1),
                "chop": round(float(row["_chop"]), 1),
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

        latest_regime = {
            "regime": "TREND" if candles and candles[-1]["regime"] == 1 else "RANGE",
            "regime_label": "🔥 趨勢盤" if candles and candles[-1]["regime"] == 1 else "⚖️ 盤整盤",
            "regime_score": candles[-1]["regime_score"] if candles else 50.0,
            "adx": candles[-1]["adx"] if candles else 20.0,
            "chop": candles[-1]["chop"] if candles else 50.0,
        }

        return jsonify({
            "ok": True,
            "symbol": symbol,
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
    interval = request.args.get("interval", "1h")
    limit = int(request.args.get("limit", 1000))
    limit = max(150, min(limit, 1800))

    try:
        bt_data = arena.get_coin_strategy_backtest(
            symbol=symbol,
            strategy_id=strategy_id,
            interval=interval,
            limit=limit,
        )
        return jsonify({"ok": True, "backtest": bt_data})
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 500


@app.route("/api/bot/status")
def api_bot_status() -> Any:
    ensure_system_started()
    return jsonify({"ok": True, "bot": bot.get_status(), "telegram": notifier.get_public_status()})


@app.route("/api/bot/toggle", methods=["POST"])
def api_bot_toggle() -> Any:
    status = bot.toggle_running()
    return jsonify({"ok": True, "bot": status})


@app.route("/api/bot/scan", methods=["POST"])
def api_bot_scan() -> Any:
    status = bot.scan_once()
    return jsonify({"ok": True, "bot": status})


@app.route("/api/bot/close", methods=["POST"])
def api_bot_close() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    symbol = str(payload.get("symbol", "")).upper()
    if not symbol:
        return jsonify({"ok": False, "error": "請指定要平倉的幣種代碼"}), 400
    res = bot.manual_close(symbol)
    return jsonify(res)


@app.route("/api/reoptimize", methods=["POST"])
def api_reoptimize() -> Any:
    if not _reopt_lock.acquire(blocking=False):
        return jsonify({"ok": False, "error": "系統正在執行跨時區雙盤覆盤中，請稍候..."}), 429
    try:
        payload: Dict[str, Any] = request.get_json(silent=True) or {}
        interval = str(payload.get("interval", "auto"))
        report = arena.run_full_tournament(interval=interval, portfolio_capital=100000.0)
        bot.bootstrap_from_arena()
        return jsonify({"ok": True, "report": report, "bot": bot.get_status()})
    finally:
        _reopt_lock.release()


# ===================== Telegram 即時推播設定 API =====================
@app.route("/api/telegram/status")
def api_telegram_status() -> Any:
    return jsonify({"ok": True, "telegram": notifier.get_public_status()})


@app.route("/api/telegram/config", methods=["POST"])
def api_telegram_config() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    status = notifier.save_config(
        bot_token=payload.get("bot_token"),
        chat_id=payload.get("chat_id"),
        enabled=payload.get("enabled"),
        notify_on_open=payload.get("notify_on_open"),
        notify_on_close=payload.get("notify_on_close"),
    )
    return jsonify({"ok": True, "telegram": status})


@app.route("/api/telegram/detect_chat_id", methods=["POST"])
def api_telegram_detect_chat_id() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    token = str(payload.get("bot_token", "")).strip()
    ok, msg, info = notifier.detect_chat_id(token)
    if ok and info.get("chat_id"):
        notifier.save_config(bot_token=token if token else None, chat_id=info["chat_id"], enabled=True)
    return jsonify({"ok": ok, "message": msg, "info": info, "telegram": notifier.get_public_status()})


@app.route("/api/telegram/test", methods=["POST"])
def api_telegram_test() -> Any:
    payload: Dict[str, Any] = request.get_json(silent=True) or {}
    if payload.get("bot_token") or payload.get("chat_id"):
        notifier.save_config(
            bot_token=payload.get("bot_token"),
            chat_id=payload.get("chat_id"),
            enabled=True,
        )
    ok, msg = notifier.send_test_alert()
    return jsonify({"ok": ok, "message": msg, "telegram": notifier.get_public_status()})


# 若由 Gunicorn 載入模組時自動初始化背景交易執行緒
if os.environ.get("WERKZEUG_RUN_MAIN") != "false":
    ensure_system_started()


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8588"))
    lan_ip = get_lan_ip()
    print(f"\n🚀 Crypto Quant Arena PWA 手機與桌面戰情室已啟動:")
    print(f"   • 電腦本機開啟: http://127.0.0.1:{port}")
    print(f"   • 同 Wi-Fi 手機開啟: http://{lan_ip}:{port}")
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
