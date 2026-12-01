from __future__ import annotations

import datetime, json, os, threading
from typing import Any, Dict, Optional, Tuple
import requests


class TelegramNotifier:
    def __init__(self, state_dir: str) -> None:
        self.state_dir = state_dir
        os.makedirs(self.state_dir, exist_ok=True)
        self.config_path = os.path.join(self.state_dir, "telegram_config.json")
        self._lock = threading.Lock()
        self._session = requests.Session()
        self.bot_token: str = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat_id: str = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self.enabled = self.notify_on_open = self.notify_on_close = True
        self.sent_count = 0
        self.last_error = self.last_sent_at = ""
        self._load_disk_config()

    def _load_disk_config(self) -> None:
        if not os.path.exists(self.config_path):
            return
        try:
            with open(self.config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
            if not self.bot_token and cfg.get("bot_token"):
                self.bot_token = str(cfg["bot_token"]).strip()
            if not self.chat_id and cfg.get("chat_id"):
                self.chat_id = str(cfg["chat_id"]).strip()
            for k in ("enabled", "notify_on_open", "notify_on_close"):
                if k in cfg:
                    setattr(self, k, bool(cfg[k]))
        except Exception:
            pass

    def save_config(self, bot_token: Optional[str] = None, chat_id: Optional[str] = None, enabled: Optional[bool] = None, notify_on_open: Optional[bool] = None, notify_on_close: Optional[bool] = None) -> Dict[str, Any]:
        with self._lock:
            if bot_token is not None and not bot_token.startswith("***"):
                self.bot_token = bot_token.strip()
            if chat_id is not None:
                self.chat_id = chat_id.strip()
            if enabled is not None:
                self.enabled = bool(enabled)
            if notify_on_open is not None:
                self.notify_on_open = bool(notify_on_open)
            if notify_on_close is not None:
                self.notify_on_close = bool(notify_on_close)
            try:
                with open(self.config_path, "w", encoding="utf-8") as f:
                    json.dump({"bot_token": self.bot_token, "chat_id": self.chat_id, "enabled": self.enabled, "notify_on_open": self.notify_on_open, "notify_on_close": self.notify_on_close}, f, ensure_ascii=False, indent=2)
            except Exception as exc:
                self.last_error = str(exc)
        return self.get_public_status()

    def is_configured(self) -> bool:
        return bool(self.bot_token and self.chat_id)

    def get_public_status(self) -> Dict[str, Any]:
        with self._lock:
            mt = f"{self.bot_token[:6]}...{self.bot_token[-4:]}" if len(self.bot_token) > 10 else ("***已設定***" if self.bot_token else "")
            return {"configured": bool(self.bot_token and self.chat_id), "enabled": self.enabled, "masked_token": mt, "chat_id": self.chat_id, "notify_on_open": self.notify_on_open, "notify_on_close": self.notify_on_close, "sent_count": self.sent_count, "last_sent_at": self.last_sent_at, "last_error": self.last_error}

    def detect_chat_id(self, candidate_token: str = "") -> Tuple[bool, str, Dict[str, Any]]:
        token = (candidate_token.strip() if candidate_token and not candidate_token.startswith("***") else "") or self.bot_token
        if not token:
            return False, "請先輸入從 @BotFather 取得的 Bot Token", {}
        try:
            data = self._session.get(f"https://api.telegram.org/bot{token}/getUpdates", timeout=10).json()
            if not data.get("ok"):
                return False, f"Telegram API 錯誤: {data.get('description', '')}", {}
            for upd in reversed(data.get("result") or []):
                chat = (upd.get("message") or upd.get("channel_post") or {}).get("chat") or {}
                if chat.get("id") is not None:
                    title = chat.get("title") or chat.get("username") or chat.get("first_name") or "User"
                    return True, f"成功偵測到對話：{title} (Chat ID: {chat['id']})", {"chat_id": str(chat["id"]), "chat_title": str(title)}
            return False, "尚未收到對話紀錄！請先在 Telegram 對你的機器人傳一句「hi」再試。", {}
        except Exception as exc:
            return False, f"連線失敗: {exc}", {}

    def send_message_sync(self, html_text: str) -> Tuple[bool, str]:
        with self._lock:
            token, chat_id = self.bot_token, self.chat_id
            if not token or not chat_id:
                return False, "尚未設定 Bot Token 或 Chat ID"
        try:
            data = self._session.post(f"https://api.telegram.org/bot{token}/sendMessage", json={"chat_id": chat_id, "text": html_text, "parse_mode": "HTML", "disable_web_page_preview": True}, timeout=10).json()
            with self._lock:
                if data.get("ok"):
                    self.sent_count += 1
                    self.last_sent_at = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
                    self.last_error = ""
                    return True, "推播發送成功！"
                self.last_error = str(data.get("description", "發送失敗"))
                return False, f"發送失敗: {self.last_error}"
        except Exception as exc:
            return False, f"發送例外: {exc}"

    def send_async(self, html_text: str) -> None:
        if self.enabled and self.is_configured():
            threading.Thread(target=self.send_message_sync, args=(html_text,), daemon=True).start()

    def send_test_alert(self) -> Tuple[bool, str]:
        now_tw = (datetime.datetime.utcnow() + datetime.timedelta(hours=8)).strftime("%Y-%m-%d %H:%M:%S")
        return self.send_message_sync(f"🚀 <b>【Crypto Quant Arena 24h 雲端戰情室】連線成功！</b>\n• 模式：🔥趨勢盤 ⇄ ⚖️盤整盤 自動切換\n• 時間：{now_tw} (UTC+8)")

    def notify_open_position(self, pos: Dict[str, Any]) -> None:
        if self.enabled and self.notify_on_open and self.is_configured():
            self.send_async(f"⚡ <b>【雙盤進場】{pos['symbol']} ({pos['side']})</b>\n• 策略：{pos.get('regime_mode','')} · <code>{pos.get('strategy_name','')}@{pos.get('interval','')}</code>\n• 進場：<code>${pos['entry_price']}</code> | 停損：<code>${pos['stop_loss']}</code> | 停利：<code>${pos['take_profit']}</code>\n• 依據：{pos.get('reason','')}")

    def notify_close_position(self, closed_rec: Dict[str, Any], total_equity: float) -> None:
        if self.enabled and self.notify_on_close and self.is_configured():
            pnl_usd, pnl_pct = float(closed_rec.get("realized_pnl_usd", 0.0)), float(closed_rec.get("realized_pnl_pct", 0.0))
            self.send_async(f"{'💰' if pnl_usd >= 0 else '🛡️'} <b>【部位出場】{closed_rec['symbol']}</b>\n• 損益：<b>{pnl_usd:+.2f} USDT ({pnl_pct:+.2f}%)</b>\n• 原因：{closed_rec.get('exit_reason','')}\n• 總淨值：<code>${total_equity:,.2f}</code>")
