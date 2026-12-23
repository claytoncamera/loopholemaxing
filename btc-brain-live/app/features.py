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


# ------------------------------------------------------------------ S1: 15m 24h liquidation-sweep features
# Definitions mirror /workspace/btc-research/hires/common.py build() + strategies.py
# (config S1_sweep_N24h_V2.0_oid0.003_none, exit fix3R). All features are causal (data <= bar close).
M15 = H // 4


def build_s1_features(c15, m15, oi15, tv15):
    d = c15[c15.confirm == 1][["t", "open", "high", "low", "close", "vol"]].copy()
    if m15 is not None and len(m15):
        mm = m15[m15.confirm == 1][["t", "mh", "ml"]]
        d = d.merge(mm, on="t", how="left")
    else:
        d["mh"] = np.nan
        d["ml"] = np.nan
    d["mh"] = d.mh.fillna(d.high)
    d["ml"] = d.ml.fillna(d.low)
    if oi15 is not None and len(oi15):
        oi_col = "oi_contracts" if "oi_contracts" in oi15.columns else "oi"
        d = d.merge(oi15[["t", oi_col]].rename(columns={oi_col: "oi"}), on="t", how="left")
    else:
        d["oi"] = np.nan
    if tv15 is not None and len(tv15):
        d = d.merge(tv15[["t", "taker_sell", "taker_buy"]], on="t", how="left")
    else:
        d["taker_sell"] = np.nan
        d["taker_buy"] = np.nan
    d = d.sort_values("t").drop_duplicates("t").reset_index(drop=True)
    d["dt"] = pd.to_datetime(d.t, unit="ms", utc=True)
    # OI cleaning as hires build(): drop non-positive and >20% one-bar jumps, then ffill
    oi = d.oi.where(d.oi > 0)
    ch = oi / oi.ffill().shift(1) - 1
    oi = oi.where(~(ch.abs() >= 0.2))
    d["oi"] = oi.ffill()
    pc = d.close.shift(1)
    tr = np.maximum(d.high - d.low, np.maximum((d.high - pc).abs(), (d.low - pc).abs()))
    d["atr"] = tr.ewm(alpha=1 / 14, adjust=False).mean()
    hl = (d.high - d.low).replace(0, np.nan)
    d["clv"] = (d.close - d.low) / hl
    tot = d.taker_buy + d.taker_sell
    d["imb_share"] = (d.taker_buy - d.taker_sell) / tot.replace(0, np.nan)
    d["oi1b"] = d.oi / d.oi.shift(1) - 1
    d["tod"] = (d.t % 86400000) // 60000
    d["date"] = d.dt.dt.floor("D")
    pv = d.pivot_table(index="date", columns="tod", values="vol", aggfunc="first")
    full = pd.date_range(pv.index.min(), pv.index.max(), freq="D", tz="UTC") if len(pv) else pv.index
    pv = pv.reindex(full)
    med = pv.rolling(14, min_periods=5).median().shift(1).stack().rename("vtod").reset_index()
    med.columns = ["date", "tod", "vtod"]
    d = d.merge(med, on=["date", "tod"], how="left")
    d["rvol_tod"] = d.vol / d.vtod
    nlb = 96  # 24h of 15m bars
    d["plo"] = d.low.rolling(nlb).min().shift(1)
    d["phi"] = d.high.rolling(nlb).max().shift(1)
    d["hour_close"] = ((d.dt.dt.hour * 60 + d.dt.dt.minute + 15) // 60) % 24
    return d


def s1_signal(d, i, p):
    """Returns (side, stop_price). side 0 = no signal. Conditions as strategies.py S1 (trend 'none')."""
    r = d.iloc[i]
    need = [r.plo, r.phi, r.clv, r.rvol_tod, r.oi1b, r.imb_share, r.atr]
    if any(pd.isna(x) for x in need):
        return 0, None
    vol_mult = p.get("vol_mult", 2.0)
    oi_drop = p.get("oi_drop", 0.003)
    long_ok = ((r.low < r.plo) and (r.close > r.plo) and (r.clv >= 0.6) and (r.rvol_tod >= vol_mult)
               and (r.oi1b <= -oi_drop) and (r.imb_share > 0))
    short_ok = ((r.high > r.phi) and (r.close < r.phi) and (r.clv <= 0.4) and (r.rvol_tod >= vol_mult)
                and (r.oi1b <= -oi_drop) and (r.imb_share < 0))
    if long_ok:
        return 1, float(r.low - 0.1 * r.atr)
    if short_ok:
        return -1, float(r.high + 0.1 * r.atr)
    return 0, None
