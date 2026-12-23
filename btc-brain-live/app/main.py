"""btc-brain-live FastAPI app. GET-only, read-only API over the paper ledger. PAPER ONLY - no order endpoints exist."""
import asyncio, os, time
from contextlib import asynccontextmanager
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from . import __version__
from .common import data_dir, dpath, read_json, read_jsonl
from .config import STRATEGIES, PROMOTION_GATE, public_config
from .engine import summarize, forward_oos
from .seed import sync_seeds
from . import scheduler, shadow
from .config import SHADOW

ALLOW_ORIGIN_REGEX = (r"^(https://(www\.)?loopholemaxing\.com|https://claytoncamera\.github\.io"
                      r"|http://localhost(:\d+)?|http://127\.0\.0\.1(:\d+)?)$")
_TASKS = []


@asynccontextmanager
async def lifespan(app):
    app.state.seed_report = sync_seeds()
    if os.environ.get("DISABLE_SCHEDULER") != "1":
        _TASKS.append(asyncio.create_task(scheduler.loop()))  # first cycle runs in background; health is up immediately
    yield
    for t in _TASKS:
        t.cancel()


app = FastAPI(title="btc-brain-live", version=__version__, lifespan=lifespan,
              description="24/7 BTC Brain paper-hypothesis engine. Alert-only / paper-test. No order execution, no exchange keys.")
app.add_middleware(CORSMiddleware, allow_origin_regex=ALLOW_ORIGIN_REGEX, allow_methods=["GET", "HEAD", "OPTIONS"],
                   allow_headers=["*"], allow_credentials=False, max_age=86400)


def _ledger():
    return read_jsonl(dpath("ledger", "alerts.jsonl")), read_jsonl(dpath("ledger", "resolutions.jsonl"))


@app.get("/")
def root():
    return {"service": "btc-brain-live", "version": __version__, "paper_only": True,
            "endpoints": ["/api/health", "/api/signal", "/api/paper-ledger", "/api/changelog", "/api/research-runs",
                          "/api/forward-oos", "/api/config", "/api/cycles", "/api/shadow"]}


@app.get("/api/health")
def health():
    s = scheduler.STATE
    return {"status": "ok" if s["last_cycle_ok"] is not False else "degraded", "version": __version__,
            "uptime_s": round(time.time() - s["started_at"], 1), "last_cycle_utc": s["last_cycle_utc"],
            "last_cycle_ok": s["last_cycle_ok"], "last_cycle_seconds": s["last_cycle_seconds"], "cycle_running": s["running"],
            "cycles_ok": s["cycles_ok"], "cycles_failed": s["cycles_failed"], "last_error": s["last_error"],
            "data_dir": data_dir(), "active_strategies": [x["id"] for x in STRATEGIES if x["enabled"]], "paper_only": True,
            "live_orders_enabled": False}


@app.get("/api/signal")
def signal():
    sig = read_json(dpath("ledger", "latest_signal.json"))
    if not sig:
        return {"status": "warming_up", "paper_only": True, "live_orders_enabled": False,
                "message": "first market cycle still running",
                "strategies": {x["id"]: {"tier": "paper-hypothesis", "timeframe": x["timeframe"], "status": "warming_up",
                                         "description": x["description"]} for x in STRATEGIES},
                "shadow": shadow.concise_summary()}
    return {"status": "ok", "live_orders_enabled": False, **sig, "shadow": sig.get("shadow") or shadow.concise_summary()}


@app.get("/api/paper-ledger")
def paper_ledger(limit: int = Query(50, ge=1, le=500)):
    alerts, res = _ledger()
    done = {r["alert_id"] for r in res}
    summ = summarize(alerts, res)
    return {"paper_only": True, "promotion_gate": PROMOTION_GATE,
            "open_alerts": [a for a in alerts if a["alert_id"] not in done],
            "recent_resolved": sorted(res, key=lambda r: r.get("exit_bar_close_ms", 0), reverse=True)[:limit],
            "recent_alerts": alerts[-limit:][::-1],
            "summary": {"n": summ["pooled"]["n"], "win_rate_pct": summ["pooled"]["win_rate_pct"],
                        "expectancy_bps": summ["pooled"]["expectancy_bps"], "max_dd_pct": summ["pooled"]["max_dd_unlevered_pct"],
                        "promotion_gate_progress": summ["pooled"]["promotion_gate"], "totals": summ["totals"]},
            "strategies": summ["strategies"], "ledger_started_utc": (read_json(dpath("ledger", "state.json"), {}) or {}).get("ledger_started_utc"),
            "shadow": shadow.concise_summary(), "live_orders_enabled": False}


@app.get("/api/changelog")
def changelog():
    cl = read_json(dpath("changelog.json")) or {"entries": []}
    cl["entries"] = sorted(cl["entries"], key=lambda e: (e.get("date") or "", e["id"]))
    return cl


@app.get("/api/research-runs")
def research_runs():
    return read_json(dpath("research_runs.json")) or {"runs": []}


@app.get("/api/forward-oos")
def forward():
    _, res = _ledger()
    return forward_oos(res, (read_json(dpath("ledger", "state.json"), {}) or {}).get("ledger_started_utc"))


@app.get("/api/config")
def config():
    return public_config()


@app.get("/api/cycles")
def cycles(limit: int = Query(96, ge=1, le=2000)):
    rows = read_jsonl(dpath("ledger", "cycles.jsonl"))
    return {"n_total": len(rows), "cycles": rows[-limit:][::-1]}


@app.get("/api/shadow")
def shadow_state():
    """Read-only paper shadow trackers. Never places orders."""
    st = shadow.load_state()
    daily = read_jsonl(dpath("shadow_daily.jsonl"))
    return {"paper_only": True, "live_orders_enabled": False, "status": "paper-hypothesis/shadow-only",
            "updated_at_utc": st.get("updated_at_utc"), "summary": shadow.summary(st),
            "config": SHADOW, "n_daily_rows": len(daily), "recent_daily": daily[-14:][::-1],
            "macro": st.get("macro"), "pending_f1_2r": len(st.get("pending_f1_2r") or [])}
