#!/usr/bin/env python3
"""Daily AI-agents digest: run TradingAgents + FinRobot + AI Hedge Fund,
post Chinese summary to #bigtreesignal_ai.

Usage:
  python3 ai_agents_daily.py --post            # full daily run + post to Discord
  python3 ai_agents_daily.py --dry-run         # full run, no Discord post
  python3 ai_agents_daily.py --tickers NVDA    # limit tickers (comma-separated)
  python3 ai_agents_daily.py --test-parse      # parse trial outputs only (no LLM calls)

Schedule: weekdays ~04:30 ET via cron (ai-agents-daily); ~2h runtime.
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from signal_ledger import (  # noqa: E402  (quant upgrade P0/P1)
    get_close, append_signals, normalize_ta, normalize_fr, normalize_hf,
    recent_hit_rate,
)

HOME = os.path.expanduser("~")
ENV_FILE = os.path.join(HOME, "workspace/user/files/env.txt")
TA_DIR = os.path.join(HOME, "workspace/ai-agents/tradingagents")
FR_DIR = os.path.join(HOME, "workspace/ai-agents/finrobot/finrobot_desktop")
HF_DIR = os.path.join(HOME, "workspace/ai-agents/ai-hedge-fund")
HF_MANDATE = "hedge_fund/fund/example.yaml"
HF_MODEL = "gpt-6-sol"   # registry name that routes to OpenAI (tested 2026-09-29)
MACRO_DIR = os.path.join(HOME, "workspace/ai-agents/macro-agents")
FW_VENV_PY = os.path.join(HOME, "workspace/ai-agents/fedwatcher/venv/bin/python")
# Macro agents: run once per day (not per ticker). policy_agent.py needs the
# fedwatcher venv (openai SDK); the other three are stdlib-only.
MACRO_AGENTS = {
    "policy": [FW_VENV_PY, os.path.join(MACRO_DIR, "policy_agent.py")],
    "funds": [sys.executable, os.path.join(MACRO_DIR, "funds_flow_agent.py")],
    "macro": [sys.executable, os.path.join(MACRO_DIR, "macro_fundamentals.py")],
    "news": [sys.executable, os.path.join(MACRO_DIR, "macro_news_agent.py"), "--live"],
}
MACRO_OUTPUTS = {
    "policy": os.path.join(MACRO_DIR, "output", "policy_agent.json"),
    "funds": os.path.join(MACRO_DIR, "output", "funds_flow_agent.json"),
    "macro": os.path.join(MACRO_DIR, "output", "macro_fundamentals.json"),
    "news": os.path.join(MACRO_DIR, "output", "macro_news_agent.json"),
}
MACRO_LABELS = [("policy", "政策面"), ("funds", "资金面"),
                ("macro", "宏观基本面"), ("news", "消息面")]
RUNS_BASE = os.path.join(HOME, "workspace/ai-agents/daily-runs")
DATA_DIR = os.path.join(HOME, "workspace/bot-ops/data")
CHANNEL_ID = "1539140161491832842"
UA = "DiscordBot (https://github.com/larryluo8303-create/treeProjectDiscordBot, 2.5)"

STOCKS = ["NVDA", "AAPL", "MSFT", "AMZN", "GOOGL", "META",
          "TSLA", "AMD", "AVGO", "MU", "COIN", "MSTR"]
ETFS = ["SPY", "QQQ", "DIA", "IWM", "TLT"]
TA_TICKERS = ETFS + STOCKS      # TradingAgents handles ETFs
# FinRobot 不支持的标的：MSTR 为 BTC treasury 公司，EBITDA margin -7295%
# 超出 FinRobot validators.py 的 (-500%, 90%) 校验带，pipeline 在 data_collection
# 直接 abort（2026-10-03 定位）。此处显式跳过，日报中标注原因而非记"失败"。
FR_SKIP = {"MSTR": "模型暂不支持BTC treasury类公司"}
FR_TICKERS = [t for t in STOCKS if t not in FR_SKIP]  # FinRobot is stock-only by design
HF_TICKERS = STOCKS             # Hedge fund: stocks only (ETF has no XBRL fundamentals, agents abstain)

RATING_ZH = {"BUY": "买入", "HOLD": "持有", "SELL": "卖出",
             "OVERWEIGHT": "增持", "UNDERWEIGHT": "减持",
             "NEUTRAL": "中性"}
DISCLAIMER = "以上分析基于公开信息，仅供参考，不构成投资建议。"


def read_secret(name):
    for line in open(ENV_FILE, encoding="utf-8"):
        line = line.strip()
        if line.startswith(name + "="):
            return line.split("=", 1)[1].split("#")[0].strip().strip('"').strip("'")
    raise RuntimeError(f"{name} not found in env.txt")


def base_env():
    env = dict(os.environ)
    env["NO_PROXY"] = "localhost,127.0.0.1"
    env["no_proxy"] = "localhost,127.0.0.1"
    env["OPENAI_API_KEY"] = read_secret("OPENAI_API_KEY")
    return env


def ta_report_path(out_dir, ticker, day):
    """Newest complete_report.md for ticker+day, or None (day-level cache)."""
    rep_base = os.path.join(out_dir, "reports")
    cands = []
    if os.path.isdir(rep_base):
        for d in os.listdir(rep_base):
            if d.startswith(f"{ticker}_{day.replace('-', '')}"):
                p = os.path.join(rep_base, d, "complete_report.md")
                if os.path.isfile(p):
                    cands.append((os.path.getmtime(p), p))
    return sorted(cands)[-1][1] if cands else None


def run_ta(ticker, out_dir, day):
    """Run TradingAgents CLI for one ticker. Returns path to complete_report.md or None."""
    env = base_env()
    env.update({
        "TRADINGAGENTS_LLM_PROVIDER": "openai",
        "TRADINGAGENTS_QUICK_THINK_LLM": "gpt-5.4-mini",
        "TRADINGAGENTS_DEEP_THINK_LLM": "gpt-5.4-mini",
        "TRADINGAGENTS_RESULTS_DIR": out_dir,
        "TRADINGAGENTS_OUTPUT_LANGUAGE": "en",
        "TRADINGAGENTS_MAX_DEBATE_ROUNDS": "1",
        "TRADINGAGENTS_MAX_RISK_ROUNDS": "1",
    })
    cmd = [os.path.join(TA_DIR, ".venv/bin/tradingagents"),
           "--ticker", ticker, "--date", day,
           "--analysts", "market,news", "--save", "--no-show"]
    subprocess.run(cmd, cwd=TA_DIR, env=env, capture_output=True, text=True, timeout=900)
    # find newest report dir for this ticker+day
    return ta_report_path(out_dir, ticker, day)


def parse_ta_report(path):
    """Extract Portfolio Manager rating from a complete_report.md."""
    text = open(path, encoding="utf-8").read()
    m = re.search(r"^### Portfolio Manager.*?\*\*Rating\*\*:\s*([A-Za-z\- /]+)",
                  text, re.S | re.M)
    if not m:
        return None
    rating = m.group(1).strip().upper().split()[0]
    return rating


def run_fr(ticker):
    """Run FinRobot research for one ticker. Returns stdout text or None.

    Parse-tolerant: FinRobot prints warnings to stderr and may exit non-zero
    even when the report completed — accept any stdout containing a
    Recommendation line.
    """
    env = base_env()
    cmd = [os.path.join(FR_DIR, ".venv/bin/python"), "run_research.py",
           ticker, "openai:gpt-5.4-mini", "en"]
    r = None
    try:
        r = subprocess.run(cmd, cwd=FR_DIR, env=env, capture_output=True,
                           text=True, timeout=2400)
        out = r.stdout or ""
    except subprocess.TimeoutExpired as e:
        # FinRobot prints the full report to stdout and then hangs on exit
        # (unclosed event loop / non-daemon thread). Salvage what it printed
        # instead of discarding it.
        out = e.stdout or ""
        if isinstance(out, bytes):
            out = out.decode("utf-8", "replace")
    if "Recommendation" in out:
        return out
    rc = r.returncode if r is not None else None
    return out if rc == 0 and out else None


def hf_env():
    """Env for the AI hedge fund free-data client.

    NOTE: httpx2 (used by the free data client) crashes parsing '[::1]' in
    no_proxy, so strip proxy-bypass vars here. https_proxy stays untouched.
    """
    env = base_env()
    env.pop("NO_PROXY", None)
    env.pop("no_proxy", None)
    env["HEDGE_FUND_DATA_CLIENT"] = "free"
    return env


def run_hf(ticker, out_dir, day):
    """Run the AI hedge fund (free data client) for one ticker.
    Returns path to the record JSON or None."""
    out_path = os.path.join(out_dir, f"{ticker}_hf.json")
    env = hf_env()
    cmd = [os.path.join(HF_DIR, ".venv/bin/python"), "-m", "hedge_fund.run",
           HF_MANDATE, "--tickers", ticker, "--date", day,
           "--model", HF_MODEL, "--out", out_path]
    try:
        subprocess.run(cmd, cwd=HF_DIR, env=env, capture_output=True,
                       text=True, timeout=1200)
    except subprocess.TimeoutExpired:
        pass
    return out_path if os.path.isfile(out_path) and os.path.getsize(out_path) > 100 else None


def parse_hf_record(path):
    """Extract final target weight and per-model signal values from a run record."""
    try:
        rec = json.load(open(path, encoding="utf-8"))
    except Exception:
        return None
    prop = rec.get("proposal") or {}
    tickers = prop.get("universe") or []
    t = tickers[0] if tickers else None
    weight = (prop.get("final_weights") or {}).get(t)
    models = {}
    for strat in prop.get("strategies") or []:
        for sig in strat.get("signals") or []:
            if sig.get("ticker") == t and sig.get("model_name"):
                models[sig["model_name"]] = sig.get("value")
    if weight is None and not models:
        return None
    return {"weight": weight if weight is not None else 0.0, "models": models}


def hf_zh(hf):
    """Compact Chinese summary of the hedge fund stance."""
    if not hf:
        return "失败"
    w = hf.get("weight") or 0.0
    if abs(w) < 1e-9:
        return "观望"
    return f"{'偏多' if w > 0 else '偏空'}（权重{w:+.2f}）"


def parse_fr_output(text):
    """Extract Recommendation / Price Target / Implied Upside from FinRobot stdout.

    FinRobot 输出有两种排版,都要兼容:
      A: **Recommendation: SELL** / **Price target: USD 131.40**
      B: - **Recommendation:** **BUY** / - **Price Target:** **USD 352.31**
         - **Implied Upside:** **about 55.1%**
    先去掉 ** 再用宽松正则抓,避免被排版细节卡住。
    """
    if not text:
        return None
    clean = text.replace("**", "")
    rec = re.search(r"Recommendation:\s*([A-Z]+)", clean)
    if not rec:
        return None
    tgt = re.search(r"Price [Tt]arget:\s*(?:USD\s*)?\$?\s*([\d,]+\.?\d*)", clean)
    up = re.search(r"Implied Upside:\s*(?:about|approximately)?\s*([-\d.]+%)", clean, re.I)
    return {
        "recommendation": rec.group(1),
        "target": float(tgt.group(1).replace(",", "")) if tgt else None,
        "upside": up.group(1) if up else None,
    }


def zh(rating):
    return RATING_ZH.get(rating, rating)


def run_macro_agent(key):
    """Run one macro agent subprocess; return its parsed output JSON or None.

    Agents always rewrite their output file on success; a stale/missing file
    means failure (never silently reuse yesterday's output).
    """
    out_path = MACRO_OUTPUTS[key]
    before = os.path.getmtime(out_path) if os.path.isfile(out_path) else 0
    try:
        subprocess.run(MACRO_AGENTS[key], capture_output=True, text=True,
                       timeout=1500)
    except subprocess.TimeoutExpired:
        print(f"macro {key} timed out", file=sys.stderr)
    except Exception as e:
        print(f"macro {key} failed: {e}", file=sys.stderr)
    try:
        if os.path.isfile(out_path) and os.path.getmtime(out_path) > before:
            return json.load(open(out_path, encoding="utf-8"))
    except Exception as e:
        print(f"macro {key} output unreadable: {e}", file=sys.stderr)
    return None


def news_to_unified(n):
    """Map macro_news_agent output to the unified digest schema.

    Mirrors suggest_strength() in macro_news_agent.py (kept stable there).
    """
    bulls = sum(1 for e in n.get("events", []) if e.get("impact") == "利多")
    bears = sum(1 for e in n.get("events", []) if e.get("impact") == "利空")
    tilted = [e.get("why", "") for e in n.get("events", [])
              if e.get("impact") != "中性"]
    return {"direction": n.get("overall"),
            "strength": max(1, min(5, 3 + bulls - bears)),
            "reason": tilted[0] if tilted else n.get("summary", ""),
            "data_time": n.get("date")}


def macro_line(label, m):
    """One digest line for a macro agent: 方向（强度N）——一句话理由（数据时间）."""
    if not m or not m.get("direction"):
        return f"• {label}：暂无数据"
    dt = str(m.get("data_time") or "")[:10]
    dt_s = f"（数据{dt}）" if dt else ""
    return (f"• {label}：{m['direction']}（强度{m['strength']}）"
            f"——{m.get('reason', '')}{dt_s}")


def agent_footnote(window=20):
    """P1-7: one-line footnote with each agent's recent hit rate.

    Reads the ledger (never crashes the digest: any error -> "").
    Agents with <10 scored signals show 样本不足.
    """
    try:
        names = (("tradingagents", "TradingAgents"),
                 ("finrobot", "FinRobot"),
                 ("hedgefund", "对冲基金"))
        parts = []
        any_data = False
        for key, label in names:
            hr, n = recent_hit_rate(key, n=window)
            if hr is None:
                parts.append(f"{label} 样本不足")
            else:
                any_data = True
                parts.append(f"{label} {hr:.0%}（n={n}）")
        if not any_data:
            return ""
        return f"📈 Agent 战绩（近{window}个已到期信号）：{'｜'.join(parts)}"
    except Exception as e:
        print(f"agent_footnote skipped: {e}", file=sys.stderr)
        return ""


def build_digest(day, results, macro=None):
    """results: {ticker: {'ta': rating|None, 'fr': dict|None}}
    macro: {agent_key: unified-dict|None}"""
    lines = [f"🤖 AI Agent 每日观点（{day[5:].replace('-', '/')}）", ""]
    lines.append("📊 ETF（TradingAgents）")
    for t in ETFS:
        if t in results:
            r = results[t].get("ta")
            lines.append(f"• {t}：{zh(r) if r else '运行失败'}")
    lines.append("")
    lines.append("🏛️ 宏观（政策/资金/基本面/消息）")
    macro = macro or {}
    for key, label in MACRO_LABELS:
        m = macro.get(key)
        if key == "news" and m:
            m = news_to_unified(m)
        lines.append(macro_line(label, m))
    lines.append("")
    lines.append("💻 个股（TradingAgents / FinRobot / 对冲基金）")
    for t in STOCKS:
        if t not in results:
            continue
        ta = results[t].get("ta")
        fr = results[t].get("fr")
        hf = results[t].get("hf")
        ta_s = zh(ta) if ta else "失败"
        if t in FR_SKIP:
            fr_s = FR_SKIP[t]
        elif fr:
            fr_s = f"{zh(fr['recommendation'])}"
            if fr["target"]:
                fr_s += f" 目标${fr['target']:.1f}"
                if fr["upside"]:
                    fr_s += f"（{fr['upside']}）"
        else:
            fr_s = "失败"
        lines.append(f"• {t}：{ta_s} / {fr_s} / HF{hf_zh(hf)}")
    footnote = agent_footnote()
    if footnote:
        lines += ["", footnote]
    lines += ["", DISCLAIMER]
    return "\n".join(lines)


def discord_post(text):
    token = read_secret("DISCORD_BOT_TOKEN")

    def verify_landed(header):
        """2026-10-09: the egress proxy sometimes truncates the POST response
        (http.client.IncompleteRead) after Discord already created the message.
        In that case adopt the landed message instead of losing the id."""
        try:
            req = urllib.request.Request(
                f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages?limit=5",
                headers={"Authorization": "Bot " + token, "User-Agent": UA})
            msgs = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
            for m in msgs:
                if (m.get("content") or "").startswith(header):
                    return m.get("id")
        except Exception as e:
            print(f"discord verify lookup failed: {e}", file=sys.stderr)
        return None

    # split into <=1900 char chunks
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
            f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages",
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
            # POST may have succeeded while the response read was truncated.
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


def write_signal_ledger(day, results, source):
    """P0-2: append one ledger record per (ticker, agent) conclusion.

    Parse failures (None) produce no record — they are already reported
    as 运行失败/失败 in the digest. Schema violations are logged to stderr
    as LEDGER REJECT and skipped; they never break the daily run.
    """
    recs = []
    for symbol, r in results.items():
        entry = get_close(symbol, day)
        src = source + ("#price_unavailable" if entry is None else "")
        cands = [
            ("tradingagents", symbol,
             lambda: normalize_ta(day, symbol, r.get("ta"), src, entry)),
            ("finrobot", symbol,
             lambda: normalize_fr(day, symbol, r.get("fr"), src, entry)
             if r.get("fr") else None),
            ("hedgefund", symbol,
             lambda: normalize_hf(day, symbol, r.get("hf"), src, entry)
             if r.get("hf") else None),
        ]
        for agent, sym, build in cands:
            try:
                rec = build()
            except ValueError as e:
                print(f"LEDGER REJECT {sym} {agent}: {e}", file=sys.stderr)
                continue
            if rec:
                recs.append(rec)
    try:
        added, skipped = append_signals(recs)
        print(f"ledger: {added} added, {skipped} skipped(dup)",
              file=sys.stderr)
    except Exception as e:
        print(f"ledger write failed (non-fatal): {e}", file=sys.stderr)


def test_parse():
    base = os.path.join(HOME, "workspace/ai-agents/trial-outputs/tradingagents-runs/reports")
    for t in ["NVDA_20260929_193055", "SPY_20260929_193257"]:
        p = os.path.join(base, t, "complete_report.md")
        print(t.split("_")[0], "TA rating:", parse_ta_report(p))
    sample = "**Recommendation: BUY**  \n**Price Target: USD 352.30 per share**  \n**Implied Upside: 54.5%**"
    print("FR parse:", parse_fr_output(sample))
    hf_path = os.path.join(HOME, "workspace/ai-agents/nvda_free_run.json")
    if os.path.isfile(hf_path):
        hf = parse_hf_record(hf_path)
        print("HF NVDA:", "weight", hf["weight"], "| models", hf["models"], "| zh:", hf_zh(hf))


def _safe_one(agent, fn, ticker):
    """Run one ticker's agent fn, never raise (for thread-pool use)."""
    try:
        return ticker, fn(ticker)
    except Exception as e:
        print(f"{agent} {ticker} failed: {e}", file=sys.stderr)
        return ticker, None


def run_parallel(agent, tickers, fn, workers=3):
    """Run fn over tickers in a thread pool. Returns {ticker: value}."""
    out = {}
    if not tickers:
        return out
    with ThreadPoolExecutor(max_workers=workers) as ex:
        futs = [ex.submit(_safe_one, agent, fn, t) for t in tickers]
        for f in as_completed(futs):
            t, v = f.result()
            out[t] = v
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--post", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--tickers", default=None)
    ap.add_argument("--test-parse", action="store_true")
    args = ap.parse_args()

    if args.test_parse:
        test_parse()
        return

    # Backfill support: AI_AGENTS_DAY=YYYY-MM-DD overrides the run day (default: today).
    day = os.environ.get("AI_AGENTS_DAY") or date.today().isoformat()
    if args.tickers:
        wanted = [t.strip().upper() for t in args.tickers.split(",")]
        ta_tickers = [t for t in TA_TICKERS if t in wanted]
        fr_tickers = [t for t in FR_TICKERS if t in wanted]
        hf_tickers = [t for t in HF_TICKERS if t in wanted]
    else:
        ta_tickers, fr_tickers, hf_tickers = TA_TICKERS, FR_TICKERS, HF_TICKERS

    out_dir = os.path.join(RUNS_BASE, day)
    os.makedirs(out_dir, exist_ok=True)
    os.makedirs(DATA_DIR, exist_ok=True)

    results = {}

    def ta_one(t):
        # day-level cache: reuse today's report if it already exists
        rep = ta_report_path(out_dir, t, day) or run_ta(t, out_dir, day)
        return parse_ta_report(rep) if rep else None

    def fr_one(t):
        # day-level cache: reuse today's fr_*.txt if it parses
        cache = os.path.join(out_dir, f"fr_{t}.txt")
        if os.path.isfile(cache) and os.path.getsize(cache) > 100:
            parsed = parse_fr_output(open(cache, encoding="utf-8").read())
            if parsed:
                return parsed
        text = run_fr(t)
        if text:
            open(cache, "w", encoding="utf-8").write(text)
        return parse_fr_output(text) if text else None

    def hf_one(t):
        # day-level cache: reuse today's hf json if it parses
        out_path = os.path.join(out_dir, f"{t}_hf.json")
        if os.path.isfile(out_path) and os.path.getsize(out_path) > 100:
            parsed = parse_hf_record(out_path)
            if parsed is not None:
                return parsed
        rec = run_hf(t, out_dir, day)
        return parse_hf_record(rec) if rec else None

    # Thread pools: FinRobot is the bottleneck (~25-40 min/ticker), 6 workers
    # (proven OK in the 2026-09-29 resume run); TradingAgents and the hedge
    # fund are quicker, 4 workers.
    for t, v in run_parallel("TA", ta_tickers, ta_one, workers=4).items():
        results.setdefault(t, {})["ta"] = v
    for t, v in run_parallel("FR", fr_tickers, fr_one, workers=6).items():
        results.setdefault(t, {})["fr"] = v
    for t, v in run_parallel("HF", hf_tickers, hf_one, workers=4).items():
        results.setdefault(t, {})["hf"] = v

    # Macro agents: once per day, independent of tickers (~5 min, parallel).
    macro = run_parallel("MACRO", list(MACRO_AGENTS), run_macro_agent, workers=4)

    digest = build_digest(day, results, macro)
    print(digest)

    snap = {"date": day, "results": results, "macro": macro, "posted": False}
    snap_path = os.path.join(DATA_DIR, f"ai_agents_{day}.json")
    if args.post and not args.dry_run:
        # dup guard (2026-10-06): same-day reruns reuse the per-day cache;
        # skip re-posting if today's snapshot already went out.
        prior = {}
        if os.path.exists(snap_path):
            try:
                prior = json.load(open(snap_path))
            except Exception:
                prior = {}
        if prior.get("posted"):
            print("digest already posted today; skipping discord_post (dup guard)",
                  file=sys.stderr)
            snap["posted"] = True
            if prior.get("message_ids"):
                snap["message_ids"] = prior["message_ids"]
        else:
            ids = discord_post(digest)
            snap["posted"] = bool(ids)
            snap["message_ids"] = ids or []
    json.dump(snap, open(snap_path, "w"), ensure_ascii=False, indent=1)
    write_signal_ledger(day, results, snap_path)


if __name__ == "__main__":
    main()
