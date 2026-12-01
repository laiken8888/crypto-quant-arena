from __future__ import annotations

from typing import Any, Dict, Iterable, List, Set

import numpy as np
import pandas as pd


def compute_momentum_rankings(
    close_panel: pd.DataFrame,
    benchmark_symbol: str = "BTC-USDT",
    bars_per_day: int = 6,
) -> pd.DataFrame:
    """
    計算前 20 大純加密貨幣之多週期風險調整動能分數與對 BTC 之滾動 Beta（嚴格無未來函數）。
    預設輸入為 4H 收盤價矩陣 (bars_per_day = 6)：
    - 綜合 7d / 14d / 30d / 60d 波動率標準化報酬
    - 扣除近 1 日過度急漲急跌反轉噪音
    - 計算 30d 滾動 Beta 以供 Beta-Neutral 對沖配重
    """
    if close_panel.empty or len(close_panel) < bars_per_day * 15:
        return pd.DataFrame(columns=["symbol", "score", "beta", "vol_ann", "ret_7d", "ret_30d", "rank"])

    rets = close_panel.pct_change().replace([np.inf, -np.inf], np.nan).fillna(0.0)
    ann_factor = np.sqrt(365.0 * bars_per_day)

    w_1d = max(1, bars_per_day * 1)
    w_7d = max(2, bars_per_day * 7)
    w_14d = max(4, bars_per_day * 14)
    w_30d = min(len(close_panel) - 1, max(6, bars_per_day * 30))
    w_60d = min(len(close_panel) - 1, max(10, bars_per_day * 60))

    r_7 = close_panel.iloc[-1] / close_panel.iloc[-w_7d].replace(0.0, np.nan) - 1.0
    r_14 = close_panel.iloc[-1] / close_panel.iloc[-w_14d].replace(0.0, np.nan) - 1.0
    r_30 = close_panel.iloc[-1] / close_panel.iloc[-w_30d].replace(0.0, np.nan) - 1.0
    r_60 = close_panel.iloc[-1] / close_panel.iloc[-w_60d].replace(0.0, np.nan) - 1.0
    r_1 = close_panel.iloc[-1] / close_panel.iloc[-w_1d].replace(0.0, np.nan) - 1.0

    vol_30 = rets.iloc[-w_30d:].std(ddof=1) * ann_factor
    vol_safe = vol_30.clip(lower=0.20)

    # 多週期夏普化動能評分，並輕微抑制短線單日暴衝追高風險
    raw_score = (
        0.20 * (r_7 / vol_safe)
        + 0.30 * (r_14 / vol_safe)
        + 0.30 * (r_30 / vol_safe)
        + 0.20 * (r_60 / vol_safe)
        - 0.10 * (r_1.abs() / vol_safe)
    )

    if benchmark_symbol in rets.columns:
        bench_ret = rets[benchmark_symbol].iloc[-w_30d:]
        bench_var = float(bench_ret.var(ddof=1))
    else:
        bench_ret = rets.iloc[-w_30d:].mean(axis=1)
        bench_var = float(bench_ret.var(ddof=1))

    rows: List[Dict[str, Any]] = []
    for sym in close_panel.columns:
        sc = float(raw_score.get(sym, np.nan))
        if not np.isfinite(sc):
            continue
        sym_ret = rets[sym].iloc[-w_30d:]
        if bench_var > 1e-12:
            cov = float(np.cov(sym_ret, bench_ret)[0, 1])
            beta = float(np.clip(cov / bench_var, 0.35, 2.20))
        else:
            beta = 1.0

        rows.append({
            "symbol": sym,
            "score": round(sc, 6),
            "beta": round(beta, 4),
            "vol_ann": round(float(vol_safe.get(sym, 0.60)), 4),
            "ret_7d": round(float(r_7.get(sym, 0.0)) * 100.0, 2),
            "ret_30d": round(float(r_30.get(sym, 0.0)) * 100.0, 2),
        })

    out = pd.DataFrame(rows)
    if out.empty:
        return pd.DataFrame(columns=["symbol", "score", "beta", "vol_ann", "ret_7d", "ret_30d", "rank"])

    out.sort_values("score", ascending=False, inplace=True)
    out.reset_index(drop=True, inplace=True)
    out["rank"] = np.arange(1, len(out) + 1)
    return out


def select_beta_neutral_basket(
    rankings: pd.DataFrame,
    current_longs: Iterable[str] = (),
    current_shorts: Iterable[str] = (),
    n_long: int = 3,
    n_short: int = 3,
    rank_buffer: int = 5,
    gross_exposure: float = 1.0,
) -> Dict[str, Any]:
    """
    依據橫截面排名與 Rank Buffer 選出多空對沖籃子，並進行逆波動率與 Beta-Neutral 對沖配重：
    - 微資金模式預設 n_long=3, n_short=3, rank_buffer=5
    - 既有做多標的只要排名仍在 <= n_long + rank_buffer (即前 8 名) 則保留不換倉，降低摩擦成本
    - 既有做空標的只要排名仍在 >= N - (n_short + rank_buffer) + 1 則保留不換倉
    - 最終調整多空兩側權重使 ∑(w_long * beta_long) + ∑(w_short * beta_short) == 0
    """
    total_n = len(rankings)
    if total_n < (n_long + n_short):
        return {"weights": {}, "long_basket": [], "short_basket": [], "net_beta": 0.0}

    cur_l: Set[str] = set(current_longs or [])
    cur_s: Set[str] = set(current_shorts or [])

    # 1. 篩選多頭籃子 (含 Rank Buffer 緩衝留任)
    long_keep_cutoff = min(total_n // 2, n_long + rank_buffer)
    retained_longs = [
        row["symbol"]
        for _, row in rankings.iterrows()
        if row["symbol"] in cur_l and int(row["rank"]) <= long_keep_cutoff
    ][:n_long]

    long_selected = list(retained_longs)
    for _, row in rankings.iterrows():
        if len(long_selected) >= n_long:
            break
        sym = str(row["symbol"])
        if sym not in long_selected:
            long_selected.append(sym)

    # 2. 篩選空頭籃子 (由最後一名往前挑，含 Rank Buffer 緩衝留任)
    short_keep_floor = max(total_n // 2 + 1, total_n - (n_short + rank_buffer) + 1)
    rev_rankings = rankings.sort_values("rank", ascending=False)
    retained_shorts = [
        row["symbol"]
        for _, row in rev_rankings.iterrows()
        if row["symbol"] in cur_s
        and int(row["rank"]) >= short_keep_floor
        and row["symbol"] not in long_selected
    ][:n_short]

    short_selected = list(retained_shorts)
    for _, row in rev_rankings.iterrows():
        if len(short_selected) >= n_short:
            break
        sym = str(row["symbol"])
        if sym not in short_selected and sym not in long_selected:
            short_selected.append(sym)

    rmap = rankings.set_index("symbol").to_dict(orient="index")

    # 3. 逆 Beta × 逆波動率基礎權重，確保單側 Beta 均衡且雙側嚴格 Beta-Neutral
    half_gross = gross_exposure * 0.5
    raw_l = {s: 1.0 / max(rmap[s]["beta"] * rmap[s]["vol_ann"], 0.15) for s in long_selected}
    raw_s = {s: 1.0 / max(rmap[s]["beta"] * rmap[s]["vol_ann"], 0.15) for s in short_selected}

    sum_l = sum(raw_l.values()) or 1.0
    sum_s = sum(raw_s.values()) or 1.0

    w_long = {s: (v / sum_l) * half_gross for s, v in raw_l.items()}
    w_short = {s: -(v / sum_s) * half_gross for s, v in raw_s.items()}

    long_beta = sum(w_long[s] * rmap[s]["beta"] for s in long_selected)
    short_beta = sum(abs(w_short[s]) * rmap[s]["beta"] for s in short_selected)

    # 微調使多空 Beta 完全相等，同時維持總 Gross Exposure 不超過目標值
    if long_beta > 1e-9 and short_beta > 1e-9:
        avg_beta = 0.5 * (long_beta + short_beta)
        l_scale = avg_beta / long_beta
        s_scale = avg_beta / short_beta
        tot_after = sum(w_long.values()) * l_scale + sum(abs(v) for v in w_short.values()) * s_scale
        norm = gross_exposure / max(tot_after, 1e-9)
        w_long = {s: round(v * l_scale * norm, 6) for s, v in w_long.items()}
        w_short = {s: round(v * s_scale * norm, 6) for s, v in w_short.items()}

    combined_weights: Dict[str, float] = {**w_long, **w_short}
    net_beta = sum(combined_weights[s] * rmap[s]["beta"] for s in combined_weights)

    return {
        "weights": combined_weights,
        "long_basket": [
            {"symbol": s, "weight": w_long[s], **rmap[s]} for s in long_selected
        ],
        "short_basket": [
            {"symbol": s, "weight": w_short[s], **rmap[s]} for s in short_selected
        ],
        "net_beta": round(float(net_beta), 5),
    }
