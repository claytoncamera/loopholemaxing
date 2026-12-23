"""Paper-hypothesis engine: alert generation, resolution and forward-OOS stats. ALERT-ONLY / PAPER - never places orders.

1h strategies (A1/A2/D2): rules + resolver mirror /workspace/btc-research/paper (signal at 1h close, entry next 1h open,
  2.5 ATR stop, stop-first, trail from close, 10 bps RT fee + 5 bps RT slippage + actual OKX funding, mark-price liq check).
F1_4h_short_bear: mirrors /workspace/btc-research/v2/engine.py sim(): maker sell limit filled only if a 15m high trades
  strictly above the limit inside the next 4h bar; same-15m-bar fill+stop => stopped; TP never on the fill bar; stop-first;
  maker 2 bps entry/TP, taker 7.5 bps (fee+slip) on stop/time exits; actual funding on settlements inside the hold.
S1_15m_liq_sweep_3r: mirrors /workspace/btc-research/hires/common.py simulate() (fix3R): 15m 24h liquidation-sweep,
  entry next 15m open, structural stop beyond the sweep wick floored at 0.30%, skip if risk > 5%, stop-first, 3R TP,
  24h time stop; 10 bps RT fee + 5 bps RT slippage + actual funding. Paper only.
"""
import numpy as np
import pandas as pd
from .common import dpath, read_jsonl, append_jsonl, read_json, write_json, iso_utc, iso_et, now_ms
from .config import (STRATEGIES, PROMOTION_GATE, LEVERAGE, COST_MODEL_1H, COST_MODEL_MAKER, ENTRY_ZONE_BPS,
                     CATCHUP_MAX_BARS_1H, CATCHUP_MAX_BARS_4H, CATCHUP_MAX_BARS_15M, MODE)
from .features import build_features, build_4h, build_s1_features, s1_signal, regime, session

H = 3600_000
M15 = H // 4
MAK = 2e-4
TAK = 7.5e-4


def P(name):
    return dpath("ledger", name)


# ------------------------------------------------------------------ rules
def rule_compression_breakout_24h(d, i, p):
    r = d.iloc[i]
    if pd.isna(r.bbw_pct) or pd.isna(r.hh24) or not (r.bbw_pct < p["bbw_pct_max"]):
        return 0
    s = 1 if r.close > r.hh24 else (-1 if r.close < r.ll24 else 0)
    if s and p.get("trend_filter"):
        up = r.ema50 > r.ema200
        if (s == 1 and not up) or (s == -1 and up):
            return 0
    return s


def rule_funding_extreme_contrarian_trend(d, i, p):
    r = d.iloc[i]
    if pd.isna(r.fund_pct):
        return 0
    s = 1 if r.fund_pct < p["low_pct"] else (-1 if r.fund_pct > p["high_pct"] else 0)
    if s and p.get("trend_filter"):
        up = r.ema50 > r.ema200
        if (s == 1 and not up) or (s == -1 and up):
            return 0
    return s


def rule_maker_rally_short_bear(a, i, p):
    """F1: daily bear regime (last completed day) and 4h RSI(14) > rsi_min at the 4h close -> SHORT (maker limit above)."""
    r = a.iloc[i]
    if pd.isna(r.atr) or pd.isna(r.rsi):
        return 0
    return -1 if (bool(r.bear) and r.rsi > p["rsi_min"]) else 0


RULES = {
    "compression_breakout_24h": rule_compression_breakout_24h,
    "funding_extreme_contrarian_trend": rule_funding_extreme_contrarian_trend,
    "maker_rally_short_bear": rule_maker_rally_short_bear,
}


# ------------------------------------------------------------------ risk
def leverage_plan(sl_pct):
    """Largest integer leverage <= default (5x) with liq_buffer >= 2x stop; never above max (10x).
    liq distance (isolated, approx) = 1/L - mmr; liq_buffer = liq distance - stop distance."""
    mmr = LEVERAGE["maintenance_margin_rate"]
    chosen = None
    for L in range(int(LEVERAGE["default_leverage"]), 0, -1):
        liq_dist = (1.0 / L - mmr) * 100
        if liq_dist - sl_pct >= LEVERAGE["min_liq_buffer_mult"] * sl_pct:
            chosen = L
            break
    L = min(chosen or 1, LEVERAGE["max_leverage"])
    liq_dist = (1.0 / L - mmr) * 100
    return L, liq_dist, liq_dist - sl_pct, chosen is not None


def bootstrap_ci(x, iters=PROMOTION_GATE["bootstrap_iters"], seed=PROMOTION_GATE["bootstrap_seed"]):
    x = np.asarray(x, dtype=float)
    if len(x) < 2:
        return (None, None)
    rng = np.random.default_rng(seed)
    means = rng.choice(x, size=(iters, len(x)), replace=True).mean(axis=1)
    return (round(float(np.percentile(means, 2.5)), 1), round(float(np.percentile(means, 97.5)), 1))


def scored(resolutions, sid=None):
    """Resolved paper trades that count toward stats (filled, non-synthetic)."""
    return [r for r in resolutions if r.get("net_bps") is not None and not r.get("synthetic")
            and (sid is None or r["strategy_id"] == sid)]


def gate_status(net_bps):
    g = PROMOTION_GATE
    n = len(net_bps)
    lo, hi = bootstrap_ci(net_bps) if n >= 2 else (None, None)
    passed = n >= g["min_trades"] and lo is not None and lo > g["min_ci_low_bps"]
    return {"n_resolved": n, "n_required": g["min_trades"], "progress_pct": round(min(n / g["min_trades"], 1) * 100, 1),
            "ci95_bps": [lo, hi], "ci_low_required_gt_bps": g["min_ci_low_bps"], "passed": bool(passed),
            "tier": "paper-promoted" if passed else "paper-hypothesis", "rule": g["rule"]}


def _f(x, n):
    return None if x is None or pd.isna(x) else round(float(x), n)


# ------------------------------------------------------------------ alerts
def make_alert_1h(st, d, i, side, entry_ref, entry_bar_t, resolutions):
    r = d.iloc[i]
    ex = st["exit"]; s = side
    risk = ex["sl_atr"] * float(r.atr)
    sl = entry_ref - s * risk
    sl_pct = risk / entry_ref * 100
    L, liq_dist, liq_buf, ok = leverage_plan(sl_pct)
    zone_w = ENTRY_ZONE_BPS / 1e4
    exit_txt = (f"chandelier trail {ex['trail_atr']}xATR from best close" if ex["type"] == "trail" else f"fixed TP {ex['tp_r']}R")
    return {
        "alert_id": f"{st['id']}-{iso_utc(int(r.t)).replace('-', '').replace(':', '')}-{'L' if s == 1 else 'S'}",
        "issued_at_utc": iso_utc(now_ms()), "strategy_id": st["id"], "strategy_version": st["version"], "timeframe": "1h",
        "tier": gate_status([x["net_bps"] for x in scored(resolutions, st["id"])])["tier"],
        "direction": "LONG" if s == 1 else "SHORT", "side": s, "order_type": "market (next 1h open)",
        "entry_zone": [round(entry_ref * (1 - zone_w), 1), round(entry_ref * (1 + zone_w), 1)], "entry_ref": round(entry_ref, 1),
        "stop_loss": round(sl, 1), "sl_pct": round(sl_pct, 3),
        "tp1": round(entry_ref + s * risk, 1), "tp2": round(entry_ref + s * 2 * risk, 1), "tp3": round(entry_ref + s * 3 * risk, 1),
        "invalidation": f"1h trade beyond stop {sl:.1f}, or time stop {ex['max_hold_h']}h after entry",
        "leverage_suggested": L, "liq_price_est": round(entry_ref * (1 - s * liq_dist / 100), 1), "liq_buffer_pct": round(liq_buf, 3),
        "liq_check_ok": ok, "regime": regime(r), "session": session(r),
        "catalyst": {"close": round(float(r.close), 1), "atr14": round(float(r.atr), 1), "bbw_pct": _f(r.bbw_pct, 3),
                     "hh24": _f(r.hh24, 1), "ll24": _f(r.ll24, 1), "rvol": _f(r.rvol, 2), "cvd6": _f(r.cvd6, 3),
                     "oi_chg24": _f(r.oi_chg24, 4), "funding_last_settled": _f(r.fund3, 6), "fund_pct": _f(r.fund_pct, 3),
                     "ema50": round(float(r.ema50), 1), "ema200": round(float(r.ema200), 1)},
        "oos_evidence": st.get("oos_evidence"), "cost_model": COST_MODEL_1H,
        "expires_at_utc": iso_utc(entry_bar_t + ex["max_hold_h"] * H), "status": "paper",
        "signal_bar_open_utc": iso_utc(int(r.t)), "signal_bar_open_ms": int(r.t), "signal_close_ms": int(r.t) + H,
        "entry_bar_open_ms": int(entry_bar_t), "atr_at_signal": float(r.atr),
        "exit_rule": {"type": ex["type"], "sl_atr": ex["sl_atr"], "trail_atr": ex.get("trail_atr"), "tp_r": ex.get("tp_r"),
                      "max_hold_h": ex["max_hold_h"], "exit_text": exit_txt},
        "paper_only": True,
    }


def make_alert_f1(st, a, i, resolutions):
    r = a.iloc[i]
    p = st["params"]
    atr = float(r.atr)
    lim = float(r.close) + p["limit_atr"] * atr
    sl = lim + p["stop_atr"] * atr
    tp = lim - p["tp_r"] * p["stop_atr"] * atr
    sl_pct = (sl - lim) / lim * 100
    L, liq_dist, liq_buf, ok = leverage_plan(sl_pct)
    cts = int(r.cts)
    return {
        "alert_id": f"{st['id']}-{iso_utc(int(r.t)).replace('-', '').replace(':', '')}-S",
        "issued_at_utc": iso_utc(now_ms()), "strategy_id": st["id"], "strategy_version": st["version"], "timeframe": "4h",
        "tier": gate_status([x["net_bps"] for x in scored(resolutions, st["id"])])["tier"],
        "direction": "SHORT", "side": -1, "order_type": "maker SELL limit (post-only), valid for the next 4h bar only",
        "entry_limit": round(lim, 1), "entry_ref": round(lim, 1), "entry_valid_until_utc": iso_utc(cts + 4 * H),
        "stop_loss": round(sl, 1), "sl_pct": round(sl_pct, 3), "tp1": round(tp, 1), "tp_r": p["tp_r"],
        "invalidation": (f"limit not filled by {iso_utc(cts + 4 * H)} (cancel); after fill: trade at/above stop {sl:.1f}, "
                         f"or 72h time stop"),
        "leverage_suggested": L, "liq_price_est": round(lim * (1 + liq_dist / 100), 1), "liq_buffer_pct": round(liq_buf, 3),
        "liq_check_ok": ok,
        "regime": "daily_bear", "catalyst": {"close_4h": round(float(r.close), 1), "atr14_4h": round(atr, 1), "rsi14_4h": round(float(r.rsi), 2),
                                             "daily_close": _f(r.d_close, 1), "daily_ema50": _f(r.d_ema50, 1)},
        "oos_evidence": st.get("oos_evidence"), "cost_model": COST_MODEL_MAKER, "status": "paper",
        "signal_bar_open_utc": iso_utc(int(r.t)), "signal_bar_open_ms": int(r.t), "signal_close_ms": cts,
        "issued_after_signal_min": round((now_ms() - cts) / 60000, 1), "atr_at_signal": atr,
        "exit_rule": {"type": "maker_limit_fixed_r", "valid_bars_15m": p["valid_bars_15m"], "max_hold_15m": p["max_hold_15m"],
                      "max_hold_h": p["max_hold_15m"] // 4, "limit": lim, "sl": sl, "tp": tp,
                      "exit_text": f"maker TP {p['tp_r']}R at {tp:.1f}; stop {sl:.1f}; 72h time stop"},
        "paper_only": True,
    }


def _ctx_1h(d1h, close_ms):
    """regime/session from the last completed 1h feature bar at or before close_ms."""
    last_closed_open = (int(close_ms) // H) * H - H
    m = d1h.index[d1h.t == last_closed_open]
    if len(m):
        row = d1h.iloc[m[0]]
        return regime(row), session(row)
    if len(d1h):
        row = d1h.iloc[-1]
        return regime(row), session(row)
    return "unknown", "unknown"


def make_alert_s1(st, d, i, side, stop_px, entry_ref, entry_bar_t, resolutions, d1h, provisional=False):
    r = d.iloc[i]
    ex = st["exit"]
    s = side
    floor = ex.get("stop_floor_pct", 0.30) / 100
    sl = min(stop_px, entry_ref * (1 - floor)) if s == 1 else max(stop_px, entry_ref * (1 + floor))
    risk = abs(entry_ref - sl)
    sl_pct = risk / entry_ref * 100
    L, liq_dist, liq_buf, ok = leverage_plan(sl_pct)
    close_ms = int(r.t) + M15
    zone_w = ENTRY_ZONE_BPS / 1e4
    reg, sess = _ctx_1h(d1h, close_ms)
    return {
        "alert_id": f"{st['id']}-{iso_utc(int(r.t)).replace('-', '').replace(':', '')}-{'L' if s == 1 else 'S'}",
        "issued_at_utc": iso_utc(now_ms()), "strategy_id": st["id"], "strategy_version": st["version"], "timeframe": "15m",
        "tier": gate_status([x["net_bps"] for x in scored(resolutions, st["id"])])["tier"],
        "direction": "LONG" if s == 1 else "SHORT", "side": s, "order_type": "market (next 15m open)",
        "entry_zone": [round(entry_ref * (1 - zone_w), 1), round(entry_ref * (1 + zone_w), 1)], "entry_ref": round(entry_ref, 1),
        "stop_loss": round(sl, 1), "sl_pct": round(sl_pct, 3),
        "tp1": round(entry_ref + s * risk, 1), "tp2": round(entry_ref + s * 2 * risk, 1),
        "tp3": round(entry_ref + s * 3 * risk, 1),
        "invalidation": (f"15m trade/mark {'below' if s == 1 else 'above'} stop {sl:.1f} (sweep extreme "
                         f"{'-' if s == 1 else '+'} 0.1 ATR, min 0.30% from entry), or time stop {ex.get('max_hold_h', 24)}h after entry"),
        "leverage_suggested": L, "liq_price_est": round(entry_ref * (1 - s * liq_dist / 100), 1),
        "liq_buffer_pct": round(liq_buf, 3), "liq_check_ok": ok, "regime": reg, "session": sess,
        "catalyst": {"sweep": "24h_low_reclaimed" if s == 1 else "24h_high_rejected",
                     "low": round(float(r.low), 1), "high": round(float(r.high), 1),
                     "plo24": _f(r.plo, 1), "phi24": _f(r.phi, 1), "clv": _f(r.clv, 3), "rvol_tod": _f(r.rvol_tod, 2),
                     "oi_chg_15m": _f(r.oi1b, 5), "taker_imbalance": _f(r.imb_share, 3), "atr14_15m": _f(r.atr, 1),
                     "skip_if_risk_gt_pct": ex.get("max_risk_pct", 5.0)},
        "oos_evidence": st.get("oos_evidence"), "cost_model": COST_MODEL_1H,
        "expires_at_utc": iso_utc(entry_bar_t + ex.get("max_hold_h", 24) * H), "status": "paper",
        "signal_bar_open_utc": iso_utc(int(r.t)), "signal_bar_open_ms": int(r.t), "signal_close_ms": close_ms,
        "entry_bar_open_ms": int(entry_bar_t), "atr_at_signal": float(r.atr),
        "stop_structural": float(stop_px),
        "entry_ref_basis": "signal_close_provisional" if provisional else "next_15m_open",
        "exit_rule": {"type": "fixed_r", "tp_r": ex.get("tp_r", 3.0), "trail_atr": None,
                      "max_hold_h": ex.get("max_hold_h", 24), "stop_floor_pct": ex.get("stop_floor_pct", 0.30),
                      "max_risk_pct": ex.get("max_risk_pct", 5.0),
                      "exit_text": f"fixed TP {ex.get('tp_r', 3.0)}R; structural stop beyond sweep wick (floor 0.30%)"},
        "paper_only": True,
    }


def format_alert(a):
    ev = (a.get("oos_evidence") or {}).get("oos", {})
    if a["timeframe"] == "4h":
        entry = f"SELL LIMIT {a['entry_limit']} (maker, valid until {a['entry_valid_until_utc']})"
        tps = f"TP {a['tp1']}"
    elif a["timeframe"] == "15m":
        entry = f"{a['entry_ref']} (zone {a['entry_zone'][0]}-{a['entry_zone'][1]}, next 15m open)"
        tps = f"TP1 {a['tp1']} | TP2 {a['tp2']} | TP3 {a['tp3']}"
    else:
        entry = f"{a['entry_ref']} (zone {a['entry_zone'][0]}-{a['entry_zone'][1]}, next 1h open)"
        tps = f"TP1 {a['tp1']} | TP2 {a['tp2']} | TP3 {a['tp3']}"
    return "\n".join([
        f"[PAPER ALERT] BTC-USDT-SWAP {a['direction']} | {a['strategy_id']} {a['strategy_version']} | {a['tier']}",
        f"Entry: {entry}", f"Stop: {a['stop_loss']} ({a['sl_pct']}%) | {tps}",
        f"Exit: {a['exit_rule']['exit_text']}",
        f"Leverage (paper): {a['leverage_suggested']}x | est. liq {a['liq_price_est']} | liq buffer {a['liq_buffer_pct']}% (>= 2x stop)",
        f"Invalidation: {a['invalidation']}",
        f"Backtest OOS: n={ev.get('n')} exp {ev.get('exp_bps')} bps | not promoted (gate: >=100 live trades & CI low > 0)",
        "PAPER ONLY - no order placed.",
    ])


# ------------------------------------------------------------------ resolvers
def simulate_1h(a, d, fund):
    s = int(a["side"]); ex = a["exit_rule"]
    fee = COST_MODEL_1H["fee_bps_rt"] / 2 / 1e4
    slip = COST_MODEL_1H["slip_bps_rt"] / 2 / 1e4
    mmr = LEVERAGE["maintenance_margin_rate"]
    L = int(a["leverage_suggested"])
    idx = d.index[d.t == a["entry_bar_open_ms"]]
    if len(idx) == 0:
        return None
    e = int(idx[0])
    entry = float(d.open.iloc[e]) * (1 + s * slip)
    risk = ex["sl_atr"] * float(a["atr_at_signal"])
    sl = entry - s * risk
    tp = entry + s * ex["tp_r"] * risk if ex["type"] == "fixed_r" and ex.get("tp_r") else None
    liq_px = entry * (1 - s * (1.0 / L - mmr))
    best = None; exit_px = reason = None; mae = 0.0
    j = e; last = len(d) - 1; max_hold = int(ex["max_hold_h"])
    while True:
        o, h, l, c = (float(d[k].iloc[j]) for k in ("open", "high", "low", "close"))
        mh = float(d.mh.iloc[j]) if not pd.isna(d.mh.iloc[j]) else h
        ml = float(d.ml.iloc[j]) if not pd.isna(d.ml.iloc[j]) else l
        if s == 1:
            mae = max(mae, (entry - ml) / entry)
            if ml <= sl or l <= sl:
                exit_px = min(o, sl) if j > e else sl
                reason = "TRAIL" if sl > entry - s * risk + 1e-9 else "SL"
                if ml <= liq_px and exit_px <= liq_px:
                    exit_px, reason = liq_px, "LIQ"
            elif ml <= liq_px:
                exit_px, reason = liq_px, "LIQ"
            elif tp and h >= tp:
                exit_px, reason = tp, "TP"
        else:
            mae = max(mae, (mh - entry) / entry)
            if mh >= sl or h >= sl:
                exit_px = max(o, sl) if j > e else sl
                reason = "TRAIL" if sl < entry - s * risk - 1e-9 else "SL"
                if mh >= liq_px and exit_px >= liq_px:
                    exit_px, reason = liq_px, "LIQ"
            elif mh >= liq_px:
                exit_px, reason = liq_px, "LIQ"
            elif tp and l <= tp:
                exit_px, reason = tp, "TP"
        if exit_px is None and (j - e + 1) >= max_hold:
            exit_px, reason = c, "TIME"
        if exit_px is not None:
            break
        if j >= last:
            return None
        if ex["type"] == "trail":
            ta = ex["trail_atr"] * float(a["atr_at_signal"])
            best = c if best is None else (max(best, c) if s == 1 else min(best, c))
            sl = max(sl, best - ta) if s == 1 else min(sl, best + ta)
        j += 1
    xp = exit_px * (1 - s * slip)
    gross = s * (xp / entry - 1)
    t_entry = int(d.t.iloc[e]); t_exit_close = int(d.t.iloc[j]) + H
    funding = _funding(fund, t_entry, t_exit_close, s)
    net = gross - 2 * fee - funding
    return _resolution(a, t_entry, t_exit_close, entry, xp, reason, entry - s * risk, sl, j - e + 1, gross, 2 * fee, funding,
                       net, L, mae, liq_px)


def simulate_f1(a, q, fund):
    """q: closed 15m bars (t, open, high, low, close). Short maker limit per v2 sim()."""
    s = -1
    ex = a["exit_rule"]
    lim, sl, tp = float(ex["limit"]), float(ex["sl"]), float(ex["tp"])
    L = int(a["leverage_suggested"])
    liq_px = lim * (1 + (1.0 / L - LEVERAGE["maintenance_margin_rate"]))
    t = q.t.values
    valid = int(ex["valid_bars_15m"]); maxb = int(ex["max_hold_15m"])
    w_end_ms = int(a["signal_close_ms"]) + valid * M15
    # strict: the limit can only fill on 15m bars that OPEN at/after the alert was issued (no hindsight fills)
    issued = _iso_ms(a["issued_at_utc"])
    first_ms = max(int(a["signal_close_ms"]), -(-issued // M15) * M15)
    i0 = int(np.searchsorted(t, first_ms))
    i_end = int(np.searchsorted(t, w_end_ms))  # exclusive
    O, Hh, Ll, C = (q[k].values.astype(float) for k in ("open", "high", "low", "close"))
    hit = np.nonzero(Hh[i0:i_end] > lim)[0] if i_end > i0 else np.array([], int)
    if len(hit) == 0:
        if len(t) and int(t[-1]) + M15 >= w_end_ms:  # window fully closed without a fill
            return {"alert_id": a["alert_id"], "strategy_id": a["strategy_id"], "strategy_version": a["strategy_version"],
                    "direction": "SHORT", "side": s, "resolved_at_utc": iso_utc(now_ms()), "exit_reason": "UNFILLED",
                    "status": "paper-unfilled", "net_bps": None, "signal_bar_open_utc": a["signal_bar_open_utc"],
                    "exit_bar_close_ms": w_end_ms, "exit_bar_close_utc": iso_utc(w_end_ms)}
        return None
    jf = i0 + int(hit[0])
    ent = max(O[jf], lim)
    mae = 0.0
    if Hh[jf] >= sl:  # same-bar fill + stop -> stopped
        j, xp, why, fee_out = jf, sl, "SL", TAK
        mae = (Hh[jf] - ent) / ent
    else:
        iend = jf + maxb
        j = jf + 1; xp = why = None
        while j <= min(iend, len(t) - 1):
            if Hh[j] >= sl:
                xp, why = max(O[j], sl), "SL"; break
            if Ll[j] <= tp:
                xp, why = tp, "TP"; break
            if j == iend:
                xp, why = C[j], "TIME"; break
            j += 1
        if xp is None:
            return None  # still open
        fee_out = MAK if why == "TP" else TAK
        mae = (Hh[jf:j + 1].max() - ent) / ent
    if Hh[jf:j + 1].max() >= liq_px:
        xp, why = liq_px, "LIQ"
    gross = s * (xp / ent - 1)
    t_entry = int(t[jf]); t_exit_close = int(t[j]) + M15
    funding = _funding(fund, t_entry, t_exit_close, s)
    net = gross - MAK - fee_out - funding
    out = _resolution(a, t_entry, t_exit_close, ent, xp, why, sl, sl, round((t_exit_close - t_entry) / H, 2), gross,
                      MAK + fee_out, funding, net, L, mae, liq_px)
    out["fill_bar_open_utc"] = iso_utc(t_entry)
    return out


def path_s1(c15, mk15=None):
    """Closed 15m trade bars with mark high/low (falls back to trade high/low when mark is missing)."""
    d = c15[c15.confirm == 1][["t", "open", "high", "low", "close"]].copy()
    if mk15 is not None and len(mk15):
        d = d.merge(mk15[mk15.confirm == 1][["t", "mh", "ml"]], on="t", how="left")
    else:
        d["mh"] = np.nan
        d["ml"] = np.nan
    d["mh"] = d.mh.fillna(d.high)
    d["ml"] = d.ml.fillna(d.low)
    return d.sort_values("t").drop_duplicates("t").reset_index(drop=True)


def simulate_s1(a, p, fund):
    """S1 15m liquidation-sweep resolver (fix3R). p: closed 15m bars with mh/ml."""
    s = int(a["side"])
    ex = a["exit_rule"]
    fee = COST_MODEL_1H["fee_bps_rt"] / 2 / 1e4
    slip = COST_MODEL_1H["slip_bps_rt"] / 2 / 1e4
    mmr = LEVERAGE["maintenance_margin_rate"]
    L = int(a["leverage_suggested"])
    idx = p.index[p.t == a["entry_bar_open_ms"]]
    if len(idx) == 0:
        return None
    e = int(idx[0])
    entry = float(p.open.iloc[e]) * (1 + s * slip)
    floor = ex.get("stop_floor_pct", 0.30) / 100
    stp = float(a["stop_structural"])
    sl = min(stp, entry * (1 - floor)) if s == 1 else max(stp, entry * (1 + floor))
    risk = abs(entry - sl)
    if risk / entry > ex.get("max_risk_pct", 5.0) / 100:
        t_entry = int(p.t.iloc[e])
        return {"alert_id": a["alert_id"], "strategy_id": a["strategy_id"], "strategy_version": a["strategy_version"],
                "direction": a["direction"], "side": s, "resolved_at_utc": iso_utc(now_ms()),
                "signal_bar_open_utc": a["signal_bar_open_utc"], "entry_bar_open_utc": iso_utc(t_entry),
                "entry_bar_open_ms": t_entry, "exit_bar_close_utc": iso_utc(int(a["signal_close_ms"])),
                "exit_bar_close_ms": int(a["signal_close_ms"]), "entry_price": round(entry, 2), "exit_price": None,
                "exit_reason": "SKIPPED_RISK_GT_5PCT", "initial_stop": round(sl, 2), "final_stop": round(sl, 2),
                "hold_h": 0, "gross_bps": 0.0, "fee_bps": 0.0, "funding_bps": 0.0, "net_bps": None,
                "leverage": L, "levered_net_pct": 0.0, "mae_pct": 0.0, "liq_price": None, "liquidated": False,
                "status": "paper-skipped"}
    tp = entry + s * ex.get("tp_r", 3.0) * risk
    liq_dist = 1.0 / L - mmr
    liq_px = entry * (1 - s * liq_dist)
    max_hold = int(round(ex.get("max_hold_h", 24) * 4))
    last = len(p) - 1
    j = e
    exit_px = reason = None
    mae = 0.0
    while True:
        o, h, l, c = (float(p[k].iloc[j]) for k in ("open", "high", "low", "close"))
        mh, ml = float(p.mh.iloc[j]), float(p.ml.iloc[j])
        if s == 1:
            adv = (entry - min(ml, l)) / entry
            hit_sl = min(ml, l) <= sl
            liq_hit = ml <= liq_px
            if hit_sl:
                px = (min(o, sl) if j > e else sl)
                mae = max(mae, min(adv, abs(px - entry) / entry))
                exit_px, reason = px, "SL"
            else:
                mae = max(mae, adv)
                if h >= tp:
                    exit_px, reason = tp, "TP"
        else:
            adv = (max(mh, h) - entry) / entry
            hit_sl = max(mh, h) >= sl
            liq_hit = mh >= liq_px
            if hit_sl:
                px = (max(o, sl) if j > e else sl)
                mae = max(mae, min(adv, abs(px - entry) / entry))
                exit_px, reason = px, "SL"
            else:
                mae = max(mae, adv)
                if l <= tp:
                    exit_px, reason = tp, "TP"
        if exit_px is None and liq_hit and mae >= liq_dist:
            exit_px, reason = liq_px, "LIQ"
        if exit_px is None and (j - e + 1) >= max_hold:
            exit_px, reason = c, "TIME"
        if exit_px is not None:
            break
        if j >= last:
            return None
        j += 1
    liquidated = reason == "LIQ" or (reason == "SL" and mae >= liq_dist and ((s == 1 and exit_px <= liq_px) or (s == -1 and exit_px >= liq_px)))
    if liquidated:
        exit_px, reason = liq_px, "LIQ"
    xp = exit_px * (1 - s * slip)
    gross = s * (xp / entry - 1)
    t_entry = int(p.t.iloc[e])
    t_exit_close = int(p.t.iloc[j]) + M15
    funding = _funding(fund, t_entry, t_exit_close, s)
    net = gross - 2 * fee - funding
    out = _resolution(a, t_entry, t_exit_close, entry, xp, reason, sl, sl, round((j - e + 1) * 0.25, 2),
                      gross, 2 * fee, funding, net, L, mae, liq_px)
    out["take_profit"] = round(float(tp), 2)
    return out


def _iso_ms(iso):
    return int(pd.Timestamp(iso).timestamp() * 1000)


def _funding(fund, t_entry, t_exit_close, s):
    ft = fund.ft.values; fr = fund.rate.values
    lo = np.searchsorted(ft, t_entry, side="right"); hi = np.searchsorted(ft, t_exit_close, side="right")
    return float(s * fr[lo:hi].sum())


def _resolution(a, t_entry, t_exit_close, entry, xp, reason, init_stop, final_stop, hold_h, gross, fees, funding, net, L, mae, liq_px):
    liquidated = reason == "LIQ"
    lev_net = -1.0 if liquidated else max(net * L, -1.0)
    return {
        "alert_id": a["alert_id"], "strategy_id": a["strategy_id"], "strategy_version": a["strategy_version"],
        "direction": a["direction"], "side": a["side"], "resolved_at_utc": iso_utc(now_ms()),
        "signal_bar_open_utc": a["signal_bar_open_utc"], "entry_bar_open_utc": iso_utc(t_entry), "entry_bar_open_ms": t_entry,
        "exit_bar_close_utc": iso_utc(t_exit_close), "exit_bar_close_ms": t_exit_close,
        "entry_price": round(float(entry), 2), "exit_price": round(float(xp), 2), "exit_reason": reason,
        "initial_stop": round(float(init_stop), 2), "final_stop": round(float(final_stop), 2), "hold_h": hold_h,
        "gross_bps": round(gross * 1e4, 2), "fee_bps": round(fees * 1e4, 2), "funding_bps": round(funding * 1e4, 3),
        "net_bps": round(net * 1e4, 2), "leverage": L, "levered_net_pct": round(lev_net * 100, 3),
        "mae_pct": round(float(mae) * 100, 3), "liq_price": round(float(liq_px), 2), "liquidated": liquidated,
        "status": "paper-closed",
    }


# ------------------------------------------------------------------ stats
def max_dd(returns):
    if len(returns) == 0:
        return 0.0
    eq = np.cumprod(1 + np.asarray(returns, dtype=float))
    peak = np.maximum.accumulate(np.concatenate([[1.0], eq]))[1:]
    return round(float((1 - eq / peak).max() * 100), 2)


def strategy_stats(sid, alerts, resolutions):
    rs = sorted(scored(resolutions, sid), key=lambda r: r["exit_bar_close_ms"])
    al = [a for a in alerts if a["strategy_id"] == sid and not a.get("synthetic")]
    done = {r["alert_id"] for r in resolutions}
    unfilled = len([r for r in resolutions if r["strategy_id"] == sid and r.get("exit_reason") == "UNFILLED"])
    row = {"alerts_issued": len(al), "resolved": len(rs), "unfilled": unfilled,
           "open": len([a for a in al if a["alert_id"] not in done])}
    net = np.array([r["net_bps"] for r in rs], dtype=float)
    if len(rs):
        lev = np.array([r["levered_net_pct"] / 100 for r in rs])
        neg = net[net <= 0].sum()
        row.update({"win_rate_pct": round(float((net > 0).mean() * 100), 1), "expectancy_bps": round(float(net.mean()), 2),
                    "profit_factor": round(float(net[net > 0].sum() / -neg), 2) if neg < 0 else None,
                    "total_net_bps": round(float(net.sum()), 1), "max_dd_unlevered_pct": max_dd(net / 1e4),
                    "max_dd_levered_pct": max_dd(lev), "liquidations": int(sum(r["liquidated"] for r in rs)),
                    "exit_reasons": pd.Series([r["exit_reason"] for r in rs]).value_counts().to_dict()})
    else:
        row.update({"win_rate_pct": None, "expectancy_bps": None, "profit_factor": None, "total_net_bps": 0.0,
                    "max_dd_unlevered_pct": None, "max_dd_levered_pct": None, "liquidations": 0, "exit_reasons": {}})
    row["promotion_gate"] = gate_status(net.tolist())
    row["tier"] = row["promotion_gate"]["tier"]
    return row


def summarize(alerts, resolutions):
    strategies = {s["id"]: strategy_stats(s["id"], alerts, resolutions) for s in STRATEGIES}
    allnet = [r["net_bps"] for r in scored(resolutions)]
    pooled = {"n": len(allnet), "win_rate_pct": round(float(np.mean(np.array(allnet) > 0) * 100), 1) if allnet else None,
              "expectancy_bps": round(float(np.mean(allnet)), 2) if allnet else None,
              "max_dd_unlevered_pct": max_dd(np.array(sorted_net(resolutions)) / 1e4) if allnet else None,
              "promotion_gate": gate_status(allnet)}
    return {"generated_at_utc": iso_utc(now_ms()), "generated_at_et": iso_et(now_ms()), "mode": MODE,
            "promotion_gate": PROMOTION_GATE, "strategies": strategies, "pooled": pooled,
            "totals": {"alerts": len([a for a in alerts if not a.get("synthetic")]), "resolved": len(allnet),
                       "unfilled": len([r for r in resolutions if r.get("exit_reason") == "UNFILLED"])}}


def sorted_net(resolutions):
    return [r["net_bps"] for r in sorted(scored(resolutions), key=lambda r: r["exit_bar_close_ms"])]


def forward_oos(resolutions, ledger_started_utc=None):
    out = {"generated_at_utc": iso_utc(now_ms()), "ledger_started_utc": ledger_started_utc, "promotion_gate": PROMOTION_GATE,
           "note": "Forward OOS = live paper alerts resolved after launch on data the strategies were never fitted on.",
           "strategies": {}}
    for st in STRATEGIES:
        rs = sorted(scored(resolutions, st["id"]), key=lambda r: r["exit_bar_close_ms"])
        eq1 = eqL = 1.0; curve = []
        for r in rs:
            eq1 *= 1 + r["net_bps"] / 1e4
            eqL *= 1 + r["levered_net_pct"] / 100
            curve.append({"t": r["exit_bar_close_utc"], "net_bps": r["net_bps"], "equity_1x": round(eq1, 5), "equity_lev": round(eqL, 5),
                          "leverage": r["leverage"], "exit_reason": r["exit_reason"]})
        net = [r["net_bps"] for r in rs]
        out["strategies"][st["id"]] = {"tier": gate_status(net)["tier"], "timeframe": st["timeframe"], "n": len(net),
                                       "return_1x_pct": round((eq1 - 1) * 100, 2), "return_lev_pct": round((eqL - 1) * 100, 2),
                                       "max_dd_1x_pct": max_dd(np.array(net) / 1e4) if net else None,
                                       "promotion_gate": gate_status(net), "backtest_oos_reference": st["oos_evidence"].get("oos"),
                                       "equity_curve": curve[-500:]}
    out["pooled"] = gate_status(sorted_net(resolutions))
    return out


# ------------------------------------------------------------------ cycle
def _busy(sid, bar_close_ms, alerts, res_by_id, after_exit=False):
    """One open paper position per strategy: busy if an earlier alert is unresolved or exits after this decision time.
    S1 (after_exit=True): next signal only on a bar strictly after the exit bar."""
    for a in alerts:
        if a["strategy_id"] != sid or a["signal_close_ms"] >= bar_close_ms:
            continue
        r = res_by_id.get(a["alert_id"])
        if r is None:
            return True
        if after_exit:
            if r["exit_bar_close_ms"] >= bar_close_ms:
                return True
        elif r["exit_bar_close_ms"] > bar_close_ms:
            return True
    return False


def run_cycle(frames, snap):
    c1h, c15, c4h, c1d, mk, fund, oi, tv = (frames[k] for k in ["c1h", "c15", "c4h", "c1d", "mk", "fund", "oi", "tv"])
    mk15, oi15, tv15 = frames.get("mk15"), frames.get("oi15"), frames.get("tv15")
    alerts = read_jsonl(P("alerts.jsonl"))
    resolutions = read_jsonl(P("resolutions.jsonl"))
    state = read_json(P("state.json"), {}) or {}
    state.setdefault("ledger_started_utc", iso_utc(now_ms()))

    # ---- resolve open alerts
    d1 = c1h[c1h.confirm == 1].merge(mk[mk.confirm == 1][["t", "mh", "ml"]], on="t", how="left").sort_values("t").reset_index(drop=True)
    q15 = c15[c15.confirm == 1].sort_values("t").reset_index(drop=True)
    q15s = path_s1(c15, mk15)
    done = {r["alert_id"] for r in resolutions}
    new_res = []
    for a in alerts:
        if a["alert_id"] in done or a.get("status") != "paper":
            continue
        tf = a.get("timeframe")
        if tf == "4h":
            r = simulate_f1(a, q15, fund)
        elif tf == "15m":
            r = simulate_s1(a, q15s, fund)
        else:
            r = simulate_1h(a, d1, fund)
        if r:
            new_res.append(r)
    try:
        from .shadow import tag_resolutions, runtime_cfg
        tag_resolutions(new_res, alerts, runtime_cfg(), p15=q15, fund=fund)
    except Exception:  # noqa - shadow tags must never fail a cycle
        pass
    append_jsonl(P("resolutions.jsonl"), new_res)
    resolutions += new_res
    res_by_id = {r["alert_id"]: r for r in resolutions}

    # ---- evaluate new closed bars
    d = build_features(c1h, mk, fund, oi, tv)
    a4 = build_4h(c4h, c1d)
    d15 = build_s1_features(c15, mk15, oi15, tv15) if len(c15) else None
    new_al = []
    existing = {(a["strategy_id"], a["signal_bar_open_ms"]) for a in alerts}
    latest_1h = int(d.t.iloc[-1]); latest_4h = int(a4.t.iloc[-1])
    latest_15m = int(d15.t.iloc[-1]) if d15 is not None and len(d15) else None
    s1h = state.get("last_eval_1h_ms"); s4 = state.get("last_eval_4h_ms"); s15 = state.get("last_eval_15m_ms")
    start1 = latest_1h if s1h is None else max(s1h + H, latest_1h - (CATCHUP_MAX_BARS_1H - 1) * H)
    start4 = latest_4h if s4 is None else max(s4 + 4 * H, latest_4h - (CATCHUP_MAX_BARS_4H - 1) * 4 * H)
    start15 = None
    if latest_15m is not None:
        start15 = latest_15m if s15 is None else max(s15 + M15, latest_15m - (CATCHUP_MAX_BARS_15M - 1) * M15)
    now = now_ms()
    for st in [s for s in STRATEGIES if s["enabled"]]:
        tf = st["timeframe"]
        if tf == "1h":
            frame, start, latest, bar = d, start1, latest_1h, H
        elif tf == "4h":
            frame, start, latest, bar = a4, start4, latest_4h, 4 * H
        else:
            if d15 is None or start15 is None:
                continue
            frame, start, latest, bar = d15, start15, latest_15m, M15
        after_exit = tf == "15m"
        for i in np.nonzero((frame.t.values >= start) & (frame.t.values <= latest))[0]:
            bt = int(frame.t.iloc[i])
            if (st["id"], bt) in existing or _busy(st["id"], bt + bar, alerts + new_al, res_by_id, after_exit=after_exit):
                continue
            stop_px = None
            if tf == "15m":
                side, stop_px = s1_signal(frame, int(i), st["params"])
            else:
                side = RULES[st["rule"]](frame, int(i), st["params"])
            if side == 0:
                continue
            if tf == "1h":
                nxt = c1h[c1h.t == bt + H]
                entry_ref = float(nxt.open.iloc[0]) if len(nxt) else float(d.close.iloc[i])
                a = make_alert_1h(st, d, int(i), side, entry_ref, bt + H, resolutions)
                a["entry_ref_basis"] = "next_bar_open" if len(nxt) else "signal_close_provisional"
            elif tf == "15m":
                nxt = c15[c15.t == bt + M15]
                entry_ref = float(nxt.open.iloc[0]) if len(nxt) else float(d15.close.iloc[i])
                a = make_alert_s1(st, d15, int(i), side, stop_px, entry_ref, bt + M15, resolutions, d,
                                  provisional=not len(nxt))
            else:
                if now >= bt + bar + 4 * H:
                    continue  # limit window already over (service was down) - never issue stale maker alerts
                a = make_alert_f1(st, a4, int(i), resolutions)
            new_al.append(a); existing.add((st["id"], bt))
    try:
        from .shadow import tag_alerts
        tag_alerts(new_al)
    except Exception:  # noqa - shadow tags must never fail a cycle
        pass
    append_jsonl(P("alerts.jsonl"), new_al)
    alerts += new_al
    state["last_eval_1h_ms"] = latest_1h
    state["last_eval_4h_ms"] = latest_4h
    if latest_15m is not None:
        state["last_eval_15m_ms"] = latest_15m

    # ---- signal snapshot
    r = d.iloc[-1]; r4 = a4.iloc[-1]
    res_by_id = {x["alert_id"]: x for x in resolutions}
    open_al = [a for a in alerts if a["alert_id"] not in res_by_id]
    per = {}
    for st in STRATEGIES:
        if st["timeframe"] == "1h":
            frame, i = d, len(d) - 1
            side = RULES[st["rule"]](frame, i, st["params"])
        elif st["timeframe"] == "4h":
            frame, i = a4, len(a4) - 1
            side = RULES[st["rule"]](frame, i, st["params"])
        else:
            if d15 is None or not len(d15):
                side = 0
            else:
                side, _ = s1_signal(d15, len(d15) - 1, st["params"])
        sig = {1: "LONG", -1: "SHORT", 0: "no_signal"}[side]
        mine = [a for a in open_al if a["strategy_id"] == st["id"]]
        last = next((a for a in reversed(alerts) if a["strategy_id"] == st["id"]), None)
        row = {"tier": gate_status([x["net_bps"] for x in scored(resolutions, st["id"])])["tier"],
               "timeframe": st["timeframe"], "latest_bar_signal": sig,
               "status": "open_paper_position" if mine else ("signal" if sig != "no_signal" else "flat"),
               "open_alert": mine[-1] if mine else None,
               "last_alert_id": last["alert_id"] if last else None, "description": st["description"]}
        if st["timeframe"] == "15m" and d15 is not None and len(d15):
            rr = d15.iloc[-1]
            row.update({"rvol_tod": _f(rr.rvol_tod, 2), "oi_chg_15m": _f(rr.oi1b, 5),
                        "taker_imbalance": _f(rr.imb_share, 3), "clv": _f(rr.clv, 3),
                        "plo24": _f(rr.plo, 1), "phi24": _f(rr.phi, 1),
                        "oi_15m_coverage_last_24h_bars": int(d15.oi1b.notna().iloc[-96:].sum())})
        per[st["id"]] = row
    signal = {
        "generated_at_utc": iso_utc(now), "generated_at_et": iso_et(now), "mode": MODE, "paper_only": True,
        "price": {"btc_perp_okx": snap["prices"]["okx_perp_last"], "btc_spot_coinbase": snap["prices"]["coinbase_spot_last"],
                  "basis_bps": snap["prices"]["basis_bps"], "last_closed_1h_close": round(float(r.close), 1),
                  "last_closed_1h_close_et": iso_et(int(r.t) + H)},
        "data_ok": snap["ok"], "data_problems": snap["problems"],
        "regime": {"h1": regime(r), "session": session(r), "daily": "bear" if r4.bear else ("bull" if r4.bull else "neutral"),
                   "rsi14_4h": _f(r4.rsi, 2), "atr14_4h": _f(r4.atr, 1), "ema50_1h": _f(r.ema50, 1), "ema200_1h": _f(r.ema200, 1),
                   "atr14_1h": _f(r.atr, 1), "bbw_pct_1h": _f(r.bbw_pct, 3), "fund_pct_90d": _f(r.fund_pct, 3),
                   "funding_current": snap["funding"]["rate"], "next_funding_utc": snap["funding"]["next_funding_utc"],
                   "oi_chg24": _f(r.oi_chg24, 4), "cvd6": _f(r.cvd6, 3)},
        "strategies": per,
        "new_alerts": [a["alert_id"] for a in new_al], "new_resolutions": [x["alert_id"] for x in new_res],
        "messages": [format_alert(a) for a in new_al],
    }
    summary = summarize(alerts, resolutions)
    write_json(P("summary.json"), summary)
    write_json(P("latest_signal.json"), signal)
    write_json(P("forward_oos.json"), forward_oos(resolutions, state["ledger_started_utc"]))
    write_json(P("state.json"), state)
    return {"signal": signal, "summary": summary, "new_alerts": new_al, "new_resolutions": new_res}
