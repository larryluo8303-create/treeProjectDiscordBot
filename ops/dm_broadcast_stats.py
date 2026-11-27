#!/usr/bin/env python3
"""DM 群发统计：已发送 / 已点击 ✅ / 转化率。只读，不修改任何状态。"""
import json, os
from datetime import datetime

BOT_OPS = os.path.expanduser("~/workspace/bot-ops")

def load(p, default):
    try:
        with open(p, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return default

state = load(os.path.join(BOT_OPS, "dm_broadcast_state.json"), {})
trial = load(os.path.expanduser("~/workspace/treeProjectDiscordBot/data/trial30.json"), {})

users = state.get("users", {})
sent = [uid for uid, v in users.items() if v.get("status") == "sent"]
opted_out = state.get("opted_out", [])
dm_closed = load(os.path.join(BOT_OPS, "dm_broadcast_dm_closed.json"), [])

claimed = trial.get("claimed", {})
clicked = [uid for uid, v in claimed.items() if v.get("role_granted")]

# 点击的人里，多少是这次 DM 群发带来的（via=button 且在 sent 名单里）
clicked_from_dm = [uid for uid in clicked if uid in sent]

print(f"DM 已发送: {len(sent)}")
print(f"退订(STOP): {len(opted_out)}")
print(f"DM 关闭(发不出去): {len(dm_closed)}")
print(f"点击 ✅ 开通试用: {len(clicked)}")
print(f"其中来自本次 DM 群发: {len(clicked_from_dm)}")
if sent:
    print(f"DM→点击转化率: {len(clicked_from_dm)/len(sent)*100:.1f}%")

# 每日发送量
daily = state.get("daily", {})
if daily:
    print("\n每日发送:")
    for d in sorted(daily)[-7:]:
        print(f"  {d}: {daily[d]}")
