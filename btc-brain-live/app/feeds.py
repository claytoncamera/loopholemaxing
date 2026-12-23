"""Read-only public market data (GET only, no keys).
OKX BTC-USDT-SWAP: 1h/15m/4H(utc)/1D(utc) trade candles, 1h + 15m mark candles, funding history + current,
1h/15m OI, 1h/15m taker volume, ticker.
Coinbase BTC-USD: ticker + 1h candles (spot cross-check). Writes DATA_DIR/market/*.csv + snapshot.json.
15m OI/taker history is accumulated locally because OKX rubik keeps only ~100 rows (~25h)."""
import os
import pandas as pd
from .common import http_json, iso_utc, iso_et, now_ms, write_json, dpath
from .config import DATA

OKX = "https://www.okx.com"
CB = "https://api.exchange.coinbase.com"
INST = "BTC-USDT-SWAP"
H = 3600_000
BAR_MS = {"1H": H, "15m": H // 4, "4H": 4 * H, "1Dutc": 24 * H}


def okx_pages(endpoint, params, target, limit=100):
    rows, after, status = {}, None, None
    while len(rows) < target:
        q = "&".join(f"{k}={v}" for k, v in params.items()) + f"&limit={limit}"
        if after is not None:
            q += f"&after={after}"
        status, js = http_json(f"{OKX}{endpoint}?{q}")
        if js.get("code") != "0":
            raise RuntimeError(f"OKX error {endpoint}: {js}")
        data = js["data"]
        if not data:
            break
        for r in data:
            rows[int(r[0])] = r
        oldest = min(int(r[0]) for r in data)
        if after is not None and oldest >= after:
            break
        after = oldest
    return status, [rows[k] for k in sorted(rows)]


def candles_df(rows, mark=False):
    if mark:
        df = pd.DataFrame(rows, columns=["t", "mo", "mh", "ml", "mc", "confirm"])
    else:
        df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "vol_contracts", "vol", "vol_quote", "confirm"])
    df = df.astype({c: float for c in df.columns if c != "confirm"})
    df["t"] = df["t"].astype("int64")
    df["confirm"] = df["confirm"].astype(int)
    return df.sort_values("t").drop_duplicates("t").reset_index(drop=True)


def check_series(df, bar_ms, label, problems):
    if df.empty:
        problems.append(f"{label}: empty")
        return
    if not (df.t % bar_ms == 0).all():
        problems.append(f"{label}: timestamps not aligned to bar")
    gaps = int((df.t.diff().dropna() != bar_ms).sum())
    if gaps > 0:
        problems.append(f"{label}: {gaps} gaps")
    if (df.t > now_ms() + 60_000).any():
        problems.append(f"{label}: future timestamps")


def fetch(save=True):
    checks, problems = {}, []
    t0 = now_ms()
    frames = {}
    for key, bar, n in [("c1h", "1H", DATA["history_1h_bars"]), ("c15", "15m", DATA["history_15m_bars"]),
                        ("c4h", "4H", DATA["history_4h_bars"]), ("c1d", "1Dutc", DATA["history_1d_bars"])]:
        st, rows = okx_pages("/api/v5/market/history-candles", {"instId": INST, "bar": bar}, n)
        frames[key] = candles_df(rows)
        checks[f"okx_{bar}_candles"] = {"http": st, "rows": len(frames[key])}
    st, rows = okx_pages("/api/v5/market/history-mark-price-candles", {"instId": INST, "bar": "1H"}, DATA["history_1h_bars"])
    frames["mk"] = candles_df(rows, mark=True)
    checks["okx_1h_mark_candles"] = {"http": st, "rows": len(frames["mk"])}

    st, js = http_json(f"{OKX}/api/v5/public/funding-rate-history?instId={INST}&limit=400")
    fund = pd.DataFrame(js["data"])
    rate = fund["realizedRate"].where(fund["realizedRate"] != "", fund["fundingRate"])
    fund = pd.DataFrame({"ft": fund.fundingTime.astype("int64"), "rate": rate.astype(float)}).sort_values("ft").reset_index(drop=True)
    frames["fund"] = fund
    checks["okx_funding_history"] = {"http": st, "rows": len(fund), "first": iso_utc(int(fund.ft.min())), "last": iso_utc(int(fund.ft.max()))}
    st, js = http_json(f"{OKX}/api/v5/public/funding-rate?instId={INST}")
    fr = js["data"][0]
    current_funding = {"rate": float(fr["fundingRate"]), "next_funding_utc": iso_utc(int(fr["fundingTime"])),
                       "last_settled_rate": float(fr.get("settFundingRate") or fr["fundingRate"])}
    checks["okx_funding_current"] = {"http": st}

    st, js = http_json(f"{OKX}/api/v5/rubik/stat/contracts/open-interest-history?instId={INST}&period=1H&limit=100")
    oi = pd.DataFrame(js["data"], columns=["t", "oi_contracts", "oi", "oi_usd"]).astype(float)
    oi["t"] = oi.t.astype("int64")
    frames["oi"] = oi.sort_values("t").reset_index(drop=True)
    checks["okx_oi_history_1h"] = {"http": st, "rows": len(oi)}
    st, js = http_json(f"{OKX}/api/v5/rubik/stat/taker-volume-contract?instId={INST}&period=1H&limit=100")
    tv = pd.DataFrame(js["data"], columns=["t", "taker_sell", "taker_buy"]).astype(float)
    tv["t"] = tv.t.astype("int64")
    frames["tv"] = tv.sort_values("t").reset_index(drop=True)
    checks["okx_taker_volume_1h"] = {"http": st, "rows": len(tv)}

    st, js = http_json(f"{OKX}/api/v5/market/ticker?instId={INST}")
    tk = js["data"][0]
    perp_last = float(tk["last"]); perp_ts = int(tk["ts"])
    checks["okx_ticker"] = {"http": st}
    st, cb = http_json(f"{CB}/products/BTC-USD/ticker")
    spot_last = float(cb["price"])
    spot_ts = int(pd.Timestamp(cb["time"]).timestamp() * 1000)
    checks["coinbase_ticker"] = {"http": st}
    st, cbc = http_json(f"{CB}/products/BTC-USD/candles?granularity=3600")
    cbk = pd.DataFrame(cbc, columns=["ts", "low", "high", "open", "close", "volume"])
    cbk["t"] = cbk.ts.astype("int64") * 1000
    checks["coinbase_1h_candles"] = {"http": st, "rows": len(cbk)}

    # Additive S1 feeds. Failures are warnings so the 1h/4h pipeline is never blocked.
    warnings = []
    frames["mk15"] = pd.DataFrame(columns=["t", "mo", "mh", "ml", "mc", "confirm"])
    frames["oi15"] = pd.DataFrame(columns=["t", "oi_contracts", "oi", "oi_usd"])
    frames["tv15"] = pd.DataFrame(columns=["t", "taker_sell", "taker_buy"])
    try:
        st, rows = okx_pages("/api/v5/market/history-mark-price-candles", {"instId": INST, "bar": "15m"},
                             DATA["history_15m_bars"])
        frames["mk15"] = candles_df(rows, mark=True)
        checks["okx_15m_mark_candles"] = {"http": st, "rows": len(frames["mk15"])}
    except Exception as e:  # noqa
        warnings.append(f"okx_15m_mark_candles: {e!r}")
    for key, endpoint, cols in [
        ("oi15", "/api/v5/rubik/stat/contracts/open-interest-history", ["t", "oi_contracts", "oi", "oi_usd"]),
        ("tv15", "/api/v5/rubik/stat/taker-volume-contract", ["t", "taker_sell", "taker_buy"]),
    ]:
        try:
            st, js = http_json(f"{OKX}{endpoint}?instId={INST}&period=15m&limit=100")
            new = pd.DataFrame(js["data"], columns=cols).astype(float)
            new["t"] = new.t.astype("int64")
            frames[key] = _accumulate(key, new)
            checks[f"okx_{key}"] = {"http": st, "rows": len(frames[key]),
                                    "first": iso_utc(int(frames[key].t.min())) if len(frames[key]) else None,
                                    "last": iso_utc(int(frames[key].t.max())) if len(frames[key]) else None}
        except Exception as e:  # noqa
            warnings.append(f"okx_{key}: {e!r}")
            frames[key] = _accumulate(key, frames[key])
    if len(frames["c15"]) < 96 * 15:
        warnings.append(f"15m history short for S1 time-of-day volume median ({len(frames['c15'])} bars)")

    c1h = frames["c1h"]
    conf1h = c1h[c1h.confirm == 1]
    check_series(conf1h, H, "okx_1h", problems)
    check_series(frames["c15"][frames["c15"].confirm == 1], H // 4, "okx_15m", problems)
    check_series(frames["c4h"][frames["c4h"].confirm == 1], 4 * H, "okx_4h", problems)
    check_series(frames["c1d"][frames["c1d"].confirm == 1], 24 * H, "okx_1d", problems)
    if ((conf1h.high < conf1h[["open", "close"]].max(axis=1)) | (conf1h.low > conf1h[["open", "close"]].min(axis=1))).any():
        problems.append("okx_1h: OHLC inconsistent")
    last_closed_open = int(conf1h.t.max())
    staleness_min = (now_ms() - (last_closed_open + H)) / 60000
    if staleness_min > DATA["max_staleness_min"]:
        problems.append(f"stale 1h data: last closed bar ended {staleness_min:.0f} min ago")
    basis_bps = (perp_last / spot_last - 1) * 1e4
    if abs(basis_bps) > DATA["max_spot_basis_bps"]:
        problems.append(f"perp/spot basis {basis_bps:.1f} bps exceeds {DATA['max_spot_basis_bps']}")
    if abs(now_ms() - spot_ts) > 15 * 60000:
        problems.append("coinbase ticker timestamp older than 15 min")
    cb_match = cbk[cbk.t == last_closed_open]
    cb_diff = None
    if len(cb_match):
        cb_diff = (float(conf1h.close.iloc[-1]) / float(cb_match.close.iloc[-1]) - 1) * 1e4
    snap = {
        "fetched_at_utc": iso_utc(now_ms()), "fetched_at_et": iso_et(now_ms()), "fetch_seconds": round((now_ms() - t0) / 1000, 1),
        "checks": checks, "problems": problems, "ok": not problems,
        "last_closed_1h_open_utc": iso_utc(last_closed_open), "last_closed_1h_close_utc": iso_utc(last_closed_open + H),
        "staleness_min": round(staleness_min, 1),
        "prices": {"okx_perp_last": perp_last, "okx_perp_ts_utc": iso_utc(perp_ts), "coinbase_spot_last": spot_last,
                   "coinbase_ts_utc": iso_utc(spot_ts), "basis_bps": round(basis_bps, 2),
                   "last_closed_1h_close": float(conf1h.close.iloc[-1]),
                   "last_closed_1h_vs_coinbase_close_bps": None if cb_diff is None else round(cb_diff, 2)},
        "funding": current_funding,
        "warnings": warnings,
    }
    if save:
        for k, df in frames.items():
            df.to_csv(dpath("market", f"{k}.csv"), index=False)
        write_json(dpath("market", "snapshot.json"), snap)
    return frames, snap


def _accumulate(name, new):
    """Merge newly fetched 15m OI/taker rows with the locally accumulated CSV (OKX rubik keeps ~25h)."""
    p = dpath("market", f"{name}.csv")
    if os.path.exists(p) and os.path.getsize(p) > 0:
        try:
            old = pd.read_csv(p)
            if len(old):
                new = pd.concat([old, new], ignore_index=True)
        except (pd.errors.EmptyDataError, ValueError):
            pass
    if new is None or not len(new):
        return new if new is not None else pd.DataFrame()
    new = new.copy()
    new["t"] = new.t.astype("int64")
    return new.drop_duplicates("t", keep="last").sort_values("t").reset_index(drop=True)


def load_frames():
    out = {}
    for k in ["c1h", "c15", "c4h", "c1d", "mk", "fund", "oi", "tv"]:
        p = dpath("market", f"{k}.csv")
        if not os.path.exists(p):
            return None
        out[k] = pd.read_csv(p)
    for k in ["mk15", "oi15", "tv15"]:
        p = dpath("market", f"{k}.csv")
        out[k] = pd.read_csv(p) if os.path.exists(p) else None
    return out
