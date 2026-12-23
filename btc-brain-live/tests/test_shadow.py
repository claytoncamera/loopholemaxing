"""pytest suite for app.shadow (tsmom14 daily vol-target, Meta C shadow, Trend+T-bills, shadow tags, F1 2R, fallbacks)
and GET /api/shadow. Paper only; no keys, no orders."""
import copy, json, math, os
import numpy as np
import pandas as pd
import pytest

os.environ["DISABLE_SCHEDULER"] = "1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
H = 3600_000
M15 = H // 4


@pytest.fixture()
def ledger(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture()
def cfg():
    from app.shadow import runtime_cfg
    return runtime_cfg()


@pytest.fixture()
def client(ledger):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


def ms(s):
    return int(pd.Timestamp(s, tz="UTC").value // 1_000_000)


def _series(vals, start="2026-01-01"):
    return pd.Series(np.asarray(vals, float), index=pd.date_range(start, periods=len(vals), freq="D"))


def _table(n=230, slope=0.003, seed=3):
    rng = np.random.default_rng(seed)
    c = 40000 * np.exp(np.cumsum(slope + 0.02 * rng.standard_normal(n)))
    return _series(c, "2026-03-01")


# ------------------------------------------------------------------ tags
def test_weekday_and_top12_tags():
    from app import shadow
    assert shadow.is_weekday(ms("2026-12-21 05:00")) is True        # Monday
    assert shadow.is_weekday(ms("2026-12-19 05:00")) is False       # Saturday
    assert shadow.is_weekday(ms("2026-12-20 23:59")) is False       # Sunday
    for h in range(24):
        assert shadow.in_f1_top12(ms(f"2026-12-21 {h:02d}:30")) == (h in {1, 4, 5, 8, 9, 12, 14, 16, 17, 20, 21, 22})
    assert len(shadow.F1_TOP12_UTC_HOURS) == 12
    t = shadow.time_tags(None, "x")
    assert t["is_weekday"] is None and t["in_f1_top12_utc_hours"] is None


def test_tag_alerts_uses_cached_macro_and_never_raises(ledger):
    from app import shadow
    st = {"macro": {"day": "2026-12-22", "qqq_above_sma50": False, "mstr_premium_z": -1.234}}
    a = [{"alert_id": "x", "entry_bar_open_ms": ms("2026-12-22 04:00")}, {"alert_id": "bad", "entry_bar_open_ms": "nope"}]
    shadow.tag_alerts(a, st)
    t = a[0]["shadow_tags"]
    assert t["is_weekday"] is True and t["in_f1_top12_utc_hours"] is True and t["qqq_above_sma50"] is False and t["mstr_premium_z"] == -1.234
    assert t["shadow_only"] is True and "error" in a[1]["shadow_tags"]
    b = [{"alert_id": "y", "signal_close_ms": ms("2026-12-22 04:00")}]
    shadow.tag_alerts(b, {})                                              # no macro cached -> nulls
    assert b[0]["shadow_tags"]["qqq_above_sma50"] is None and b[0]["shadow_tags"]["mstr_premium_z"] is None


# ------------------------------------------------------------------ tsmom14 math
def test_tsmom_table_formula(cfg):
    from app import shadow
    sc = shadow.shadow_cfg(cfg)
    rng = np.random.default_rng(1)
    c = _series(30000 * np.exp(np.cumsum(0.002 + 0.03 * rng.standard_normal(260))))
    t = shadow.tsmom_table(c, sc)
    i = -1
    r14 = c.iloc[i] / c.iloc[i - 14] - 1
    rv = np.log(c).diff().iloc[-20:].std() * math.sqrt(365)
    exp = np.sign(r14) * min(3.0, 0.30 / rv)
    assert t.target.iloc[i] == pytest.approx(exp, rel=1e-12)
    assert t.rv20.iloc[i] == pytest.approx(rv, rel=1e-12)
    assert t.sma200.iloc[i] == pytest.approx(c.iloc[-200:].mean())
    assert t.regime.iloc[i] == ("bull" if c.iloc[i] >= c.iloc[-200:].mean() else "bear")
    assert t.regime.iloc[100] is None                                   # < 200 days -> no regime
    calm = _series(np.linspace(100, 101, 260))                          # tiny vol -> capped at 3x
    assert shadow.tsmom_table(calm, sc).target.iloc[-1] == pytest.approx(3.0)
    down = _series(np.linspace(200, 100, 260) * (1 + 0.01 * np.sin(np.arange(260))))
    td = shadow.tsmom_table(down, sc)
    assert td.target.iloc[-1] < 0 and td.regime.iloc[-1] == "bear"


def test_shadow_config_parity_with_reference(cfg):
    from app.config import SHADOW
    from app import shadow
    sc = shadow.shadow_cfg(cfg)
    assert SHADOW["tbill_apr"] == 0.042 and SHADOW["fee_bps_side"] == 3.2
    assert SHADOW["lookback_days"] == 14 and SHADOW["rv_days"] == 20 and SHADOW["target_vol"] == 0.3
    assert SHADOW["max_exposure"] == 3.0 and SHADOW["meta_c"]["f1_lev_cap"] == 3.9
    assert SHADOW["meta_c"]["bear"] == {"trend": 0.4, "f1": 0.4, "cash": 0.2}
    assert SHADOW["meta_c"]["bull"] == {"trend": 0.6, "f1": 0.0, "cash": 0.4}
    assert SHADOW["trend_tbills"]["bear"] == {"trend": 0.4, "f1": 0.0, "cash": 0.6}
    assert SHADOW["trend_tbills"]["bull"] == {"trend": 0.6, "f1": 0.0, "cash": 0.4}
    assert sc["tbill_apr"] == 0.042 and cfg["live_orders_enabled"] is False


# ------------------------------------------------------------------ daily stepping
def test_bootstrap_then_daily_pnl(ledger, cfg):
    from app import shadow
    from app.common import read_jsonl
    sc = shadow.shadow_cfg(cfg)
    c = _table()
    full = shadow.tsmom_table(c, sc)
    st = {}
    rows, msgs = shadow.step_days(st, full.iloc[:-1], cfg)                 # bootstrap on day N-2
    assert len(rows) == 1 and rows[0]["kind"] == "bootstrap" and msgs == []
    p0 = st[shadow.TREND_ID]["pos"]; e0 = st[shadow.TREND_ID]["equity"]
    assert e0 == pytest.approx(10000 * (1 - abs(p0) * 3.2e-4))
    d = full.index[-1]; dms = ms(str(d))
    fund = pd.DataFrame({"ft": [dms + 8 * 3600_000, dms + 16 * 3600_000, dms + 24 * 3600_000, dms + 32 * 3600_000], "rate": [1e-4, 2e-4, -5e-5, 9.0]})
    rows, msgs = shadow.step_days(st, full, cfg, fund=fund)
    assert len(rows) == 1 and rows[0]["funding_settlements"] == 3        # (d, d+1] only
    ret = c.iloc[-1] / c.iloc[-2] - 1; want = full.target.iloc[-1]
    fsum = 1e-4 + 2e-4 - 5e-5
    tb = 0.042 / 365 * (1 - min(abs(p0), 1))
    fee = abs(want - p0) * 3.2e-4 if shadow._rebalance(p0, want, 0.1) else 0.0
    assert st[shadow.TREND_ID]["equity"] == pytest.approx(e0 * (1 + p0 * ret - p0 * fsum + tb - fee), rel=1e-12)
    rows2, _ = shadow.step_days(st, full, cfg, fund=fund)                # idempotent: same day not reprocessed
    assert rows2 == []
    assert len(read_jsonl(os.path.join(str(ledger), "shadow_daily.jsonl"))) == 2
    assert os.path.exists(os.path.join(str(ledger), "shadow_daily.jsonl"))


def test_rebalance_band_matches_research():
    from app import shadow
    assert shadow._rebalance(1.0, 1.05, 0.1) is False
    assert shadow._rebalance(1.0, 1.2, 0.1) is True
    assert shadow._rebalance(0.5, -0.5, 0.1) is True                      # sign flip always trades
    assert shadow._rebalance(2.5, 2.7, 0.1) is False                      # band scales with |target|


def test_flip_messages_only_on_regime_or_direction_change(ledger, cfg):
    from app import shadow
    sc = shadow.shadow_cfg(cfg)
    up = list(np.linspace(30000, 60000, 220)); down = list(np.linspace(60000, 52000, 15))
    c = _series(up + down)
    t = shadow.tsmom_table(c, sc)
    st = {}
    shadow.step_days(st, t.iloc[:221], cfg)                              # bootstrap in uptrend: long
    assert st[shadow.TREND_ID]["direction"] == 1
    all_msgs = []
    for k in range(222, len(t) + 1):
        _, m = shadow.step_days(st, t.iloc[:k], cfg)
        all_msgs += m
    flips = int((np.sign(t.target.iloc[220:]).diff().fillna(0) != 0).sum()) + int((t.regime.iloc[220:] != t.regime.iloc[220:].shift()).iloc[1:].sum())
    assert 1 <= len(all_msgs) <= flips
    assert all("SHADOW / PAPER ONLY" in m for m in all_msgs) and any("direction 1 -> -1" in m for m in all_msgs)


def test_meta_c_weights_f1_cap_and_liquidation(ledger, cfg):
    from app import shadow
    sc = shadow.shadow_cfg(cfg)
    c = _series(list(np.linspace(60000, 40000, 230)))                     # persistent bear
    t = shadow.tsmom_table(c, sc)
    st = {}
    shadow.step_days(st, t.iloc[:-1], cfg)
    d = t.index[-1]; dms = ms(str(d))
    res = [{"strategy_id": "F1_4h_short_bear", "alert_id": "a", "exit_bar_close_ms": dms + 3600_000, "net_bps": 100.0, "leverage": 5, "liquidated": False},
           {"strategy_id": "F1_4h_short_bear", "alert_id": "u", "exit_bar_close_ms": dms + 3600_000, "net_bps": None, "exit_reason": "UNFILLED"},
           {"strategy_id": "A1_comp_trail", "alert_id": "b", "exit_bar_close_ms": dms + 3600_000, "net_bps": 500.0, "leverage": 5}]
    f1r, n = shadow.f1_day_realized(res, dms, 3.9)
    assert n == 1 and f1r == pytest.approx(3.9 * 0.01)                    # 5x capped to 3.9x, unfilled + other strategies ignored
    liq = [{"strategy_id": "F1_4h_short_bear", "alert_id": "l", "exit_bar_close_ms": dms + 1, "net_bps": -400.0, "leverage": 5, "liquidated": True}]
    assert shadow.f1_day_realized(liq, dms, 3.9)[0] == -1.0
    m0 = st[shadow.META_ID]["equity"]; p = st[shadow.TREND_ID]["pos"]
    rows, _ = shadow.step_days(st, t, cfg, resolutions=res)
    w = rows[0]["meta_c_weights"]
    assert w == {"trend": 0.4, "f1": 0.4, "cash": 0.2}
    tb = 0.042 / 365
    ret = c.iloc[-1] / c.iloc[-2] - 1
    want = t.target.iloc[-1]; fee = abs(want - p) * 3.2e-4 if shadow._rebalance(p, want, 0.1) else 0.0
    exp = 0.4 * (p * ret + tb * (1 - min(abs(p), 1)) - fee) + 0.4 * (3.9 * 0.01 + tb) + 0.2 * tb
    assert st[shadow.META_ID]["equity"] == pytest.approx(m0 * (1 + exp), rel=1e-10)


def test_meta_c_bull_weights(ledger, cfg):
    from app import shadow
    c = _series(list(np.linspace(30000, 60000, 230)))
    t = shadow.tsmom_table(c, shadow.shadow_cfg(cfg))
    st = {}
    shadow.step_days(st, t.iloc[:-1], cfg)
    rows, _ = shadow.step_days(st, t, cfg)
    assert rows[0]["meta_c_weights"] == {"trend": 0.6, "f1": 0.0, "cash": 0.4}


def test_f1_open_mtm():
    from app import shadow
    t0 = ms("2026-12-22 00:00")
    p = pd.DataFrame({"t": [t0 + k * 900_000 for k in range(8)], "open": [100, 100, 101, 101, 100, 99, 98, 97.0],
                      "high": [100.5, 100.8, 101.6, 101.2, 100.2, 99.5, 98.5, 97.5], "low": [99.5] * 8, "close": [100, 101, 101, 100, 99, 98, 97, 96.0]})
    a = {"alert_id": "f", "strategy_id": "F1_4h_short_bear", "timeframe": "4h", "entry_limit": 101.5,
         "signal_close_ms": t0, "leverage_suggested": 5, "cost_model": {"maker_bps_side": 2.0},
         "exit_rule": {"limit": 101.5, "valid_bars_15m": 16}}
    u, n = shadow.f1_open_mtm([a], [], p, t0 + 8 * 900_000, 3.9)
    assert n == 1 and u == pytest.approx(3.9 * (-(96 / 101.5 - 1) - 2e-4))
    assert shadow.f1_open_mtm([a], [{"alert_id": "f"}], p, t0 + 8 * 900_000, 3.9) == (0.0, 0)    # resolved -> not open
    a2 = {**a, "entry_limit": 105.0, "exit_rule": {"limit": 105.0, "valid_bars_15m": 16}}
    assert shadow.f1_open_mtm([a2], [], p, t0 + 8 * 900_000, 3.9) == (0.0, 0)                 # never filled


# ------------------------------------------------------------------ macro fetch + fallbacks
def _yahoo_js(vals):
    ts = [int(pd.Timestamp("2025-01-02 21:00", tz="UTC").value // 1e9) + 86400 * k for k in range(len(vals))]
    return {"chart": {"result": [{"timestamp": ts, "indicators": {"quote": [{"close": list(vals) + []}]}}]}}


def test_qqq_and_mstr_tags_and_null_fallback(cfg):
    from app import shadow
    up = np.linspace(400, 500, 120)
    assert shadow.qqq_above_sma50(pd.Series(up)) is True
    assert shadow.qqq_above_sma50(pd.Series(up[::-1])) is False
    assert shadow.qqq_above_sma50(pd.Series(up[:10])) is None
    btc = pd.Series(np.linspace(40000, 50000, 400), index=pd.date_range("2025-01-01", periods=400, freq="D"))
    rng = np.random.default_rng(0)
    mstr = pd.Series(300 * np.exp(np.cumsum(0.02 * rng.standard_normal(400))), index=btc.index)[btc.index.dayofweek < 5]
    z = shadow.mstr_premium_z(mstr, btc)
    assert z is not None and np.isfinite(z)
    assert shadow.mstr_premium_z(mstr, btc.iloc[:100]) is None and shadow.mstr_premium_z(None, btc) is None

    def boom(url, timeout):
        raise RuntimeError("network down")
    st = {}
    m = shadow.refresh_macro(st, cfg, btc=btc, getter=boom, today="2026-12-22")
    assert m["qqq_above_sma50"] is None and m["mstr_premium_z"] is None and len(m["errors"]) == 2

    calls = []

    def ok(url, timeout):
        calls.append(url)
        n = 120 if "QQQ" in url else 400
        return _yahoo_js(np.linspace(400, 500, n) if "QQQ" in url else 300 * np.exp(np.cumsum(0.02 * rng.standard_normal(n))))
    st2 = {}
    m2 = shadow.refresh_macro(st2, cfg, btc=btc, getter=ok, today="2026-12-22")
    assert m2["qqq_above_sma50"] is True and m2["errors"] == [] and len(calls) == 2
    shadow.refresh_macro(st2, cfg, btc=btc, getter=ok, today="2026-12-22")    # cached per UTC day
    assert len(calls) == 2


def test_yahoo_parser_drops_null_partial_bar():
    from app import shadow
    js = _yahoo_js([1.0, 2.0, None])
    s = shadow.yahoo_daily("QQQ", 1, getter=lambda u, t: js)
    assert len(s) == 2 and s.iloc[-1] == 2.0


def test_coinbase_daily_paging_excludes_forming_bar():
    from app import shadow
    now = ms("2026-12-22 15:00"); today = ms("2026-12-22")
    days = [today - k * 86_400_000 for k in range(0, 460)]

    def g(url, timeout):
        q = dict(x.split("=", 1) for x in url.split("?")[1].split("&"))
        a, b = ms(q["start"][:-1]), ms(q["end"][:-1])
        return [[d // 1000, 1, 2, 1.5, float(d // 86_400_000), 10] for d in days if a <= d <= b][::-1]
    s = shadow.coinbase_daily(5, days=420, getter=g, now=now)
    assert len(s) >= 420 and s.index[-1] == pd.Timestamp("2026-12-21") and s.index.is_monotonic_increasing


def test_run_offline_uses_okx_fallback_and_never_raises(ledger, cfg, monkeypatch):
    from app import shadow
    md = ledger / "market"; md.mkdir()
    t0 = ms("2026-01-01")
    n = 400
    c = 40000 * np.exp(np.cumsum(0.01 * np.random.default_rng(5).standard_normal(n)))
    pd.DataFrame({"t": [t0 + k * 86_400_000 for k in range(n)], "open": c, "high": c, "low": c, "close": c, "vol": 1, "vol_quote": 1,
                  "confirm": [1] * (n - 1) + [0]}).to_csv(md / "c1d.csv", index=False)

    def boom(url, timeout):
        raise RuntimeError("offline")
    now = t0 + n * 86_400_000 - 3600_000
    out = shadow.run(cfg, md=str(md), getter=boom, now=now, frames={"c15": pd.DataFrame(), "fund": pd.DataFrame(columns=["ft", "rate"])})
    assert out["ok"] is True and out["daily_source"] == "okx_1dutc_fallback" and out["new_daily_rows"] == 1
    s = out["summary"]
    assert s["tsmom14_daily_voltarget"]["status"] == "paper-hypothesis/shadow-only" and s["macro"]["qqq_above_sma50"] is None
    assert s["trend_tbills_shadow"]["f1_exposure"] == 0.0
    assert (ledger / "shadow.json").exists()
    out2 = shadow.run(cfg, md=str(ledger / "missing"), getter=boom, now=now + 86_400_000 * 2)
    assert isinstance(out2, dict) and out2["notify"] in (False, True)       # broken inputs -> no exception


# ------------------------------------------------------------------ F1 2R shadow (live engine.simulate_f1)
def _f1_fixture(path_prices, lim=100.0, atr=2.0):
    from app.common import iso_utc
    t0 = ms("2026-12-21 20:00")
    rows = []
    for k, (o, h, l, c) in enumerate(path_prices):
        rows.append({"t": t0 + k * 900_000, "open": o, "high": h, "low": l, "close": c, "confirm": 1})
    p = pd.DataFrame(rows)
    sl = lim + atr
    tp = lim - 1.5 * atr
    a = {"alert_id": "F1_test-S", "strategy_id": "F1_4h_short_bear", "strategy_version": "4h-v1", "direction": "SHORT",
         "side": -1, "timeframe": "4h", "entry_limit": lim, "stop_loss": sl, "tp1": tp, "tp_r": 1.5, "atr_at_signal": atr,
         "exit_rule": {"type": "maker_limit_fixed_r", "valid_bars_15m": 16, "max_hold_15m": 288, "max_hold_h": 72,
                       "limit": lim, "sl": sl, "tp": tp},
         "leverage_suggested": 5, "cost_model": {"maker_bps_side": 2.0, "taker_plus_slip_bps_side": 7.5},
         "signal_close_ms": t0, "issued_at_utc": iso_utc(t0), "signal_bar_open_utc": "2026-12-21T16:00:00Z",
         "status": "paper"}
    fund = pd.DataFrame({"ft": [t0 - 3600_000], "rate": [1e-4]})
    return a, p, fund


def test_shadow_f1_2r_hits_further_target(cfg, ledger):
    from app import shadow
    from app.engine import simulate_f1
    # fill at 100 (limit), stop 102, TP1.5R=97, TP2R=96
    path = [(99.5, 100.2, 99.4, 99.8), (99.8, 99.9, 98.5, 98.6), (98.6, 98.7, 96.9, 97.2), (97.2, 97.3, 95.8, 96.0)] + [(96, 96.2, 95.5, 96)] * 20
    a, p, fund = _f1_fixture(path)
    prim = simulate_f1(a, p, fund)
    assert prim["exit_reason"] == "TP" and prim["exit_price"] == pytest.approx(97.0)
    s2 = shadow.shadow_f1_2r(a, p, fund, cfg, 2.0)
    assert s2["status"] == "resolved" and s2["exit_reason"] == "TP" and s2["exit_price"] == pytest.approx(96.0) and s2["net_bps"] > prim["net_bps"]
    assert a["exit_rule"]["tp"] == 97.0                                    # original alert untouched
    new = [dict(prim)]
    shadow.tag_resolutions(new, [a], cfg, p15=p, fund=fund, state={})
    tg = new[0]["shadow_tags"]
    assert tg["shadow_f1_2r_tp"]["status"] == "resolved" and tg["primary_tp_r"] == 1.5 and tg["tag_time_basis"] == "actual_entry_bar_open"


def test_shadow_f1_2r_reverses_to_stop(cfg):
    from app import shadow
    from app.engine import simulate_f1
    path = [(99.5, 100.2, 99.4, 99.8), (99.8, 99.9, 96.9, 97.5), (97.5, 102.5, 97.4, 102.2)] + [(102, 102.3, 101, 102)] * 5
    a, p, fund = _f1_fixture(path)
    assert simulate_f1(a, p, fund)["exit_reason"] == "TP"
    s2 = shadow.shadow_f1_2r(a, p, fund, cfg, 2.0)
    assert s2["exit_reason"] == "SL" and s2["net_bps"] < 0


def test_shadow_f1_2r_pending_then_resolved(cfg, ledger):
    from app import shadow
    from app.common import read_jsonl
    from app.engine import simulate_f1
    base = [(99.5, 100.2, 99.4, 99.8), (99.8, 99.9, 96.9, 97.1), (97.1, 97.5, 96.5, 97.0)]
    a, p, fund = _f1_fixture(base)
    prim = simulate_f1(a, p, fund)
    assert prim["exit_reason"] == "TP"
    st = {}
    new = [dict(prim)]
    shadow.tag_resolutions(new, [a], cfg, p15=p, fund=fund, state=st)
    assert new[0]["shadow_tags"]["shadow_f1_2r_tp"]["status"] == "open" and st["pending_f1_2r"] == ["F1_test-S"]
    a2, p2, _ = _f1_fixture(base + [(97.0, 97.1, 95.9, 96.0)])
    done = shadow.resolve_pending_f1_2r(st, [a], new, cfg, p2, fund)
    assert len(done) == 1 and done[0]["exit_reason"] == "TP" and st["pending_f1_2r"] == []
    assert len(read_jsonl(os.path.join(str(ledger), "shadow_f1_2r.jsonl"))) == 1


def test_unfilled_f1_and_missing_path_tags(cfg):
    from app import shadow
    a, p, fund = _f1_fixture([(99, 99.5, 98, 99)] * 20)
    r = [{"alert_id": a["alert_id"], "exit_reason": "UNFILLED", "net_bps": None}]
    shadow.tag_resolutions(r, [a], cfg, p15=p, fund=fund, state={})
    assert r[0]["shadow_tags"]["shadow_f1_2r_tp"]["status"] == "unfilled" and r[0]["shadow_tags"]["is_weekday"] is None
    r2 = [{"alert_id": a["alert_id"], "entry_bar_open_ms": a["signal_close_ms"], "net_bps": 1.0}]
    shadow.tag_resolutions(r2, [a], cfg, p15=None, fund=None, state={})
    assert r2[0]["shadow_tags"]["shadow_f1_2r_tp"]["status"] == "unavailable"


def test_engine_and_scheduler_hooks_present_and_guarded():
    src_e = open(os.path.join(ROOT, "app", "engine.py")).read()
    src_c = open(os.path.join(ROOT, "app", "scheduler.py")).read()
    src_s = open(os.path.join(ROOT, "app", "shadow.py")).read()
    assert "tag_alerts(new_al)" in src_e and src_e.index("tag_alerts(new_al)") < src_e.index('append_jsonl(P("alerts.jsonl"), new_al)')
    assert "tag_resolutions(" in src_e and "except Exception" in src_e.split("tag_resolutions(")[1][:250]
    assert "shadow.run(" in src_c and "except Exception" in src_c
    from app.config import SHADOW
    assert SHADOW["fee_bps_side"] == 3.2 and SHADOW["meta_c"]["f1_lev_cap"] == 3.9
    banned = ("place_order", "create_order", "api_key", "API_SECRET", "private_key", "live_orders_enabled = True")
    for tok in banned:
        assert tok not in src_s and tok not in src_e and tok not in src_c


# ------------------------------------------------------------------ /api/shadow + additive consumers
def test_api_shadow_readonly_paper_only(client, ledger):
    r = client.get("/api/shadow")
    assert r.status_code == 200
    j = r.json()
    assert j["paper_only"] is True and j["live_orders_enabled"] is False
    assert j["status"] == "paper-hypothesis/shadow-only"
    assert set(j["summary"]) >= {"tsmom14_daily_voltarget", "meta_c_shadow", "trend_tbills_shadow", "macro", "pending_f1_2r"}
    assert j["config"]["tbill_apr"] == 0.042 and j["config"]["trend_tbills"]["bear"]["f1"] == 0.0
    assert client.post("/api/shadow").status_code in (404, 405)
    sig = client.get("/api/signal").json()
    assert sig["paper_only"] is True and "shadow" in sig
    led = client.get("/api/paper-ledger").json()
    assert led["paper_only"] is True and "shadow" in led and led["summary"]["n"] == 0
    cfg = client.get("/api/config").json()
    assert cfg["live_orders_enabled"] is False and cfg["shadow"]["fee_bps_side"] == 3.2
    # existing endpoints still 200
    for ep in ["/api/health", "/api/changelog", "/api/research-runs", "/api/forward-oos", "/api/cycles"]:
        assert client.get(ep).status_code == 200


def test_api_shadow_after_offline_bootstrap(client, ledger, cfg):
    from app import shadow
    md = ledger / "market"; md.mkdir()
    t0 = ms("2026-01-01"); n = 400
    c = 40000 * np.exp(np.cumsum(0.01 * np.random.default_rng(5).standard_normal(n)))
    pd.DataFrame({"t": [t0 + k * 86_400_000 for k in range(n)], "open": c, "high": c, "low": c, "close": c,
                  "vol": 1, "confirm": [1] * n}).to_csv(md / "c1d.csv", index=False)
    now = t0 + n * 86_400_000 - 3600_000
    out = shadow.run(cfg, md=str(md), getter=lambda u, t: (_ for _ in ()).throw(RuntimeError("offline")), now=now,
                     frames={"c15": pd.DataFrame(), "fund": pd.DataFrame(columns=["ft", "rate"])})
    assert out["ok"] is True
    j = client.get("/api/shadow").json()
    tt = j["summary"]["trend_tbills_shadow"]
    assert tt["status"] == "paper-hypothesis/shadow-only" and tt["weights"]["f1"] == 0.0 and tt["f1_exposure"] == 0.0
    assert j["summary"]["meta_c_shadow"]["weights"]["trend"] in (0.4, 0.6)


# ------------------------------------------------------------------ trend_tbills_shadow (Trend + T-bills, NO F1)
def _tt_expected_weights(regime, cfg):
    mc = cfg["shadow"]["meta_c"][regime]
    return {"trend": mc["trend"], "f1": 0.0, "cash": round(mc["cash"] + mc["f1"], 10)}


def test_trend_tbills_weights_match_research_f1_wt_to_tbill(cfg):
    from app import shadow
    sc = shadow.shadow_cfg(cfg)
    assert shadow.tt_weights(sc, "bear") == {"trend": 0.4, "f1": 0.0, "cash": 0.6}
    assert shadow.tt_weights(sc, "bull") == {"trend": 0.6, "f1": 0.0, "cash": 0.4}
    for reg in ("bear", "bull"):
        w = shadow.tt_weights(sc, reg)
        assert w == _tt_expected_weights(reg, cfg) and abs(sum(w.values()) - 1) < 1e-12
    bad = copy.deepcopy(sc); bad["trend_tbills"]["bear"] = {"trend": 0.4, "f1": 0.4, "cash": 0.2}   # misconfig -> F1 folded to T-bill
    wb = shadow.tt_weights(bad, "bear")
    assert wb["trend"] == 0.4 and wb["f1"] == 0.0 and wb["cash"] == pytest.approx(0.6)


def _run_path(shadow, cfg, closes, start_k=225):
    t = shadow.tsmom_table(closes, shadow.shadow_cfg(cfg))
    st = {}
    shadow.step_days(st, t.iloc[:start_k], cfg)
    rows = []
    for k in range(start_k + 1, len(t) + 1):
        r, _ = shadow.step_days(st, t.iloc[:k], cfg)
        rows += r
    return t, st, rows


def test_trend_tbills_regime_switch_and_return_parity(ledger, cfg):
    from app import shadow
    c = _series(list(np.linspace(30000, 70000, 225)) + list(np.linspace(70000, 45000, 40) * (1 + 0.01 * np.sin(np.arange(40)))))
    t, st, rows = _run_path(shadow, cfg, c)
    assert {"bull", "bear"} <= set(r["trend_tbills_weights"] and ("bear" if r["trend_tbills_weights"]["cash"] == 0.6 else "bull") for r in rows)
    tb = 0.042 / 365; fee = 3.2e-4; band = 0.1
    eq = st[shadow.TT_ID]
    k0 = 224
    boot = 10000 * (1 - (0.4 if t.regime.iloc[k0] == "bear" else 0.6) * abs(t.target.iloc[k0]) * fee)
    e = boot; p = float(t.target.iloc[k0]); w_prev = None; flips = 0; seen = set()
    for k in range(k0 + 1, len(t)):
        ret = float(t.close.iloc[k] / t.close.iloc[k - 1] - 1)
        tbill = tb * (1 - min(abs(p), 1))
        want = float(t.target.iloc[k]); fee_cost = 0.0
        if shadow._rebalance(p, want, band):
            fee_cost = abs(want - p) * fee; newp = want
        else:
            newp = p * (1 + ret) / (1 + p * ret)
        reg_prev = t.regime.iloc[k - 1]; seen.add(reg_prev)
        w = {"bear": {"trend": 0.4, "cash": 0.6}, "bull": {"trend": 0.6, "cash": 0.4}}[reg_prev]
        assert rows[k - k0 - 1]["trend_tbills_weights"] == {"trend": w["trend"], "f1": 0.0, "cash": w["cash"]}
        w_old = w_prev or w
        flips += int(w_old["trend"] != w["trend"])
        reb = abs(w["trend"] - w_old["trend"]) * abs(p) * fee
        e *= 1 + w["trend"] * (p * ret + tbill - fee_cost) + w["cash"] * tb - reb
        assert rows[k - k0 - 1]["trend_tbills_equity"] == pytest.approx(round(e, 2), abs=0.011)
        w_prev = w; p = newp
    assert {"bull", "bear"} <= seen
    assert flips >= 1
    assert eq["equity"] == pytest.approx(e, rel=1e-9)
    assert eq["status"] == "paper-hypothesis/shadow-only" and eq["last_day"] == str(t.index[-1].date())


def test_trend_tbills_zero_f1_guarantee(ledger, cfg):
    from app import shadow
    c = _series(list(np.linspace(60000, 40000, 231)))
    t = shadow.tsmom_table(c, shadow.shadow_cfg(cfg))
    res_big = [{"strategy_id": "F1_4h_short_bear", "alert_id": "a", "exit_bar_close_ms": ms(str(d)) + 3600_000, "net_bps": 300.0,
                "leverage": 5, "liquidated": False} for d in t.index[-5:]]
    outs = []
    for res in ([], res_big):
        st = {}
        shadow.step_days(st, t.iloc[:-5], cfg)
        for k in range(len(t) - 4, len(t) + 1):
            shadow.step_days(st, t.iloc[:k], cfg, resolutions=res)
        outs.append(st)
    assert outs[0][shadow.TT_ID]["equity"] == outs[1][shadow.TT_ID]["equity"]          # F1 results never touch TT
    assert outs[0][shadow.META_ID]["equity"] != outs[1][shadow.META_ID]["equity"]      # ...but do touch Meta C
    assert outs[1][shadow.TT_ID]["weights"]["f1"] == 0.0
    s = shadow.summary(outs[1])
    assert s[shadow.TT_ID]["f1_exposure"] == 0.0 and s[shadow.TT_ID]["equity_mtm"] == pytest.approx(s[shadow.TT_ID]["equity"])


def test_trend_tbills_bear_equals_meta_c_without_f1_pnl(ledger, cfg):
    from app import shadow
    c = _series(list(np.linspace(60000, 40000, 230)))
    t = shadow.tsmom_table(c, shadow.shadow_cfg(cfg))
    st = {}
    shadow.step_days(st, t.iloc[:-1], cfg)
    tb = 0.042 / 365
    m0 = st[shadow.META_ID]["equity"]; q0 = st[shadow.TT_ID]["equity"]
    rows, _ = shadow.step_days(st, t, cfg)
    rm = st[shadow.META_ID]["equity"] / m0 - 1; rq = st[shadow.TT_ID]["equity"] / q0 - 1
    assert rq == pytest.approx(rm - 0.4 * tb + 0.4 * tb, abs=1e-12)   # F1 flat day in bear: F1 sleeve earns T-bill, same as TT cash


def test_trend_tbills_backward_compat_existing_state(ledger, cfg):
    from app import shadow
    sc = shadow.shadow_cfg(cfg)
    c = _table()
    t = shadow.tsmom_table(c, sc)
    st = {}
    shadow.step_days(st, t.iloc[:-3], cfg)
    legacy = {k: copy.deepcopy(v) for k, v in st.items() if k != shadow.TT_ID}
    legacy.pop(shadow.TT_ID, None)
    ref = copy.deepcopy(st)
    for k in range(len(t) - 2, len(t) + 1):
        shadow.step_days(ref, t.iloc[:k], cfg)
    rows_all = []
    for k in range(len(t) - 2, len(t) + 1):
        r, _ = shadow.step_days(legacy, t.iloc[:k], cfg); rows_all += r
    assert shadow.TT_ID in legacy
    for key in (shadow.TREND_ID, shadow.META_ID):
        assert legacy[key] == ref[key]                                              # existing trackers unchanged
    assert legacy[shadow.TT_ID]["last_day"] == str(t.index[-1].date())
    assert legacy[shadow.TT_ID]["started_day"] == str(t.index[-4].date())
    kinds = [r["kind"] for r in rows_all]
    assert kinds[0] == "bootstrap_trend_tbills" and kinds.count("bootstrap_trend_tbills") == 1
    st2 = {}
    shadow.step_days(st2, t, cfg)
    before = {k: copy.deepcopy(st2[k]) for k in (shadow.TREND_ID, shadow.META_ID)}
    del st2[shadow.TT_ID]
    rows, _ = shadow.step_days(st2, t, cfg)
    assert len(rows) == 1 and rows[0]["kind"] == "bootstrap_trend_tbills"
    assert all(st2[k] == before[k] for k in before) and st2[shadow.TT_ID]["started_day"] == str(t.index[-1].date())
    s = shadow.summary(st2)
    assert set(s) >= {shadow.TREND_ID, shadow.META_ID, shadow.TT_ID}


def test_honesty_no_order_code_in_live_app():
    app_dir = os.path.join(ROOT, "app")
    banned = ("place_order", "create_order", "/api/v5/trade", "OKX_API", "api_secret", "PRIVATE KEY")
    for name in os.listdir(app_dir):
        if not name.endswith(".py"):
            continue
        src = open(os.path.join(app_dir, name)).read()
        for tok in banned:
            assert tok not in src, f"{name} contains {tok}"
    from app.config import public_config
    assert public_config()["live_orders_enabled"] is False
