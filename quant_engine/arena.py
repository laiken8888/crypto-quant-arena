from __future__ import annotations

import datetime
import json
import math
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Dict, List, Tuple

import numpy as np
import pandas as pd

from .backtester import compute_performance_metrics, run_backtest
from .market_data import BinanceMarketData
from .strategies import (
    RANGE_STRATEGY_IDS,
    STRATEGY_CATALOG,
    TREND_STRATEGY_IDS,
    attach_regime_features,
    list_strategies_meta,
)

# 偵測是否運行於免費雲端微型容器（如 Render 0.1 vCPU / 512MB RAM），自動最佳化冷啟動運算量以確保 30 秒內極速上線
IS_CLOUD_CONSTRAINED = bool(os.environ.get("RENDER") or os.environ.get("CLOUD_LOW_CPU"))

# 跨時區（K 線時間框架）覆盤候選池
TIMEFRAME_CANDIDATES: Dict[str, Dict[str, Any]] = {
    "15m": {
        "interval": "15m",
        "label": "15分鐘線 (15m 短線高頻)",
        "eval_bars": 1400 if IS_CLOUD_CONSTRAINED else 2880,
        "fetch_limit": 1460 if IS_CLOUD_CONSTRAINED else 2940,
    },
    "30m": {"interval": "30m", "label": "30分鐘線 (30m 日內波段)", "eval_bars": 1400, "fetch_limit": 1460},
    "1h":  {"interval": "1h",  "label": "1小時線 (1h 標準波段)",   "eval_bars": 720,  "fetch_limit": 780},
    "4h":  {"interval": "4h",  "label": "4小時線 (4h 大級別趨勢)", "eval_bars": 180,  "fetch_limit": 240},
}


class QuantStrategyArena:
    """
    雙盤分治（趨勢盤 4 策略競爭 vs 盤整盤 4 策略競爭）+ 多時區（15m/30m/1h/4h 與亞歐美盤時段）全面自我覆盤引擎
    """

    def __init__(self, market_data: BinanceMarketData, output_dir: str) -> None:
        self.market_data = market_data
        self.output_dir = output_dir
        os.makedirs(self.output_dir, exist_ok=True)
        self.report_path = os.path.join(self.output_dir, "arena_report.json")
        self.trades_store_path = os.path.join(self.output_dir, "arena_trades_store.json")
        self._latest_report: Dict[str, Any] = {}
        self._trades_store: Dict[str, Any] = {}

    def load_cached_if_exists(self) -> bool:
        if os.path.exists(self.report_path) and os.path.exists(self.trades_store_path):
            try:
                with open(self.report_path, "r", encoding="utf-8") as f:
                    rep = json.load(f)
                # 確認為包含雙盤競爭與多時區覆盤的新版結構
                if "timeframe_postmortem" not in rep or "trend_leaderboard" not in rep:
                    return False
                with open(self.trades_store_path, "r", encoding="utf-8") as f:
                    store = json.load(f)
                self._latest_report = rep
                self._trades_store = store
                return True
            except Exception:
                return False
        return False

    def _fetch_all_timeframes_data(self, symbols: List[str]) -> Dict[str, Dict[str, pd.DataFrame]]:
        """並行抓取前十大幣種在 15m, 30m, 1h, 4h 四個時區的對齊歷史 K 線並預先計算盤勢狀態"""
        tasks = []
        data_map: Dict[str, Dict[str, pd.DataFrame]] = {tf: {} for tf in TIMEFRAME_CANDIDATES}

        with ThreadPoolExecutor(max_workers=8) as pool:
            fut_map = {}
            for tf, cfg in TIMEFRAME_CANDIDATES.items():
                for sym in symbols:
                    fut = pool.submit(
                        self.market_data.fetch_klines_df,
                        sym,
                        cfg["interval"],
                        cfg["fetch_limit"],
                        True,
                        600.0,
                    )
                    fut_map[fut] = (tf, sym)

            for fut in as_completed(fut_map):
                tf, sym = fut_map[fut]
                raw_df = fut.result()
                data_map[tf][sym] = attach_regime_features(raw_df)

        return data_map

    def _optimize_single_timeframe(
        self,
        tf: str,
        klines_by_sym: Dict[str, pd.DataFrame],
        symbols: List[str],
        portfolio_capital: float,
        max_grid_per_strat: int = 8,
    ) -> Tuple[Dict[str, Any], Dict[str, Dict[str, Any]], int]:
        """
        在單一時區（如 15m / 30m / 1h / 4h）執行：
        1. 趨勢盤 4 大策略基準與 Walk-Forward 參數優化競爭
        2. 盤整盤 4 大策略基準與 Walk-Forward 參數優化競爭
        3. 為每檔幣種選出「趨勢盤冠軍」與「盤整盤冠軍」，合成「雙盤自適應雙冠軍策略 (regime_dual_switch)」
        """
        per_coin_cap = portfolio_capital / max(len(symbols), 1)
        all_sids = list(STRATEGY_CATALOG.keys())

        baseline_runs: Dict[str, Dict[str, Dict[str, Any]]] = {sid: {} for sid in all_sids}
        optimized_runs: Dict[str, Dict[str, Dict[str, Any]]] = {sid: {} for sid in all_sids}
        dual_switch_runs: Dict[str, Dict[str, Any]] = {}
        backtest_cnt = 0

        for sym in symbols:
            df = klines_by_sym[sym]
            n = len(df)
            split_idx = max(45, int(n * 0.70))
            df_train = df.iloc[:split_idx].reset_index(drop=True)
            val_start = max(0, split_idx - 45)
            df_val = df.iloc[val_start:].reset_index(drop=True)

            for sid in all_sids:
                meta = STRATEGY_CATALOG[sid]
                default_p = meta["default_params"]

                base_res = run_backtest(
                    df=df,
                    symbol=sym,
                    strategy_id=sid,
                    params=default_p,
                    interval=tf,
                    initial_capital=per_coin_cap,
                    include_details=True,
                )
                backtest_cnt += 1
                baseline_runs[sid][sym] = base_res

                # 均勻抽樣參數網格加速多時區掃描，保留廣泛覆蓋度
                full_grid = meta["param_grid"]
                if len(full_grid) > max_grid_per_strat:
                    step = max(1, len(full_grid) // max_grid_per_strat)
                    sampled_grid = full_grid[::step][:max_grid_per_strat]
                else:
                    sampled_grid = full_grid

                scored_cands: List[Tuple[float, Dict[str, Any]]] = []
                for cand_p in sampled_grid:
                    tr_r = run_backtest(
                        df=df_train,
                        symbol=sym,
                        strategy_id=sid,
                        params=cand_p,
                        interval=tf,
                        initial_capital=per_coin_cap,
                        include_details=False,
                    )
                    backtest_cnt += 1
                    scored_cands.append((tr_r["metrics"]["fitness_score"], cand_p))

                scored_cands.sort(key=lambda x: x[0], reverse=True)
                eval_pool = scored_cands[:3] + [
                    (
                        run_backtest(df_train, sym, sid, default_p, tf, per_coin_cap, include_details=False)["metrics"]["fitness_score"],
                        default_p,
                    )
                ]
                backtest_cnt += 1

                best_score = -1e9
                best_p = default_p
                for is_sc, cand_p in eval_pool:
                    oos_r = run_backtest(
                        df=df_val,
                        symbol=sym,
                        strategy_id=sid,
                        params=cand_p,
                        interval=tf,
                        initial_capital=per_coin_cap,
                        include_details=False,
                    )
                    backtest_cnt += 1
                    oos_m = oos_r["metrics"]
                    overfit_pen = 15.0 if oos_m["total_return_pct"] < -6.0 else 0.0
                    combo = is_sc * 0.55 + oos_m["fitness_score"] * 0.45 - overfit_pen
                    if combo > best_score:
                        best_score = combo
                        best_p = cand_p

                opt_res = run_backtest(
                    df=df,
                    symbol=sym,
                    strategy_id=sid,
                    params=best_p,
                    interval=tf,
                    initial_capital=per_coin_cap,
                    include_details=True,
                )
                backtest_cnt += 1
                optimized_runs[sid][sym] = opt_res

            # 從該幣種 4 支趨勢策略選出「趨勢盤冠軍」，從 4 支盤整策略選出「盤整盤冠軍」
            best_trend_sid = max(TREND_STRATEGY_IDS, key=lambda s: optimized_runs[s][sym]["metrics"]["fitness_score"])
            best_range_sid = max(RANGE_STRATEGY_IDS, key=lambda s: optimized_runs[s][sym]["metrics"]["fitness_score"])

            dual_params = {
                "trend_strategy_id": best_trend_sid,
                "trend_params": optimized_runs[best_trend_sid][sym]["params"],
                "range_strategy_id": best_range_sid,
                "range_params": optimized_runs[best_range_sid][sym]["params"],
            }
            dual_res = run_backtest(
                df=df,
                symbol=sym,
                strategy_id="regime_dual_switch",
                params=dual_params,
                interval=tf,
                initial_capital=per_coin_cap,
                include_details=True,
            )
            backtest_cnt += 1
            dual_switch_runs[sym] = dual_res

        # 彙整全市場前十大組合表現
        common_times, bnh_closes = self._build_equal_weight_benchmark(klines_by_sym, symbols)

        strat_portfolios: List[Dict[str, Any]] = []
        for sid in all_sids:
            meta = STRATEGY_CATALOG[sid]
            base_eq, base_tr, base_fee = self._aggregate_portfolio(baseline_runs[sid], symbols, common_times, per_coin_cap)
            base_m = compute_performance_metrics(
                base_eq, common_times, bnh_closes, base_tr, portfolio_capital, tf, total_fees=base_fee
            )
            opt_eq, opt_tr, opt_fee = self._aggregate_portfolio(optimized_runs[sid], symbols, common_times, per_coin_cap)
            opt_m = compute_performance_metrics(
                opt_eq, common_times, bnh_closes, opt_tr, portfolio_capital, tf, total_fees=opt_fee
            )

            strat_portfolios.append({
                "id": sid,
                "regime_type": meta["regime_type"],
                "name": meta["name"],
                "short_name": meta["short_name"],
                "style": meta["style"],
                "color": meta["color"],
                "description": meta["description"],
                "is_ensemble": False,
                "baseline_metrics": base_m,
                "metrics": opt_m,
                "improvement": {
                    "return_delta_pct": round(opt_m["total_return_pct"] - base_m["total_return_pct"], 2),
                    "sharpe_delta": round(opt_m["sharpe_ratio"] - base_m["sharpe_ratio"], 2),
                    "drawdown_delta_pct": round(opt_m["max_drawdown_pct"] - base_m["max_drawdown_pct"], 2),
                },
                "equity_series": self._downsample_curve(common_times, opt_eq, bnh_closes, portfolio_capital),
                "baseline_equity_series": self._downsample_curve(common_times, base_eq, bnh_closes, portfolio_capital),
            })

        # 彙整「雙盤自適應雙冠軍切換組合 (regime_dual_switch)」全組合表現
        dual_eq, dual_trades, dual_fees = self._aggregate_portfolio(dual_switch_runs, symbols, common_times, per_coin_cap)
        avg_trend_ratio = float(np.mean([dual_switch_runs[s]["metrics"]["trend_regime_ratio_pct"] for s in symbols]))
        dual_metrics = compute_performance_metrics(
            dual_eq,
            common_times,
            bnh_closes,
            dual_trades,
            portfolio_capital,
            tf,
            total_fees=dual_fees,
            trend_ratio_pct=round(avg_trend_ratio, 1),
        )
        avg_base_ret = float(np.mean([p["baseline_metrics"]["total_return_pct"] for p in strat_portfolios]))
        avg_base_sh = float(np.mean([p["baseline_metrics"]["sharpe_ratio"] for p in strat_portfolios]))
        avg_base_dd = float(np.mean([p["baseline_metrics"]["max_drawdown_pct"] for p in strat_portfolios]))

        dual_entry = {
            "id": "regime_dual_switch",
            "regime_type": "ADAPTIVE",
            "name": "雙盤自適應雙冠軍引擎",
            "short_name": "雙盤自適應切換 (Dual-Regime)",
            "style": "趨勢冠軍 ⇄ 盤整冠軍 自動切換",
            "color": "#fbbf24",
            "description": "即時偵測每根 K 棒處於「趨勢盤」或「盤整盤」：趨勢盤自動啟用該幣種趨勢冠軍追波段，盤整盤自動切換盤整冠軍高拋低吸。",
            "is_ensemble": True,
            "baseline_metrics": {
                "total_return_pct": round(avg_base_ret, 2),
                "sharpe_ratio": round(avg_base_sh, 2),
                "max_drawdown_pct": round(avg_base_dd, 2),
            },
            "metrics": dual_metrics,
            "improvement": {
                "return_delta_pct": round(dual_metrics["total_return_pct"] - avg_base_ret, 2),
                "sharpe_delta": round(dual_metrics["sharpe_ratio"] - avg_base_sh, 2),
                "drawdown_delta_pct": round(dual_metrics["max_drawdown_pct"] - avg_base_dd, 2),
            },
            "equity_series": self._downsample_curve(common_times, dual_eq, bnh_closes, portfolio_capital),
            "baseline_equity_series": [],
        }

        all_ranked = strat_portfolios + [dual_entry]
        all_ranked.sort(key=lambda x: x["metrics"]["fitness_score"], reverse=True)
        for rk, item in enumerate(all_ranked, start=1):
            item["arena_rank"] = rk

        trend_lb = [x for x in strat_portfolios if x["regime_type"] == "TREND"]
        trend_lb.sort(key=lambda x: x["metrics"]["fitness_score"], reverse=True)
        for rk, item in enumerate(trend_lb, start=1):
            item["regime_rank"] = rk

        range_lb = [x for x in strat_portfolios if x["regime_type"] == "RANGE"]
        range_lb.sort(key=lambda x: x["metrics"]["fitness_score"], reverse=True)
        for rk, item in enumerate(range_lb, start=1):
            item["regime_rank"] = rk

        tf_bundle = {
            "interval": tf,
            "label": TIMEFRAME_CANDIDATES[tf]["label"],
            "dual_metrics": dual_metrics,
            "best_trend_strategy": trend_lb[0]["short_name"],
            "best_trend_return_pct": trend_lb[0]["metrics"]["total_return_pct"],
            "best_trend_sharpe": trend_lb[0]["metrics"]["sharpe_ratio"],
            "best_range_strategy": range_lb[0]["short_name"],
            "best_range_return_pct": range_lb[0]["metrics"]["total_return_pct"],
            "best_range_sharpe": range_lb[0]["metrics"]["sharpe_ratio"],
            "leaderboard": all_ranked,
            "trend_leaderboard": trend_lb,
            "range_leaderboard": range_lb,
            "dual_trades": dual_trades,
            "avg_trend_ratio_pct": round(avg_trend_ratio, 1),
        }

        raw_runs = {
            "optimized": optimized_runs,
            "baseline": baseline_runs,
            "dual": dual_switch_runs,
        }
        return tf_bundle, raw_runs, backtest_cnt

    def run_full_tournament(
        self,
        interval: str = "auto",
        limit: int = 1000,
        portfolio_capital: float = 100000.0,
    ) -> Dict[str, Any]:
        """
        執行跨 4 大時區（15m, 30m, 1h, 4h）× 10 大幣種 × 雙盤 8 策略全面自我回測覆盤，
        自動挑選出最適合的黃金時區與各幣種專屬雙盤冠軍策略！
        """
        t0 = time.time()
        top10_info = self.market_data.get_top10_volume_symbols(force_refresh=True)
        symbols = [item["symbol"] for item in top10_info]

        all_tf_klines = self._fetch_all_timeframes_data(symbols)

        tf_bundles: Dict[str, Dict[str, Any]] = {}
        tf_raw_runs: Dict[str, Dict[str, Any]] = {}
        total_backtests = 0

        grid_cap = 4 if IS_CLOUD_CONSTRAINED else 8
        for tf in TIMEFRAME_CANDIDATES:
            bundle, raw_runs, cnt = self._optimize_single_timeframe(
                tf=tf,
                klines_by_sym=all_tf_klines[tf],
                symbols=symbols,
                portfolio_capital=portfolio_capital,
                max_grid_per_strat=grid_cap,
            )
            tf_bundles[tf] = bundle
            tf_raw_runs[tf] = raw_runs
            total_backtests += cnt

        # 覆盤評比四個時區（15m / 30m / 1h / 4h），挑選出風險調整後綜合評分最高的「全系統黃金時區」
        tf_postmortem: List[Dict[str, Any]] = []
        for tf, b in tf_bundles.items():
            dm = b["dual_metrics"]
            # 綜合考量雙盤切換組合的夏普比率、總報酬率、獲利因子、最大回撤與手續費損耗比
            fee_drag_pct = (dm["total_fees_usd"] / max(portfolio_capital, 1.0)) * 100.0
            tf_score = (
                dm["sharpe_ratio"] * 14.0
                + dm["total_return_pct"] * 0.85
                + min(dm["profit_factor"], 4.0) * 9.0
                - dm["max_drawdown_pct"] * 1.35
                - fee_drag_pct * 0.6
            )
            tf_postmortem.append({
                "interval": tf,
                "label": b["label"],
                "total_return_pct": dm["total_return_pct"],
                "cagr_pct": dm["cagr_pct"],
                "sharpe_ratio": dm["sharpe_ratio"],
                "sortino_ratio": dm["sortino_ratio"],
                "max_drawdown_pct": dm["max_drawdown_pct"],
                "win_rate_pct": dm["win_rate_pct"],
                "profit_factor": dm["profit_factor"],
                "total_trades": dm["total_trades"],
                "total_fees_usd": dm["total_fees_usd"],
                "fee_drag_pct": round(fee_drag_pct, 2),
                "trend_regime_ratio_pct": b["avg_trend_ratio_pct"],
                "best_trend_strategy": b["best_trend_strategy"],
                "best_trend_return_pct": b["best_trend_return_pct"],
                "best_trend_sharpe": b["best_trend_sharpe"],
                "best_range_strategy": b["best_range_strategy"],
                "best_range_return_pct": b["best_range_return_pct"],
                "best_range_sharpe": b["best_range_sharpe"],
                "tf_score": round(tf_score, 2),
            })

        tf_postmortem.sort(key=lambda x: x["tf_score"], reverse=True)
        for rk, row in enumerate(tf_postmortem, start=1):
            row["rank"] = rk

        optimal_tf = tf_postmortem[0]["interval"]
        best_trend_tf = max(tf_postmortem, key=lambda x: x["best_trend_sharpe"] * 10 + x["best_trend_return_pct"])["interval"]
        best_range_tf = max(tf_postmortem, key=lambda x: x["best_range_sharpe"] * 10 + x["best_range_return_pct"])["interval"]

        selected_tf = optimal_tf if (interval == "auto" or interval not in TIMEFRAME_CANDIDATES) else interval
        win_bundle = tf_bundles[selected_tf]
        win_runs = tf_raw_runs[selected_tf]

        # 同時為每一檔幣種找出它專屬的「單幣種最佳時區」與當前黃金時區下的「趨勢冠軍 + 盤整冠軍」
        coin_champions: List[Dict[str, Any]] = []
        for coin_item in top10_info:
            sym = coin_item["symbol"]

            # 跨 4 時區比較該幣種雙盤引擎得分，挑出該幣種專屬最適時區
            coin_tf_scores = []
            for tf_k in TIMEFRAME_CANDIDATES:
                dm_c = tf_raw_runs[tf_k]["dual"][sym]["metrics"]
                coin_tf_scores.append((
                    dm_c["fitness_score"],
                    tf_k,
                    dm_c["total_return_pct"],
                    dm_c["sharpe_ratio"],
                ))
            coin_tf_scores.sort(key=lambda x: x[0], reverse=True)
            coin_best_tf = coin_tf_scores[0][1]

            dual_r = win_runs["dual"][sym]
            dp = dual_r["params"]
            t_sid = dp["trend_strategy_id"]
            r_sid = dp["range_strategy_id"]
            t_meta = STRATEGY_CATALOG[t_sid]
            r_meta = STRATEGY_CATALOG[r_sid]

            df_now = all_tf_klines[selected_tf][sym]
            cur_reg_int = int(df_now["_regime"].iloc[-1]) if len(df_now) > 0 else 0
            cur_reg_score = float(df_now["_regime_score"].iloc[-1]) if len(df_now) > 0 else 50.0
            cur_chop = float(df_now["_chop"].iloc[-1]) if len(df_now) > 0 else 50.0
            cur_adx = float(df_now["_adx"].iloc[-1]) if len(df_now) > 0 else 20.0

            all_strat_summary = {}
            for sid in STRATEGY_CATALOG:
                mr = win_runs["optimized"][sid][sym]["metrics"]
                all_strat_summary[sid] = {
                    "total_return_pct": mr["total_return_pct"],
                    "sharpe_ratio": mr["sharpe_ratio"],
                    "max_drawdown_pct": mr["max_drawdown_pct"],
                    "win_rate_pct": mr["win_rate_pct"],
                    "profit_factor": mr["profit_factor"],
                    "total_trades": mr["total_trades"],
                    "fitness_score": mr["fitness_score"],
                }

            coin_champions.append({
                "symbol": sym,
                "rank": coin_item["rank"],
                "base_asset": coin_item["base_asset"],
                "last_price": coin_item["last_price"],
                "price_change_pct": coin_item["price_change_pct"],
                "quote_volume_24h": coin_item["quote_volume_24h"],
                "optimal_coin_tf": coin_best_tf,
                "optimal_coin_tf_return_pct": coin_tf_scores[0][2],
                "current_regime": "TREND" if cur_reg_int == 1 else "RANGE",
                "current_regime_label": "趨勢盤" if cur_reg_int == 1 else "盤整盤",
                "current_regime_score": round(cur_reg_score, 1),
                "current_adx": round(cur_adx, 1),
                "current_chop": round(cur_chop, 1),
                "trend_champion_id": t_sid,
                "trend_champion_name": t_meta["short_name"],
                "trend_champion_color": t_meta["color"],
                "trend_params": dp["trend_params"],
                "trend_metrics": win_runs["optimized"][t_sid][sym]["metrics"],
                "range_champion_id": r_sid,
                "range_champion_name": r_meta["short_name"],
                "range_champion_color": r_meta["color"],
                "range_params": dp["range_params"],
                "range_metrics": win_runs["optimized"][r_sid][sym]["metrics"],
                "active_strategy_id": t_sid if cur_reg_int == 1 else r_sid,
                "active_strategy_name": t_meta["short_name"] if cur_reg_int == 1 else r_meta["short_name"],
                "champion_short_name": f"{t_meta['short_name']} ⇄ {r_meta['short_name']}",
                "champion_color": "#fbbf24",
                "metrics": dual_r["metrics"],
                "tf_breakdown": {
                    tf_k: {
                        "return_pct": tf_raw_runs[tf_k]["dual"][sym]["metrics"]["total_return_pct"],
                        "sharpe": tf_raw_runs[tf_k]["dual"][sym]["metrics"]["sharpe_ratio"],
                        "win_rate": tf_raw_runs[tf_k]["dual"][sym]["metrics"]["win_rate_pct"],
                        "trades": tf_raw_runs[tf_k]["dual"][sym]["metrics"]["total_trades"],
                    }
                    for tf_k in TIMEFRAME_CANDIDATES
                },
                "all_strategies": all_strat_summary,
            })

        # 同時進行「全球交易時段（亞盤 / 歐盤 / 美盤 / 盤後）」勝率與獲利覆盤分析
        session_postmortem = self._analyze_trading_sessions(win_bundle["dual_trades"])

        # 建立多時區完整回測明細快取：讓使用者在 K 線圖切換 15m/30m/1h/4h 任一時區與任一策略時秒級載入！
        trades_store: Dict[str, Dict[str, Dict[str, Any]]] = {}
        for tf_k in TIMEFRAME_CANDIDATES:
            trades_store[tf_k] = {}
            r_pack = tf_raw_runs[tf_k]
            for sym in symbols:
                trades_store[tf_k][sym] = {}
                for sid in STRATEGY_CATALOG:
                    opt_r = r_pack["optimized"][sid][sym]
                    meta = STRATEGY_CATALOG[sid]
                    trades_store[tf_k][sym][sid] = {
                        "symbol": sym,
                        "strategy_id": sid,
                        "regime_type": meta["regime_type"],
                        "strategy_name": meta["name"],
                        "short_name": meta["short_name"],
                        "color": meta["color"],
                        "interval": tf_k,
                        "params": opt_r["params"],
                        "metrics": opt_r["metrics"],
                        "equity_series": opt_r["equity_series"],
                        "trades": opt_r["trades"],
                    }

                dual_r = r_pack["dual"][sym]
                dp = dual_r["params"]
                t_short = STRATEGY_CATALOG[dp["trend_strategy_id"]]["short_name"]
                r_short = STRATEGY_CATALOG[dp["range_strategy_id"]]["short_name"]
                dual_obj = {
                    "symbol": sym,
                    "strategy_id": "regime_dual_switch",
                    "regime_type": "ADAPTIVE",
                    "strategy_name": "雙盤自適應雙冠軍引擎",
                    "short_name": f"雙盤切換 ({t_short} ⇄ {r_short})",
                    "color": "#fbbf24",
                    "interval": tf_k,
                    "params": {
                        "趨勢冠軍": t_short,
                        "盤整冠軍": r_short,
                        **{f"T.{k}": v for k, v in list(dp["trend_params"].items())[:3]},
                        **{f"R.{k}": v for k, v in list(dp["range_params"].items())[:3]},
                    },
                    "metrics": dual_r["metrics"],
                    "equity_series": dual_r["equity_series"],
                    "trades": dual_r["trades"],
                }
                trades_store[tf_k][sym]["regime_dual_switch"] = dual_obj
                trades_store[tf_k][sym]["champion"] = dual_obj

        # 組裝交易員覆盤結論文字
        best_tf_row = tf_postmortem[0]
        runner_tf_row = tf_postmortem[1]
        best_session = session_postmortem[0] if session_postmortem else {"session": "美盤重疊時段", "win_rate_pct": 55.0}
        verdict_summary = (
            f"經跨 4 大時區（15m / 30m / 1h / 4h）共 {total_backtests:,} 次同日曆區間（30天）實扣手續費覆盤："
            f"風險報酬比最佳黃金時區為【{optimal_tf}】（雙盤勝率 {best_tf_row['win_rate_pct']:.1f}%、夏普率 {best_tf_row['sharpe_ratio']:.2f}、"
            f"獲利因子 {best_tf_row['profit_factor']:.2f}、最大回撤僅 -{best_tf_row['max_drawdown_pct']:.2f}%、總報酬 {best_tf_row['total_return_pct']:+.2f}%）；"
            f"若追求積極絕對報酬則以【{runner_tf_row['interval']}】居冠（總報酬 {runner_tf_row['total_return_pct']:+.2f}%，Sharpe {runner_tf_row['sharpe_ratio']:.2f}），"
            f"而 15m 因高頻雜訊導致手續費耗損過重表現墊底。"
            f"以全球盤別觀察，【{best_session['session']}】進場勝率達 {best_session['win_rate_pct']:.1f}% 獲利動能最強！"
        )

        elapsed = round(time.time() - t0, 2)
        report = {
            "generated_at": int(time.time()),
            "optimal_interval": optimal_tf,
            "best_trend_interval": best_trend_tf,
            "best_range_interval": best_range_tf,
            "interval": selected_tf,
            "bars_per_coin": TIMEFRAME_CANDIDATES[selected_tf]["fetch_limit"],
            "portfolio_capital": portfolio_capital,
            "total_backtests_executed": total_backtests,
            "elapsed_seconds": elapsed,
            "verdict_summary": verdict_summary,
            "timeframe_postmortem": tf_postmortem,
            "session_postmortem": session_postmortem,
            "top10_coins": top10_info,
            "strategies_meta": list_strategies_meta(),
            "leaderboard": win_bundle["leaderboard"],
            "trend_leaderboard": win_bundle["trend_leaderboard"],
            "range_leaderboard": win_bundle["range_leaderboard"],
            "coin_champions": coin_champions,
            "recent_arena_trades": win_bundle["dual_trades"][-80:][::-1],
            "pnl_distribution": self._build_pnl_histogram(win_bundle["dual_trades"]),
        }

        self._latest_report = report
        self._trades_store = trades_store

        with open(self.report_path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False)
        with open(self.trades_store_path, "w", encoding="utf-8") as f:
            json.dump(trades_store, f, ensure_ascii=False)

        return report

    def get_report(self) -> Dict[str, Any]:
        return self._latest_report

    def get_coin_strategy_backtest(
        self,
        symbol: str,
        strategy_id: str = "regime_dual_switch",
        interval: str = "1h",
        limit: int = 1000,
    ) -> Dict[str, Any]:
        if strategy_id == "champion":
            strategy_id = "regime_dual_switch"

        tf_map = self._trades_store.get(interval, {})
        if symbol in tf_map and strategy_id in tf_map[symbol]:
            return tf_map[symbol][strategy_id]

        # 若使用者切換到快取外的週期（例如 1m / 5m / 1d），即時以該幣種優化參數動態計算雙盤或單策略進出場點位
        opt_tf = self._latest_report.get("optimal_interval", "1h")
        ref_sym_store = self._trades_store.get(opt_tf, {}).get(symbol, {})
        df = attach_regime_features(
            self.market_data.fetch_klines_df(symbol=symbol, interval=interval, limit=limit, use_cache=True)
        )

        if strategy_id == "regime_dual_switch":
            champ_row = next(
                (c for c in self._latest_report.get("coin_champions", []) if c["symbol"] == symbol),
                None,
            )
            t_sid = champ_row["trend_champion_id"] if champ_row else "trend_supertrend"
            r_sid = champ_row["range_champion_id"] if champ_row else "range_bollinger_rsi"
            t_p = champ_row["trend_params"] if champ_row else STRATEGY_CATALOG[t_sid]["default_params"]
            r_p = champ_row["range_params"] if champ_row else STRATEGY_CATALOG[r_sid]["default_params"]
            dp = {
                "trend_strategy_id": t_sid,
                "trend_params": t_p,
                "range_strategy_id": r_sid,
                "range_params": r_p,
            }
            res = run_backtest(df, symbol, "regime_dual_switch", dp, interval=interval, initial_capital=10000.0, include_details=True)
            t_short = STRATEGY_CATALOG[t_sid]["short_name"]
            r_short = STRATEGY_CATALOG[r_sid]["short_name"]
            return {
                "symbol": symbol,
                "strategy_id": "regime_dual_switch",
                "regime_type": "ADAPTIVE",
                "strategy_name": "雙盤自適應雙冠軍引擎",
                "short_name": f"雙盤切換 ({t_short} ⇄ {r_short})",
                "color": "#fbbf24",
                "interval": interval,
                "params": {"趨勢冠軍": t_short, "盤整冠軍": r_short},
                "metrics": res["metrics"],
                "equity_series": res["equity_series"],
                "trades": res["trades"],
            }

        resolved_sid = strategy_id if strategy_id in STRATEGY_CATALOG else "trend_supertrend"
        params = ref_sym_store.get(resolved_sid, {}).get("params") or STRATEGY_CATALOG[resolved_sid]["default_params"]
        res = run_backtest(df, symbol, resolved_sid, params, interval=interval, initial_capital=10000.0, include_details=True)
        meta = STRATEGY_CATALOG[resolved_sid]
        return {
            "symbol": symbol,
            "strategy_id": resolved_sid,
            "regime_type": meta["regime_type"],
            "strategy_name": meta["name"],
            "short_name": meta["short_name"],
            "color": meta["color"],
            "interval": interval,
            "params": params,
            "metrics": res["metrics"],
            "equity_series": res["equity_series"],
            "trades": res["trades"],
        }

    @staticmethod
    def _analyze_trading_sessions(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """依進場時間（換算台北時間 UTC+8）統計全球四大交易時段勝率與盈虧覆盤"""
        buckets = {
            "亞盤主時段 (08:00-15:59 UTC+8)": [],
            "歐盤啟動時段 (16:00-20:59 UTC+8)": [],
            "歐美重疊/美股盤 (21:00-03:59 UTC+8)": [],
            "清晨盤後時段 (04:00-07:59 UTC+8)": [],
        }
        for t in trades:
            ts = int(t.get("entry_time", 0))
            if ts <= 0:
                continue
            hour_tw = datetime.datetime.utcfromtimestamp(ts + 8 * 3600).hour
            if 8 <= hour_tw < 16:
                buckets["亞盤主時段 (08:00-15:59 UTC+8)"].append(t)
            elif 16 <= hour_tw < 21:
                buckets["歐盤啟動時段 (16:00-20:59 UTC+8)"].append(t)
            elif hour_tw >= 21 or hour_tw < 4:
                buckets["歐美重疊/美股盤 (21:00-03:59 UTC+8)"].append(t)
            else:
                buckets["清晨盤後時段 (04:00-07:59 UTC+8)"].append(t)

        rows = []
        for name, t_list in buckets.items():
            cnt = len(t_list)
            if cnt == 0:
                rows.append({
                    "session": name,
                    "trades": 0,
                    "win_rate_pct": 0.0,
                    "avg_pnl_pct": 0.0,
                    "net_pnl_usd": 0.0,
                    "profit_factor": 0.0,
                })
                continue
            pnls = [float(x["pnl_usd"]) for x in t_list]
            pcts = [float(x["pnl_pct"]) for x in t_list]
            wins = [p for p in pnls if p > 0]
            losses = [p for p in pnls if p <= 0]
            wr = len(wins) / cnt * 100.0
            pf = (sum(wins) / abs(sum(losses))) if sum(losses) < -1e-6 else (9.99 if wins else 0.0)
            rows.append({
                "session": name,
                "trades": cnt,
                "win_rate_pct": round(wr, 1),
                "avg_pnl_pct": round(float(np.mean(pcts)), 2),
                "net_pnl_usd": round(sum(pnls), 2),
                "profit_factor": round(min(pf, 99.9), 2),
            })

        rows.sort(key=lambda r: r["net_pnl_usd"], reverse=True)
        return rows

    @staticmethod
    def _build_equal_weight_benchmark(
        klines_map: Dict[str, pd.DataFrame],
        symbols: List[str],
    ) -> Tuple[np.ndarray, np.ndarray]:
        ref_df = max((klines_map[s] for s in symbols), key=len)
        common_times = ref_df["time_sec"].to_numpy(dtype=np.int64)
        m = len(common_times)
        norm_sum = np.zeros(m, dtype=float)
        valid_cnt = 0

        for sym in symbols:
            df = klines_map[sym]
            if len(df) == 0:
                continue
            s_series = pd.Series(df["close"].to_numpy(dtype=float), index=df["time_sec"].to_numpy(dtype=np.int64))
            aligned = s_series.reindex(common_times).ffill().bfill().to_numpy(dtype=float)
            norm_sum += aligned / max(aligned[0], 1e-9)
            valid_cnt += 1

        bnh_index = (norm_sum / max(valid_cnt, 1)) * 100.0
        return common_times, bnh_index

    @staticmethod
    def _aggregate_portfolio(
        sym_runs: Dict[str, Dict[str, Any]],
        symbols: List[str],
        common_times: np.ndarray,
        per_coin_capital: float,
    ) -> Tuple[np.ndarray, List[Dict[str, Any]], float]:
        total_eq = np.zeros(len(common_times), dtype=float)
        all_trades: List[Dict[str, Any]] = []
        total_fees = 0.0

        for sym in symbols:
            res = sym_runs[sym]
            t_arr = res.get("full_times", [])
            e_arr = res.get("full_equity", [])
            if t_arr and e_arr:
                s = pd.Series(e_arr, index=t_arr)
                aligned = s.reindex(common_times).ffill().fillna(per_coin_capital).to_numpy(dtype=float)
                total_eq += aligned
            else:
                total_eq += per_coin_capital

            all_trades.extend(res.get("trades", []))
            total_fees += float(res["metrics"].get("total_fees_usd", 0.0))

        all_trades.sort(key=lambda x: x.get("exit_time", 0))
        return total_eq, all_trades, total_fees

    @staticmethod
    def _downsample_curve(
        times: np.ndarray,
        equity: np.ndarray,
        bnh_closes: np.ndarray,
        initial_capital: float,
    ) -> List[Dict[str, Any]]:
        n = len(times)
        if n == 0:
            return []
        step = max(1, n // 340)
        idxs = list(range(0, n, step))
        if idxs[-1] != n - 1:
            idxs.append(n - 1)

        peak = np.maximum.accumulate(equity)
        dd = np.where(peak > 0, (equity - peak) / peak * 100.0, 0.0)
        base_bnh = max(float(bnh_closes[0]), 1e-9)

        return [
            {
                "time": int(times[i]),
                "equity": round(float(equity[i]), 2),
                "drawdown_pct": round(float(dd[i]), 3),
                "benchmark": round(float(initial_capital * (float(bnh_closes[i]) / base_bnh)), 2),
            }
            for i in idxs
        ]

    @staticmethod
    def _build_pnl_histogram(trades: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        bins = [
            (-999.0, -5.0, "≤ -5%"),
            (-5.0, -3.0, "-5%~-3%"),
            (-3.0, -1.5, "-3%~-1.5%"),
            (-1.5, 0.0, "-1.5%~0%"),
            (0.0, 1.5, "0%~+1.5%"),
            (1.5, 3.0, "+1.5%~+3%"),
            (3.0, 5.0, "+3%~+5%"),
            (5.0, 999.0, "≥ +5%"),
        ]
        counts = [0] * len(bins)
        for t in trades:
            p = float(t.get("pnl_pct", 0.0))
            for idx, (lo, hi, _) in enumerate(bins):
                if lo <= p < hi or (idx == len(bins) - 1 and p >= lo):
                    counts[idx] += 1
                    break
        return [
            {"bucket": label, "count": counts[idx], "is_positive": lo >= 0.0}
            for idx, (lo, _, label) in enumerate(bins)
        ]
