#!/usr/bin/env python3
"""Score matured signals in the ledger and build the agent scoreboard.

Usage:
  python3 score_signals.py               # score matured signals, write scoreboard
  python3 score_signals.py --calibration # confidence buckets -> calibration.json
  python3 score_signals.py --backfill    # one-off: import data/ai_agents_*.json

A signal is "matured" when its exit date (horizon_days TRADING days after
the signal day, see signal_ledger.exit_date_for) <= today.
Exit price = close on the exit date (nearest trading day <= it).
  direction hit: long  -> move_pct > 0 ; short -> move_pct < 0
  neutral signals are excluded from hit-rate (counted separately).
"""
import argparse
import glob
import json
import os
import sys
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from signal_ledger import (  # noqa: E402
    DATA_DIR, LEDGER_PATH, KNOWN_AGENTS, get_close, load_ledger,
    write_ledger_all, append_signals, normalize_ta, normalize_fr,
    normalize_hf, exit_date_for, is_matured,
)

SCOREBOARD_PATH = os.path.join(DATA_DIR, "agent_scoreboard.json")
CALIBRATION_PATH = os.path.join(DATA_DIR, "calibration.json")
MIN_SCORED_FOR_RATE = 10      # below this -> "样本不足"
WATCHLIST_WINDOW_DAYS = 28
WATCHLIST_MIN_N = 20
WATCHLIST_MAX_HIT = 0.50


def matured(rec, today):
    return is_matured(rec["date"], rec.get("horizon_days", 5),
                      today.isoformat())


def score_record(rec, today):
    """Fill score fields in place. Returns True if newly scored.

    Only matured signals are scored: exit date (horizon_days TRADING days
    after the signal day) <= today. Scoring an unmatured signal would use
    a truncated window and bias the hit-rate, so it is refused outright.
    """
    if rec.get("scored"):
        return False
    if not matured(rec, today):
        return False
    if rec.get("entry_price") is None:
        return False
    end = exit_date_for(rec["date"], rec.get("horizon_days", 5))
    exit_price = get_close(rec["symbol"], end)
    if exit_price is None:
        return False
    move = (exit_price - rec["entry_price"]) / rec["entry_price"] * 100.0
    direction = rec["direction"]
    hit = None
    if direction == "long":
        hit = move > 0
    elif direction == "short":
        hit = move < 0
    # neutral -> hit stays None (excluded from hit-rate)
    abs_err = None
    if rec.get("expected_move_pct") is not None:
        abs_err = abs(move - rec["expected_move_pct"])
    rec.update({
        "scored": True,
        "exit_price": round(exit_price, 2),
        "exit_date": end,
        "move_pct": round(move, 2),
        "hit": hit,
        "abs_err": round(abs_err, 2) if abs_err is not None else None,
    })
    return True


def build_scoreboard(records, today):
    agents = {}
    for rec in records:
        a = agents.setdefault(rec["agent"], {
            "n_signals": 0, "n_scored": 0, "n_hit": 0, "n_neutral": 0,
            "abs_errs": [], "by_symbol": {},
            "by_src": {},  # expected_move_src -> n_scored/n_hit/abs_errs
            "recent": [],  # (date, hit) for watchlist window
        })
        a["n_signals"] += 1
        sym = a["by_symbol"].setdefault(rec["symbol"], {
            "n_signals": 0, "n_scored": 0, "n_hit": 0})
        sym["n_signals"] += 1
        if rec.get("scored"):
            a["n_scored"] += 1
            sym["n_scored"] += 1
            if rec["direction"] == "neutral":
                a["n_neutral"] += 1
            elif rec.get("hit") is not None:
                if rec["hit"]:
                    a["n_hit"] += 1
                    sym["n_hit"] += 1
                if rec.get("abs_err") is not None:
                    a["abs_errs"].append(rec["abs_err"])
                    src = rec.get("expected_move_src") or "unknown"
                    s = a["by_src"].setdefault(
                        src, {"n_scored": 0, "n_hit": 0, "abs_errs": []})
                    s["n_scored"] += 1
                    if rec["hit"]:
                        s["n_hit"] += 1
                    s["abs_errs"].append(rec["abs_err"])
            d = date.fromisoformat(rec["date"])
            if (today - d).days <= WATCHLIST_WINDOW_DAYS \
                    and rec["direction"] != "neutral" \
                    and rec.get("hit") is not None:
                a["recent"].append(rec["hit"])

    out_agents = {}
    watchlist = []
    for agent, a in sorted(agents.items()):
        denom = a["n_scored"] - a["n_neutral"]
        hit_rate = round(a["n_hit"] / denom, 4) if denom > 0 else None
        errs = a["abs_errs"]
        status = "active"
        if agent not in KNOWN_AGENTS:
            status = "paper"
        elif a["n_scored"] < MIN_SCORED_FOR_RATE:
            status = "insufficient"
        rn, rh = len(a["recent"]), sum(1 for h in a["recent"] if h)
        recent_rate = round(rh / rn, 4) if rn else None
        if (status == "active" and rn >= WATCHLIST_MIN_N
                and recent_rate is not None
                and recent_rate < WATCHLIST_MAX_HIT):
            watchlist.append({
                "agent": agent,
                "window_days": WATCHLIST_WINDOW_DAYS,
                "window_n": rn,
                "window_hit_rate": recent_rate,
                "reason": (f"近{WATCHLIST_WINDOW_DAYS}天命中率"
                           f"{recent_rate:.1%} < 50%（n={rn}），进入观察名单"),
            })
        by_symbol = {}
        for s, b in sorted(a["by_symbol"].items()):
            sden = b["n_scored"]
            by_symbol[s] = {
                "n_signals": b["n_signals"], "n_scored": b["n_scored"],
                "hit_rate": round(b["n_hit"] / sden, 4) if sden > 0 else None,
            }
        by_src = {}
        for src, b in sorted(a["by_src"].items()):
            errs = b["abs_errs"]
            by_src[src] = {
                "n_scored": b["n_scored"],
                "hit_rate": round(b["n_hit"] / b["n_scored"], 4)
                if b["n_scored"] else None,
                "avg_abs_err_pct": round(sum(errs) / len(errs), 2)
                if errs else None,
            }
        out_agents[agent] = {
            "n_signals": a["n_signals"],
            "n_scored": a["n_scored"],
            "n_neutral": a["n_neutral"],
            "hit_rate": hit_rate,
            "avg_abs_err_pct": round(sum(errs) / len(errs), 2) if errs else None,
            "by_expected_move_src": by_src,
            "status": status,
            f"recent_{WATCHLIST_WINDOW_DAYS}d_hit_rate": recent_rate,
            f"recent_{WATCHLIST_WINDOW_DAYS}d_n": rn,
            "by_symbol": by_symbol,
        }
    return {
        "as_of": today.isoformat(),
        "agents": out_agents,
        "watchlist": watchlist,
        "notes": ("hit_rate 只统计 long/short 信号；neutral 信号不计入分母，"
                  "单独列 n_neutral。by_expected_move_src 按 expected_move_pct "
                  "来源拆分（reported=报告原生如 Implied Upside，"
                  "derived=用 target 推算）。"),
    }


def run_score():
    today = date.today()
    records = load_ledger()
    n_new = sum(1 for r in records if score_record(r, today))
    if n_new:
        write_ledger_all(records)
    board = build_scoreboard(records, today)
    with open(SCOREBOARD_PATH, "w", encoding="utf-8") as f:
        json.dump(board, f, ensure_ascii=False, indent=1)
    print(f"ledger: {len(records)} signals, newly scored: {n_new}")
    print(f"scoreboard -> {SCOREBOARD_PATH}")
    for agent, a in board["agents"].items():
        hr = f"{a['hit_rate']:.1%}" if a["hit_rate"] is not None else "n/a"
        print(f"  {agent}: scored={a['n_scored']} hit_rate={hr} "
              f"status={a['status']}")
    if board["watchlist"]:
        print("WATCHLIST:")
        for w in board["watchlist"]:
            print(f"  {w['agent']}: {w['reason']}")


def run_calibration():
    records = [r for r in load_ledger()
               if r.get("scored") and r.get("confidence") is not None
               and r.get("hit") is not None]
    buckets = {}
    for r in records:
        c = r["confidence"]
        lo = int(c * 10) / 10
        key = f"{lo:.1f}-{lo + 0.1:.1f}"
        b = buckets.setdefault(key, {"n": 0, "hits": 0})
        b["n"] += 1
        b["hits"] += 1 if r["hit"] else 0
    out = {"as_of": date.today().isoformat(), "buckets": {}}
    for k in sorted(buckets):
        b = buckets[k]
        out["buckets"][k] = {
            "n": b["n"],
            "actual_hit_rate": round(b["hits"] / b["n"], 4),
        }
    with open(CALIBRATION_PATH, "w", encoding="utf-8") as f:
        json.dump(out, f, ensure_ascii=False, indent=1)
    print(f"calibration: {len(records)} scored signals with confidence")
    print(f"-> {CALIBRATION_PATH}")
    print(json.dumps(out["buckets"], ensure_ascii=False, indent=1))


def run_backfill():
    """One-off: import historical data/ai_agents_*.json snapshots."""
    recs = []
    for path in sorted(glob.glob(os.path.join(DATA_DIR, "ai_agents_*.json"))):
        snap = json.load(open(path, encoding="utf-8"))
        day = snap.get("date")
        results = snap.get("results", {})
        for symbol, r in results.items():
            entry = get_close(symbol, day)
            src = path + ("#price_unavailable" if entry is None else "")
            ta = normalize_ta(day, symbol, r.get("ta"), src, entry)
            if ta:
                recs.append(ta)
            fr = r.get("fr")
            if fr:
                fr_rec = normalize_fr(day, symbol, fr, src, entry)
                if fr_rec:
                    recs.append(fr_rec)
            hf = r.get("hf")
            if hf:
                hf_rec = normalize_hf(day, symbol, hf, src, entry)
                if hf_rec:
                    recs.append(hf_rec)
    added, skipped = append_signals(recs)
    print(f"backfill: {len(recs)} candidate records, "
          f"added={added} skipped(dup)={skipped}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--calibration", action="store_true")
    ap.add_argument("--backfill", action="store_true")
    args = ap.parse_args()
    if args.backfill:
        run_backfill()
    elif args.calibration:
        run_calibration()
    else:
        run_score()


if __name__ == "__main__":
    main()
