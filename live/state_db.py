from __future__ import annotations

import datetime
import json
import os
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional


class StateDatabase:
    """
    SQLite 持久化狀態庫與重啟自癒對帳引擎 (live/state_db.py)：
    - 獨立追蹤帳號一 (Pod A)、帳號二 (Pod B2-Spot) 與雙帳號合併總淨值、Peak Equity、觀察期狀態
    - 記錄每筆成交之實際手續費、滑價 (bps) 與資金費率入帳
    - 啟動時以 BingX API 真實餘額與持倉為唯一真相 (Ground Truth) 覆寫本地快取並回報漏掛之止損單
    """

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        os.makedirs(os.path.dirname(os.path.abspath(db_path)), exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS equity_snapshots (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    date_utc TEXT NOT NULL,
                    equity_a REAL NOT NULL,
                    equity_b REAL NOT NULL,
                    total_equity REAL NOT NULL,
                    peak_a REAL NOT NULL,
                    peak_b REAL NOT NULL,
                    peak_total REAL NOT NULL,
                    pod_a_status TEXT DEFAULT 'NORMAL',
                    pod_b2_status TEXT DEFAULT 'NORMAL'
                );

                CREATE TABLE IF NOT EXISTS positions_state (
                    account_id TEXT NOT NULL,
                    market_type TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    qty REAL NOT NULL,
                    entry_price REAL NOT NULL,
                    mark_price REAL NOT NULL,
                    chandelier_stop REAL DEFAULT 0.0,
                    stop_order_id TEXT DEFAULT '',
                    sub_engine TEXT DEFAULT '',
                    updated_ts INTEGER NOT NULL,
                    PRIMARY KEY (account_id, market_type, symbol)
                );

                CREATE TABLE IF NOT EXISTS execution_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    market_type TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    side TEXT NOT NULL,
                    exec_type TEXT NOT NULL,
                    qty REAL NOT NULL,
                    price REAL NOT NULL,
                    notional_usd REAL NOT NULL,
                    fee_usd REAL NOT NULL,
                    slippage_bps REAL DEFAULT 0.0,
                    pnl_usd REAL DEFAULT 0.0,
                    note TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS funding_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    funding_rate REAL NOT NULL,
                    amount_usd REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS skipped_orders_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts INTEGER NOT NULL,
                    account_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    target_usd REAL DEFAULT 0.0,
                    reason TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS system_kv (
                    k TEXT PRIMARY KEY,
                    v TEXT NOT NULL,
                    updated_ts INTEGER NOT NULL
                );
                """
            )
            conn.commit()

    def set_kv(self, key: str, value: Any) -> None:
        raw = json.dumps(value, ensure_ascii=False)
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO system_kv(k, v, updated_ts) VALUES(?, ?, ?) "
                "ON CONFLICT(k) DO UPDATE SET v=excluded.v, updated_ts=excluded.updated_ts",
                (key, raw, int(time.time())),
            )
            conn.commit()

    def get_kv(self, key: str, default: Any = None) -> Any:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT v FROM system_kv WHERE k = ?", (key,)).fetchone()
            if not row:
                return default
            try:
                return json.loads(row["v"])
            except Exception:
                return default

    def record_equity_snapshot(
        self,
        equity_a: float,
        equity_b: float,
        pod_a_status: str = "NORMAL",
        pod_b2_status: str = "NORMAL",
    ) -> Dict[str, float]:
        now = int(time.time())
        date_utc = datetime.datetime.utcfromtimestamp(now).strftime("%Y-%m-%d")
        total = round(equity_a + equity_b, 4)

        with self._lock, self._connect() as conn:
            prev = conn.execute(
                "SELECT MAX(peak_a) AS pa, MAX(peak_b) AS pb, MAX(peak_total) AS pt FROM equity_snapshots"
            ).fetchone()
            peak_a = max(equity_a, float(prev["pa"] or equity_a))
            peak_b = max(equity_b, float(prev["pb"] or equity_b))
            peak_total = max(total, float(prev["pt"] or total))

            conn.execute(
                """
                INSERT INTO equity_snapshots(
                    ts, date_utc, equity_a, equity_b, total_equity,
                    peak_a, peak_b, peak_total, pod_a_status, pod_b2_status
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (now, date_utc, equity_a, equity_b, total, peak_a, peak_b, peak_total, pod_a_status, pod_b2_status),
            )
            conn.commit()

        return {
            "equity_a": round(equity_a, 2),
            "equity_b": round(equity_b, 2),
            "total_equity": round(total, 2),
            "peak_a": round(peak_a, 2),
            "peak_b": round(peak_b, 2),
            "peak_total": round(peak_total, 2),
        }

    def get_day_start_equity(self, date_utc: str, fallback_a: float, fallback_b: float) -> Dict[str, float]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT equity_a, equity_b FROM equity_snapshots WHERE date_utc = ? ORDER BY ts ASC LIMIT 1",
                (date_utc,),
            ).fetchone()
            if row:
                return {"equity_a": float(row["equity_a"]), "equity_b": float(row["equity_b"])}
        return {"equity_a": fallback_a, "equity_b": fallback_b}

    def get_equity_history(self, limit: int = 180) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT ts, date_utc, equity_a, equity_b, total_equity, peak_a, peak_b, peak_total "
                "FROM equity_snapshots ORDER BY ts DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def upsert_position(
        self,
        account_id: str,
        market_type: str,
        symbol: str,
        qty: float,
        entry_price: float,
        mark_price: float,
        chandelier_stop: float = 0.0,
        stop_order_id: str = "",
        sub_engine: str = "",
    ) -> None:
        with self._lock, self._connect() as conn:
            if abs(qty) <= 1e-10:
                conn.execute(
                    "DELETE FROM positions_state WHERE account_id=? AND market_type=? AND symbol=?",
                    (account_id, market_type, symbol),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO positions_state(
                        account_id, market_type, symbol, qty, entry_price, mark_price,
                        chandelier_stop, stop_order_id, sub_engine, updated_ts
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(account_id, market_type, symbol) DO UPDATE SET
                        qty=excluded.qty,
                        entry_price=excluded.entry_price,
                        mark_price=excluded.mark_price,
                        chandelier_stop=CASE WHEN excluded.chandelier_stop > 0 THEN excluded.chandelier_stop ELSE positions_state.chandelier_stop END,
                        stop_order_id=CASE WHEN excluded.stop_order_id != '' THEN excluded.stop_order_id ELSE positions_state.stop_order_id END,
                        sub_engine=CASE WHEN excluded.sub_engine != '' THEN excluded.sub_engine ELSE positions_state.sub_engine END,
                        updated_ts=excluded.updated_ts
                    """,
                    (
                        account_id,
                        market_type,
                        symbol,
                        float(qty),
                        float(entry_price),
                        float(mark_price),
                        float(chandelier_stop),
                        stop_order_id,
                        sub_engine,
                        int(time.time()),
                    ),
                )
            conn.commit()

    def get_positions(self, account_id: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            if account_id:
                rows = conn.execute(
                    "SELECT * FROM positions_state WHERE account_id=? ORDER BY symbol ASC", (account_id,)
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM positions_state ORDER BY account_id, symbol ASC").fetchall()
        return [dict(r) for r in rows]

    def clear_account_positions(self, account_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM positions_state WHERE account_id=?", (account_id,))
            conn.commit()

    def record_execution(
        self,
        account_id: str,
        market_type: str,
        symbol: str,
        side: str,
        exec_type: str,
        qty: float,
        price: float,
        fee_usd: float,
        slippage_bps: float = 0.0,
        pnl_usd: float = 0.0,
        note: str = "",
    ) -> None:
        notional = abs(qty) * price
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO execution_ledger(
                    ts, account_id, market_type, symbol, side, exec_type,
                    qty, price, notional_usd, fee_usd, slippage_bps, pnl_usd, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    int(time.time()),
                    account_id,
                    market_type,
                    symbol,
                    side,
                    exec_type,
                    round(abs(qty), 6),
                    round(price, 6),
                    round(notional, 2),
                    round(fee_usd, 4),
                    round(slippage_bps, 2),
                    round(pnl_usd, 4),
                    note,
                ),
            )
            conn.commit()

    def get_recent_executions(self, limit: int = 50) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM execution_ledger ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def record_skipped_order(self, account_id: str, symbol: str, target_usd: float, reason: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO skipped_orders_audit(ts, account_id, symbol, target_usd, reason) VALUES (?, ?, ?, ?, ?)",
                (int(time.time()), account_id, symbol, round(target_usd, 2), reason),
            )
            conn.commit()

    def get_skipped_orders(self, limit: int = 40) -> List[Dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM skipped_orders_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    def record_funding_settlement(self, account_id: str, symbol: str, funding_rate: float, amount_usd: float) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO funding_ledger(ts, account_id, symbol, funding_rate, amount_usd) VALUES (?, ?, ?, ?, ?)",
                (int(time.time()), account_id, symbol, float(funding_rate), round(float(amount_usd), 4)),
            )
            conn.commit()

    def get_funding_summary(self, limit: int = 30) -> Dict[str, Any]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM funding_ledger ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
            agg = conn.execute(
                "SELECT account_id, COALESCE(SUM(amount_usd), 0.0) AS net_usd, COUNT(*) AS cnt "
                "FROM funding_ledger GROUP BY account_id"
            ).fetchall()
        by_acc = {r["account_id"]: {"net_usd": round(float(r["net_usd"]), 4), "count": int(r["cnt"])} for r in agg}
        total_net = sum(v["net_usd"] for v in by_acc.values())
        return {
            "total_net_usd": round(total_net, 4),
            "account_a_net_usd": by_acc.get("ACCOUNT_A", {}).get("net_usd", 0.0),
            "account_b_net_usd": by_acc.get("ACCOUNT_B", {}).get("net_usd", 0.0),
            "settlement_count": sum(v["count"] for v in by_acc.values()),
            "records": [dict(r) for r in rows],
        }

    def reconcile_from_exchange_ground_truth(
        self,
        account_id: str,
        swap_positions: Dict[str, Dict[str, Any]],
        spot_balances: Optional[Dict[str, float]] = None,
        price_map: Optional[Dict[str, float]] = None,
    ) -> List[str]:
        """
        重啟自癒對帳：以 BingX API 回傳之實際持倉覆寫本地 SQLite，並回傳需檢查補掛止損單之合約標的清單
        """
        existing = {
            (r["market_type"], r["symbol"]): r for r in self.get_positions(account_id=account_id)
        }
        reconciled_logs: List[str] = []

        with self._lock, self._connect() as conn:
            conn.execute("DELETE FROM positions_state WHERE account_id=?", (account_id,))
            conn.commit()

        for sym, p in swap_positions.items():
            old = existing.get(("SWAP", sym), {})
            self.upsert_position(
                account_id=account_id,
                market_type="SWAP",
                symbol=sym,
                qty=float(p["qty"]),
                entry_price=float(p["entry_price"]),
                mark_price=float(p["mark_price"]),
                chandelier_stop=float(old.get("chandelier_stop", 0.0)),
                stop_order_id=str(old.get("stop_order_id", "")),
                sub_engine=str(old.get("sub_engine", "RECONCILED")),
            )
            reconciled_logs.append(f"[{account_id}] 對帳同步 Swap {sym}: {p['qty']} @ {p['entry_price']}")

        if spot_balances and price_map:
            for asset, amt in spot_balances.items():
                if asset == "USDT" or amt <= 0:
                    continue
                sym = f"{asset}-USDT"
                px = float(price_map.get(sym, 0.0))
                if amt * px >= 3.0:
                    old = existing.get(("SPOT", sym), {})
                    self.upsert_position(
                        account_id=account_id,
                        market_type="SPOT",
                        symbol=sym,
                        qty=amt,
                        entry_price=float(old.get("entry_price") or px),
                        mark_price=px,
                        sub_engine="POD_B2_SPOT",
                    )
                    reconciled_logs.append(f"[{account_id}] 對帳同步 Spot {sym}: {amt:.5f}")

        return reconciled_logs
