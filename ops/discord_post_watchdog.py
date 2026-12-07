#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""discord_post_watchdog.py -- Discord 落帖看门狗。

每天晚上检查当日应发的 Discord 消息是否真实落帖：
- 频道帖：用 Discord API 拉频道最近消息，按标题前缀 + 当日(ET)核验。
- DM 任务：看各自日志文件当日是否有成功运行（无 Traceback）。
- bot 内建的日报/周报：只检查、不重跑（无 cron 可触发），缺失则报告。

输出 JSON，供 cron worker 判定：
{
  "date": "2026-10-10",
  "retry": [{"job_id": ..., "reason": ...}],   # 当日未重跑过、需要 cron.run 重跑一次的
  "already_retried": [...],                    # 当日已重跑过、不再重复的
  "report_only_missing": [...],                # 只检查不重跑、缺失需人工看的
  "ok": [...]
}
重跑去重状态：data/watchdog_state.json {"retried": {"YYYY-MM-DD": [job_id]}}

用法：
    python3 discord_post_watchdog.py --check
    python3 discord_post_watchdog.py --mark <job_id>   # 记录今日已重跑
"""
import argparse
import json
import os
import sys
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo

HOME = os.path.expanduser("~")
BASE = os.path.join(HOME, "workspace/bot-ops")
DATA_DIR = os.path.join(BASE, "data")
ENV_FILE = os.path.join(HOME, "workspace/user/files/env.txt")
STATE_FILE = os.path.join(DATA_DIR, "watchdog_state.json")
UA = "bigtreesignal-watchdog/1.0"
ET = ZoneInfo("America/Toronto")

AI_CHANNEL = "1539140161491832842"      # #bigtreesignal_ai
SUMMARY_CHANNEL = "923449257711763466"  # 群日报/周报频道

WEEKDAYS = [0, 1, 2, 3, 4]  # Mon-Fri

# 每个项目最早检查时间(ET)——没到点不算缺失，只记 pending
CHECK_AFTER = {
    "funds-flow-daily": "17:00",
    "six-dim-compass-discord": "17:15",
    "ai-agents-daily-discord": "23:00",
    "signal-scorecard-weekly": "10:30",
    "options-scan-daily": "17:30",
    "subscription-signal-check": "22:15",
    "earnings-dividend-reminder": "09:30",
    "daily_summary(群日报)": "17:00",
    "weekly_summary(群周报)": "21:00",
}


def is_due(key):
    now_hm = datetime.now(ET).strftime("%H:%M")
    return now_hm >= CHECK_AFTER.get(key, "00:00")


def read_secret(name):
    with open(ENV_FILE) as f:
        for line in f:
            line = line.strip()
            if line.startswith(name + "="):
                return line.split("=", 1)[1].strip().strip("'\"")
    raise RuntimeError("%s not found in env.txt" % name)


def channel_has_today(channel_id, prefix, today, use_embed_title=False, limit=30):
    """频道最近消息里是否有今天(ET)以 prefix 开头的消息。返回 (True|False|None, 说明)。"""
    token = read_secret("DISCORD_BOT_TOKEN")
    req = urllib.request.Request(
        "https://discord.com/api/v10/channels/%s/messages?limit=%d" % (channel_id, limit),
        headers={"Authorization": "Bot " + token, "User-Agent": UA})
    try:
        msgs = json.loads(urllib.request.urlopen(req, timeout=30).read().decode())
    except Exception as e:
        return None, "Discord API 读取失败: %s" % e
    for m in msgs:
        ts = m.get("timestamp", "")
        try:
            msg_day = datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone(ET).date()
        except Exception:
            continue
        if msg_day != today:
            continue
        if use_embed_title:
            for emb in m.get("embeds", []) or []:
                if (emb.get("title") or "").startswith(prefix):
                    return True, m.get("id")
        else:
            if prefix in (m.get("content") or "")[:80]:
                return True, m.get("id")
    return False, "未找到"


def dm_job_ok(log_path, today):
    """DM 任务日志：文件当日有更新且尾部无 Traceback 算成功。"""
    if not os.path.exists(log_path):
        return False, "日志文件不存在"
    mtime_day = datetime.fromtimestamp(os.path.getmtime(log_path), tz=ET).date()
    if mtime_day != today:
        return False, "今日无运行记录"
    try:
        with open(log_path, encoding="utf-8", errors="replace") as f:
            tail = f.read()[-20000:]
    except Exception as e:
        return False, "日志读取失败: %s" % e
    if "Traceback" in tail:
        return False, "日志尾部有 Traceback"
    return True, "ok"


def memory_log_has_today(marker, today):
    """兜底证据：cron worker 每次运行都会在 ~/memory/YYYY-MM-DD.md 追加运行记录。
    任务脚本自身的日志文件若因空跑/日志路径变更等原因未更新，用 memory 日志核验。"""
    p = os.path.join(HOME, "memory", today.isoformat() + ".md")
    if not os.path.exists(p):
        return False
    try:
        with open(p, encoding="utf-8", errors="replace") as f:
            content = f.read()
    except Exception:
        return False
    return marker in content


def options_scan_expected(today):
    """期权扫描：当日有 alerts 才期望发帖；扫描 JSON 缺失返回 None。"""
    p = os.path.join(DATA_DIR, "options_scan_%s.json" % today.isoformat())
    if not os.path.exists(p):
        return None
    try:
        with open(p) as f:
            payload = json.load(f)
    except Exception:
        return None
    return bool(payload.get("alerts"))


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {"retried": {}}


def save_state(state):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--mark", default=None, help="记录某 job 今日已重跑")
    args = ap.parse_args()

    if args.mark:
        today_key = datetime.now(ET).date().isoformat()
        state = load_state()
        lst = state.setdefault("retried", {}).setdefault(today_key, [])
        if args.mark not in lst:
            lst.append(args.mark)
        save_state(state)
        print(json.dumps({"marked": args.mark, "date": today_key}, ensure_ascii=False))
        return 0

    today = datetime.now(ET).date()
    dow = today.weekday()
    day_key = today.isoformat()
    state = load_state()
    retried_today = set(state.get("retried", {}).get(day_key, []))

    retry, already, report_missing, ok, pending = [], [], [], [], []

    def note(job_id, found, reason, detail=""):
        if found:
            ok.append(job_id)
        elif job_id in retried_today:
            already.append({"job_id": job_id, "reason": reason})
        else:
            retry.append({"job_id": job_id, "reason": reason, "detail": detail})

    # ---- 频道帖 ----
    channel_checks = [
        ("funds-flow-daily", WEEKDAYS, AI_CHANNEL, "📊 资金面日报", False),
        ("six-dim-compass-discord", WEEKDAYS, AI_CHANNEL, "🧭 六维市场罗盘", False),
        ("ai-agents-daily-discord", WEEKDAYS, AI_CHANNEL, "🤖 AI Agent 每日观点", False),
        ("signal-scorecard-weekly", [0], AI_CHANNEL, "AI 信号成绩单", False),
    ]
    for job_id, days, ch, prefix, use_embed in channel_checks:
        if dow not in days:
            continue
        if not is_due(job_id):
            pending.append(job_id)
            continue
        found, info = channel_has_today(ch, prefix, today, use_embed)
        if found is None:
            report_missing.append({"job_id": job_id, "reason": "核验失败: %s" % info})
        else:
            note(job_id, found, "频道未找到今日'%s'" % prefix, "api_info=%s" % info)

    # 期权扫描：有 alerts 才期望发帖
    if dow in WEEKDAYS and is_due("options-scan-daily"):
        exp = options_scan_expected(today)
        if exp is None:
            note("options-scan-daily", False, "当日扫描 JSON 缺失或损坏")
        elif exp:
            found, info = channel_has_today(AI_CHANNEL, "【期权异动扫描】", today)
            if found is None:
                report_missing.append({"job_id": "options-scan-daily",
                                       "reason": "核验失败: %s" % info})
            else:
                note("options-scan-daily", found, "有异动但频道未找到今日帖子")
        else:
            ok.append("options-scan-daily(今日无异动，无需发帖)")

    # ---- DM 任务（日志核验） ----
    dm_checks = [
        ("subscription-signal-check", WEEKDAYS,
         os.path.join(BASE, "logs", "subscription_check.log"),
         "subscription-signal-check"),
        ("earnings-dividend-reminder", [0, 1, 2, 3, 4, 5, 6],
         os.path.join(BASE, "logs", "earnings_reminder.log"),
         "earnings-dividend-reminder"),
    ]
    for job_id, days, log_path, mem_marker in dm_checks:
        if dow not in days:
            continue
        if not is_due(job_id):
            pending.append(job_id)
            continue
        found, reason = dm_job_ok(log_path, today)
        if not found and memory_log_has_today(mem_marker, today):
            found, reason = True, "ok(memory 日志有当日运行记录)"
        note(job_id, found, "DM 任务异常: %s" % reason)

    # ---- bot 内建日报/周报（只检查） ----
    summary_checks = [
        ("daily_summary(群日报)", WEEKDAYS, SUMMARY_CHANNEL, "📋 今日重点总结", True),
        ("weekly_summary(群周报)", [5], SUMMARY_CHANNEL, "📋 本周重点总结", True),
    ]
    for name, days, ch, prefix, use_embed in summary_checks:
        if dow not in days:
            continue
        if not is_due(name):
            pending.append(name)
            continue
        # 群频道消息量大：只看最近 30 条会漏掉 16:00 的日报（2026-10-23 实测误报），放宽到 API 上限 100
        found, info = channel_has_today(ch, prefix, today, use_embed, limit=100)
        if found is None:
            report_missing.append({"name": name, "reason": "核验失败: %s" % info})
        elif not found:
            report_missing.append({"name": name,
                                   "reason": "频道未找到今日'%s'（bot 内建任务，无 cron 可重跑，需人工看）" % prefix})
        else:
            ok.append(name)

    result = {"date": day_key, "retry": retry, "already_retried": already,
              "report_only_missing": report_missing, "pending": pending, "ok": ok}
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
