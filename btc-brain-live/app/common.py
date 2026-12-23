"""Shared helpers. No exchange keys, no order endpoints, GET-only public market data."""
import json, os, shutil, subprocess, time, urllib.request
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
H_MS = 3600_000
APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT_DIR = os.path.dirname(APP_DIR)
SEED_DIR = os.path.join(ROOT_DIR, "seed")
UA = "btc-brain-live/1.0 (+paper-only research; GET public market data)"


def data_dir():
    """DATA_DIR env (Railway volume /data), else /data if writable, else ./data next to the app."""
    d = os.environ.get("DATA_DIR")
    if not d:
        d = "/data" if os.path.isdir("/data") and os.access("/data", os.W_OK) else os.path.join(ROOT_DIR, "data")
    os.makedirs(d, exist_ok=True)
    return d


def dpath(*parts):
    p = os.path.join(data_dir(), *parts)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    return p


def iso_utc(ms):
    return datetime.fromtimestamp(ms / 1000, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_et(ms):
    return datetime.fromtimestamp(ms / 1000, ET).strftime("%Y-%m-%d %H:%M ET")


def now_ms():
    return int(time.time() * 1000)


def _get(url, timeout):
    if shutil.which("curl"):
        out = subprocess.run(["curl", "-s", "-m", str(timeout), "-A", UA, "-w", "\n%{http_code}", url],
                             capture_output=True, text=True, timeout=timeout + 5)
        body, _, code = out.stdout.rpartition("\n")
        return (int(code) if code.strip().isdigit() else 0), body
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:  # noqa: S310 (public https GET)
        return r.status, r.read().decode()


def http_json(url, tries=3, timeout=20):
    """GET a public URL (curl if present, else urllib). Returns (status, json). Raises after retries."""
    last = None
    for k in range(tries):
        try:
            status, body = _get(url, timeout)
            if status == 200:
                return status, json.loads(body)
            last = f"HTTP {status}: {body[:160]}"
        except Exception as e:  # noqa
            last = repr(e)
        time.sleep(1.5 * (k + 1))
    raise RuntimeError(f"GET failed {url}: {last}")


def read_jsonl(p):
    if not os.path.exists(p):
        return []
    rows = []
    with open(p) as f:
        for line in f:
            line = line.strip()
            if line:
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    continue
    return rows


def append_jsonl(p, rows):
    if not rows:
        return
    with open(p, "a") as f:
        for r in rows:
            f.write(json.dumps(r, separators=(",", ":"), default=_jsonable) + "\n")


def _jsonable(x):
    try:
        return float(x)
    except Exception:  # noqa
        return str(x)


def write_json(p, obj):
    tmp = p + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, indent=2, default=_jsonable)
    os.replace(tmp, p)


def read_json(p, default=None):
    if not os.path.exists(p):
        return default
    try:
        with open(p) as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return default
