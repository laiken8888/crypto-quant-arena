from __future__ import annotations

import base64
import hashlib
import os
from typing import Optional

from cryptography.fernet import Fernet, InvalidToken


def _derive_fernet_key() -> bytes:
    """
    由環境變數 APP_ENCRYPTION_KEY 衍生合法的 32-byte URL-safe base64 Fernet 金鑰。
    若雲端未設定 APP_ENCRYPTION_KEY，則退回以 DASHBOARD_ADMIN_PIN 或本機預設種子衍生。
    """
    raw = (
        os.environ.get("APP_ENCRYPTION_KEY", "").strip()
        or os.environ.get("DASHBOARD_ADMIN_PIN", "").strip()
        or "snowball-a-local-default-key-change-in-prod"
    )
    digest = hashlib.sha256(raw.encode("utf-8")).digest()
    return base64.urlsafe_b64encode(digest)


def encrypt_secret(plain_text: str) -> str:
    """使用 Fernet AES 對稱加密敏感字串（如 BingX API Key / Secret）"""
    if not plain_text:
        return ""
    f = Fernet(_derive_fernet_key())
    return f.encrypt(plain_text.encode("utf-8")).decode("utf-8")


def decrypt_secret(cipher_text: str) -> str:
    """解密 Fernet 密文；若金鑰變更或密文損毀則安全回傳空字串"""
    if not cipher_text:
        return ""
    f = Fernet(_derive_fernet_key())
    try:
        return f.decrypt(cipher_text.encode("utf-8")).decode("utf-8")
    except (InvalidToken, Exception):
        return ""


def mask_secret(plain_text: str) -> str:
    """產生前端專用遮罩字串（永不回傳明文給前端）"""
    s = (plain_text or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "****"
    return f"****{s[-4:]}"
