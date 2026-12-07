#!/usr/bin/env python3
"""Shared signal-ledger helpers for the bigTreeSignal quant upgrade (P0/P1).

Ledger file: ~/workspace/bot-ops/data/signals_ledger.jsonl
(one JSON object per line; dedup key = date+symbol+agent).

A ledger record (the enforced JSON schema, P1-5):
{
  "date": "2026-10-02",          # signal date (ISO)
  "symbol": "NVDA",
  "agent": "tradingagents",     # tradingagents|finrobot|hedgefund|funds_daily|compass
  "direction": "long",          # long|short|neutral
  "horizon_days": 5,            # default 5 TRADING days (P0 decision 3)
  "expected_move_pct": 54.5,    # nullable
  "expected_move_src": "reported",  # reported|derived|null; null iff expected_move_pct null
  "confidence": null,           # 0..1, nullable (agents do not emit it yet)
  "entry_price": 237.25,        # signal-day close, nullable if unfetchable
  "source": "data/ai_agents_2026-10-02.json",
  "key_reasons": [],            # <=3 strings, may be empty
  "created_at": "2026-10-02T...",
  # scoring fields, filled by score_signals.py:
  "scored": false, "exit_price": null, "exit_date": null,
  "move_pct": null, "hit": null, "abs_err": null
}
"""
import json
import os
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

NY = ZoneInfo("America/New_York")

HOME = os.path.expanduser("~")
DATA_DIR = os.path.join(HOME, "workspace/bot-ops/data")
LEDGER_PATH = os.environ.get("SIGNAL_LEDGER_PATH",
                             os.path.join(DATA_DIR, "signals_ledger.jsonl"))

KNOWN_AGENTS = {"tradingagents", "finrobot", "hedgefund", "funds_daily", "compass"}

TA_DIRECTION = {"BUY": "long", "OVERWEIGHT": "long",
                "SELL": "short", "UNDERWEIGHT": "short",
                "HOLD": "neutral", "NEUTRAL": "neutral"}
FR_DIRECTION = {"BUY": "long", "SELL": "short", "HOLD": "neutral"}

UA = "Mozilla/5.0 (X11; Linux x86_64)"

# ---- price source: Yahoo Finance chart API (no key needed) -----------------
_price_cache = {}


def get_close(symbol, day_iso):
    """Close on the nearest trading day <= day_iso. None if unfetchable."""
    key = (symbol.upper(), day_iso)
    if key in _price_cache:
        return _price_cache[key]
    try:
        day = date.fromisoformat(day_iso)
    except ValueError:
        return None
    p1 = int(datetime(day.year, day.month, day.day,
                      tzinfo=timezone.utc).timestamp()) - 15 * 86400
    p2 = int(datetime(day.year, day.month, day.day,
                      tzinfo=timezone.utc).timestamp()) + 86400
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/"
           f"{symbol.upper()}?interval=1d&period1={p1}&period2={p2}")
    try:
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        d = json.load(urllib.request.urlopen(req, timeout=25))
        r = d["chart"]["result"][0]
        ts = r["timestamp"]
        closes = r["indicators"]["quote"][0]["close"]
        best = None
        for t, c in zip(ts, closes):
            dstr = datetime.fromtimestamp(t, timezone.utc).date().isoformat()
            if dstr <= day_iso and c:
                best = float(c)
        _price_cache[key] = best
        return best
    except Exception:
        _price_cache[key] = None
        return None


# ---- trading-day calendar (P0 decision 3) ------------------------------------
# A "trading day" is a day with real close data (SPY as market proxy).
# No local holiday calendar: for dates within available Yahoo data we use
# actual closes; for future dates (no data yet) we assume Mon-Fri.
_trading_day_cache = {}


def _trading_day_set(start_iso, end_iso):
    """Set of ISO dates with a real close in [start_iso, end_iso]."""
    key = (start_iso, end_iso)
    if key in _trading_day_cache:
        return _trading_day_cache[key]
    days = set()
    try:
        s = date.fromisoformat(start_iso)
        e = date.fromisoformat(end_iso)
        p1 = int(datetime(s.year, s.month, s.day,
                          tzinfo=timezone.utc).timestamp()) - 86400
        p2 = int(datetime(e.year, e.month, e.day,
                          tzinfo=timezone.utc).timestamp()) + 86400
        url = (f"https://query1.finance.yahoo.com/v8/finance/chart/SPY"
               f"?interval=1d&period1={p1}&period2={p2}")
        req = urllib.request.Request(url, headers={"User-Agent": UA})
        d = json.load(urllib.request.urlopen(req, timeout=25))
        r = d["chart"]["result"][0]
        for t, c in zip(r["timestamp"],
                        r["indicators"]["quote"][0]["close"]):
            if c:
                days.add(datetime.fromtimestamp(t, NY).date().isoformat())
    except Exception:
        pass
    _trading_day_cache[key] = days
    return days


def add_trading_days(day_iso, n):
    """ISO date of the n-th trading day AFTER day_iso (exclusive).

    Past/present dates use real Yahoo close data (SPY proxy); future dates
    fall back to Mon-Fri assumption (holidays unknown without a calendar).
    """
    start = date.fromisoformat(day_iso)
    end = start + timedelta(days=n * 2 + 10)
    known = _trading_day_set((start - timedelta(days=2)).isoformat(),
                             end.isoformat())
    last_known = max(known) if known else None
    d, counted, out = start, 0, None
    while counted < n:
        d += timedelta(days=1)
        ds = d.isoformat()
        if last_known is not None and ds <= last_known:
            is_td = ds in known
        else:
            is_td = d.weekday() < 5
        if is_td:
            counted += 1
            out = ds
    return out


def exit_date_for(day_iso, horizon_days=5):
    """Signal expiry date = horizon_days trading days after the signal day."""
    return add_trading_days(day_iso, horizon_days)


def is_matured(day_iso, horizon_days, today_iso):
    """A signal is matured when its trading-day exit date <= today."""
    return exit_date_for(day_iso, horizon_days) <= today_iso


# ---- direction mapping (conservative; see governance doc) ------------------
def ta_to_direction(rating):
    return TA_DIRECTION.get((rating or "").upper())


def fr_to_direction(rec):
    return FR_DIRECTION.get((rec or "").upper())


def hf_to_direction(weight):
    if weight is None:
        return None
    if abs(weight) < 1e-9:
        return "neutral"
    return "long" if weight > 0 else "short"


def parse_pct(s):
    """'54.5%' -> 54.5 ; None -> None."""
    if s is None:
        return None
    m = str(s).strip().rstrip("%")
    try:
        return float(m)
    except ValueError:
        return None


def normalize_ta(day, symbol, rating, source, entry_price=None):
    direction = ta_to_direction(rating)
    if not direction:
        return None
    return _record(day, symbol, "tradingagents", direction, None, None,
                   source, entry_price)


def normalize_fr(day, symbol, fr, source, entry_price=None):
    direction = fr_to_direction(fr.get("recommendation"))
    if not direction:
        return None
    exp = parse_pct(fr.get("upside"))
    src = "reported" if exp is not None else None
    if exp is None and fr.get("target") and entry_price:
        try:
            exp = (fr["target"] - entry_price) / entry_price * 100.0
            src = "derived"
        except (TypeError, ZeroDivisionError):
            exp = None
            src = None
    return _record(day, symbol, "finrobot", direction, exp, None,
                   source, entry_price, src)


def normalize_hf(day, symbol, hf, source, entry_price=None):
    direction = hf_to_direction(hf.get("weight"))
    if not direction:
        return None
    return _record(day, symbol, "hedgefund", direction, None, None,
                   source, entry_price, None)


def _record(day, symbol, agent, direction, expected_move_pct, confidence,
            source, entry_price, expected_move_src=None):
    rec = {
        "date": day,
        "symbol": symbol.upper(),
        "agent": agent,
        "direction": direction,
        "horizon_days": 5,
        "expected_move_pct": expected_move_pct,
        "expected_move_src": expected_move_src,
        "confidence": confidence,
        "entry_price": entry_price,
        "source": source,
        "key_reasons": [],
        "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "scored": False,
        "exit_price": None,
        "exit_date": None,
        "move_pct": None,
        "hit": None,
        "abs_err": None,
    }
    validate_signal(rec)  # P1-5: schema enforced at our boundary
    return rec


# ---- P1-5: JSON schema enforcement -----------------------------------------
REQUIRED_FIELDS = {
    "date": str, "symbol": str, "agent": str, "direction": str,
    "horizon_days": int, "entry_price": (float, int, type(None)),
    "expected_move_pct": (float, int, type(None)),
    "expected_move_src": (str, type(None)),
    "confidence": (float, int, type(None)),
    "source": str, "key_reasons": list,
}


def validate_signal(rec):
    """Raise ValueError listing schema violations. Called on every record."""
    problems = []
    for f, types in REQUIRED_FIELDS.items():
        if f not in rec:
            problems.append(f"missing field: {f}")
        elif not isinstance(rec[f], types):
            problems.append(f"bad type for {f}: {type(rec[f]).__name__}")
    if rec.get("direction") not in ("long", "short", "neutral"):
        problems.append(f"bad direction: {rec.get('direction')}")
    if rec.get("agent") not in KNOWN_AGENTS:
        problems.append(f"unknown agent: {rec.get('agent')}")
    src = rec.get("expected_move_src")
    if src not in ("reported", "derived", None):
        problems.append(f"bad expected_move_src: {src}")
    if (rec.get("expected_move_pct") is None) != (src is None):
        problems.append("expected_move_pct/src mismatch: src must be null "
                        "iff expected_move_pct is null")
    c = rec.get("confidence")
    if c is not None and not (0 <= c <= 1):
        problems.append(f"confidence out of range: {c}")
    if len(rec.get("key_reasons") or []) > 3:
        problems.append("key_reasons > 3")
    try:
        date.fromisoformat(rec.get("date", ""))
    except ValueError:
        problems.append(f"bad date: {rec.get('date')}")
    if problems:
        raise ValueError("signal schema violations: " + "; ".join(problems))
    return True


# ---- ledger IO ---------------------------------------------------------------
def load_ledger(path=LEDGER_PATH):
    recs = []
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line:
                    recs.append(json.loads(line))
    return recs


def append_signals(records, path=LEDGER_PATH):
    """Append records, skipping duplicates on (date, symbol, agent). Returns
    (n_added, n_skipped). Schema-invalid records raise and are NOT written."""
    existing = {(r["date"], r["symbol"], r["agent"]) for r in load_ledger(path)}
    added, skipped = 0, 0
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        for rec in records:
            validate_signal(rec)
            key = (rec["date"], rec["symbol"], rec["agent"])
            if key in existing:
                skipped += 1
                continue
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            existing.add(key)
            added += 1
    return added, skipped


def write_ledger_all(records, path=LEDGER_PATH):
    """Atomic full rewrite (used by the scorer after filling score fields)."""
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        for rec in records:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    os.replace(tmp, path)


def recent_hit_rate(agent, n=20, min_n=10):
    """Hit rate over the agent's last n scored long/short signals.

    Returns (hit_rate, n_used); (None, n_used) when n_used < min_n
    ("样本不足"). Used by the Discord digest footnote.
    """
    recs = [r for r in load_ledger()
            if r["agent"] == agent and r.get("scored")
            and r["direction"] != "neutral" and r.get("hit") is not None]
    recs.sort(key=lambda r: r["date"])
    tail = recs[-n:]
    if len(tail) < min_n:
        return None, len(tail)
    return sum(1 for r in tail if r["hit"]) / len(tail), len(tail)
