#!/usr/bin/env python3
"""六维市场罗盘：交易日收盘后运行 3 个宏观 agent + 真实技术面，
拼成六维罗盘发到 Discord #bigtreesignal_ai。

资金面维度直接采用资金面日报的综合结论（data/funds_flow.json），
不再经 funds_flow_agent 二次解读，保证两者口径一致。

Usage:
  python3 six_dim_compass.py --post      # 运行并发布到 Discord
  python3 six_dim_compass.py --dry-run   # 只运行并打印，不发布

Cron: 交易日 16:30 ET（six-dim-compass-discord）。
"""
import argparse
import json
import os
import re
import subprocess
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone

HOME = os.path.expanduser("~")
ENV_FILE = os.path.join(HOME, "workspace/user/files/env.txt")
MACRO_DIR = os.path.join(HOME, "workspace/ai-agents/macro-agents")
TA_VENV_PY = os.path.join(HOME, "workspace/ai-agents/tradingagents/.venv/bin/python")
FW_VENV_PY = os.path.join(HOME, "workspace/ai-agents/fedwatcher/venv/bin/python")
ARCHIVE = os.path.join(MACRO_DIR, "output", "jin10_archive.jsonl")
CHANNEL_ID = "1539140161491832842"
FUNDS_SNAPSHOT = os.path.join(
    HOME, "workspace", "bot-ops", "data", "funds_flow.json")
UA = "DiscordBot (https://github.com/larryluo8303-create/treeProjectDiscordBot, 2.5)"
LOG_FILE = os.path.join(
    HOME, "workspace/goals/discord-community-hookup-bigtree-rag-bot",
    "hidden_files", "compass_runs.log")
ETFS = ["SPY", "QQQ", "IWM", "TLT"]
AGENT_TIMEOUT = 600


def log(msg):
    try:
        os.makedirs(os.path.dirname(LOG_FILE), exist_ok=True)
        with open(LOG_FILE, "a") as f:
            f.write(f"{datetime.now().isoformat(timespec='seconds')} {msg}\n")
    except Exception:
        pass


def run_macro_agent(key, cmd, out_path):
    """Run one macro agent; return parsed output dict or None."""
    before = os.path.getmtime(out_path) if os.path.exists(out_path) else 0
    try:
        subprocess.run(cmd, capture_output=True, text=True, timeout=AGENT_TIMEOUT)
    except Exception as e:
        print(f"macro {key} failed: {e}", file=sys.stderr)
        return None
    try:
        if not os.path.exists(out_path) or os.path.getmtime(out_path) <= before:
            print(f"macro {key}: output not refreshed", file=sys.stderr)
            return None
        with open(out_path) as f:
            return json.load(f)
    except Exception as e:
        print(f"macro {key} output unreadable: {e}", file=sys.stderr)
        return None


def news_input_from_archive(hours=24):
    """Build {"headlines": [...]} from archive items within the last N hours."""
    items = []
    if not os.path.exists(ARCHIVE):
        return None, 0
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    try:
        with open(ARCHIVE) as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except Exception:
                    continue
                ts = rec.get("time", "")
                try:
                    # archive times look like "2026-09-30 05:54:14" (UTC+8 feed time);
                    # fall back to file order if unparseable
                    dt = datetime.strptime(ts, "%Y-%m-%d %H:%M:%S").replace(
                        tzinfo=timezone(timedelta(hours=8)))
                except Exception:
                    dt = None
                if dt is None or dt >= cutoff:
                    items.append(rec)
    except Exception as e:
        print(f"archive read failed: {e}", file=sys.stderr)
        return None, 0
    return {"headlines": items}, len(items)


def funds_dim_from_daily():
    """资金面维度直接采用资金面日报的综合结论（data/funds_flow.json）。

    2026-09-30 用户要求：罗盘资金面与日报结论统一，不再经 LLM agent
    二次解读（曾出现日报"中性"但罗盘"偏多"打架）。
    日报 16:15 先跑，罗盘 16:30 读当日快照，行尾如实显示数据时间。
    """
    try:
        with open(FUNDS_SNAPSHOT) as f:
            d = json.load(f)
        # "2026-09-30T18:05:06.423196-04:00" -> "09-30 18:05"
        ts = d.get("timestamp", "") or d.get("date", "?")
        m = re.match(r"\d{4}-(\d{2})-(\d{2})T(\d{2}):(\d{2})", ts)
        data_time = f"{m.group(1)}-{m.group(2)} {m.group(3)}:{m.group(4)}" if m else ts
        return {"direction": d.get("direction", "中性"),
                "strength": d.get("strength", 2),
                "reason": d.get("reason_zh", ""),
                "data_time": data_time}
    except Exception as e:
        print(f"funds snapshot unreadable: {e}", file=sys.stderr)
        return None


def technical_dim():
    """Real technical read on the 4 ETFs via yfinance. Returns (line, data_date, is_holiday)."""
    code = """
import yfinance as yf, json
from datetime import date
out = {}
for t in ["SPY","QQQ","IWM","TLT"]:
    df = yf.download(t, period="1y", interval="1d", progress=False, auto_adjust=True)
    c = df["Close"].iloc[:,0]
    ma50 = float(c.rolling(50).mean().iloc[-1]); ma200 = float(c.rolling(200).mean().iloc[-1])
    last = float(c.iloc[-1]); prev = float(c.iloc[-2])
    d = c.diff()
    gain = float(d.clip(lower=0).rolling(14).mean().iloc[-1])
    loss = float(-d.clip(upper=0).rolling(14).mean().iloc[-1])
    rsi = 100 - 100/(1+gain/loss) if loss else 100.0
    out[t] = {"last": round(last,2), "chg": round((last-prev)/prev*100,2),
              "a50": last>ma50, "a200": last>ma200, "rsi": round(rsi,1)}
print(json.dumps({"data_date": str(df.index[-1].date()), "tickers": out}))
"""
    try:
        r = subprocess.run([TA_VENV_PY, "-c", code], capture_output=True,
                           text=True, timeout=300)
        d = json.loads(r.stdout.strip().splitlines()[-1])
    except Exception as e:
        print(f"technical fetch failed: {e}", file=sys.stderr)
        return None, None, False
    tks = d["tickers"]
    data_date = d["data_date"]
    today = str(date.today())
    # US market holiday: latest bar is older than today on a weekday
    is_holiday = data_date < today and datetime.now().weekday() < 5
    n_up50 = sum(1 for t in ETFS if tks[t]["a50"])
    n_dn200 = sum(1 for t in ETFS if not tks[t]["a200"])
    oversold = [t for t in ETFS if tks[t]["rsi"] < 30]
    if n_up50 >= 3:
        direction, strength = "偏多", 3
    elif n_dn200 >= 2:
        direction, strength = "偏空", 3
    else:
        direction, strength = "中性", 2
    bits = []
    for t in ETFS:
        v = tks[t]
        bits.append(f"{t}{v['chg']:+.2f}%({'↑' if v['a50'] else '↓'}50)")
    reason = f"{'、'.join(bits)}；" + (
        f"{'、'.join(oversold)} RSI超卖" if oversold else "动能分化")
    line = f"技术面：{direction}（{strength}/5）——{reason}；数据 {data_date}收盘"
    return {"direction": direction, "strength": strength, "reason": reason,
            "data_time": data_date}, data_date, is_holiday


def special_events(news):
    """Heuristic: bearish events hitting >=3 ETFs count as special events."""
    if not news:
        return "无重大特殊事件", "消息面 agent 暂无数据"
    hits = [e for e in news.get("events", [])
            if e.get("impact") == "利空" and len(e.get("affected", [])) >= 3]
    if not hits:
        return "无重大特殊事件", "近24小时无 FOMC/CPI/非农级突发"
    top = hits[0]
    return "有利空事件", str(top.get("headline", ""))[:60]


def map_news(m, n_arch):
    """Map macro_news_agent output to the unified digest schema."""
    if not m:
        return None
    bull = sum(1 for e in m.get("events", []) if e.get("impact") == "利多")
    bear = sum(1 for e in m.get("events", []) if e.get("impact") == "利空")
    strength = 3 if abs(bull - bear) >= 5 else 2
    return {"direction": m.get("overall", "中性"), "strength": strength,
            "reason": m.get("summary", ""),
            "data_time": f"近24小时归档{n_arch}条" if n_arch else "金十归档"}


def dim_line(label, m):
    if not m:
        return f"{label}：暂无数据"
    d = m.get("direction", "中性")
    s = m.get("strength", "")
    s_part = f"（{s}/5）" if s else ""
    reason = str(m.get("reason", "")).rstrip("；。").rstrip()
    return (f"{label}：{d}{s_part}——{reason}；"
            f"数据时间 {m.get('data_time', '?')}")


def overall_assessment(dirs):
    bull = sum(1 for d in dirs if d == "偏多")
    bear = sum(1 for d in dirs if d == "偏空")
    if bear >= 3:
        return "整体偏空"
    if bull >= 4:
        return "整体偏多"
    if bear > bull:
        return "整体中性偏空"
    if bull > bear:
        return "整体中性偏多"
    return "整体中性"


def post_to_discord(text):
    token = None
    with open(ENV_FILE) as f:
        for line in f:
            m = re.match(r"^DISCORD_BOT_TOKEN=(.+)$", line.strip())
            if m:
                token = m.group(1).strip().strip('"').split("#")[0].strip()
    if not token:
        raise RuntimeError("Discord token not found")
    req = urllib.request.Request(
        f"https://discord.com/api/v10/channels/{CHANNEL_ID}/messages",
        data=json.dumps({"content": text}).encode(),
        headers={"Authorization": f"Bot {token}",
                 "Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.load(r).get("id")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--post", action="store_true")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    do_post = args.post and not args.dry_run
    day = str(date.today())

    news_payload, n_arch = news_input_from_archive(24)
    news_input_path = "/tmp/compass_news_input.json"
    if news_payload:
        with open(news_input_path, "w") as f:
            json.dump(news_payload, f, ensure_ascii=False)

    agents = {
        "policy": ([FW_VENV_PY, os.path.join(MACRO_DIR, "policy_agent.py")],
                   os.path.join(MACRO_DIR, "output", "policy_agent.json")),
        # funds 维度改用 funds_dim_from_daily() 直接读日报结论，
        # 不再跑 funds_flow_agent（该 agent 仍在 ai_agents_daily.py 的
        # Macro 板块中使用）。
        "macro": ([sys.executable, os.path.join(MACRO_DIR, "macro_fundamentals.py")],
                  os.path.join(MACRO_DIR, "output", "macro_fundamentals.json")),
        "news": ([sys.executable, os.path.join(MACRO_DIR, "macro_news_agent.py"),
                  "--input", news_input_path],
                 os.path.join(MACRO_DIR, "output", "macro_news_agent.json")),
    }
    results = {}
    with ThreadPoolExecutor(max_workers=4) as ex:
        futs = {ex.submit(run_macro_agent, k, cmd, out): k
                for k, (cmd, out) in agents.items()}
        for fut in as_completed(futs):
            results[futs[fut]] = fut.result()

    tech, data_date, is_holiday = technical_dim()

    if is_holiday:
        msg = f"🧭 六维市场罗盘 · {day}\n今日美股休市，罗盘暂停，明日恢复。"
        mid = post_to_discord(msg) if do_post else None
        log(f"holiday-skip posted={bool(mid)}")
        print(msg)
        print("POSTED" if mid else "DRY-RUN")
        return

    labels = [("policy", "1️⃣ 政策面"), ("funds", "2️⃣ 资金面"),
              ("macro", "3️⃣ 宏观基本面"), ("news", "4️⃣ 消息面")]
    lines = [f"🧭 六维市场罗盘 · {day}"]
    dirs = []
    for key, label in labels:
        m = results.get(key)
        if key == "news":
            m = map_news(m, n_arch)
        elif key == "funds":
            m = funds_dim_from_daily()
        line = dim_line(label, m)
        if key == "news" and n_arch < 5:
            line += f"（注：归档仅{n_arch}条，覆盖不足）"
        lines.append(line)
        dirs.append(m.get("direction", "中性") if m else "中性")

    t = tech or {}
    tdir = t.get("direction", "中性")
    lines.append(f"5️⃣ 技术面：{tdir}（{t.get('strength', '')}/5）"
                 f"——{t.get('reason', '暂无数据')}；数据 {t.get('data_time', '?')}收盘")
    dirs.append(tdir)

    se_label, se_reason = special_events(results.get("news"))
    lines.append(f"6️⃣ 特殊事件：{se_label}——{se_reason}")
    dirs.append("中性")

    n_bull = sum(1 for d in dirs if d == "偏多")
    n_bear = sum(1 for d in dirs if d == "偏空")
    n_mid = sum(1 for d in dirs if d == "中性")
    lines.append("")
    lines.append(f"综合：{n_bear}偏空 + {n_mid}中性 + {n_bull}偏多 → "
                 f"{overall_assessment(dirs)}")
    lines.append("BigTreeSignal共振输入暂未接通。")
    lines.append("以上分析基于公开信息，仅供参考，不构成投资建议。")
    msg = "\n".join(lines)

    mid = post_to_discord(msg) if do_post else None
    log(f"day={day} posted={bool(mid)} msg_id={mid} "
        f"agents={ {k: bool(v) for k, v in results.items()} } n_arch={n_arch}")
    print(msg)
    print("POSTED " + str(mid) if mid else "DRY-RUN (not posted)")


if __name__ == "__main__":
    main()
