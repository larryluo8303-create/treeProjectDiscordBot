#!/usr/bin/env python3
"""BigTree Discord 「免费试用一个月」推广 DM 群发脚本.

只做一件事：把推广文案私信发给全服非付费成员. 不动服务器任何东西,
不在任何频道发消息.

================================================================
DM 文案（v3: 点击 ✅ 按钮即开通, 终稿用户已审）:
----------------------------------------------------------------
Hi {name},我是 bigTreeSignal 的小助手🌲

🎉 为期一个月的免费信号体验活动开始了!

bigTreeSignal ETF 信号(TradingView invite-only 指标)+ 会员频道完整内容,
**免费体验 30 天**.

想参加?点击下面的 ✅ 按钮,自动为你开通.

说明:每人终身只能参加一次,现有付费会员已自动排除.

不想再收到这类推广消息?直接回复 STOP,我就不再打扰你.
----------------------------------------------------------------
消息带 ✅ 报名按钮(custom_id=trial_join), 点击后 bot 端 trial_cog
即时发放「信号体验」组并开始 30 天计时.
================================================================

用法:
  python3 dm_broadcast.py --dry-run            # 试运行:只打印前5条文案+统计,不真发
  python3 dm_broadcast.py --refresh-members    # 先重拉全量成员名单再跑
  python3 dm_broadcast.py --limit 20           # 只发20条(测试用)
  python3 dm_broadcast.py                      # 正式跑(断点续跑,幂等)

退订说明:
  用户在 DM 里回复 STOP/退订 由 bot 端 trial_cog 监听并写入本脚本的
  state 文件(opted_out 名单). 本脚本每次发送前都会检查该名单,已退订
  的用户自动跳过. 也可直接调用本文件的 mark_opt_out(user_id) 标记.

产出:
  ~/workspace/bot-ops/dm_broadcast_state.json      状态(断点续跑)
  ~/workspace/bot-ops/dm_broadcast_members.json    成员名单缓存
  ~/workspace/bot-ops/dm_broadcast_dm_closed.json  DM被关闭的用户名单(走群公告补)
"""

import argparse
import datetime as dt
import json
import os
import random
import sys
import time
import urllib.error
import urllib.request

BASE = "https://discord.com/api/v10"
GUILD_ID = "895349295975370802"

# 付费组 role id(快照核实): 懒人🌴 57人 / 懒人etf🌲 108人
PAID_ROLE_IDS = {"1445447888439349319", "1445448090227179711"}

BOT_OPS = os.path.expanduser("~/workspace/bot-ops")
STATE_FILE = os.path.join(BOT_OPS, "dm_broadcast_state.json")
MEMBERS_FILE = os.path.join(BOT_OPS, "dm_broadcast_members.json")
DM_CLOSED_FILE = os.path.join(BOT_OPS, "dm_broadcast_dm_closed.json")

DM_GAP_MIN, DM_GAP_MAX = 8.0, 12.0   # 每条 DM 间隔(秒,随机)
DAILY_CAP = 400                       # 每天上限

TOKEN = None
with open(os.path.expanduser("~/workspace/user/files/env.txt")) as f:
    for line in f:
        line = line.strip()
        if line.startswith("DISCORD_BOT_TOKEN="):
            TOKEN = line.split("=", 1)[1].strip()
            break
if not TOKEN:
    print("ERROR: no DISCORD_BOT_TOKEN", file=sys.stderr)
    sys.exit(1)


TRIAL_JOIN_BUTTON_ID = "trial_join"


def build_dm_text(name: str) -> str:
    """推广文案(v3: 点击 ✅ 即开通, 终稿用户已审).
    与 bot/trial_cog.py 的 TRIAL30_PROMO_TEMPLATE 逐字同步, 改文案两边一起改."""
    return (
        f"Hi {name},我是 bigTreeSignal 的小助手🌲\n"
        f"\n"
        f"🎉 为期一个月的免费信号体验活动开始了!\n"
        f"\n"
        f"bigTreeSignal ETF 信号(TradingView invite-only 指标)+ 会员频道完整内容,"
        f"**免费体验 30 天**.\n"
        f"\n"
        f"📺 信号使用教程:https://www.youtube.com/watch?v=uykQwiDW55k\n"
        f"\n"
        f"想参加?点击下面的 ✅ 按钮,自动为你开通.\n"
        f"\n"
        f"说明:每人终身只能参加一次,现有付费会员已自动排除.\n"
        f"\n"
        f"不想再收到这类推广消息?直接回复 STOP,我就不再打扰你."
    )


def build_dm_components():
    """报名按钮组件(与 bot 端 trial_cog 的 custom_id 对齐)."""
    return [{
        "type": 1,  # action row
        "components": [{
            "type": 2,  # button
            "style": 1,  # primary
            "label": "✅ 我要参加免费试用",
            "custom_id": TRIAL_JOIN_BUTTON_ID,
        }],
    }]


class RateLimited(Exception):
    pass


def api(path, params="", method="GET", payload=None):
    """带 429 退避的 REST 调用. 返回 (status, body)."""
    url = f"{BASE}{path}{params}"
    data = json.dumps(payload).encode() if payload is not None else None
    last_wait = 1.0
    for _ in range(8):
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Authorization": f"Bot {TOKEN}",
                     "Content-Type": "application/json",
                     "User-Agent": "bigTree-dm-broadcast/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            body = {}
            try:
                body = json.loads(e.read() or "{}")
            except Exception:
                pass
            if e.code == 429:
                wait = float(body.get("retry_after", last_wait))
                print(f"  [429] wait {wait:.1f}s {method} {path}", flush=True)
                time.sleep(wait + 0.5)
                last_wait = min(wait * 2, 60)
                continue
            return e.code, body
    raise RateLimited(f"still rate limited: {method} {path}")


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
            assert isinstance(st, dict)
    except (FileNotFoundError, json.JSONDecodeError, AssertionError, OSError):
        st = {}
    # 归一化: 缺键补默认, 避免残缺 state 文件导致 KeyError
    st.setdefault("users", {})
    st.setdefault("opted_out", [])
    st.setdefault("daily", {})
    return st


def reload_merge(st):
    """重读磁盘 state 并与内存中的本轮进度合并.

    trial_cog 的 STOP 监听会并发往同一 state 文件写 opted_out
    (read-modify-write). 直接 save_state 会覆盖丢掉那条退订记录,
    导致已退订用户仍收到 DM. 每次落盘前先合并: opted_out 取并集,
    users/daily 以本轮内存进度优先(键冲突时内存胜).
    """
    fresh = load_state()
    merged = {
        "users": dict(fresh.get("users", {})),
        "opted_out": sorted(set(fresh.get("opted_out", []))
                            | set(st.get("opted_out", []))),
        "daily": dict(fresh.get("daily", {})),
    }
    merged["users"].update(st.get("users", {}))
    merged["daily"].update(st.get("daily", {}))
    return merged


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1)
    os.replace(tmp, STATE_FILE)


def mark_opt_out(user_id):
    """标记退订(供 trial_cog 的 STOP 监听调用,bot 与脚本共享此 state 文件)."""
    st = load_state()
    uid = str(user_id)
    if uid not in st["opted_out"]:
        st["opted_out"].append(uid)
    st["users"].setdefault(uid, {})["status"] = "opted_out"
    save_state(st)
    print(f"opt_out marked: {uid}")


def fetch_all_members():
    """分页拉全量成员,缓存到 MEMBERS_FILE. 返回成员列表."""
    members, after = [], "0"
    while True:
        status, batch = api("/guilds/" + GUILD_ID + "/members",
                            params=f"?limit=1000&after={after}")
        if status != 200 or not batch:
            break
        members.extend(batch)
        after = batch[-1]["user"]["id"]
        print(f"  已取 {len(members)} ...", flush=True)
        if len(batch) < 1000:
            break
    slim = []
    for m in members:
        u = m["user"]
        slim.append({
            "id": u["id"],
            "username": u.get("username", ""),
            "nick": m.get("nick") or "",
            "bot": bool(u.get("bot")),
            "roles": m.get("roles", []),
            "joined_at": m.get("joined_at", ""),
        })
    tmp = MEMBERS_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                   "count": len(slim), "members": slim},
                  f, ensure_ascii=False)
    os.replace(tmp, MEMBERS_FILE)
    return slim


def load_members(refresh=False):
    if refresh or not os.path.exists(MEMBERS_FILE):
        print("拉取全量成员名单...", flush=True)
        return fetch_all_members()
    with open(MEMBERS_FILE, encoding="utf-8") as f:
        return json.load(f)["members"]


def display_name(m):
    return m.get("nick") or m.get("username") or "朋友"


def build_targets(members, st):
    """筛出待发送名单:去机器人/付费组/已发送/DM已关闭/已退订.

    dm_closed 是永久失败(对方关了陌生人私信), 下次不再重试,
    免得浪费 API 配额和 8-12s 间隔. 瞬时失败(failed/rate_fail/
    channel_error_*) 保留, 下次运行自动重试.
    """
    opted = set(st.get("opted_out", []))
    targets, skipped = [], {"bot": 0, "paid": 0, "sent": 0,
                            "dm_closed": 0, "opted_out": 0}
    for m in members:
        uid = m["id"]
        if m["bot"]:
            skipped["bot"] += 1
            continue
        if PAID_ROLE_IDS & set(m["roles"]):
            skipped["paid"] += 1
            continue
        if uid in opted:
            skipped["opted_out"] += 1
            continue
        status = st.get("users", {}).get(uid, {}).get("status")
        if status == "sent":
            skipped["sent"] += 1
            continue
        if status == "dm_closed":
            skipped["dm_closed"] += 1
            continue
        targets.append(m)
    return targets, skipped


def send_dm(user_id, text):
    """发一条 DM. 返回 (ok, reason): ok / dm_closed / rate_fail / error."""
    status, ch = api("/users/@me/channels", method="POST",
                     payload={"recipient_id": str(user_id)})
    if status == 403:
        return False, "dm_closed"
    if status not in (200, 201) or not isinstance(ch, dict) or "id" not in ch:
        return False, f"channel_error_{status}"
    try:
        status2, _ = api(f"/channels/{ch['id']}/messages", method="POST",
                         payload={"content": text,
                                  "components": build_dm_components()})
    except RateLimited:
        return False, "rate_fail"
    if status2 in (200, 201):
        return True, "ok"
    if status2 == 403:
        return False, "dm_closed"
    return False, f"send_error_{status2}"


def today_str():
    """当天日期(美东自然日). 每天 400 条上限按美东午夜重置.

    注意: 之前用的是 UTC 日期, 会在美东 20:00(夏令时) 提前重置,
    导致 24 小时内实际可发 800 条. 已改为 America/Toronto."""
    try:
        from zoneinfo import ZoneInfo
        tz = ZoneInfo("America/Toronto")
    except Exception:
        tz = dt.timezone(dt.timedelta(hours=-4))  # 兜底: EDT
    return dt.datetime.now(tz).strftime("%Y-%m-%d")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="试运行,不真发")
    ap.add_argument("--refresh-members", action="store_true")
    ap.add_argument("--limit", type=int, default=0, help="最多发 N 条(0=不限)")
    args = ap.parse_args()

    members = load_members(refresh=args.refresh_members)
    st = load_state()
    targets, skipped = build_targets(members, st)

    print(f"成员总数 {len(members)}, 待发送 {len(targets)}, "
          f"跳过{skipped}")

    if args.dry_run:
        print("\n--- 文案预览(前5条) ---")
        for m in targets[:5]:
            print(f"[{m['id']}] {display_name(m)}:")
            print(build_dm_text(display_name(m)))
            print("---")
        print(f"\n干跑统计: 待发送 {len(targets)} 条, "
              f"按每天 {DAILY_CAP} 条约需 "
              f"{(len(targets) + DAILY_CAP - 1) // DAILY_CAP} 天发完.")
        return

    sent_today = st["daily"].get(today_str(), 0)
    dm_closed, n_sent = [], 0
    for m in targets:
        if args.limit and n_sent >= args.limit:
            break
        if sent_today >= DAILY_CAP:
            print(f"今日已达上限 {DAILY_CAP} 条,明天继续(断点已保存).")
            break
        uid = m["id"]
        st = reload_merge(st)  # 拿最新退订名单(并发写入不丢失)
        if uid in st.get("opted_out", []):  # 发送间隙被退订
            continue
        ok, reason = send_dm(uid, build_dm_text(display_name(m)))
        now = dt.datetime.now(dt.timezone.utc).isoformat()
        if ok:
            st["users"][uid] = {"status": "sent", "ts": now}
            sent_today += 1
            n_sent += 1
        elif reason == "dm_closed":
            st["users"][uid] = {"status": "dm_closed", "ts": now}
            dm_closed.append(uid)
        else:
            st["users"][uid] = {"status": "failed", "reason": reason,
                               "ts": now}
            print(f"  发送失败 {uid}: {reason},继续下一条", flush=True)
        st["daily"][today_str()] = sent_today
        st = reload_merge(st)  # 落盘前再合并一次, 防止覆盖并发退订
        save_state(st)
        if (n_sent + len(dm_closed)) % 20 == 0:
            print(f"  进度: 已发 {n_sent}, DM关闭 {len(dm_closed)}, "
                  f"今日 {sent_today}/{DAILY_CAP}", flush=True)
        time.sleep(random.uniform(DM_GAP_MIN, DM_GAP_MAX))

    # DM 关闭名单落盘(走群公告补)
    if dm_closed or os.path.exists(DM_CLOSED_FILE):
        try:
            with open(DM_CLOSED_FILE, encoding="utf-8") as f:
                prev = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            prev = []
        merged = sorted(set(prev) | set(dm_closed))
        with open(DM_CLOSED_FILE, "w", encoding="utf-8") as f:
            json.dump(merged, f)
        print(f"DM关闭用户累计 {len(merged)} 人 -> {DM_CLOSED_FILE}")

    print(f"本轮完成: 成功 {n_sent}, DM关闭 {len(dm_closed)}, "
          f"今日累计 {sent_today}/{DAILY_CAP}")


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "mark_opt_out" and len(sys.argv) == 3:
        mark_opt_out(sys.argv[2])
    else:
        main()
