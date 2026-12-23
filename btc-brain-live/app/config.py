"""Engine configuration. Every strategy is tier 'paper-hypothesis' until the live promotion gate passes.
Backtest evidence below is copied verbatim from the verified research files (see 'source' fields); nothing is estimated."""
import os

PROMOTION_GATE = {
    "min_trades": 100,
    "min_ci_low_bps": 0,
    "bootstrap_iters": 5000,
    "bootstrap_seed": 7,
    "rule": ">= 100 live resolved paper trades AND bootstrap 95% CI lower bound of net expectancy > 0 bps",
}

LEVERAGE = {
    "default_leverage": 5,
    "max_leverage": 10,
    "min_liq_buffer_mult": 2,  # liq_buffer (liq distance - stop distance) must be >= 2x stop distance
    "maintenance_margin_rate": 0.004,
}

COST_MODEL_1H = {"fee_bps_rt": 10, "slip_bps_rt": 5, "funding": "actual 8h settlements (OKX realizedRate)"}
COST_MODEL_MAKER = {"maker_bps_side": 2, "taker_plus_slip_bps_side": 7.5,
                    "note": "maker limit entry + maker TP 2 bps/side; stop & time exits taker 5 bps + 2.5 bps slip; actual funding"}


def _int_env(name, default):
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


DATA = {
    "history_1h_bars": _int_env("HISTORY_1H_BARS", 2400),
    "history_15m_bars": _int_env("HISTORY_15M_BARS", 5000),
    "history_4h_bars": _int_env("HISTORY_4H_BARS", 500),
    "history_1d_bars": _int_env("HISTORY_1D_BARS", 300),
    "max_staleness_min": 75,
    "max_spot_basis_bps": 50,
}

CYCLE_SECONDS = _int_env("CYCLE_SECONDS", 900)
ENTRY_ZONE_BPS = 10
CATCHUP_MAX_BARS_1H = 72
CATCHUP_MAX_BARS_4H = 18
CATCHUP_MAX_BARS_15M = 288  # 72h of 15m bars, matching the 1h catch-up window
MODE = "phase1_alert_only_paper_test"
INSTRUMENT = "OKX BTC-USDT-SWAP (signal/perp, public REST) + Coinbase BTC-USD (spot cross-check)"

# SHADOW-ONLY paper trackers. Never orders. Weights match Phase 1 research (v5 verify_meta_c_oos.py).
SHADOW = {
    "enabled": True,
    "start_equity": 10000.0,
    "lookback_days": 14,
    "rv_days": 20,
    "sma_days": 200,
    "target_vol": 0.3,
    "max_exposure": 3.0,
    "rebalance_band": 0.1,
    "fee_bps_side": 3.2,
    "tbill_apr": 0.042,
    "tbill_note": "assumed constant T-bill yield (3m ^IRX ~4.2%); override in config.shadow.tbill_apr",
    "meta_c": {
        "bear": {"trend": 0.4, "f1": 0.4, "cash": 0.2},
        "bull": {"trend": 0.6, "f1": 0.0, "cash": 0.4},
        "f1_lev_cap": 3.9,
    },
    "trend_tbills": {
        "bear": {"trend": 0.4, "f1": 0.0, "cash": 0.6},
        "bull": {"trend": 0.6, "f1": 0.0, "cash": 0.4},
    },
    "catchup_max_days": 10,
    "http_timeout_s": 8,
    "f1_shadow_tp_r": 2.0,
    "note": "SHADOW-ONLY paper trackers (tsmom14_daily_voltarget, meta_c_shadow, trend_tbills_shadow = Trend+T-bills no F1, F1 2R + time/macro tags). notify only on daily regime/direction flip. Never orders.",
    "paths": {
        "state": "shadow.json",
        "daily": "shadow_daily.jsonl",
        "f1_2r": "shadow_f1_2r.jsonl",
    },
    "research_ref": "/workspace/btc-research/v5/META_C_OOS_VERIFICATION.md",
}

STRATEGIES = [
    {
        "id": "A1_comp_trail", "version": "1h-v1", "enabled": True, "timeframe": "1h", "tier": "paper-hypothesis",
        "rule": "compression_breakout_24h", "params": {"bbw_pct_max": 0.2, "lookback": 24, "trend_filter": False},
        "exit": {"sl_atr": 2.5, "type": "trail", "trail_atr": 3, "tp_r": None, "max_hold_h": 96},
        "description": "1h Bollinger-width compression (bbw pct < 0.20) + close breaks 24h high/low; 2.5 ATR stop, 3 ATR chandelier trail, 96h time stop.",
        "oos_evidence": {"source": "/workspace/btc-research/grid_results.csv (Binance USDT-M 1h; OOS 2026-04-01..2026-12-21)",
                         "train": {"n": 54, "exp_bps": 5.5}, "val": {"n": 31, "exp_bps": 24.6},
                         "oos": {"n": 45, "win": 22.2, "exp_bps": -1.2, "ci95_bps": [-60.4, 74.7]},
                         "verdict": "passed train+val screen; OOS flat/negative"},
    },
    {
        "id": "A2_trend_comp_trail", "version": "1h-v1", "enabled": True, "timeframe": "1h", "tier": "paper-hypothesis",
        "rule": "compression_breakout_24h", "params": {"bbw_pct_max": 0.2, "lookback": 24, "trend_filter": True},
        "exit": {"sl_atr": 2.5, "type": "trail", "trail_atr": 3, "tp_r": None, "max_hold_h": 96},
        "description": "A1 with 1h EMA50/EMA200 trend filter (longs only in uptrend, shorts only in downtrend).",
        "oos_evidence": {"source": "/workspace/btc-research/grid_results.csv (Binance USDT-M 1h; OOS 2026-04-01..2026-12-21)",
                         "train": {"n": 31, "exp_bps": 5.0}, "val": {"n": 17, "exp_bps": 7.4},
                         "oos": {"n": 27, "win": 22.2, "exp_bps": 36.0, "ci95_bps": [-55, 153]},
                         "verdict": "OOS positive but thin val (n=17); unproven"},
    },
    {
        "id": "D2_funding_trend_3r", "version": "1h-v1", "enabled": True, "timeframe": "1h", "tier": "paper-hypothesis",
        "rule": "funding_extreme_contrarian_trend", "params": {"low_pct": 0.05, "high_pct": 0.95, "trend_filter": True},
        "exit": {"sl_atr": 2.5, "type": "fixed_r", "trail_atr": None, "tp_r": 3, "max_hold_h": 72},
        "description": "Funding-rate 90d percentile extreme (<5% long / >95% short) contrarian, with EMA50/200 trend filter; 2.5 ATR stop, 3R target, 72h.",
        "oos_evidence": {"source": "/workspace/btc-research/grid_results.csv (Binance USDT-M 1h; OOS 2026-04-01..2026-12-21)",
                         "train": {"n": 26, "exp_bps": -26.4}, "val": {"n": 12, "exp_bps": 162.4},
                         "oos": {"n": 20, "win": 40.0, "exp_bps": 53.3},
                         "verdict": "failed train; OOS positive; unproven"},
    },
    {
        "id": "F1_4h_short_bear", "version": "4h-v1", "enabled": True, "timeframe": "4h", "tier": "paper-hypothesis",
        "rule": "maker_rally_short_bear",
        "params": {"rsi_min": 55, "limit_atr": 0.5, "stop_atr": 1.0, "tp_r": 1.5, "valid_bars_15m": 16, "max_hold_15m": 288},
        "exit": {"type": "maker_limit_fixed_r", "sl_atr": 1.0, "tp_r": 1.5, "max_hold_h": 72},
        "description": ("Daily trend bearish (last completed UTC day: close < EMA50 and EMA50 falling over 5 days) + 4h RSI(14) > 55 at 4h close "
                        "-> maker SELL limit 0.5 ATR(14,4h) above the 4h close, valid for the next 4h bar only; stop 1.0 ATR above the limit; "
                        "maker TP 1.5R; 3-day max hold; 5x default paper leverage (liq buffer >= 2x stop)."),
        "backtest_ref": "F1_4h_short_bear_k0.5_s1.0_R1.5_rsi (v2 static pick, chosen on Train+Val only)",
        "oos_evidence": {"source": "/workspace/btc-research/v2/grid_directional.csv + REPORT.md (Binance USDT-M, 15m intrabar fills; OOS 2026-04-01..2026-12-21)",
                         "train": {"n": 33, "win": 51.5, "pf": 1.77, "exp_bps": 57.6},
                         "val": {"n": 47, "win": 51.1, "pf": 1.61, "exp_bps": 40.7},
                         "oos": {"n": 26, "win": 57.7, "pf": 2.08, "exp_bps": 53.2, "ci95_bps": [-9.2, 112.5],
                                 "ret_1x_pct": 14.4, "dd_1x_pct": 4.8, "ret_5x_pct": 84.0, "dd_5x_pct": 22.3,
                                 "ret_10x_pct": 190.5, "dd_10x_pct": 40.8, "liquidations": 0},
                         "verdict": "strongest v2 paper-hypothesis; OOS CI crosses 0; OOS window was a -34% bear market (directional tailwind)"},
    },
    {
        "id": "S1_15m_liq_sweep_3r", "version": "15m-v1", "enabled": True, "timeframe": "15m", "tier": "paper-hypothesis",
        "rule": "s1_liq_sweep_15m",
        "params": {"lookback_h": 24, "vol_mult": 2.0, "oi_drop": 0.003, "trend_filter": False},
        "exit": {"type": "fixed_r", "tp_r": 3.0, "trail_atr": None, "max_hold_h": 24,
                 "stop_floor_pct": 0.30, "max_risk_pct": 5.0},
        "description": ("15m 24h liquidation-sweep reversal: sweep of the prior 24h extreme that closes back inside, "
                        "CLV confirmation, time-of-day volume >= 2x, 15m OI drop >= 0.3%, taker imbalance in the reversal direction; "
                        "structural stop beyond the sweep wick (floor 0.30%), 3R target, 24h time stop; "
                        "5x default paper leverage (liq buffer >= 2x stop)."),
        "backtest_ref": "S1_sweep_N24h_V2.0_oid0.003_none fix3R",
        "oos_evidence": {"source": "/workspace/btc-research/hires (Binance USDT-M 15m; OOS 2026-04-01..2026-12-21)",
                         "train": {"n": 38, "exp_bps": 71.9}, "val": {"n": 15, "exp_bps": 74.0},
                         "oos": {"n": 24, "win": 33.3, "pf": 1.35, "exp_bps": 20.2, "ci95_bps": [-41.0, 92.2]},
                         "verdict": "only 15m passer with OOS exp>0 and n>=24; driven by one +532 bps trade; CI includes 0; paper-hypothesis"},
    },
]


def public_config():
    return {"mode": MODE, "live_orders_enabled": False, "paper_only": True, "instrument": INSTRUMENT, "promotion_gate": PROMOTION_GATE,
            "leverage": LEVERAGE, "cost_model_1h": COST_MODEL_1H, "cost_model_maker": COST_MODEL_MAKER,
            "cycle_seconds": CYCLE_SECONDS, "strategies": STRATEGIES, "shadow": SHADOW}
