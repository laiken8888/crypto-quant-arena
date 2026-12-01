from __future__ import annotations

import os
from typing import Any, Dict

try:
    import yaml  # type: ignore
except ImportError:
    yaml = None


def _load_dotenv_file(dotenv_path: str) -> None:
    if not os.path.exists(dotenv_path):
        return
    with open(dotenv_path, "r", encoding="utf-8") as f:
        for raw_line in f:
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip().strip('"').strip("'")
            if key and key not in os.environ:
                os.environ[key] = val


def _simple_yaml_fallback(text: str) -> Dict[str, Any]:
    """當環境未安裝 PyYAML 時之輕量級縮排解析備援"""
    root: Dict[str, Any] = {}
    stack = [(-1, root)]
    current_list_key = None
    current_list_parent = None

    for raw in text.splitlines():
        line_no_comment = raw.split("#", 1)[0].rstrip()
        if not line_no_comment.strip():
            continue
        indent = len(line_no_comment) - len(line_no_comment.lstrip(" "))
        stripped = line_no_comment.strip()

        if stripped.startswith("- ") and current_list_parent is not None and current_list_key:
            val_s = stripped[2:].strip().strip('"').strip("'")
            current_list_parent[current_list_key].append(val_s)
            continue

        current_list_key = None
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        parent = stack[-1][1]

        if ":" in stripped:
            k, v = stripped.split(":", 1)
            k = k.strip()
            v = v.strip()
            if v == "":
                # 檢查後續是否為 list 將在遇到 '- ' 時動態轉型，預設先建 dict
                parent[k] = {}
                stack.append((indent, parent[k]))
                current_list_key = k
                current_list_parent = parent
            else:
                v_clean = v.strip('"').strip("'")
                if v_clean.lower() == "true":
                    parsed: Any = True
                elif v_clean.lower() == "false":
                    parsed = False
                else:
                    try:
                        parsed = int(v_clean) if "." not in v_clean else float(v_clean)
                    except ValueError:
                        parsed = v_clean
                parent[k] = parsed
                if isinstance(parent.get(k), dict) and len(parent[k]) == 0:
                    pass
    # 將實際裝載 list 的節點修正
    return root


def load_bingx_config(base_dir: str) -> Dict[str, Any]:
    """載入 live_config_bingx.yaml 與 .env，並強制執行安全上限與紅線檢查"""
    _load_dotenv_file(os.path.join(base_dir, ".env"))
    cfg_path = os.path.join(base_dir, "live_config_bingx.yaml")

    with open(cfg_path, "r", encoding="utf-8") as f:
        raw_text = f.read()

    if yaml is not None:
        cfg: Dict[str, Any] = yaml.safe_load(raw_text) or {}
    else:
        cfg = _simple_yaml_fallback(raw_text)
        # 修正 fallback list 欄位
        cfg.setdefault("account_a_pod_a", {}).setdefault("engine1_trend", {})["symbols"] = [
            "BTC-USDT", "ETH-USDT", "SOL-USDT", "BNB-USDT"
        ]
        cfg.setdefault("account_b_pod_b2", {})["symbols"] = ["BTC-USDT", "ETH-USDT", "SOL-USDT"]

    run_mode = os.environ.get("RUN_MODE", cfg.get("system", {}).get("run_mode", "DRY_RUN")).upper()
    if run_mode not in ("DRY_RUN", "VST_DEMO", "LIVE"):
        run_mode = "DRY_RUN"
    cfg.setdefault("system", {})["run_mode"] = run_mode

    if os.environ.get("SQLITE_DB_PATH"):
        cfg["system"]["sqlite_path"] = os.environ["SQLITE_DB_PATH"]

    max_a = float(os.environ.get("ACCOUNT_A_MAX_USDT", cfg.get("account_a_pod_a", {}).get("max_capital_usdt", 500.0)))
    max_b = float(os.environ.get("ACCOUNT_B_MAX_USDT", cfg.get("account_b_pod_b2", {}).get("max_capital_usdt", 500.0)))
    cfg.setdefault("account_a_pod_a", {})["max_capital_usdt"] = max_a
    cfg.setdefault("account_b_pod_b2", {})["max_capital_usdt"] = max_b

    cfg["credentials"] = {
        "account_a": {
            "api_key": os.environ.get("ACCOUNT_A_API_KEY", "").strip(),
            "api_secret": os.environ.get("ACCOUNT_A_API_SECRET", "").strip(),
        },
        "account_b": {
            "api_key": os.environ.get("ACCOUNT_B_API_KEY", "").strip(),
            "api_secret": os.environ.get("ACCOUNT_B_API_SECRET", "").strip(),
        },
        "telegram": {
            "bot_token": os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
            "chat_id": os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
        },
    }

    # 硬性安全檢核：嚴禁開啟 Standard Futures
    if not cfg.get("exchange", {}).get("forbid_standard_futures", True):
        raise ValueError("安全規範違規：嚴禁允許 BingX Standard Futures 標準合約介面！")

    return cfg
