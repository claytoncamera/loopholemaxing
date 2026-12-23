# btc-brain-live

24/7 **alert-only / paper-test** engine for BTC Brain. FastAPI + async scheduler that re-evaluates five pre-registered
strategies every 15 minutes on public market data and records every alert, fill and outcome as a **paper** trade.

**No live trading.** No exchange API keys, no order endpoints, GET-only public data (OKX BTC-USDT-SWAP + Coinbase BTC-USD).

## Strategies (all tier `paper-hypothesis`)
| id | tf | rule | backtest OOS (2026-04-01..2026-12-21) |
|---|---|---|---|
| A1_comp_trail | 1h | BB-width compression + 24h breakout, 2.5 ATR stop, 3 ATR trail | n=45, -1.2 bps |
| A2_trend_comp_trail | 1h | A1 + EMA50/200 trend filter | n=27, +36.0 bps, CI [-55, 153] |
| D2_funding_trend_3r | 1h | funding 90d pct extreme contrarian + trend, 3R | n=20, +53.3 bps |
| F1_4h_short_bear | 4h | daily bear + 4h RSI>55 -> maker sell limit +0.5 ATR, 1 ATR stop, 1.5R maker TP, 72h | n=26, 57.7% win, PF 2.08, +53.2 bps, CI [-9.2, 112.5] |
| S1_15m_liq_sweep_3r | 15m | 24h liquidation-sweep reclaim/reject, >=2x TOD volume, 0.3% OI drop, 3R | n=24, 33.3% win, PF 1.35, +20.2 bps, CI [-41.0, 92.2] |

**Promotion gate:** >= 100 live resolved paper trades AND bootstrap 95% CI lower bound of net expectancy > 0 bps.
**Leverage cap:** largest integer <= 5x (max 10x) with liquidation buffer >= 2x stop distance.
Costs: 1h and S1 = 10 bps RT fee + 5 bps RT slippage + actual OKX funding; F1 = maker 2 bps/side, stop/time exits 7.5 bps (taker+slip), actual funding.
F1 fills are strict: the limit can only fill on 15m bars that open after the alert was issued.

`verification/parity_f1_v2.py` replays F1 through this engine on the v2 research dataset: 26/26 OOS signals match, +53.17 bps both sides
(max per-trade diff 0.005 bps).

## Shadow trackers (paper-hypothesis / shadow-only)
Daily sleeves, marked after 00:00 UTC on closed Coinbase BTC-USD daily closes (OKX 1Dutc fallback). Never orders.
| id | rule |
|---|---|
| `tsmom14_daily_voltarget` | 14d-return sign x min(3, 0.30/rv20), 10% rebalance band, 3.2 bps/side, funding, 4.2% T-bill on idle |
| `meta_c_shadow` | prev close BTC<SMA200: 40 trend / 40 F1 / 20 T-bill; else 60 / 0 / 40. F1 at min(lev, 3.9x) |
| `trend_tbills_shadow` | Trend + T-bills, NO F1: bear 40/0/60, bull 60/0/40 |

Zero-risk tags on alerts/resolutions: `shadow_f1_2r_tp`, `is_weekday`, `in_f1_top12_utc_hours`, `qqq_above_sma50`, `mstr_premium_z` (timeout/fallback `null`).
Honest F1 note: rebuilt F1 lost money before Aug 2024 (2020-2023 n=157 -2.7 bps; Jan-Jul 2024 n=17 -39.3 bps). 2020-2026 Trend+T-bills Sharpe 1.23 / DD 23.2% vs Meta C 0.81-1.18 / 31.9-51.2%.

## API (GET only, CORS: loopholemaxing.com, www, claytoncamera.github.io, localhost)
`/api/health` `/api/signal` `/api/paper-ledger` `/api/changelog` `/api/research-runs` `/api/forward-oos` `/api/config` `/api/cycles` `/api/shadow`

## Data
`DATA_DIR` (Railway volume at `/data`; falls back to `./data`): `ledger/alerts.jsonl`, `ledger/resolutions.jsonl` (append-only),
`ledger/summary.json`, `ledger/latest_signal.json`, `ledger/forward_oos.json`, `ledger/cycles.jsonl`, `market/*.csv`,
`changelog.json`, `research_runs.json`, `shadow.json`, `shadow_daily.jsonl`, `shadow_f1_2r.jsonl`. Seeds in `seed/` are copied on first start and merged by id afterwards (runtime entries are never overwritten).
The engine auto-appends changelog entries on resolved-trade milestones (1/10/25/50/100) and tier changes.

## Run
    pip install -r requirements-dev.txt
    DISABLE_SCHEDULER=1 pytest -q            # includes one live public-data cycle (-m "not live" to skip)
    uvicorn app.main:app --port 8080         # first cycle starts in the background; /api/health is up immediately

Deploy: Railway service `btc-brain-live` (root directory `/btc-brain-live`, Dockerfile, 1 replica, volume `/data`, healthcheck `/api/health`).
Daily backup: `.github/workflows/btc-brain-daily-snapshot.yml` commits API snapshots to branch `btc-brain-data` at 05:00 UTC.
