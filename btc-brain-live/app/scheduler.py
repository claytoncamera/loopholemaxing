"""Async background scheduler: one paper cycle on startup (in background) and every CYCLE_SECONDS (default 900 s)."""
import asyncio, logging, time, traceback
from .common import dpath, append_jsonl, read_json, iso_utc, now_ms
from .config import CYCLE_SECONDS
from . import feeds, engine
from .seed import append_changelog

log = logging.getLogger("btc-brain-live")

STATE = {"started_at": time.time(), "last_cycle_utc": None, "last_cycle_ok": None, "last_error": None,
         "cycles_ok": 0, "cycles_failed": 0, "running": False, "last_cycle_seconds": None}
_lock = asyncio.Lock()


def run_once():
    """Blocking: fetch public data -> resolve -> evaluate -> write ledger. Returns the engine result."""
    t0 = now_ms()
    prev = read_json(dpath("ledger", "summary.json"), {}) or {}
    frames, snap = feeds.fetch(save=True)
    out = engine.run_cycle(frames, snap)
    try:
        from . import shadow
        sh = shadow.run(shadow.runtime_cfg(), frames=frames)
    except Exception as e:  # noqa - shadow failures never fail the cycle
        sh = {"ok": False, "error": repr(e)[:300], "notify": False, "messages": []}
    try:
        from .common import write_json
        summ = dict(out["summary"])
        if isinstance(sh.get("summary"), dict):
            summ["shadow"] = sh["summary"]
            write_json(dpath("ledger", "summary.json"), summ)
        sig = dict(out["signal"])
        sig["shadow"] = shadow.concise_summary()
        write_json(dpath("ledger", "latest_signal.json"), sig)
        out["signal"] = sig
        out["summary"] = summ
    except Exception:  # noqa
        pass
    out["shadow"] = {k: sh.get(k) for k in ("ok", "summary", "new_daily_rows", "daily_source", "notes", "error", "f1_2r_resolved") if k in sh}
    _milestones(prev, out["summary"])
    rec = {"t": iso_utc(t0), "secs": round((now_ms() - t0) / 1000, 1), "ok": True, "data_ok": snap["ok"],
           "price": snap["prices"]["okx_perp_last"], "new_alerts": [a["alert_id"] for a in out["new_alerts"]],
           "new_resolutions": [r["alert_id"] for r in out["new_resolutions"]],
           "resolved_total": out["summary"]["totals"]["resolved"]}
    append_jsonl(dpath("ledger", "cycles.jsonl"), [rec])
    return out, rec


def _milestones(prev, cur):
    """Auto-append changelog entries for tier changes and resolved-trade milestones (so every change is tracked)."""
    for sid, row in cur["strategies"].items():
        p = (prev.get("strategies") or {}).get(sid, {})
        if p and p.get("tier") != row["tier"]:
            append_changelog({"id": f"auto-tier-{sid}-{row['tier']}-{row['resolved']}", "type": "promotion_gate",
                              "title": f"{sid} tier changed {p.get('tier')} -> {row['tier']}",
                              "details": {"resolved": row["resolved"], "ci95_bps": row["promotion_gate"]["ci95_bps"],
                                          "expectancy_bps": row["expectancy_bps"]}})
        for m in (1, 10, 25, 50, 100):
            if (p.get("resolved") or 0) < m <= row["resolved"]:
                append_changelog({"id": f"auto-milestone-{sid}-{m}", "type": "paper_ledger_milestone",
                                  "title": f"{sid} reached {m} resolved forward-OOS paper trade(s)",
                                  "details": {"win_rate_pct": row["win_rate_pct"], "expectancy_bps": row["expectancy_bps"],
                                              "ci95_bps": row["promotion_gate"]["ci95_bps"], "tier": row["tier"]}})


async def cycle():
    if _lock.locked():
        return None
    async with _lock:
        STATE["running"] = True
        t0 = time.time()
        try:
            _, rec = await asyncio.to_thread(run_once)
            STATE.update(last_cycle_ok=True, last_error=None, cycles_ok=STATE["cycles_ok"] + 1)
            return rec
        except Exception as e:  # noqa - keep the loop alive
            STATE.update(last_cycle_ok=False, last_error=repr(e)[:500], cycles_failed=STATE["cycles_failed"] + 1)
            log.error("cycle failed: %s\n%s", e, traceback.format_exc()[-2000:])
            append_jsonl(dpath("ledger", "cycles.jsonl"), [{"t": iso_utc(now_ms()), "ok": False, "error": repr(e)[:300]}])
            return None
        finally:
            STATE["running"] = False
            STATE["last_cycle_utc"] = iso_utc(now_ms())
            STATE["last_cycle_seconds"] = round(time.time() - t0, 1)


def seconds_to_next_slot(now=None, period=CYCLE_SECONDS, offset=45):
    """Align cycles to wall-clock slots (e.g. :00:45, :15:45, ...) so alerts go out ~1 min after each bar close."""
    now = time.time() if now is None else now
    nxt = (int(now - offset) // period + 1) * period + offset
    return max(5.0, nxt - now)


async def loop():
    while True:
        await cycle()
        await asyncio.sleep(seconds_to_next_slot())
