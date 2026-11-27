#!/usr/bin/env python3
"""查询 Discord 邀请码 GHXH9Xw6rn 的当前 uses，并与推广基线对比.

只读：单次 GET /invites/{code}，429 按 retry-after 退避.
用法: python3 check_invite_uses.py
  产出: JSON {code, current_uses, baseline_uses, new_invites, checked_at}
基线文件: ~/workspace/bot-ops/invite_GHXH9Xw6rn_baseline.json
"""
import json, os, sys, time
import urllib.request, urllib.error
from datetime import datetime, timezone, timedelta

BASE = "https://discord.com/api/v10"
TOKEN = None
with open(os.path.expanduser("~/workspace/user/files/env.txt")) as f:
    for line in f:
        line = line.strip()
        if line.startswith("DISCORD_BOT_TOKEN="):
            TOKEN = line.split("=", 1)[1].strip().strip('"').strip("'")
            break
if not TOKEN:
    print("ERROR: no DISCORD_BOT_TOKEN", file=sys.stderr); sys.exit(1)

CODE = "GHXH9Xw6rn"
GUILD_ID = "895349295975370802"
BASELINE_PATH = os.path.expanduser("~/workspace/bot-ops/invite_GHXH9Xw6rn_baseline.json")

def api_get(path):
    url = f"{BASE}{path}"
    for attempt in range(6):
        req = urllib.request.Request(url, method="GET",
            headers={"Authorization": f"Bot {TOKEN}", "User-Agent": "bigTree-invite-check/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                wait = float(e.headers.get("Retry-After", "5")) + 1
                time.sleep(min(wait, 120)); continue
            if e.code in (500, 502, 503, 504) and attempt < 5:
                time.sleep(3 * (attempt + 1)); continue
            print(f"ERROR: HTTP {e.code} on {path}", file=sys.stderr); sys.exit(1)
    print("ERROR: rate limited repeatedly", file=sys.stderr); sys.exit(1)

inv = None
for it in api_get(f"/guilds/{GUILD_ID}/invites"):
    if it.get("code") == CODE:
        inv = it
        break
if inv is None:
    print(f"ERROR: invite {CODE} not found in guild invites", file=sys.stderr); sys.exit(1)
current_uses = inv.get("uses")
if current_uses is None:
    print("ERROR: invite entry has no 'uses'", file=sys.stderr); sys.exit(1)

baseline_uses = None
if os.path.exists(BASELINE_PATH):
    with open(BASELINE_PATH) as f:
        baseline_uses = json.load(f).get("baseline_uses")

toronto = timezone(timedelta(hours=-4))
out = {
    "code": CODE,
    "current_uses": current_uses,
    "baseline_uses": baseline_uses,
    "new_invites": (current_uses - baseline_uses) if baseline_uses is not None else None,
    "checked_at": datetime.now(toronto).isoformat(timespec="seconds"),
}
print(json.dumps(out, ensure_ascii=False))
