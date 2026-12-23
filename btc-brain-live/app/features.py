"""Features. 1h definitions mirror /workspace/btc-research/feat.py (paper ledger); 4h/1D definitions mirror
/workspace/btc-research/v2/families.py ind() (EWM ATR/RSI alpha=1/14, EMA span, daily bull/bear from last COMPLETED day)."""
import numpy as np
import pandas as pd

H = 3600_000


def build_features(c1h, mk, fund, oi, tv):
    d = c1h[c1h.confirm == 1].copy()
    d = d.merge(mk[mk.confirm == 1][["t", "mh", "ml"]], on="t", how="left")
    d = d.merge(oi[["t", "oi"]], on="t", how="left")
    d = d.merge(tv[["t", "taker_sell", "taker_buy"]], on="t", how="left")
    f = fund.rename(columns={"rate": "fund"}).copy()
    f["t"] = f.ft - H  # settlement at ft is known at the close of the bar that opened at ft-1h
    d = d.merge(f[["t", "fund"]], on="t", how="left")
    d = d.sort_values("t").reset_index(drop=True)
    d["dt"] = pd.to_datetime(d.t, unit="ms", utc=True)
    c = d.close
    d["ret1"] = np.log(c / c.shift(1))
    d["atr"] = pd.concat([d.high - d.low, (d.high - c.shift()).abs(), (d.low - c.shift()).abs()], axis=1).max(axis=1).rolling(14).mean()
    d["atrp"] = d.atr / c
    d["ema50"] = c.ewm(span=50, adjust=False).mean()
    d["ema200"] = c.ewm(span=200, adjust=False).mean()
    d["rv24"] = d.ret1.rolling(24).std()
    d["rv24_pct"] = d.rv24.rolling(24 * 90, min_periods=24 * 30).rank(pct=True)
    d["vol_med"] = d.vol.rolling(168).median().shift(1)
    d["rvol"] = d.vol / d.vol_med
    tt = d.taker_buy + d.taker_sell
    delta = d.taker_buy - d.taker_sell
    d["tbr"] = d.taker_buy / tt.replace(0, np.nan)
    d["cvd6"] = delta.rolling(6, min_periods=6).sum() / tt.rolling(6, min_periods=6).sum()
    ma = c.rolling(20).mean(); sd = c.rolling(20).std()
    d["bbw"] = (4 * sd) / ma
    d["bbw_pct"] = d.bbw.rolling(24 * 30, min_periods=24 * 10).rank(pct=True)
    for n in (12, 24, 48):
        d[f"hh{n}"] = d.high.rolling(n).max().shift(1)
        d[f"ll{n}"] = d.low.rolling(n).min().shift(1)
    d["oi_chg24"] = d.oi / d.oi.shift(24) - 1
    d["fund3"] = d.fund.ffill()
    d["fund_pct"] = d.fund3.rolling(24 * 90, min_periods=24 * 30).rank(pct=True)
    d["hour_close"] = (d.dt.dt.hour + 1) % 24
    d["dow"] = d.dt.dt.dayofweek
    return d


def regime(row):
    if pd.isna(row.ema200) or pd.isna(row.ema50):
        trend = "unknown"
    else:
        trend = "bull" if row.ema50 > row.ema200 else "bear"
    v = row.rv24_pct
    vol = "vol_na" if pd.isna(v) else ("low_vol" if v < 1 / 3 else ("high_vol" if v > 2 / 3 else "mid_vol"))
    return f"{trend}_{vol}"


def session(row):
    h = int(row.hour_close)
    base = "weekend" if (row.dow >= 5 and not (row.dow == 6 and h == 0)) else "weekday"
    if 0 <= h < 7:
        s = "asia"
    elif 7 <= h < 12:
        s = "london"
    elif 12 <= h < 16:
        s = "london_ny_overlap"
    elif 16 <= h < 21:
        s = "ny"
    else:
        s = "late_us"
    return f"{base}_{s}"


def _ind(a, bar_ms):
    a = a.copy()
    c = a.close
    tr = pd.concat([a.high - a.low, (a.high - c.shift()).abs(), (a.low - c.shift()).abs()], axis=1).max(axis=1)
    a["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    a["ema50"] = c.ewm(span=50, adjust=False).mean()
    dlt = c.diff()
    up = dlt.clip(lower=0).ewm(alpha=1 / 14, adjust=False).mean()
    dn = (-dlt.clip(upper=0)).ewm(alpha=1 / 14, adjust=False).mean()
    a["rsi"] = 100 - 100 / (1 + up / dn)
    a["cts"] = a.t + bar_ms  # bar close time (ms)
    return a


def daily_regime(c1d):
    D = _ind(c1d[c1d.confirm == 1].sort_values("t").reset_index(drop=True), 24 * H)
    D["bull"] = (D.close > D.ema50) & (D.ema50.diff(5) > 0)
    D["bear"] = (D.close < D.ema50) & (D.ema50.diff(5) < 0)
    return D


def build_4h(c4h, c1d):
    """Closed 4h bars with ATR/RSI and the daily regime of the last COMPLETED UTC day (merge_asof backward on close times)."""
    a = _ind(c4h[c4h.confirm == 1].sort_values("t").reset_index(drop=True), 4 * H)
    D = daily_regime(c1d)
    reg = D[["cts", "bull", "bear", "close", "ema50"]].rename(columns={"cts": "dcts", "close": "d_close", "ema50": "d_ema50"})
    a = pd.merge_asof(a.sort_values("cts"), reg.sort_values("dcts"), left_on="cts", right_on="dcts", direction="backward")
    a["bull"] = a.bull.fillna(False).astype(bool)
    a["bear"] = a.bear.fillna(False).astype(bool)
    return a.reset_index(drop=True)
