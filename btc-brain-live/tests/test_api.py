"""btc-brain-live tests: endpoints, CORS, seed backfill integrity, F1 logic, risk caps, and one LIVE market cycle.
Run: DISABLE_SCHEDULER=1 pytest -q   (the live cycle hits public OKX/Coinbase GET endpoints; skip with -m 'not live')."""
import json, os
import numpy as np
import pandas as pd
import pytest

os.environ["DISABLE_SCHEDULER"] = "1"
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
H = 3600_000
M15 = H // 4


@pytest.fixture()
def data_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("DATA_DIR", str(tmp_path))
    return tmp_path


@pytest.fixture()
def client(data_dir):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield c


ENDPOINTS = ["/api/health", "/api/signal", "/api/paper-ledger", "/api/changelog", "/api/research-runs", "/api/forward-oos",
             "/api/config", "/api/cycles", "/api/shadow", "/"]


# ------------------------------------------------------------------ endpoints
@pytest.mark.parametrize("ep", ENDPOINTS)
def test_endpoints_200_json(client, ep):
    r = client.get(ep)
    assert r.status_code == 200
    assert isinstance(r.json(), dict)


def test_health_shape(client, data_dir):
    h = client.get("/api/health").json()
    for k in ["status", "version", "uptime_s", "last_cycle_utc", "data_dir", "active_strategies", "paper_only"]:
        assert k in h
    assert h["paper_only"] is True and h["live_orders_enabled"] is False
    assert h["data_dir"] == str(data_dir)
    assert h["active_strategies"] == ["A1_comp_trail", "A2_trend_comp_trail", "D2_funding_trend_3r", "F1_4h_short_bear",
                                     "S1_15m_liq_sweep_3r"]


def test_signal_warming_up_before_first_cycle(client):
    s = client.get("/api/signal").json()
    assert s["status"] == "warming_up" and s["paper_only"] is True
    assert all(v["tier"] == "paper-hypothesis" for v in s["strategies"].values())


def test_paper_ledger_empty_gate(client):
    j = client.get("/api/paper-ledger").json()
    assert j["summary"]["n"] == 0
    g = j["summary"]["promotion_gate_progress"]
    assert g["n_required"] == 100 and g["passed"] is False and g["tier"] == "paper-hypothesis"
    assert j["promotion_gate"]["min_ci_low_bps"] == 0
    assert set(j["strategies"]) == {"A1_comp_trail", "A2_trend_comp_trail", "D2_funding_trend_3r", "F1_4h_short_bear",
                                    "S1_15m_liq_sweep_3r"}


def test_forward_oos_shape(client):
    j = client.get("/api/forward-oos").json()
    assert set(j["strategies"]) == {"A1_comp_trail", "A2_trend_comp_trail", "D2_funding_trend_3r", "F1_4h_short_bear",
                                    "S1_15m_liq_sweep_3r"}
    assert j["strategies"]["F1_4h_short_bear"]["backtest_oos_reference"]["exp_bps"] == 53.2
    assert j["strategies"]["S1_15m_liq_sweep_3r"]["backtest_oos_reference"]["exp_bps"] == 20.2


def test_no_write_methods(client):
    for ep in ENDPOINTS:
        assert client.post(ep).status_code in (404, 405)


# ------------------------------------------------------------------ CORS
@pytest.mark.parametrize("origin", ["https://loopholemaxing.com", "https://www.loopholemaxing.com",
                                    "https://claytoncamera.github.io", "http://localhost:5173", "http://localhost:8000"])
def test_cors_allowed(client, origin):
    r = client.get("/api/health", headers={"Origin": origin})
    assert r.headers.get("access-control-allow-origin") == origin
    p = client.options("/api/signal", headers={"Origin": origin, "Access-Control-Request-Method": "GET"})
    assert p.status_code == 200 and p.headers.get("access-control-allow-origin") == origin


@pytest.mark.parametrize("origin", ["https://evil.com", "https://loopholemaxing.com.evil.io", "http://loopholemaxing.com"])
def test_cors_rejected(client, origin):
    r = client.get("/api/health", headers={"Origin": origin})
    assert "access-control-allow-origin" not in r.headers


# ------------------------------------------------------------------ seed backfill
def _seed(name):
    with open(os.path.join(ROOT, "seed", name)) as f:
        return json.load(f)


def test_seed_changelog_integrity():
    c = _seed("changelog.json")
    ids = [e["id"] for e in c["entries"]]
    assert len(ids) == len(set(ids)) == 9
    dates = [e["date"] for e in c["entries"]]
    assert dates == sorted(dates), "seed changelog must be chronological"
    for key in ["autopsy", "1h-oos", "local-mac", "phase1", "5m15m", "v2-684", "btc-brain-live", "s1-15m", "shadow-trackers"]:
        assert any(key in i for i in ids), key
    sh = next(e for e in c["entries"] if e["id"] == "cl-009-shadow-trackers")
    assert "tsmom14_daily_voltarget" in sh["summary"] and "meta_c_shadow" in sh["summary"] and "trend_tbills_shadow" in sh["summary"]
    assert "n=157" in sh["summary"] and "-2.7 bps" in sh["summary"] and "n=17" in sh["summary"] and "-39.3 bps" in sh["summary"]
    assert "1.23" in sh["summary"] and "23.2%" in sh["summary"]
    assert sh["details"]["live_orders_enabled"] is False and sh["details"]["trend_tbills_f1_weight"] == 0.0
    s1 = next(e for e in c["entries"] if "s1-15m" in e["id"])
    assert "S1_15m_liq_sweep_3r" in s1["title"] and "5th" in s1["title"]
    assert s1["details"]["tier"] == "paper-hypothesis" and s1["details"]["live_orders_enabled"] is False
    a = next(e for e in c["entries"] if "autopsy" in e["id"])
    assert a["details"]["n"] == 8571 and a["details"]["hit_rate_pct"] == 49.7 and a["details"]["always_up_pct"] == 55.4
    assert ">= 100" in c["promotion_gate"] and "2x stop" in c["promotion_gate"]


def test_seed_research_runs_integrity():
    r = _seed("research_runs.json")["runs"]
    req = {"run_id", "date", "timeframe", "config_count", "passers_train_val", "passers_oos_gate", "best_candidate", "oos_metrics", "verdict", "notes"}
    for run in r:
        assert req <= set(run), run["run_id"]
        assert run["passers_oos_gate"] == 0
    by = {x["run_id"]: x for x in r}
    assert by["rr-1h-104"]["config_count"] == 104 and by["rr-hires-400"]["config_count"] == 400 and by["rr-v2-684"]["config_count"] == 684
    assert by["rr-v2-684"]["oos_metrics"]["n"] == 26 and by["rr-v2-684"]["oos_metrics"]["expectancy_bps"] == 53.2


@pytest.mark.skipif(not os.path.exists("/workspace/btc-research/v2/grid_directional.csv"), reason="research files only on the research box")
def test_seed_numbers_match_source_files():
    g = pd.read_csv("/workspace/btc-research/v2/grid_directional.csv")
    row = g[g.name == "F1_4h_short_bear_k0.5_s1.0_R1.5_rsi"].iloc[0]
    o = next(x for x in _seed("research_runs.json")["runs"] if x["run_id"] == "rr-v2-684")["oos_metrics"]
    assert int(row.oos_n) == o["n"]
    assert round(row.oos_win * 100, 1) == o["win_rate_pct"]
    assert round(row.oos_exp, 1) == o["expectancy_bps"]
    assert [round(row.oos_ci_lo, 1), round(row.oos_ci_hi, 1)] == o["ci95_bps"]
    assert round(row.oos_ret5x * 100, 1) == o["ret_5x_pct"] and round(row.oos_dd5x * 100, 1) == o["dd_5x_pct"]
    assert round(row.oos_ret10x * 100, 1) == o["ret_10x_pct"] and round(row.oos_dd10x * 100, 1) == o["dd_10x_pct"]
    assert len(g) + len(pd.read_csv("/workspace/btc-research/v2/grid_f5_carry.csv")) == 684
    h = pd.read_csv("/workspace/btc-research/grid_results.csv")
    assert h[h.strategy != "H0_sma24_direction_24h"].groupby(["strategy", "sl", "exit"]).ngroups == 104
    a2 = h[(h.strategy == "A2_compress_break_24h_trend") & (h.exit == "trail3") & (h.sl == 2.5) & (h.split == "oos")].iloc[0]
    assert int(a2.n) == 27 and a2.exp_bps == 36.0


def test_seed_merge_preserves_runtime(data_dir):
    from app.seed import sync_seeds, append_changelog
    from app.common import read_json, write_json
    assert sync_seeds()["changelog.json"]["action"] == "copied"
    assert append_changelog({"id": "auto-test-1", "title": "runtime"})
    live = read_json(str(data_dir / "changelog.json"))
    live["entries"] = [e for e in live["entries"] if e["id"] != "cl-007-btc-brain-live-launch"]  # simulate an older seed
    write_json(str(data_dir / "changelog.json"), live)
    rep = sync_seeds()
    assert rep["changelog.json"] == {"action": "merged", "added": 1, "entries": 10}
    ids = [e["id"] for e in read_json(str(data_dir / "changelog.json"))["entries"]]
    assert "auto-test-1" in ids and "cl-007-btc-brain-live-launch" in ids


# ------------------------------------------------------------------ strategy / risk logic
def test_all_strategies_paper_hypothesis_and_gate():
    from app.config import STRATEGIES, PROMOTION_GATE, LEVERAGE
    assert {s["tier"] for s in STRATEGIES} == {"paper-hypothesis"}
    assert PROMOTION_GATE["min_trades"] == 100 and PROMOTION_GATE["min_ci_low_bps"] == 0
    assert LEVERAGE["default_leverage"] == 5 and LEVERAGE["max_leverage"] == 10 and LEVERAGE["min_liq_buffer_mult"] == 2


@pytest.mark.parametrize("sl_pct", [0.5, 1.1, 2.2, 5.0, 8.0, 15.0])
def test_leverage_plan_liq_buffer(sl_pct):
    from app.engine import leverage_plan
    L, liq, buf, ok = leverage_plan(sl_pct)
    assert 1 <= L <= 5
    if ok:
        assert buf >= 2 * sl_pct - 1e-9
    if sl_pct <= 2.2:
        assert L == 5


def test_gate_status():
    from app.engine import gate_status
    assert gate_status([50.0] * 99)["passed"] is False
    assert gate_status([float(x) for x in np.random.default_rng(1).normal(-5, 50, 150)])["passed"] is False
    g = gate_status([float(x) for x in np.random.default_rng(1).normal(40, 50, 120)])
    assert g["passed"] is True and g["tier"] == "paper-promoted" and g["ci95_bps"][0] > 0


def _a4(bear, rsi, close=50000.0, atr=1000.0):
    return pd.DataFrame({"t": [0], "cts": [4 * H], "close": [close], "atr": [atr], "rsi": [rsi], "bear": [bear], "bull": [not bear],
                         "d_close": [1.0], "d_ema50": [2.0]})


@pytest.mark.parametrize("bear,rsi,exp", [(True, 60, -1), (True, 55, 0), (True, 50, 0), (False, 70, 0)])
def test_f1_rule(bear, rsi, exp):
    from app.engine import rule_maker_rally_short_bear
    from app.config import STRATEGIES
    p = next(s for s in STRATEGIES if s["id"] == "F1_4h_short_bear")["params"]
    assert rule_maker_rally_short_bear(_a4(bear, rsi), 0, p) == exp


def _f1_alert(issued_ms=4 * H):
    from app.engine import make_alert_f1
    from app.config import STRATEGIES
    from app.common import iso_utc
    st = next(s for s in STRATEGIES if s["id"] == "F1_4h_short_bear")
    a = make_alert_f1(st, _a4(True, 60), 0, [])
    a["issued_at_utc"] = iso_utc(issued_ms)
    return a


def test_f1_alert_levels():
    a = _f1_alert()
    assert a["direction"] == "SHORT" and a["tier"] == "paper-hypothesis" and a["paper_only"] is True
    assert a["entry_limit"] == 50500.0 and a["stop_loss"] == 51500.0 and a["tp1"] == 49000.0
    assert a["leverage_suggested"] == 5 and a["liq_buffer_pct"] >= 2 * a["sl_pct"]
    assert a["exit_rule"]["max_hold_h"] == 72 and a["entry_valid_until_utc"] == "1970-01-01T08:00:00Z"


def _q(bars, start=4 * H):
    """bars: list of (open, high, low, close) 15m bars starting at the 4h signal close."""
    return pd.DataFrame({"t": [start + i * M15 for i in range(len(bars))], "open": [b[0] for b in bars], "high": [b[1] for b in bars],
                         "low": [b[2] for b in bars], "close": [b[3] for b in bars]})


FUND = pd.DataFrame({"ft": [8 * H], "rate": [0.0001]})


def test_f1_fill_then_tp():
    from app.engine import simulate_f1
    r = simulate_f1(_f1_alert(), _q([(50000, 50400, 49900, 50300), (50300, 50600, 50200, 50450), (50400, 50450, 48900, 49000)]), FUND)
    assert r["exit_reason"] == "TP" and r["entry_price"] == 50500.0 and r["exit_price"] == 49000.0
    assert r["fee_bps"] == 4.0  # maker in + maker TP
    assert abs(r["net_bps"] - ((1 - 49000 / 50500) * 1e4 - 4.0)) < 0.05


def test_f1_same_bar_fill_and_stop_is_stopped():
    from app.engine import simulate_f1
    r = simulate_f1(_f1_alert(), _q([(50000, 51600, 49900, 51000)]), FUND)
    assert r["exit_reason"] == "SL" and r["exit_price"] == 51500.0 and r["fee_bps"] == 9.5


def test_f1_stop_gap_fills_at_open():
    from app.engine import simulate_f1
    r = simulate_f1(_f1_alert(), _q([(50000, 50600, 49900, 50550), (51800, 51900, 51700, 51800)]), FUND)
    assert r["exit_reason"] == "SL" and r["exit_price"] == 51800.0 and r["net_bps"] < 0


def test_f1_unfilled_after_window():
    from app.engine import simulate_f1
    r = simulate_f1(_f1_alert(), _q([(50000, 50400, 49800, 50000)] * 16), FUND)
    assert r["exit_reason"] == "UNFILLED" and r["net_bps"] is None
    assert simulate_f1(_f1_alert(), _q([(50000, 50400, 49800, 50000)] * 5), FUND) is None  # window still open


def test_f1_strict_no_fill_before_issue():
    from app.engine import simulate_f1
    bars = [(50000, 50600, 49900, 50550)] + [(50000, 50400, 49800, 50000)] * 15
    assert simulate_f1(_f1_alert(issued_ms=4 * H + 60_000), _q(bars), FUND)["exit_reason"] == "UNFILLED"
    assert simulate_f1(_f1_alert(issued_ms=4 * H), _q(bars), FUND) is None  # filled on bar 0, still open


def test_f1_time_exit_and_funding():
    from app.engine import simulate_f1
    bars = [(50000, 50600, 49900, 50550)] + [(50500, 50700, 49500, 50000)] * 288
    r = simulate_f1(_f1_alert(), _q(bars), FUND)
    assert r["exit_reason"] == "TIME" and r["exit_price"] == 50000.0
    assert r["funding_bps"] == -1.0  # short receives positive funding (cost = side * rate)
    assert r["fee_bps"] == 9.5


def test_f1_parity_file():
    p = os.path.join(ROOT, "verification", "parity_f1_v2.json")
    j = json.load(open(p))
    assert j["signals_matched"] == j["research_oos_n"] == 26 and j["only_live"] == 0 and j["only_research"] == 0
    assert j["max_abs_net_bps_diff_matched"] < 0.01


def test_scheduler_slot_alignment():
    from app.scheduler import seconds_to_next_slot
    assert abs(seconds_to_next_slot(now=900 * 10 + 45 + 1) - 899) < 1e-6
    assert seconds_to_next_slot(now=900 * 10 + 40) == 5.0


# ------------------------------------------------------------------ live market cycle (public GET endpoints)
@pytest.mark.live
def test_live_market_cycle(client, data_dir):
    from app.scheduler import run_once
    out, rec = run_once()
    assert rec["ok"] and rec["price"] > 1000
    s = client.get("/api/signal").json()
    assert s["status"] == "ok" and s["paper_only"] is True
    assert s["price"]["btc_perp_okx"] > 1000 and s["price"]["btc_spot_coinbase"] > 1000
    assert abs(s["price"]["basis_bps"]) < 100
    assert set(s["strategies"]) == {"A1_comp_trail", "A2_trend_comp_trail", "D2_funding_trend_3r", "F1_4h_short_bear",
                                    "S1_15m_liq_sweep_3r"}
    assert all(v["tier"] == "paper-hypothesis" for v in s["strategies"].values())
    assert s["regime"]["daily"] in ("bear", "bull", "neutral") and s["regime"]["rsi14_4h"] is not None
    led = client.get("/api/paper-ledger").json()
    for a in led["open_alerts"]:
        assert a["paper_only"] is True and a["tier"] == "paper-hypothesis" and a["liq_buffer_pct"] >= 2 * a["sl_pct"] - 1e-9
    assert client.get("/api/cycles").json()["n_total"] == 1
    sh = client.get("/api/shadow").json()
    assert sh["paper_only"] is True and sh["live_orders_enabled"] is False
    assert sh["summary"]["tsmom14_daily_voltarget"]["status"] == "paper-hypothesis/shadow-only"
    assert sh["summary"]["trend_tbills_shadow"]["f1_exposure"] == 0.0
    assert (data_dir / "shadow.json").exists() and (data_dir / "shadow_daily.jsonl").exists()
    for f in ["c1h", "c15", "c4h", "c1d", "mk", "fund", "oi", "tv", "mk15", "oi15", "tv15"]:
        assert (data_dir / "market" / f"{f}.csv").exists()
    # second cycle is idempotent: no duplicate alerts for the same bars
    n1 = len(led["recent_alerts"])
    run_once()
    assert len(client.get("/api/paper-ledger").json()["recent_alerts"]) == n1


# ------------------------------------------------------------------ S1 15m liquidation-sweep
FIVE = ["A1_comp_trail", "A2_trend_comp_trail", "D2_funding_trend_3r", "F1_4h_short_bear", "S1_15m_liq_sweep_3r"]


def _s1_params():
    from app.config import STRATEGIES
    return next(s for s in STRATEGIES if s["id"] == "S1_15m_liq_sweep_3r")


def _s1_feat(**kw):
    row = {"t": [0], "open": [100.0], "high": [100.4], "low": [99.4], "close": [100.2], "vol": [30.0],
           "plo": [100.0], "phi": [101.0], "clv": [0.8], "rvol_tod": [2.5], "oi1b": [-0.004],
           "imb_share": [0.2], "atr": [1.0], "mh": [100.4], "ml": [99.4]}
    for k, v in kw.items():
        row[k] = [v]
    return pd.DataFrame(row)


def _d1h():
    return pd.DataFrame({"t": [0], "ema50": [2.0], "ema200": [1.0], "rv24_pct": [0.5], "hour_close": [1], "dow": [1]})


def test_s1_signal_generation_long_and_short():
    from app.features import s1_signal
    p = _s1_params()["params"]
    side, stop = s1_signal(_s1_feat(), 0, p)
    assert side == 1 and abs(stop - (99.4 - 0.1 * 1.0)) < 1e-9
    short = _s1_feat(high=101.6, low=100.4, close=100.6, clv=0.2, imb_share=-0.3, plo=100.0, phi=101.0)
    side, stop = s1_signal(short, 0, p)
    assert side == -1 and abs(stop - (101.6 + 0.1 * 1.0)) < 1e-9
    none = _s1_feat(low=100.1, close=100.2, clv=0.5)  # no 24h sweep
    assert s1_signal(none, 0, p) == (0, None)
    weak_vol = _s1_feat(rvol_tod=1.5)
    assert s1_signal(weak_vol, 0, p) == (0, None)


def test_s1_15m_oi_drop_check():
    from app.features import s1_signal, build_s1_features
    p = _s1_params()["params"]
    assert s1_signal(_s1_feat(oi1b=-0.002), 0, p) == (0, None)  # 0.2% drop is below the 0.3% gate
    assert s1_signal(_s1_feat(oi1b=-0.003), 0, p)[0] == 1
    # feature builder: a 0.4% OI drop on the last bar is recorded as oi1b ~= -0.004
    n = 120
    t0 = 1_704_067_200_000  # 2024-01-01 00:00 UTC, 15m aligned
    ts = [t0 + i * M15 for i in range(n)]
    c15 = pd.DataFrame({"t": ts, "open": [100.0] * n, "high": [100.5] * n, "low": [99.5] * n, "close": [100.0] * n,
                        "vol": [10.0] * n, "confirm": [1] * n})
    oi = pd.DataFrame({"t": ts, "oi_contracts": [10000.0] * (n - 1) + [9960.0], "oi": [1.0] * n, "oi_usd": [1.0] * n})
    tv = pd.DataFrame({"t": ts, "taker_sell": [4.0] * n, "taker_buy": [6.0] * n})
    d = build_s1_features(c15, None, oi, tv)
    assert abs(float(d.oi1b.iloc[-1]) - (9960 / 10000 - 1)) < 1e-9
    assert float(d.oi1b.iloc[-1]) <= -0.003


def _s1_alert(side=1, stop=99.3, entry=100.0, issued_ms=M15):
    from app.engine import make_alert_s1
    from app.common import iso_utc
    st = _s1_params()
    feat = _s1_feat() if side == 1 else _s1_feat(high=101.6, low=100.4, close=100.6, clv=0.2, imb_share=-0.3)
    a = make_alert_s1(st, feat, 0, side, stop, entry, M15, [], _d1h())
    a["issued_at_utc"] = iso_utc(issued_ms)
    return a


def _s1_path(bars, start=M15):
    return pd.DataFrame({"t": [start + i * M15 for i in range(len(bars))],
                         "open": [b[0] for b in bars], "high": [b[1] for b in bars],
                         "low": [b[2] for b in bars], "close": [b[3] for b in bars],
                         "mh": [b[1] for b in bars], "ml": [b[2] for b in bars]})


def test_s1_stop_and_tp_resolution():
    from app.engine import simulate_s1
    a = _s1_alert()
    # entry 100, structural stop 99.3 (wider than 0.30% floor), 3R TP
    tp = simulate_s1(a, _s1_path([(100.0, 100.4, 99.8, 100.2), (100.2, 103.0, 100.1, 102.5)]), FUND)
    assert tp["exit_reason"] == "TP" and tp["side"] == 1
    sl = simulate_s1(a, _s1_path([(100.0, 100.3, 99.2, 99.4)]), FUND)
    assert sl["exit_reason"] == "SL" and sl["net_bps"] < 0
    still_open = simulate_s1(a, _s1_path([(100.0, 100.3, 99.8, 100.1)] * 4), FUND)
    assert still_open is None
    time_exit = simulate_s1(a, _s1_path([(100.0, 100.3, 99.8, 100.1)] * 96), FUND)
    assert time_exit["exit_reason"] == "TIME"


def test_s1_leverage_cap():
    a = _s1_alert()
    assert a["paper_only"] is True and a["tier"] == "paper-hypothesis"
    assert 1 <= a["leverage_suggested"] <= 5
    assert a["liq_buffer_pct"] >= 2 * a["sl_pct"] - 1e-9
    wide = _s1_alert(stop=90.0)  # ~10% stop: 5x liq buffer cannot cover 2x stop
    assert wide["leverage_suggested"] < 5
    assert wide["liq_buffer_pct"] >= 2 * wide["sl_pct"] - 1e-9 or wide["liq_check_ok"] is False


def _synth_frames(s1_setup=True):
    """Minimal synthetic market frames that keep A1/A2/D2/F1 quiet and optionally fire S1 on the last closed 15m bar."""
    n1h, n15, n4h, n1d = 260, 16 * 96, 80, 60
    t1h0 = 1_704_067_200_000
    t15_0 = t1h0

    def candles(n, step, t0, px=50000.0, drift=0.4):
        ts = [t0 + i * step for i in range(n)]
        close = [px + i * drift for i in range(n)]
        return pd.DataFrame({"t": ts, "open": close, "high": [c + 20 for c in close], "low": [c - 20 for c in close],
                             "close": close, "vol": [10.0] * n, "vol_contracts": [10.0] * n, "vol_quote": [10.0] * n,
                             "confirm": [1] * n})

    c1h = candles(n1h, H, t1h0)
    c15 = candles(n15, M15, t15_0, px=50000.0, drift=0.05)
    c4h = candles(n4h, 4 * H, t1h0, drift=1.0)
    c1d = candles(n1d, 24 * H, t1h0 - 40 * 24 * H, drift=5.0)
    mk = pd.DataFrame({"t": c1h.t, "mo": c1h.open, "mh": c1h.high, "ml": c1h.low, "mc": c1h.close, "confirm": 1})
    mk15 = pd.DataFrame({"t": c15.t, "mo": c15.open, "mh": c15.high, "ml": c15.low, "mc": c15.close, "confirm": 1})
    fund = pd.DataFrame({"ft": [t1h0 + i * 8 * H for i in range(1, 40)],
                         "rate": [0.0001 if i % 2 == 0 else -0.00005 for i in range(1, 40)]})
    oi = pd.DataFrame({"t": c1h.t, "oi": [1000.0 + i for i in range(n1h)]})
    tv = pd.DataFrame({"t": c1h.t, "taker_sell": [5.0] * n1h, "taker_buy": [5.0] * n1h})
    oi15 = pd.DataFrame({"t": c15.t, "oi_contracts": [10000.0] * n15, "oi": [1.0] * n15, "oi_usd": [1.0] * n15})
    tv15 = pd.DataFrame({"t": c15.t, "taker_sell": [5.0] * n15, "taker_buy": [5.0] * n15})
    if s1_setup:
        i = n15 - 1
        plo = float(c15.low.iloc[i - 96:i].min())
        c15.loc[i, "low"] = plo - 15
        c15.loc[i, "high"] = plo + 25
        c15.loc[i, "close"] = plo + 20
        c15.loc[i, "open"] = plo + 5
        c15.loc[i, "vol"] = 40.0
        mk15.loc[i, ["mh", "ml", "mc"]] = [float(c15.loc[i, "high"]), float(c15.loc[i, "low"]), float(c15.loc[i, "close"])]
        oi15.loc[i, "oi_contracts"] = 9960.0
        tv15.loc[i, "taker_buy"] = 28.0
        tv15.loc[i, "taker_sell"] = 12.0
    return {"c1h": c1h, "c15": c15, "c4h": c4h, "c1d": c1d, "mk": mk, "fund": fund, "oi": oi, "tv": tv,
            "mk15": mk15, "oi15": oi15, "tv15": tv15}


def _synth_snap(frames):
    last = float(frames["c1h"].close.iloc[-1])
    return {"ok": True, "problems": [], "prices": {"okx_perp_last": last, "coinbase_spot_last": last, "basis_bps": 0.0},
            "funding": {"rate": 0.0001, "next_funding_utc": "2024-01-12T00:00:00Z"}}


def test_s1_cycle_signal_and_no_duplicate_alerts(data_dir):
    from app.engine import run_cycle
    from app.common import read_jsonl, dpath
    frames = _synth_frames(s1_setup=True)
    snap = _synth_snap(frames)
    out = run_cycle(frames, snap)
    s1_alerts = [a for a in out["new_alerts"] if a["strategy_id"] == "S1_15m_liq_sweep_3r"]
    assert len(s1_alerts) == 1
    a = s1_alerts[0]
    assert a["direction"] == "LONG" and a["timeframe"] == "15m" and a["paper_only"] is True
    assert a["leverage_suggested"] <= 5 and a["liq_buffer_pct"] >= 2 * a["sl_pct"] - 1e-9
    assert out["signal"]["strategies"]["S1_15m_liq_sweep_3r"]["latest_bar_signal"] == "LONG"
    assert set(out["signal"]["strategies"]) == set(FIVE)
    n1 = len(read_jsonl(dpath("ledger", "alerts.jsonl")))
    out2 = run_cycle(frames, snap)
    assert [x for x in out2["new_alerts"] if x["strategy_id"] == "S1_15m_liq_sweep_3r"] == []
    assert len(read_jsonl(dpath("ledger", "alerts.jsonl"))) == n1
