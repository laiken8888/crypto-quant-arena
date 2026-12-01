from __future__ import annotations

import datetime
import json
import os
import threading
import time
from typing import Any, Callable, Dict, Optional, Tuple

import requests


class BingXTelegramBot:
    """
    BingX 雙帳號運維監控與雙向指令 Telegram 機器人 (live/telegram_bot.py)：
    - 相容既有 PWA 網頁綁定介面 (`get_public_status`, `save_config`, `detect_chat_id`, `send_test_alert`)
    - 每日 UTC 00:05 推送雙帳號合併日報
    - 當雙帳號總權益 > 2,000 USDT 時，啟動 70/30 高水位棘輪抽利提醒 (Ratchet Profit-Taking)
    - 推送 14 天手動 BingX 內部 UID 零手續費劃轉建議
    - 支援 Telegram 雙向指令：`/status`、`/pods`、`/pause`、`/resume`、`/kill_all`
    """

    def __init__(self, state_dir: str, init_token: str = "", init_chat_id: str = "") -> None:
        self.state_dir = state_dir
        os.makedirs(self.state_dir, exist_ok=True)
        self.config_path = os.path.join(self.state_dir, "telegram_config.json")
        self._lock = threading.Lock()
        self._session = requests.Session()

        self.bot_token: str = init_token
        self.chat_id: str = init_chat_id
        self.enabled: bool = True
        self.notify_on_open: bool = True
        self.notify_on_close: bool = True
        self.sent_count: int = 0
        self.last_error: str = ""
        self._last_update_id: int = 0
        self._cmd_handlers: Dict[str, Callable[[], str]] = {}

        self._load_config()

    def _load_config(self) -> None:
        if not os.path.exists(self.config_path):
            return
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            self.bot_token = str(cfg.get("bot_token") or self.bot_token).strip()
            self.chat_id = str(cfg.get("chat_id") or self.chat_id).strip()
            self.enabled = bool(cfg.get("enabled", True))
            self.notify_on_open = bool(cfg.get("notify_on_open", True))
            self.notify_on_close = bool(cfg.get("notify_on_close", True))
            self.sent_count = int(cfg.get("sent_count", 0))
        except Exception:
            pass

    def register_command_handlers(self, handlers: Dict[str, Callable[[], str]]) -> None:
        self._cmd_handlers = handlers

    def save_config(
        self,
        bot_token: Optional[str] = None,
        chat_id: Optional[str] = None,
        enabled: Optional[bool] = None,
        notify_on_open: Optional[bool] = None,
        notify_on_close: Optional[bool] = None,
    ) -> Dict[str, Any]:
        with self._lock:
            if bot_token is not None and bot_token.strip() and "..." not in bot_token:
                self.bot_token = bot_token.strip()
            if chat_id is not None:
                self.chat_id = str(chat_id).strip()
            if enabled is not None:
                self.enabled = bool(enabled)
            if notify_on_open is not None:
                self.notify_on_open = bool(notify_on_open)
            if notify_on_close is not None:
                self.notify_on_close = bool(notify_on_close)
            self._persist_locked()
        return self.get_public_status()

    def _persist_locked(self) -> None:
        try:
            with open(self.config_path, "w", encoding="utf-8") as f:
                json.dump(
                    {
                        "bot_token": self.bot_token,
                        "chat_id": self.chat_id,
                        "enabled": self.enabled,
                        "notify_on_open": self.notify_on_open,
                        "notify_on_close": self.notify_on_close,
                        "sent_count": self.sent_count,
                    },
                    f,
                    ensure_ascii=False,
                    indent=2,
                )
        except Exception:
            pass

    def get_public_status(self) -> Dict[str, Any]:
        with self._lock:
            masked = ""
            if self.bot_token:
                masked = (
                    f"{self.bot_token[:6]}...{self.bot_token[-4:]}"
                    if len(self.bot_token) > 12
                    else "已設定"
                )
            return {
                "configured": bool(self.bot_token and self.chat_id),
                "has_token": bool(self.bot_token),
                "masked_token": masked,
                "chat_id": self.chat_id,
                "enabled": self.enabled,
                "notify_on_open": self.notify_on_open,
                "notify_on_close": self.notify_on_close,
                "sent_count": self.sent_count,
                "last_error": self.last_error,
                "supported_commands": ["/status", "/pods", "/pause", "/resume", "/kill_all"],
            }

    def send_html(self, html_text: str) -> Tuple[bool, str]:
        with self._lock:
            token = self.bot_token
            cid = self.chat_id
            enabled = self.enabled
        if not enabled or not token or not cid:
            return False, "Telegram 尚未啟用或未設定 Token / Chat ID"

        try:
            resp = self._session.post(
                f"https://api.telegram.org/bot{token}/sendMessage",
                json={
                    "chat_id": cid,
                    "text": html_text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
                timeout=8,
            )
            data = resp.json()
            if resp.status_code == 200 and data.get("ok"):
                with self._lock:
                    self.sent_count += 1
                    self.last_error = ""
                    self._persist_locked()
                return True, "推播成功"
            err = str(data.get("description", f"HTTP {resp.status_code}"))
            with self._lock:
                self.last_error = err
            return False, err
        except Exception as exc:
            with self._lock:
                self.last_error = str(exc)
            return False, str(exc)

    def detect_chat_id(self, temp_token: Optional[str] = None) -> Tuple[bool, str, Dict[str, Any]]:
        token = (temp_token or self.bot_token).strip()
        if not token:
            return False, "請先輸入 Telegram Bot Token", {}
        try:
            resp = self._session.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=8)
            data = resp.json()
            if not data.get("ok"):
                return False, f"Telegram API 錯誤: {data.get('description')}", {}
            results = data.get("result") or []
            for upd in reversed(results):
                msg = upd.get("message") or upd.get("channel_post") or {}
                chat = msg.get("chat") or {}
                if chat.get("id"):
                    cid = str(chat["id"])
                    title = chat.get("title") or chat.get("username") or chat.get("first_name") or "User"
                    return True, f"成功偵測對話：{title} (Chat ID: {cid})", {"chat_id": cid, "name": title}
            return False, "尚未收到對話，請先在手機 Telegram 對你的 Bot 傳送任意訊息（如 /status）再點偵測！", {}
        except Exception as exc:
            return False, f"連線失敗: {exc}", {}

    def send_test_alert(self) -> Tuple[bool, str]:
        now_tw = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        msg = (
            "🚀 <b>【BingX 雙帳號微資金實盤系統】連線成功！</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            "• <b>帳號一 (Pod A)</b>：70% 動能 3v3 對沖 + 30% 4H 突破\n"
            "• <b>帳號二 (Pod B2)</b>：1D 現貨優先 + 15% 緩衝帶混合引擎\n"
            "• <b>支援遠端指令</b>：<code>/status</code> <code>/pods</code> <code>/pause</code> <code>/resume</code> <code>/kill_all</code>\n"
            f"• <b>台北時間</b>：{now_tw} (UTC+8)"
        )
        return self.send_html(msg)

    def poll_commands_once(self) -> None:
        """輪詢並處理使用者從手機 Telegram 發送之雙向控盤指令"""
        with self._lock:
            token = self.bot_token
            allowed_chat = self.chat_id
        if not token or not self._cmd_handlers:
            return
        try:
            params: Dict[str, Any] = {"timeout": 1}
            if self._last_update_id > 0:
                params["offset"] = self._last_update_id + 1
            resp = self._session.get(f"https://api.telegram.org/bot{token}/getUpdates", params=params, timeout=5)
            if resp.status_code != 200:
                return
            for upd in resp.json().get("result") or []:
                uid = int(upd.get("update_id", 0))
                self._last_update_id = max(self._last_update_id, uid)
                msg = upd.get("message") or {}
                cid = str((msg.get("chat") or {}).get("id", ""))
                if allowed_chat and cid != allowed_chat:
                    continue
                text = str(msg.get("text", "")).strip().split("@")[0].split()[0].lower()
                if text in self._cmd_handlers:
                    reply_html = self._cmd_handlers[text]()
                    self.send_html(reply_html)
        except Exception:
            pass

    def check_ratchet_profit_alert(
        self,
        total_equity: float,
        last_ratchet_hwm: float,
        start_threshold: float = 2000.0,
        withdraw_ratio: float = 0.30,
    ) -> Optional[float]:
        """當雙帳號總權益超過 2,000 USDT 且創新高跨越 100U 階梯時，發送 70/30 高水位棘輪抽利提醒"""
        if total_equity < start_threshold:
            return None
        base_hwm = max(start_threshold, last_ratchet_hwm)
        gain_above = total_equity - base_hwm
        if gain_above < 100.0:
            return None
        lock_profit = round(gain_above * withdraw_ratio, 2)
        reinvest = round(gain_above * (1.0 - withdraw_ratio), 2)
        self.send_html(
            f"🏆 <b>【70/30 高水位棘輪抽利提醒】</b>\n"
            f"雙帳號合併總淨值已創高至 <b>${total_equity:,.2f} USDT</b>（超越前高水位 ${base_hwm:,.2f}）！\n"
            f"• 建議手動抽利落袋 (30%)：<b>${lock_profit:,.2f} USDT</b>\n"
            f"• 保留複利滾動 (70%)：<b>${reinvest:,.2f} USDT</b>"
        )
        return round(total_equity, 2)
