#!/usr/bin/env python3
"""Parity check: btc-brain-live F1 rule + simulate_f1 vs the v2 research backtest (static pick OOS trades).
Run on the research box with the system python (the v2 pickles need pandas 3):  python3 verification/parity_f1_v2.py
Backtest mode: alert issued exactly at the 4h close (the live service is stricter: fills only on 15m bars opening after issue)."""
import os, sys, json
import numpy as np, pandas as pd
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
os.environ.setdefault("DATA_DIR", "/tmp/bbl-parity")
from app.features import build_4h
from app.engine import rule_maker_rally_short_bear, make_alert_f1, simulate_f1, leverage_plan
from app.common import iso_utc
from app.config import STRATEGIES

V = "/workspace/btc-research/v2/"
ms = lambda idx: pd.DatetimeIndex(idx).astype("datetime64[ns, UTC]").asi8 // 10**6


def frame(pk):
    x = pd.read_pickle(V + pk)
    return pd.DataFrame({"t": ms(x.index), "open": x.open.values, "high": x.high.values, "low": x.low.values,
                         "close": x.close.values, "confirm": 1})


def main():
    st = next(s for s in STRATEGIES if s["id"] == "F1_4h_short_bear")
    a4 = build_4h(frame("bars_4h.pkl"), frame("bars_1D.pkl"))
    q = pd.read_pickle(V + "path_15m.pkl")
    q = pd.DataFrame({"t": ms(q.index), "open": q.open.values, "high": q.high.values, "low": q.low.values, "close": q.close.values})
    fu = pd.read_pickle(V + "funding.pkl")
    fu["ts"] = pd.to_datetime(fu.ts, utc=True).dt.round("min")
    fu = fu.drop_duplicates("ts").sort_values("ts")
    fund = pd.DataFrame({"ft": ms(fu.ts), "rate": fu.fund.values})
    t0 = pd.Timestamp("2024-08-01", tz="UTC").value // 10**6
    tend = pd.Timestamp("2026-12-22", tz="UTC").value // 10**6
    busy_until = -1
    res = []
    for i in range(len(a4)):
        cts = int(a4.cts.iloc[i])
        if cts < t0 or cts >= tend or cts < busy_until or cts >= int(q.t.iloc[-1]):
            continue
        if rule_maker_rally_short_bear(a4, i, st["params"]) != -1:
            continue
        al = make_alert_f1(st, a4, i, [])
        al["issued_at_utc"] = iso_utc(cts)
        r = simulate_f1(al, q, fund)
        if r is None:
            continue
        busy_until = r["exit_bar_close_ms"]
        r["sig_ms"] = cts
        res.append(r)
    oos0 = pd.Timestamp("2026-04-01", tz="UTC").value // 10**6
    filled = [r for r in res if r["net_bps"] is not None and r["sig_ms"] >= oos0]
    net = np.array([r["net_bps"] for r in filled])
    ref = pd.read_csv(V + "trades_static_pick_oos.csv")
    ref_sig = set((pd.to_datetime(ref.sig, utc=True).astype("datetime64[ns, UTC]").astype("int64") // 10**6).tolist())
    mine_sig = set(r["sig_ms"] for r in filled)
    out = {"live_engine_oos_n": len(filled), "live_engine_oos_win_pct": round(float((net > 0).mean() * 100), 1),
           "live_engine_oos_exp_bps": round(float(net.mean()), 2),
           "research_oos_n": len(ref), "research_oos_win_pct": round(float((ref.r > 0).mean() * 100), 1),
           "research_oos_exp_bps": round(float(ref.r.mean() * 1e4), 2),
           "signals_matched": len(ref_sig & mine_sig), "only_live": len(mine_sig - ref_sig), "only_research": len(ref_sig - mine_sig)}
    m = {int(k): v for k, v in zip(pd.to_datetime(ref.sig, utc=True).astype("datetime64[ns, UTC]").astype("int64") // 10**6, ref.r * 1e4)}
    diffs = [abs(r["net_bps"] - m[r["sig_ms"]]) for r in filled if r["sig_ms"] in m]
    out["max_abs_net_bps_diff_matched"] = round(float(max(diffs)), 4) if diffs else None
    out["generated_by"] = "verification/parity_f1_v2.py"
    with open(os.path.join(ROOT, "verification", "parity_f1_v2.json"), "w") as f:
        json.dump(out, f, indent=2)
    print(json.dumps(out, indent=2))
    return out


if __name__ == "__main__":
    main()
