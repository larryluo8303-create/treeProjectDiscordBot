#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""signal_scorecard_weekly.py - AI 信号成绩单周报生成器.

读取 ~/workspace/bot-ops/data/signals_ledger.jsonl，生成两版中文文本：
  1) Discord 版：适合直接发 #bigtreesignal_ai 频道
  2) 紧凑版：适合截图发 X / Reddit / 一亩三分地

回看验证口径（诚实，不编造）：
  - 每条信号有建仓价 entry_price；用"信号日 + 5 天后台账里最近可用日期"
    的同一标的价格算涨跌幅
  - 看多命中: 涨幅 > 0.5%；看空命中: 跌幅 > 0.5%；中性命中: |涨跌| <= 2%
  - 找不到后续价格的信号计入"待验证"，不进胜率分母

用法：
  python3 signal_scorecard_weekly.py --from 2026-09-29 --to 2026-10-03 \
      --label "09/29-10/03" --cover-from 2026-10-06 --cover-to 2026-10-08 \
      --cover-label "10/06-10/08"
"""
import argparse
import json
import os
import sys
import urllib.request
import urllib.error
from collections import defaultdict
from datetime import date, timedelta

LEDGER = os.path.expanduser("~/workspace/bot-ops/data/signals_ledger.jsonl")
INVITE = "https://discord.gg/GHXH9Xw6rn"
# #bigtreesignal_ai 频道（与 ai_agents_daily.py 一致）
SCORECARD_CHANNEL_ID = "1539140161491832842"
ENV_FILE = os.path.join(os.path.expanduser("~"), "workspace/user/files/env.txt")
UA = "bigtreesignal-scorecard/1.0"


def read_secret(name):
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip("'\"")
    raise RuntimeError(f"{name} not found in env.txt")


def discord_post(text, channel_id=SCORECARD_CHANNEL_ID):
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

AGENT_CN = {"tradingagents": "TradingAgents", "hedgefund": "对冲基金",
            "finrobot": "FinRobot"}
LONG_HIT = 0.5
SHORT_HIT = -0.5
NEUTRAL_BAND = 2.0
FWD_DAYS = 5


def add_days(dstr, n):
    y, m, d = map(int, dstr.split("-"))
    return str(date(y, m, d) + timedelta(days=n))


def load_rows():
    rows = []
    with open(LEDGER) as f:
        for line in f:
            line = line.strip()
            if line:
                rows.append(json.loads(line))
    return rows


def price_map(rows):
    pm = defaultdict(list)
    for r in rows:
        if r.get("entry_price"):
            pm[(r["symbol"], r["date"])].append(r["entry_price"])
    return {k: sum(v) / len(v) for k, v in pm.items()}


def pct(n, d):
    return ("%.1f%%" % (n / d * 100)) if d else "--"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="sfrom", required=True)
    ap.add_argument("--to", dest="sto", required=True)
    ap.add_argument("--label", required=True)
    ap.add_argument("--cover-from", default=None)
    ap.add_argument("--cover-to", default=None)
    ap.add_argument("--cover-label", default=None)
    ap.add_argument("--compact-only", action="store_true")
    ap.add_argument("--out", default=None)
    ap.add_argument("--post", action="store_true",
                    help="生成后直接发到 #bigtreesignal_ai 频道")
    args = ap.parse_args()

    cfrom = args.cover_from or args.sfrom
    cto = args.cover_to or args.sto
    clabel = args.cover_label or args.label

    rows = load_rows()
    pmap = price_map(rows)
    dates = sorted({r["date"] for r in rows})

    sigs = [r for r in rows if args.sfrom <= r["date"] <= args.sto]
    cov = [r for r in rows if cfrom <= r["date"] <= cto]

    cov_symbols = sorted({r["symbol"] for r in cov})
    cov_agents = defaultdict(int)
    for r in cov:
        cov_agents[r["agent"]] += 1

    dist = defaultdict(int)
    for r in sigs:
        dist[(r["agent"], r["direction"])] += 1

    val = defaultdict(lambda: [0, 0])
    pending = 0
    for r in sigs:
        d = r["date"]
        tgt = add_days(d, FWD_DAYS)
        cand = [x for x in dates if x >= tgt]
        key_now = (r["symbol"], d)
        dr = r["direction"]
        if (not cand or key_now not in pmap
                or (r["symbol"], cand[0]) not in pmap
                or not r.get("entry_price")):
            pending += 1
            continue
        e = pmap[key_now]
        x = pmap[(r["symbol"], cand[0])]
        mv = (x - e) / e * 100
        if dr == "long":
            hit = mv > LONG_HIT
        elif dr == "short":
            hit = mv < SHORT_HIT
        else:
            hit = abs(mv) <= NEUTRAL_BAND
        v = val[(r["agent"], dr)]
        v[1] += 1
        if hit:
            v[0] += 1

    dir_hit = defaultdict(lambda: [0, 0])
    agent_dir = defaultdict(lambda: [0, 0])
    for (ag, dr), (h, t) in val.items():
        dir_hit[dr][0] += h
        dir_hit[dr][1] += t
        if dr != "neutral":
            agent_dir[ag][0] += h
            agent_dir[ag][1] += t

    total_h = sum(v[0] for v in val.values())
    total_t = sum(v[1] for v in val.values())
    dh = dir_hit["long"][0] + dir_hit["short"][0]
    dt = dir_hit["long"][1] + dir_hit["short"][1]

    L = []
    L.append("**AI 信号成绩单 · 周报**(%s 信号回看)" % args.label)
    L.append("")
    L.append("本期覆盖（%s）：%d 个标的 · %d 条信号"
             % (clabel, len(cov_symbols), len(cov)))
    L.append("`" + " / ".join("%s %d" % (AGENT_CN.get(a, a), n)
                              for a, n in sorted(cov_agents.items())) + "`")
    L.append("")
    L.append("**信号分布**（回看窗口内）")
    for ag in ("tradingagents", "hedgefund", "finrobot"):
        tot_ag = sum(dist[(ag, d)] for d in ("long", "short", "neutral"))
        if tot_ag:
            L.append("· %s：看多 %d · 看空 %d · 中性 %d"
                     % (AGENT_CN[ag], dist[(ag, "long")],
                        dist[(ag, "short")], dist[(ag, "neutral")]))
    L.append("")
    L.append("**上周信号回看**（信号日约 %d 天后价格验证）" % FWD_DAYS)
    L.append("· 方向信号（看多/看空）：%d/%d 命中，胜率 **%s**"
             % (dh, dt, pct(dh, dt)))
    L.append("· 中性信号（±%.0f%% 内算命中）：%d/%d，命中率 %s"
             % (NEUTRAL_BAND, dir_hit["neutral"][0], dir_hit["neutral"][1],
                pct(dir_hit["neutral"][0], dir_hit["neutral"][1])))
    tail = "（%d 条待验证）" % pending if pending else ""
    L.append("· 合计：%d/%d，%s%s"
             % (total_h, total_t, pct(total_h, total_t), tail))
    L.append("")
    L.append("**Agent 胜率榜**（方向信号）")
    rank = sorted(agent_dir.items(),
                  key=lambda kv: (kv[1][0] / kv[1][1] if kv[1][1] else -1),
                  reverse=True)
    medals = ["🥇", "🥈", "🥉"]
    for i, (ag, (h, t)) in enumerate(rank):
        m = medals[i] if i < 3 else "·"
        L.append("%s %s：%d/%d，%s" % (m, AGENT_CN.get(ag, ag), h, t, pct(h, t)))
    L.append("")
    L.append("📌 口径：台账建仓价 vs 约 5 天后价格；中性要求涨跌幅在 ±2% 内；"
             "样本尚小，仅供参考。")
    L.append("⚠️ AI 模型观点回测，不构成投资建议。")
    L.append("🔗 每日实时信号 👉 %s" % INVITE)
    discord_text = "\n".join(L)

    C = []
    C.append("bigTreeSignal AI 信号成绩单（%s）" % args.label)
    C.append("覆盖：%d 标的 / %d 条信号" % (len(cov_symbols), len(cov)))
    C.append("")
    C.append("【方向信号回看】")
    C.append("看多 %d/%d（%s）｜看空 %d/%d（%s）" % (
        dir_hit["long"][0], dir_hit["long"][1], pct(*dir_hit["long"]),
        dir_hit["short"][0], dir_hit["short"][1], pct(*dir_hit["short"])))
    C.append("方向合计胜率：%s" % pct(dh, dt))
    C.append("")
    C.append("【Agent 榜】")
    for i, (ag, (h, t)) in enumerate(rank):
        C.append("%d. %s %d/%d %s"
                 % (i + 1, AGENT_CN.get(ag, ag), h, t, pct(h, t)))
    C.append("")
    C.append("中性命中率：%s（±2%% 内算命中）" % pct(*dir_hit["neutral"]))
    C.append("口径：建仓价 vs 约5天后价格；样本小，仅供参考，不构成投资建议")
    C.append("每日信号 👉 %s" % INVITE)
    compact_text = "\n".join(C)

    if args.out:
        with open(os.path.expanduser(args.out), "w") as f:
            f.write(discord_text + "\n")

    if not args.compact_only:
        print(discord_text)
        print("\n" + "=" * 30 + " 紧凑版 " + "=" * 30 + "\n")
    print(compact_text)

    if args.post:
        ids = discord_post(discord_text)
        if ids:
            print(f"posted to #bigtreesignal_ai: {ids}", file=sys.stderr)
        else:
            print("POST FAILED", file=sys.stderr)
            sys.exit(1)


if __name__ == "__main__":
    main()
