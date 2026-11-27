#!/usr/bin/env python3
"""Resume the 2026-09-29 dry run.

TA already completed 16/16 (reports on disk). This script:
  - reuses TA ratings by parsing existing complete_report.md files,
  - runs FinRobot for the 12 stocks (with per-ticker stdout cache),
  - runs AI Hedge Fund for the 12 stocks (skips tickers with a valid record),
  - reuses today's macro-agent outputs (18:1x compass run),
  - builds the Chinese digest and overwrites the partial snapshot.

Usage: python3 ai_agents_resume.py   (runs ~100 min; safe to re-run)
"""
import json
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed

sys.path.insert(0, os.path.expanduser("~/workspace/bot-ops"))
import ai_agents_daily as A

DAY = "2026-09-29"
OUT_DIR = os.path.join(A.RUNS_BASE, DAY)


def ta_rating(ticker):
    rep_base = os.path.join(OUT_DIR, "reports")
    cands = []
    if os.path.isdir(rep_base):
        for d in os.listdir(rep_base):
            if d.startswith(f"{ticker}_{DAY.replace('-', '')}"):
                p = os.path.join(rep_base, d, "complete_report.md")
                if os.path.isfile(p):
                    cands.append((os.path.getmtime(p), p))
    if not cands:
        return None
    return A.parse_ta_report(sorted(cands)[-1][1])


def fr_one_cached(ticker):
    cache = os.path.join(OUT_DIR, f"fr_{ticker}.txt")
    if os.path.isfile(cache) and os.path.getsize(cache) > 100:
        parsed = A.parse_fr_output(open(cache, encoding="utf-8").read())
        if parsed:
            print(f"FR {ticker}: cached", flush=True)
            return parsed
    try:
        text = A.run_fr(ticker)
    except Exception as e:
        print(f"FR {ticker}: exception {e}", flush=True)
        return None
    if text:
        open(cache, "w", encoding="utf-8").write(text)
    parsed = A.parse_fr_output(text) if text else None
    print(f"FR {ticker}: {'ok ' + str(parsed.get('recommendation')) if parsed else 'FAIL'}",
          flush=True)
    return parsed


def hf_one_cached(ticker):
    out_path = os.path.join(OUT_DIR, f"{ticker}_hf.json")
    if os.path.isfile(out_path) and os.path.getsize(out_path) > 100:
        parsed = A.parse_hf_record(out_path)
        if parsed is not None:
            print(f"HF {ticker}: cached", flush=True)
            return parsed
    try:
        rec = A.run_hf(ticker, OUT_DIR, DAY)
    except Exception as e:
        print(f"HF {ticker}: exception {e}", flush=True)
        return None
    parsed = A.parse_hf_record(rec) if rec else None
    print(f"HF {ticker}: {'ok' if parsed is not None else 'FAIL'}", flush=True)
    return parsed


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    os.makedirs(A.DATA_DIR, exist_ok=True)

    results = {}
    for t in A.TA_TICKERS:
        results.setdefault(t, {})["ta"] = ta_rating(t)
    n_ta = sum(1 for t in results if results[t].get("ta"))
    print(f"TA reused: {n_ta}/{len(A.TA_TICKERS)}", flush=True)

    # FR and HF are independent: run both pools concurrently.
    def fr_job(t):
        return ("fr", t, fr_one_cached(t))

    def hf_job(t):
        return ("hf", t, hf_one_cached(t))

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs = ([ex.submit(fr_job, t) for t in A.FR_TICKERS]
                + [ex.submit(hf_job, t) for t in A.HF_TICKERS])
        for f in as_completed(futs):
            kind, t, v = f.result()
            results.setdefault(t, {})[kind] = v

    # Macro: reuse today's 18:1x outputs (fresh, from the compass run).
    macro = {}
    for key, path in A.MACRO_OUTPUTS.items():
        try:
            macro[key] = json.load(open(path, encoding="utf-8"))
        except Exception as e:
            print(f"macro {key}: unreadable ({e})", flush=True)
            macro[key] = None

    digest = A.build_digest(DAY, results, macro)
    print("=" * 40 + " DIGEST " + "=" * 40, flush=True)
    print(digest, flush=True)

    snap = {"date": DAY, "results": results, "macro": macro,
            "posted": False, "resumed": True}
    snap_path = os.path.join(A.DATA_DIR, f"ai_agents_{DAY}.json")
    json.dump(snap, open(snap_path, "w"), ensure_ascii=False, indent=1)
    print("SNAPSHOT_WRITTEN " + snap_path, flush=True)

    # Per-layer completion summary for the handoff.
    summary = {}
    for t in A.TA_TICKERS:
        r = results.get(t, {})
        summary[t] = {"ta": bool(r.get("ta")), "fr": bool(r.get("fr")),
                      "hf": r.get("hf") is not None}
    print("SUMMARY " + json.dumps(summary), flush=True)


if __name__ == "__main__":
    main()
