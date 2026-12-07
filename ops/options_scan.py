#!/usr/bin/env python3
"""
Feature 4: options flow anomaly scan (MVP).

Data source: yfinance option_chain (free; fields: volume / openInterest / impliedVolatility).
Usage:
    OPTIONS_SCAN_ENABLED=1 python3 options_scan.py            # formal run
    python3 options_scan.py --dry-run                          # preview, no baseline update
    python3 options_scan.py --dry-run --tickers NVDA,SPY

Designed to run once daily after market close via cron. OFF by default
(OPTIONS_SCAN_ENABLED=1 required for formal run). --post sends alerts to
Discord #bigtreesignal_ai when anomalies are detected (quiet when none).
"""
import argparse
import datetime
import json
import logging
import os
import sys
import urllib.request
import urllib.error

try:
    import yfinance as yf
except ImportError:
    print("ERROR: yfinance not installed: pip install --break-system-packages yfinance",
          file=sys.stderr)
    sys.exit(2)

HOME = os.path.expanduser("~")
DATA_DIR = os.path.join(HOME, "workspace/bot-ops/data")
# #bigtreesignal_ai 频道（与 ai_agents_daily.py 一致）
OPTIONS_CHANNEL_ID = "1539140161491832842"
ENV_FILE = os.path.join(HOME, "workspace/user/files/env.txt")
UA = "bigtreesignal-options-scan/1.0"


def read_secret(name):
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip("'\"")
    raise RuntimeError(f"{name} not found in env.txt")


def discord_post(text, channel_id=OPTIONS_CHANNEL_ID):
    """发 Discord 文本（>1900 字符自动分段），带落帖核验。"""
    token = read_secret("DISCORD_BOT_TOKEN")

    def verify_landed(header):
        try:
            req = urllib.request.Request(
                f"https://discord.com/api/v10/channels/{channel_id}/messages?limit=5",
                headers={"Authorization": "Bot " + token, "User-Agent": UA})
            msgs = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
            for m in msgs:
                if (m.get("content") or "").startswith(header):
                    return m.get("id")
        except Exception as e:
            print(f"discord verify lookup failed: {e}", file=sys.stderr)
        return None

    chunks, cur = [], ""
    for para in text.split("\n"):
        if len(cur) + len(para) + 1 > 1900:
            chunks.append(cur)
            cur = para
        else:
            cur = cur + "\n" + para if cur else para
    if cur:
        chunks.append(cur)
    ids = []
    for ch in chunks:
        req = urllib.request.Request(
            f"https://discord.com/api/v10/channels/{channel_id}/messages",
            data=json.dumps({"content": ch}).encode("utf-8"),
            headers={"Authorization": "Bot " + token,
                     "Content-Type": "application/json", "User-Agent": UA})
        try:
            resp = urllib.request.urlopen(req, timeout=30)
            ids.append(json.loads(resp.read().decode()).get("id"))
        except urllib.error.HTTPError as e:
            print(f"Discord POST failed: HTTP {e.code} {e.read()[:200]}", file=sys.stderr)
            return None
        except Exception as e:
            print(f"Discord POST read failed ({e}); checking if message landed...",
                  file=sys.stderr)
            landed = verify_landed(ch[:60])
            if landed:
                print(f"message already in channel, adopting id {landed}", file=sys.stderr)
                ids.append(landed)
                continue
            print("could not verify; treating as not posted", file=sys.stderr)
            return ids or None
    return ids
BASELINE_PATH = os.path.join(DATA_DIR, "options_baseline.json")
LOG_PATH = os.path.join(DATA_DIR, "options_scan.log")
TZ = "America/Toronto"

# Same as ai_agents_daily.py TA_TICKERS: 5 ETFs + 12 stocks
TICKERS = ["SPY", "QQQ", "DIA", "IWM", "TLT",
           "NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META",
           "TSLA", "AMD", "AVGO", "MU", "COIN", "MSTR"]

# ---- Detection thresholds (MVP) ----
MIN_DTE = 7            # front contract: nearest expiry >= 7 days out (avoid 0DTE noise)
MIN_TOTAL_VOL = 2000   # min total volume for P/C rule (filter illiquid noise)
PC_Z_THRESH = 2.0      # P/C z-score threshold (with >=3 days history)
PC_DAY1_CHG = 0.60     # P/C day-over-day change threshold without history (60%)
IV_Z_MIN_PP = 10.0     # IV spike: absolute floor in percentage points
IV_DAY1_PP = 10.0      # IV spike without history: +10pp
IV_DAY1_REL = 0.25     # IV spike without history: and >=25% relative rise
VOL_SPIKE_MULT = 3.0   # volume spike multiple vs previous day
VOL_SPIKE_MIN = 10000  # volume spike min total volume
HISTORY_KEEP = 10      # baseline keeps last N scans

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [options_scan] %(levelname)s: %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler()],
)
log = logging.getLogger("options_scan")


def today_str():
    try:
        from zoneinfo import ZoneInfo
        return datetime.datetime.now(ZoneInfo(TZ)).strftime("%Y-%m-%d")
    except Exception:
        return datetime.date.today().isoformat()


N_EXPIRY_CANDIDATES = 4  # front-month candidates to compare by volume


def pick_front_expiry(tk):
    """Front contract = most active expiry among the first N expiries >= MIN_DTE days out.
    (Avoids thin holiday-weekly expiries that carry no volume data.)"""
    exps = tk.options or []
    if not exps:
        return None
    t = today_str()
    cands = [e for e in exps
             if (datetime.date.fromisoformat(e) - datetime.date.fromisoformat(t)).days >= MIN_DTE]
    cands = cands[:N_EXPIRY_CANDIDATES] or exps[:1]
    best, best_vol = cands[0], -1.0
    for e in cands:
        try:
            ch = tk.option_chain(e)
            v = float(ch.calls["volume"].fillna(0).sum() + ch.puts["volume"].fillna(0).sum())
        except Exception:
            v = -1.0
        if v > best_vol:
            best, best_vol = e, v
    return best


def fetch_ticker(t):
    """Fetch front-contract aggregates for one ticker. Returns (dict|None, err|None)."""
    try:
        tk = yf.Ticker(t)
        exp = pick_front_expiry(tk)
        if not exp:
            return None, "no expirations"
        ch = tk.option_chain(exp)
        calls, puts = ch.calls, ch.puts
        call_vol = float(calls["volume"].fillna(0).sum())
        put_vol = float(puts["volume"].fillna(0).sum())
        call_oi = float(calls["openInterest"].fillna(0).sum())
        put_oi = float(puts["openInterest"].fillna(0).sum())

        def wavg_iv(df):
            v = df["volume"].fillna(0).astype(float)
            iv = df["impliedVolatility"].fillna(0).astype(float)
            m = (iv > 0) & (v > 0)
            if not m.any():
                return 0.0
            return float((iv[m] * v[m]).sum() / v[m].sum())

        tot = call_vol + put_vol
        iv = wavg_iv(calls) * (call_vol / max(tot, 1)) + wavg_iv(puts) * (put_vol / max(tot, 1))
        pc = put_vol / call_vol if call_vol > 0 else 0.0
        return {
            "ticker": t, "expiry": exp,
            "call_vol": round(call_vol), "put_vol": round(put_vol),
            "call_oi": round(call_oi), "put_oi": round(put_oi),
            "total_vol": round(tot),
            "pc_ratio": round(pc, 3), "iv": round(iv * 100, 1),
        }, None
    except Exception as e:
        log.warning("%s fetch failed: %s", t, repr(e)[:120])
        return None, repr(e)[:120]


def load_baseline():
    try:
        with open(BASELINE_PATH) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_baseline(b):
    tmp = BASELINE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(b, f, ensure_ascii=False, indent=1)
    os.replace(tmp, BASELINE_PATH)


def _mean(xs):
    return sum(xs) / len(xs) if xs else 0.0


def _std(xs):
    if len(xs) < 2:
        return 0.0
    m = _mean(xs)
    return (sum((x - m) ** 2 for x in xs) / (len(xs) - 1)) ** 0.5


def detect(t, cur, hist):
    """hist: previous scans for same ticker (excluding today). Returns signal list."""
    sigs = []
    pc, iv, vol = cur["pc_ratio"], cur["iv"], cur["total_vol"]
    pcs = [h["pc_ratio"] for h in hist]
    ivs = [h["iv"] for h in hist]
    vols = [h["total_vol"] for h in hist]

    # A. Put/Call ratio anomaly
    if vol >= MIN_TOTAL_VOL and pcs:
        if len(pcs) >= 3:
            m, s = _mean(pcs), _std(pcs)
            z = (pc - m) / s if s > 0 else 0.0
            if abs(z) >= PC_Z_THRESH:
                sigs.append(("pc_z", "put/call=%.2f (avg %.2f, z=%+.1f)" % (pc, m, z)))
        else:
            prev = pcs[-1]
            chg = (pc - prev) / max(prev, 0.1)
            if abs(chg) >= PC_DAY1_CHG:
                sigs.append(("pc_chg", "put/call=%.2f (prev %.2f, %+.0f%%)" % (pc, prev, chg * 100)))

    # B. IV spike
    if ivs:
        if len(ivs) >= 3:
            m, s = _mean(ivs), _std(ivs)
            if (iv - m) >= max(2 * s, IV_Z_MIN_PP):
                sigs.append(("iv_z", "IV %.0f%% (avg %.0f%%, +%.0fpp)" % (iv, m, iv - m)))
        else:
            prev = ivs[-1]
            if (iv - prev) >= IV_DAY1_PP and prev > 0 and (iv / prev - 1) >= IV_DAY1_REL:
                sigs.append(("iv_chg", "IV %.0f%%->%.0f%% (+%.0fpp)" % (prev, iv, iv - prev)))

    # C. Volume spike
    if vols and vol >= VOL_SPIKE_MIN and vols[-1] > 0 and vol >= VOL_SPIKE_MULT * vols[-1]:
        sigs.append(("vol", "volume {:,} (prev {:,}, {:.1f}x)".format(vol, vols[-1], vol / vols[-1])))

    return sigs


def summarize(t, cur, sigs):
    parts = [d for _, d in sigs]
    kinds = {k for k, _ in sigs}
    note = ""
    if "pc_z" in kinds or "pc_chg" in kinds:
        # direction: find the pc signal detail, check if ratio went up
        for k, d in sigs:
            if k.startswith("pc"):
                note = "疑似对冲/看空押注增加" if ("+" in d) else "看多情绪升温/Call押注增加"
                break
    elif "iv_z" in kinds or "iv_chg" in kinds:
        note = "市场预期波动加大"
    s = "【期权异动】%s：%s。" % (t, "；".join(parts))
    if note:
        s += note + "。"
    return s


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--tickers", default=None)
    ap.add_argument("--post", action="store_true",
                    help="有异动时发到 Discord #bigtreesignal_ai；无异动则保持安静")
    args = ap.parse_args()

    enabled = os.environ.get("OPTIONS_SCAN_ENABLED", "").strip() == "1"
    if not args.dry_run and not enabled:
        print("OPTIONS_SCAN_ENABLED not set to 1; exiting. Use --dry-run to preview.")
        return 0

    day = today_str()
    tickers = [x.strip().upper() for x in args.tickers.split(",")] if args.tickers else TICKERS
    baseline = load_baseline()

    results, failed, alerts = [], [], []
    for t in tickers:
        cur, err = fetch_ticker(t)
        if cur is None:
            failed.append({"ticker": t, "error": err})
            continue
        hist = baseline.get(t, {}).get("history", [])
        sigs = detect(t, cur, hist)
        rec = dict(cur)
        rec["signals"] = [{"kind": k, "detail": d} for k, d in sigs]
        if sigs:
            rec["summary"] = summarize(t, cur, sigs)
            alerts.append(rec["summary"])
        results.append(rec)

    payload = {
        "date": day, "dry_run": args.dry_run,
        "source": "yfinance option_chain (~15min delayed)",
        "tickers_scanned": len(results), "tickers_failed": [f["ticker"] for f in failed],
        "results": results, "failed": failed, "alerts": alerts,
    }

    if args.dry_run:
        json_path = os.path.join(DATA_DIR, "options_scan_dryrun.json")
        md_path = os.path.join(DATA_DIR, "options_scan_dryrun.md")
    else:
        json_path = os.path.join(DATA_DIR, "options_scan_%s.json" % day)
        md_path = os.path.join(DATA_DIR, "options_scan_latest.md")

    with open(json_path, "w") as f:
        json.dump(payload, f, ensure_ascii=False, indent=1)

    lines = ["# Options flow scan %s%s" % (day, " (dry-run)" if args.dry_run else ""),
             "Source: yfinance option_chain (~15min delayed); %d scanned, %d failed." % (len(results), len(failed)),
             ""]
    if alerts:
        lines.append("## Alerts")
        lines += ["- " + a for a in alerts]
        lines.append("")
    else:
        lines.append("## No anomalies today")
        lines.append("")
    lines.append("## Per-ticker detail")
    for r in results:
        tag = " ALERT" if r["signals"] else ""
        lines.append("- {} ({}){}: P/C={:.2f}, call {:,} / put {:,}, IV {:.0f}%".format(
            r["ticker"], r["expiry"], tag, r["pc_ratio"], r["call_vol"], r["put_vol"], r["iv"]))
    with open(md_path, "w") as f:
        f.write("\n".join(lines) + "\n")

    if not args.dry_run:
        for r in results:
            h = baseline.setdefault(r["ticker"], {}).setdefault("history", [])
            h.append({"date": day, "pc_ratio": r["pc_ratio"], "iv": r["iv"],
                      "total_vol": r["total_vol"]})
            baseline[r["ticker"]]["history"] = h[-HISTORY_KEEP:]
        save_baseline(baseline)

    log.info("scan done: %d ok / %d failed, %d alerts -> %s",
             len(results), len(failed), len(alerts), json_path)
    for a in alerts:
        print(a)
    if failed:
        print("fetch failed for %s (WARNING logged, old baseline kept)" % [f["ticker"] for f in failed])

    if args.post and not args.dry_run:
        if not alerts:
            print("no anomalies today, skipping Discord post")
        else:
            text = "【期权异动扫描】%s（收盘后）\n%s\n📌 数据：yfinance 期权链（约15分钟延迟）；仅供参考，不构成投资建议。" % (
                day, "\n".join("- " + a for a in alerts))
            ids = discord_post(text)
            if ids:
                print(f"posted to #bigtreesignal_ai: {ids}", file=sys.stderr)
            else:
                print("POST FAILED", file=sys.stderr)
                return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
