"""Zero-risk SHADOW trackers for the Phase 1 paper ledger (paper-hypothesis / shadow-only; never places orders, no keys).

1. tsmom14_daily_voltarget: once per closed UTC day (after 00:00 UTC): 14d return sign, 20d realized vol (log, sqrt(365)),
   target = sign * min(cap, target_vol / rv20), BTC vs 200d SMA regime. Daily mark-to-market paper equity with BIP fees
   (3.2 bps x |turnover|), 8h funding on the held exposure, T-bill accrual on idle cash. Rebalance band 10% (= v5 research).
2. meta_c_shadow: 3-sleeve Meta C (prev close BTC<SMA200: 40 trend / 40 F1 / 20 T-bill; else 60 / 0 / 40), F1 sleeve at
   min(F1 leverage, 3.9x BIP overnight cap), realized on F1 paper resolutions + open F1 positions marked at the day close.
3. trend_tbills_shadow: 2-sleeve Trend + T-bills (NO F1) = Meta C with the F1 weight moved to T-bills (v5 verify_meta_c_oos.py:
   meta(TLS, held_ls, zero, wb=(0.4, 0.0, 0.6))): prev close BTC<SMA200 -> 40 trend / 60 T-bill; else 60 trend / 40 T-bill.
   Same trend sleeve, rebalance cost and T-bill accrual as meta_c_shadow; never reads F1 alerts/resolutions.
4. Shadow tags on alerts/resolutions: is_weekday, in_f1_top12_utc_hours, qqq_above_sma50, mstr_premium_z (cached daily,
   timeout + null fallback), and shadow_f1_2r_tp (F1 resolved with a 2R take-profit alongside the primary 1.5R).
Everything here is wrapped so a failure never blocks the live cycle or the primary alert logic.
Files (in DATA_DIR): shadow.json (state), shadow_daily.jsonl (append-only daily rows), shadow_f1_2r.jsonl (append-only).
PAPER ONLY. live_orders_enabled is always False. No exchange keys, no order endpoints.
"""
import copy, json, math, os, subprocess
from datetime import datetime, timezone
import numpy as np
import pandas as pd
from .common import data_dir, dpath, read_json, write_json, append_jsonl, read_jsonl, iso_utc, now_ms, UA

D_MS = 86_400_000
M15 = 900_000
F1_TOP12_UTC_HOURS = frozenset({1, 4, 5, 8, 9, 12, 14, 16, 17, 20, 21, 22})
DEFAULTS = {
    "enabled": True, "start_equity": 10000.0, "lookback_days": 14, "rv_days": 20, "sma_days": 200,
    "target_vol": 0.30, "max_exposure": 3.0, "rebalance_band": 0.10, "fee_bps_side": 3.2,
    "tbill_apr": 0.042, "tbill_note": "assumed constant T-bill yield (3m ^IRX ~4.2%); override in config.shadow.tbill_apr",
    "meta_c": {"bear": {"trend": 0.4, "f1": 0.4, "cash": 0.2}, "bull": {"trend": 0.6, "f1": 0.0, "cash": 0.4}, "f1_lev_cap": 3.9},
    # Trend + T-bills (no F1): Meta C weights with F1 weight -> T-bills (bear 0.4/0.0/0.6, bull 0.6/0.0/0.4)
    "trend_tbills": {"bear": {"trend": 0.4, "f1": 0.0, "cash": 0.6}, "bull": {"trend": 0.6, "f1": 0.0, "cash": 0.4}},
    "catchup_max_days": 10, "http_timeout_s": 8, "f1_shadow_tp_r": 2.0,
}
TREND_ID = "tsmom14_daily_voltarget"
META_ID = "meta_c_shadow"
TT_ID = "trend_tbills_shadow"


def tt_weights(sc, regime):
    """Trend+T-bills weights for a regime; F1 weight is forced to 0 (zero-F1 guarantee) and folded into T-bills."""
    w = dict(sc["trend_tbills"]["bear" if regime == "bear" else "bull"])
    extra = float(w.get("f1", 0.0) or 0.0)
    return {"trend": float(w["trend"]), "f1": 0.0, "cash": float(w["cash"]) + extra}


def _tt_bootstrap(sc, d, r):
    want = float(r.target); w = tt_weights(sc, r.regime); fee = sc["fee_bps_side"] / 1e4
    tt = {"id": TT_ID, "status": "paper-hypothesis/shadow-only", "started_day": str(d.date()), "last_day": str(d.date()),
          "equity": sc["start_equity"] * (1 - w["trend"] * abs(want) * fee), "weights": w, "regime_prev_close": r.regime,
          "trend_pos": want, "eq_hist": [], "mtm_hist": []}
    tt["eq_hist"] = [tt["equity"]]; tt["mtm_hist"] = [tt["equity"]]
    return tt


def shadow_cfg(cfg=None):
    out = copy.deepcopy(DEFAULTS)
    src = cfg if cfg is not None else runtime_cfg()
    for k, v in (src.get("shadow") or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k].update(v)
        else:
            out[k] = v
    return out


def runtime_cfg():
    from .config import SHADOW, MODE
    return {"shadow": copy.deepcopy(SHADOW), "mode": MODE, "live_orders_enabled": False,
            "paths": {"market_dir": "market"}}


def _p(name):
    return dpath(name)


def load_state():
    return read_json(_p("shadow.json"), {}) or {}


def save_state(s):
    write_json(_p("shadow.json"), s)


def _alerts():
    return read_jsonl(dpath("ledger", "alerts.jsonl"))


def _resolutions():
    return read_jsonl(dpath("ledger", "resolutions.jsonl"))


def _market_dir(md=None):
    return md or os.path.join(data_dir(), "market")


# ------------------------------------------------------------------ F1 field adapters (live engine + reference schema)
def _is_f1_alert(a):
    if not a:
        return False
    return (a.get("resolver") == "f1_maker_15m" or a.get("strategy_id") == "F1_4h_short_bear"
            or a.get("timeframe") == "4h")


def _is_unfilled(r):
    return bool(r.get("unfilled") or r.get("exit_reason") == "UNFILLED")


def _f1_limit(a):
    if a.get("limit_price") is not None:
        return float(a["limit_price"])
    if a.get("entry_limit") is not None:
        return float(a["entry_limit"])
    return float((a.get("exit_rule") or {})["limit"])


def _f1_decision_ms(a):
    if a.get("decision_close_ms") is not None:
        return int(a["decision_close_ms"])
    return int(a["signal_close_ms"])


def _f1_valid_until_ms(a):
    if a.get("valid_until_ms") is not None:
        return int(a["valid_until_ms"])
    return _f1_decision_ms(a) + 4 * 3600_000


def _f1_maker_fee(a):
    cm = a.get("cost_model") or {}
    if cm.get("maker_fee_bps_side") is not None:
        return float(cm["maker_fee_bps_side"]) / 1e4
    if cm.get("maker_bps_side") is not None:
        return float(cm["maker_bps_side"]) / 1e4
    return 2.0 / 1e4


def _closed_15m(c15):
    if c15 is None or len(c15) == 0:
        return c15
    d = c15
    if "confirm" in d.columns:
        d = d[d.confirm == 1]
    cols = [c for c in ("t", "open", "high", "low", "close") if c in d.columns]
    return d[cols].sort_values("t").drop_duplicates("t").reset_index(drop=True)


# ------------------------------------------------------------------ tags
def is_weekday(ms):
    return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).weekday() < 5


def in_f1_top12(ms):
    return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).hour in F1_TOP12_UTC_HOURS


def time_tags(ms, basis):
    if ms is None:
        return {"is_weekday": None, "in_f1_top12_utc_hours": None, "tag_time_basis": basis, "tag_time_utc": None}
    return {"is_weekday": is_weekday(ms), "in_f1_top12_utc_hours": in_f1_top12(ms), "tag_time_basis": basis, "tag_time_utc": iso_utc(int(ms))}


def macro_tags(state=None):
    m = (state if state is not None else load_state()).get("macro") or {}
    return {"qqq_above_sma50": m.get("qqq_above_sma50"), "mstr_premium_z": m.get("mstr_premium_z"), "macro_asof_day": m.get("day")}


def tag_alerts(alerts, state=None):
    """Adds shadow_tags in place. Time basis = expected entry time (bar after signal / F1 limit placement at the 4h close);
    the realized fill time is re-tagged on the resolution."""
    st = state if state is not None else load_state()
    mt = macro_tags(st)
    for a in alerts:
        try:
            ms = (a.get("entry_bar_open_ms") or a.get("decision_close_ms") or a.get("signal_close_ms")
                  or a.get("signal_bar_open_ms"))
            a["shadow_tags"] = {**time_tags(ms, "expected_entry_bar_open"), **mt, "shadow_only": True}
        except Exception as e:  # noqa
            a["shadow_tags"] = {"error": repr(e)[:200], "shadow_only": True}
    return alerts


def _f1_2r_alert(a, tp_r):
    b = copy.deepcopy(a)
    ex = dict(b.get("exit_rule") or {})
    lim = _f1_limit(b)
    sl = float(ex.get("sl") if ex.get("sl") is not None else b.get("stop_loss"))
    risk = abs(sl - lim)
    # F1 is a short: TP sits below the limit. Live engine uses absolute tp; reference uses tp_r.
    ex["tp_r"] = tp_r
    ex["tp"] = lim - tp_r * risk
    if ex.get("limit") is None:
        ex["limit"] = lim
    if ex.get("sl") is None:
        ex["sl"] = sl
    b["exit_rule"] = ex
    b["tp_r"] = tp_r
    b["tp1"] = ex["tp"]
    return b


def shadow_f1_2r(a, p15, fund, cfg, tp_r=2.0):
    """F1 resolved with a fixed tp_r take-profit on the same 15m path / costs. None-safe."""
    from .engine import simulate_f1
    q = _closed_15m(p15) if p15 is not None else p15
    r = simulate_f1(_f1_2r_alert(a, tp_r), q, fund)
    if r is None:
        return {"status": "open", "tp_r": tp_r}
    if _is_unfilled(r):
        return {"status": "unfilled", "tp_r": tp_r}
    return {"status": "resolved", "tp_r": tp_r, "exit_reason": r["exit_reason"], "exit_price": r["exit_price"],
            "take_profit": r.get("take_profit") if r.get("take_profit") is not None else _f1_2r_alert(a, tp_r)["exit_rule"]["tp"],
            "net_bps": r["net_bps"], "gross_bps": r["gross_bps"], "hold_h": r["hold_h"],
            "levered_net_pct": r["levered_net_pct"], "exit_bar_close_utc": r["exit_bar_close_utc"]}


def tag_resolutions(new, alerts, cfg, p15=None, fund=None, state=None):
    """Tags new resolutions in place (time tags on the actual entry bar; F1 2R shadow). Pending 2R shadows are queued in shadow.json."""
    st = state if state is not None else load_state()
    sc = shadow_cfg(cfg)
    by_id = {a["alert_id"]: a for a in alerts}
    pend = st.setdefault("pending_f1_2r", [])
    changed = False
    for r in new:
        try:
            ms = r.get("entry_bar_open_ms") if not _is_unfilled(r) else None
            tags = {**time_tags(ms, "actual_entry_bar_open"), **macro_tags(st), "shadow_only": True}
            a = by_id.get(r["alert_id"])
            if a is not None and _is_f1_alert(a):
                if _is_unfilled(r):
                    tags["shadow_f1_2r_tp"] = {"status": "unfilled", "tp_r": sc["f1_shadow_tp_r"]}
                elif p15 is None or fund is None:
                    tags["shadow_f1_2r_tp"] = {"status": "unavailable", "tp_r": sc["f1_shadow_tp_r"]}
                else:
                    s2 = shadow_f1_2r(a, p15, fund, cfg, sc["f1_shadow_tp_r"])
                    tags["shadow_f1_2r_tp"] = s2
                    if s2["status"] == "open" and r["alert_id"] not in pend:
                        pend.append(r["alert_id"]); changed = True
                    elif s2["status"] == "resolved":
                        append_jsonl(_p("shadow_f1_2r.jsonl"), [{"alert_id": r["alert_id"], "primary_net_bps": r.get("net_bps"),
                                                                "primary_exit": r.get("exit_reason"), **s2}])
                tags["primary_tp_r"] = (a.get("exit_rule") or {}).get("tp_r") or a.get("tp_r")
            r["shadow_tags"] = tags
        except Exception as e:  # noqa
            r["shadow_tags"] = {"error": repr(e)[:200], "shadow_only": True}
    if changed and state is None:
        save_state(st)
    return new


def resolve_pending_f1_2r(state, alerts, resolutions, cfg, p15, fund):
    pend = state.get("pending_f1_2r") or []
    if not pend:
        return []
    by_id = {a["alert_id"]: a for a in alerts}
    res_by = {r["alert_id"]: r for r in resolutions}
    done, keep = [], []
    for aid in pend:
        a = by_id.get(aid)
        if a is None:
            continue
        s2 = shadow_f1_2r(a, p15, fund, cfg, shadow_cfg(cfg)["f1_shadow_tp_r"])
        if s2["status"] == "open":
            keep.append(aid); continue
        pr = res_by.get(aid, {})
        done.append({"alert_id": aid, "primary_net_bps": pr.get("net_bps"), "primary_exit": pr.get("exit_reason"), **s2})
    append_jsonl(_p("shadow_f1_2r.jsonl"), done)
    state["pending_f1_2r"] = keep
    return done


# ------------------------------------------------------------------ public data (GET only, short timeout, null fallback)
def _get(url, timeout):
    out = subprocess.run(["curl", "-s", "-m", str(timeout), "-A", UA, "-w", "\n%{http_code}", url],
                         capture_output=True, text=True, timeout=timeout + 3)
    body, _, code = out.stdout.rpartition("\n")
    if code.strip() != "200":
        raise RuntimeError(f"HTTP {code.strip() or 'ERR'} {url}")
    return json.loads(body)


def yahoo_daily(sym, timeout, rng="2y", getter=None):
    js = (getter or _get)(f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}?range={rng}&interval=1d", timeout)
    r = js["chart"]["result"][0]
    s = pd.Series(r["indicators"]["quote"][0]["close"], index=pd.to_datetime(r["timestamp"], unit="s", utc=True), dtype="float64").dropna()
    s.index = s.index.tz_convert("America/New_York").normalize().tz_localize(None)
    return s[~s.index.duplicated(keep="last")]


def coinbase_daily(timeout, days=420, getter=None, now=None):
    """Closed Coinbase BTC-USD UTC daily candles (index = day open, UTC naive). <=300 per request -> paged."""
    g = getter or _get
    end = (int((now or now_ms()) // D_MS)) * D_MS  # today's open (forming bar excluded below)
    rows = {}
    cur_end = end
    while len(rows) < days:
        start = cur_end - 299 * D_MS
        js = g(f"https://api.exchange.coinbase.com/products/BTC-USD/candles?granularity=86400&start={iso_utc(start)}&end={iso_utc(cur_end)}", timeout)
        if not js:
            break
        for t, lo, hi, op, cl, v in js:
            rows[int(t) * 1000] = cl
        if min(int(x[0]) * 1000 for x in js) > start + D_MS:
            break
        cur_end = start - D_MS
    s = pd.Series(rows).sort_index()
    s = s[s.index < end]
    s.index = pd.to_datetime(s.index, unit="ms", utc=True).tz_localize(None)
    return s.astype(float)


def okx_daily_fallback(md):
    candidates = [os.path.join(md, "okx_1dutc.csv"), os.path.join(md, "c1d.csv")]
    path = next((p for p in candidates if os.path.exists(p)), None)
    if path is None:
        raise FileNotFoundError(f"no OKX daily csv in {md}")
    d = pd.read_csv(path)
    if "confirm" in d.columns:
        d = d[d.confirm == 1]
    d = d.sort_values("t")
    s = pd.Series(d.close.values.astype(float), index=pd.to_datetime(d.t, unit="ms", utc=True).dt.tz_localize(None))
    return s


def qqq_above_sma50(q):
    if q is None or len(q) < 50:
        return None
    return bool(q.iloc[-1] > q.iloc[-50:].mean())


def mstr_premium_z(mstr, btc):
    """v5 track2b proxy: ratio=MSTR/BTC on the BTC calendar (ffill weekends); z=(ratio/SMA60-1)/std250(ratio/SMA60-1)."""
    if mstr is None or btc is None or len(btc) < 320:
        return None
    m = mstr.reindex(btc.index.union(mstr.index)).ffill().reindex(btc.index)
    ratio = m / btc
    dev = ratio / ratio.rolling(60).mean() - 1
    z = dev / dev.rolling(250).std()
    z = z.dropna()
    return None if z.empty or not np.isfinite(z.iloc[-1]) else round(float(z.iloc[-1]), 3)


def refresh_macro(state, cfg, btc=None, getter=None, today=None):
    """Once per UTC day. Any failure -> value null + error note; never raises."""
    sc = shadow_cfg(cfg)
    day = today or datetime.now(timezone.utc).strftime("%Y-%m-%d")
    m = state.get("macro") or {}
    if m.get("day") == day and (not m.get("errors") or now_ms() - int(m.get("fetched_ms", 0)) < 3 * 3600_000):
        return m
    out = {"day": day, "qqq_above_sma50": None, "mstr_premium_z": None, "errors": [], "fetched_at_utc": iso_utc(now_ms()), "fetched_ms": now_ms()}
    try:
        out["qqq_above_sma50"] = qqq_above_sma50(yahoo_daily("QQQ", sc["http_timeout_s"], "6mo", getter))
    except Exception as e:  # noqa
        out["errors"].append(f"QQQ: {e!r}"[:200])
    try:
        out["mstr_premium_z"] = mstr_premium_z(yahoo_daily("MSTR", sc["http_timeout_s"], "2y", getter), btc)
        if btc is None:
            out["errors"].append("MSTR: no BTC daily series")
    except Exception as e:  # noqa
        out["errors"].append(f"MSTR: {e!r}"[:200])
    state["macro"] = out
    return out


# ------------------------------------------------------------------ tsmom14 daily vol-target
def tsmom_table(close, sc):
    """close: Series of CLOSED daily closes (index day open, ascending). Row d = values known at the close of day d."""
    c = close.astype(float)
    lr = np.log(c).diff()
    t = pd.DataFrame({"close": c})
    t["ret14"] = c / c.shift(sc["lookback_days"]) - 1
    t["sign"] = np.where(t.ret14.isna(), 0, np.sign(t.ret14))
    t["rv20"] = lr.rolling(sc["rv_days"]).std() * math.sqrt(365)
    t["target"] = (t["sign"] * np.minimum(sc["max_exposure"], sc["target_vol"] / t.rv20)).fillna(0.0)
    t["sma200"] = c.rolling(sc["sma_days"]).mean()
    t["regime"] = pd.Series([None if pd.isna(m) else ("bull" if x >= m else "bear") for x, m in zip(c.values, t.sma200.values)], index=t.index, dtype=object)
    return t


def funding_for_day(fund, day_open_ms):
    """Sum of 8h settlements charged to UTC day d: settlements with ft in (d 00:00, d+1 00:00] (as research lib5.funding_daily)."""
    if fund is None or len(fund) == 0:
        return 0.0, 0
    f = fund[(fund.ft > day_open_ms) & (fund.ft <= day_open_ms + D_MS)]
    return float(f.rate.sum()), int(len(f))


def _rebalance(pos, want, band):
    return bool((np.sign(want) != np.sign(pos)) or abs(want - pos) > band * max(1.0, abs(want)))


def f1_day_realized(resolutions, day_open_ms, lev_cap):
    out, n = 0.0, 0
    for r in resolutions:
        if r.get("strategy_id") != "F1_4h_short_bear" or _is_unfilled(r) or r.get("synthetic"):
            continue
        if r.get("net_bps") is None:
            continue
        t = r.get("exit_bar_close_ms")
        if t is not None and day_open_ms < t <= day_open_ms + D_MS:
            L = min(float(r.get("leverage", lev_cap)), lev_cap)
            out += -1.0 if r.get("liquidated") else L * float(r["net_bps"]) / 1e4
            n += 1
    return out, n


def f1_open_mtm(alerts, resolutions, c15, asof_ms, lev_cap):
    """Unrealized levered return of filled-but-unresolved F1 paper shorts marked at the last 15m close <= asof_ms."""
    done = {r["alert_id"] for r in resolutions}
    p = _closed_15m(c15)
    if p is None or len(p) == 0:
        return 0.0, 0
    p = p[p.t + M15 <= asof_ms]
    if len(p) == 0:
        return 0.0, 0
    last = float(p.close.iloc[-1]); u, n = 0.0, 0
    for a in alerts:
        if not _is_f1_alert(a) or a["alert_id"] in done or a.get("synthetic"):
            continue
        try:
            lim = _f1_limit(a); t0 = _f1_decision_ms(a); t1 = _f1_valid_until_ms(a)
        except Exception:  # noqa
            continue
        w = p[(p.t >= t0) & (p.t < t1)]
        hit = w[w.high > lim]
        if len(hit) == 0:
            continue
        ent = max(float(hit.open.iloc[0]), lim)
        L = min(float(a.get("leverage_suggested", lev_cap)), lev_cap)
        mk = _f1_maker_fee(a)
        u += L * (-(last / ent - 1) - mk); n += 1
    return u, n


def _maxdd(eq_hist):
    if not eq_hist:
        return 0.0
    e = np.asarray(eq_hist, float); pk = np.maximum.accumulate(e)
    return round(float((1 - e / pk).max() * 100), 2)


def step_days(state, table, cfg, fund=None, alerts=(), resolutions=(), c15=None, now=None):
    """Advance both shadow trackers over newly closed days. Returns (daily_rows, messages)."""
    sc = shadow_cfg(cfg); mc = sc["meta_c"]; fee = sc["fee_bps_side"] / 1e4; tb = sc["tbill_apr"] / 365.0
    tr = state.get(TREND_ID); me = state.get(META_ID)
    days = [d for d in table.index if not pd.isna(table.loc[d, "close"])]
    rows, msgs = [], []
    if not days:
        return rows, msgs
    ms_of = lambda d: int(pd.Timestamp(d).tz_localize("UTC").value // 1_000_000)
    if tr is None:  # bootstrap on the latest closed day: enter target at its close, no backfill
        d = days[-1]; r = table.loc[d]; want = float(r.target)
        tr = {"id": TREND_ID, "status": "paper-hypothesis/shadow-only", "started_day": str(d.date()), "last_day": str(d.date()),
              "equity": sc["start_equity"] * (1 - abs(want) * fee), "pos": want, "fees_cum": sc["start_equity"] * abs(want) * fee,
              "funding_cum": 0.0, "tbill_cum": 0.0, "regime": r.regime, "direction": int(np.sign(want)), "eq_hist": []}
        tr["eq_hist"] = [tr["equity"]]
        w = mc["bear"] if r.regime == "bear" else mc["bull"]
        me = {"id": META_ID, "status": "paper-hypothesis/shadow-only", "started_day": str(d.date()), "last_day": str(d.date()),
              "equity": sc["start_equity"] * (1 - w["trend"] * abs(want) * fee), "weights": w, "regime_prev_close": r.regime,
              "f1_lev_cap": mc["f1_lev_cap"], "eq_hist": [], "mtm_hist": []}
        me["eq_hist"] = [me["equity"]]; me["mtm_hist"] = [me["equity"]]
        tt = _tt_bootstrap(sc, d, r)
        state[TREND_ID], state[META_ID], state[TT_ID] = tr, me, tt
        row = {"day": str(d.date()), "kind": "bootstrap", "close": round(float(r.close), 2), "ret14": _r(r.ret14, 5), "rv20": _r(r.rv20, 4),
               "target": round(want, 4), "sma200": _r(r.sma200, 1), "regime": r.regime, "trend_equity": round(tr["equity"], 2),
               "meta_c_equity": round(me["equity"], 2), "weights": w,
               "trend_tbills_equity": round(tt["equity"], 2), "trend_tbills_weights": tt["weights"]}
        append_jsonl(_p("shadow_daily.jsonl"), [row]); rows.append(row)
        return rows, msgs
    last = pd.Timestamp(tr["last_day"])
    tt = state.get(TT_ID)
    if tt is None and last in table.index:
        tt = _tt_bootstrap(sc, last, table.loc[last]); state[TT_ID] = tt
        row = {"day": str(last.date()), "kind": "bootstrap_trend_tbills", "close": round(float(table.loc[last, "close"]), 2),
               "target": round(float(table.loc[last, "target"]), 4), "regime": table.loc[last, "regime"],
               "trend_tbills_equity": round(tt["equity"], 2), "trend_tbills_weights": tt["weights"],
               "note": "migrated pre-existing shadow.json (trend/meta_c untouched)"}
        append_jsonl(_p("shadow_daily.jsonl"), [row]); rows.append(row)
    new_days = [d for d in days if d > last][-sc["catchup_max_days"]:]
    for d in new_days:
        r = table.loc[d]; prev = table.index[table.index.get_loc(d) - 1]
        pc = float(table.loc[prev, "close"]); ret = float(r.close) / pc - 1
        p = float(tr["pos"]); f_rate, f_n = funding_for_day(fund, ms_of(d))
        fund_cost = p * f_rate                                   # long pays positive funding; short receives
        tbill = tb * (1 - min(abs(p), 1.0))
        r_tr = p * ret - fund_cost + tbill
        want = float(r.target); fee_cost = 0.0
        if _rebalance(p, want, sc["rebalance_band"]):
            fee_cost = abs(want - p) * fee; newp = want
        else:
            newp = p * (1 + ret) / (1 + p * ret) if (1 + p * ret) > 0 else 0.0
        r_tr -= fee_cost
        e0 = tr["equity"]; tr["equity"] = e0 * (1 + r_tr)
        tr["fees_cum"] += e0 * fee_cost; tr["funding_cum"] += e0 * fund_cost; tr["tbill_cum"] += e0 * tbill
        # Meta C: weights from regime at the PREVIOUS close
        reg_prev = table.loc[prev, "regime"]
        w = mc["bear"] if reg_prev == "bear" else mc["bull"]
        w_old = me.get("weights") or w
        f1r, f1n = f1_day_realized(resolutions, ms_of(d), mc["f1_lev_cap"])
        u, un = f1_open_mtm(alerts, resolutions, c15, ms_of(d) + D_MS, mc["f1_lev_cap"])
        r_f1 = f1r + (tb if un == 0 else 0.0)
        reb = abs(w["trend"] - w_old["trend"]) * abs(p) * fee
        r_me = w["trend"] * (p * ret - fund_cost + tbill - fee_cost) + w["f1"] * r_f1 + w["cash"] * tb - reb
        m0 = me["equity"]; me["equity"] = m0 * (1 + r_me); me["weights"] = w; me["regime_prev_close"] = reg_prev
        mtm = me["equity"] * (1 + w["f1"] * u)
        # Trend + T-bills (no F1): same trend-sleeve return + rebalance cost as Meta C, F1 weight -> T-bills
        wt = tt_weights(sc, reg_prev)
        if tt is None:
            tt = _tt_bootstrap(sc, prev, table.loc[prev]); state[TT_ID] = tt
        wt_old = tt.get("weights") or wt
        reb_tt = abs(wt["trend"] - wt_old["trend"]) * abs(p) * fee
        r_tt = wt["trend"] * (p * ret - fund_cost + tbill - fee_cost) + wt["cash"] * tb - reb_tt
        t0 = tt["equity"]; tt["equity"] = t0 * (1 + r_tt); tt["weights"] = wt; tt["regime_prev_close"] = reg_prev
        tt["trend_pos"] = newp; tt["last_day"] = str(d.date())
        tt["eq_hist"] = (tt.get("eq_hist") or [])[-3650:] + [tt["equity"]]
        tt["mtm_hist"] = (tt.get("mtm_hist") or [])[-3650:] + [tt["equity"]]
        tr["eq_hist"] = (tr.get("eq_hist") or [])[-3650:] + [tr["equity"]]
        me["eq_hist"] = (me.get("eq_hist") or [])[-3650:] + [me["equity"]]
        me["mtm_hist"] = (me.get("mtm_hist") or [])[-3650:] + [mtm]
        flip_reg = r.regime != tr.get("regime"); flip_dir = int(np.sign(want)) != tr.get("direction")
        if flip_reg or flip_dir:
            msgs.append("\n".join([
                f"[PAPER SHADOW] {TREND_ID} | day {d.date()} closed {r.close:.1f}" + (f" | regime {tr.get('regime')} -> {r.regime}" if flip_reg else "")
                + (f" | direction {tr.get('direction')} -> {int(np.sign(want))}" if flip_dir else ""),
                f"14d ret {r.ret14*100:+.2f}% | rv20 {r.rv20*100:.1f}% | target {want:+.2f}x (cap {sc['max_exposure']}x) | SMA200 {r.sma200:.0f}",
                f"Meta C weights next day: trend {(mc['bear'] if r.regime=='bear' else mc['bull'])['trend']:.0%} / F1 {(mc['bear'] if r.regime=='bear' else mc['bull'])['f1']:.0%} / T-bill {(mc['bear'] if r.regime=='bear' else mc['bull'])['cash']:.0%}",
                "SHADOW / PAPER ONLY - no order placed."]))
        tr["regime"] = r.regime; tr["direction"] = int(np.sign(want)); tr["pos"] = newp; tr["last_day"] = str(d.date())
        me["last_day"] = str(d.date())
        row = {"day": str(d.date()), "kind": "daily", "close": round(float(r.close), 2), "ret_1d": round(ret, 6), "ret14": _r(r.ret14, 5),
               "rv20": _r(r.rv20, 4), "sma200": _r(r.sma200, 1), "regime": r.regime, "held_pos": round(p, 4), "target": round(want, 4),
               "new_pos": round(newp, 4), "rebalanced": fee_cost > 0, "fee_bps_of_equity": round(fee_cost * 1e4, 3),
               "funding_rate_sum": round(f_rate, 8), "funding_settlements": f_n, "funding_bps_of_equity": round(fund_cost * 1e4, 3),
               "tbill_bps": round(tbill * 1e4, 3), "trend_ret": round(r_tr, 6), "trend_equity": round(tr["equity"], 2),
               "trend_maxdd_pct": _maxdd(tr["eq_hist"]), "meta_c_weights": w, "f1_realized_lev_ret": round(f1r, 6), "f1_resolved_n": f1n,
               "f1_open_n": un, "f1_unrealized_lev_ret": round(u, 6), "meta_c_ret": round(r_me, 6), "meta_c_equity": round(me["equity"], 2),
               "meta_c_equity_mtm": round(mtm, 2), "meta_c_maxdd_mtm_pct": _maxdd(me["mtm_hist"]),
               "trend_tbills_weights": wt, "trend_tbills_ret": round(r_tt, 6), "trend_tbills_equity": round(tt["equity"], 2),
               "trend_tbills_maxdd_pct": _maxdd(tt["mtm_hist"]), "regime_flip": bool(flip_reg), "direction_flip": bool(flip_dir)}
        append_jsonl(_p("shadow_daily.jsonl"), [row]); rows.append(row)
        last = d
    return rows, msgs


def _r(x, n):
    return None if x is None or pd.isna(x) else round(float(x), n)


def summary(state):
    tr, me, tt = state.get(TREND_ID) or {}, state.get(META_ID) or {}, state.get(TT_ID) or {}
    return {TREND_ID: {k: tr.get(k) for k in ("status", "started_day", "last_day", "equity", "pos", "regime", "direction", "fees_cum", "funding_cum", "tbill_cum")}
            | {"maxdd_pct": _maxdd(tr.get("eq_hist") or [])},
            META_ID: {k: me.get(k) for k in ("status", "started_day", "last_day", "equity", "weights", "regime_prev_close", "f1_lev_cap")}
            | {"equity_mtm": (me.get("mtm_hist") or [None])[-1], "maxdd_mtm_pct": _maxdd(me.get("mtm_hist") or [])},
            TT_ID: {k: tt.get(k) for k in ("status", "started_day", "last_day", "equity", "weights", "regime_prev_close", "trend_pos")}
            | {"equity_mtm": (tt.get("mtm_hist") or [None])[-1], "maxdd_mtm_pct": _maxdd(tt.get("mtm_hist") or []), "f1_exposure": 0.0},
            "macro": state.get("macro"), "pending_f1_2r": len(state.get("pending_f1_2r") or [])}


def concise_summary(state=None):
    """Small additive payload for /api/signal and /api/paper-ledger. Never raises."""
    try:
        st = state if state is not None else load_state()
        s = summary(st)
        return {"paper_only": True, "live_orders_enabled": False, "status": "paper-hypothesis/shadow-only",
                "updated_at_utc": st.get("updated_at_utc"),
                TREND_ID: {k: s[TREND_ID].get(k) for k in ("status", "equity", "pos", "regime", "direction", "last_day", "maxdd_pct")},
                META_ID: {k: s[META_ID].get(k) for k in ("status", "equity", "equity_mtm", "weights", "regime_prev_close", "last_day", "maxdd_mtm_pct")},
                TT_ID: {k: s[TT_ID].get(k) for k in ("status", "equity", "weights", "regime_prev_close", "trend_pos", "last_day", "f1_exposure", "maxdd_mtm_pct")},
                "macro": {"qqq_above_sma50": (s.get("macro") or {}).get("qqq_above_sma50"),
                          "mstr_premium_z": (s.get("macro") or {}).get("mstr_premium_z"),
                          "day": (s.get("macro") or {}).get("day")}}
    except Exception as e:  # noqa
        return {"paper_only": True, "live_orders_enabled": False, "status": "paper-hypothesis/shadow-only", "error": repr(e)[:200]}


def _load_cycle_market(frames=None):
    if frames is not None:
        return frames.get("c15"), frames.get("fund")
    try:
        from .feeds import load_frames
        fr = load_frames()
        if not fr:
            return None, None
        return fr.get("c15"), fr.get("fund")
    except Exception:  # noqa
        return None, None


def run(cfg=None, md=None, getter=None, now=None, frames=None):
    """Hook for the live cycle (after resolver + engine). Never raises; returns dict with notify + messages."""
    out = {"ok": True, "notify": False, "messages": [], "notes": []}
    try:
        cfg = cfg or runtime_cfg()
        sc = shadow_cfg(cfg)
        if not sc.get("enabled", True):
            return {**out, "notes": ["shadow disabled"]}
        md = _market_dir(md)
        state = load_state()
        now = now or now_ms()
        today_open = (now // D_MS) * D_MS
        need = state.get(TREND_ID) is None or (state.get(TREND_ID) is not None and state.get(TT_ID) is None) or pd.Timestamp(state[TREND_ID]["last_day"]).tz_localize("UTC").value // 1_000_000 + D_MS < today_open
        btc = None
        if need or (state.get("macro") or {}).get("day") != datetime.fromtimestamp(now / 1000, timezone.utc).strftime("%Y-%m-%d"):
            try:
                btc = coinbase_daily(sc["http_timeout_s"], getter=getter, now=now); out["daily_source"] = "coinbase"
            except Exception as e:  # noqa
                out["notes"].append(f"coinbase daily failed ({e!r}); OKX 1Dutc fallback"[:200])
                try:
                    btc = okx_daily_fallback(md); out["daily_source"] = "okx_1dutc_fallback"
                except Exception as e2:  # noqa
                    out["notes"].append(f"okx daily fallback failed {e2!r}"[:200])
        refresh_macro(state, cfg, btc=btc, getter=getter, today=datetime.fromtimestamp(now / 1000, timezone.utc).strftime("%Y-%m-%d"))
        if need and btc is not None and len(btc) >= sc["sma_days"] + 1:
            try:
                c15, fund = _load_cycle_market(frames)
            except Exception:  # noqa
                c15, fund = None, None
            alerts = _alerts(); resolutions = _resolutions()
            rows, msgs = step_days(state, tsmom_table(btc, sc), cfg, fund, alerts, resolutions, c15, now)
            out["new_daily_rows"] = len(rows); out["messages"] = msgs; out["notify"] = bool(msgs)
        try:
            if state.get("pending_f1_2r"):
                c15, fund = _load_cycle_market(frames)
                alerts = _alerts(); resolutions = _resolutions()
                out["f1_2r_resolved"] = len(resolve_pending_f1_2r(state, alerts, resolutions, cfg, c15, fund))
        except Exception as e:  # noqa
            out["notes"].append(f"f1 2R pending: {e!r}"[:200])
        state["updated_at_utc"] = iso_utc(now_ms())
        save_state(state)
        out["summary"] = summary(state)
    except Exception as e:  # noqa
        out.update({"ok": False, "error": repr(e)[:300]})
    return out
