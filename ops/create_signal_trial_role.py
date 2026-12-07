#!/usr/bin/env python3
"""创建「信号体验」身份组并在会员频道上设置只读覆盖.

只读 = allow VIEW_CHANNEL(1024) + deny SEND_MESSAGES(2048),
与「新人体验15天」组在会员频道上的覆盖完全一致.
幂等: 组已存在则复用, 覆盖重复打也无副作用.
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request

BASE = "https://discord.com/api/v10"
GUILD_ID = "895349295975370802"
ROLE_NAME = "信号体验"
ROLE_COLOR = 0x00BCD4  # cyan, 与年份组颜色区分

# 会员频道: 有付费组覆盖的 7 个频道, 全部给只读
CHANNELS = [
    "912366231112282172",   # 🌴树懒🦥fullversion小队🐮
    "923449257711763466",   # 🌲树懒🦥etf小队🐮
    "1010000153417097316",  # 5min-es-bot
    "1047984896964042762",  # 🌳树懒🦥信号实盘重点笔记🌲
    "1060050054741753916",  # 主要etf-4h和daily信号提醒(勿聊天)
    "1158238006600282144",  # 版块etf-daily-alert(勿聊天)
    "1212588320916377630",  # 个股-daily-alert(勿聊天)
]

ALLOW_VIEW = 1024   # VIEW_CHANNEL
DENY_SEND = 2048    # SEND_MESSAGES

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


def api(path, method="GET", payload=None):
    url = f"{BASE}{path}"
    data = json.dumps(payload).encode() if payload is not None else None
    last_wait = 1.0
    for _ in range(8):
        req = urllib.request.Request(
            url, data=data, method=method,
            headers={"Authorization": f"Bot {TOKEN}",
                     "Content-Type": "application/json",
                     "User-Agent": "bigtree-role-setup/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                raw = r.read()
                try:
                    return r.status, (json.loads(raw) if raw.strip() else {})
                except Exception:
                    return r.status, {}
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
    raise RuntimeError(f"still rate limited: {method} {path}")


def main():
    # 1. get-or-create role
    status, roles = api(f"/guilds/{GUILD_ID}/roles")
    assert status == 200, f"list roles failed: {status} {roles}"
    role = next((r for r in roles if r["name"] == ROLE_NAME), None)
    if role:
        print(f"role {ROLE_NAME!r} exists: id={role['id']}")
    else:
        status, role = api(
            f"/guilds/{GUILD_ID}/roles", method="POST",
            payload={"name": ROLE_NAME, "color": ROLE_COLOR,
                     "mentionable": False, "hoist": False,
                     "permissions": "0"})
        assert status in (200, 201), f"create role failed: {status} {role}"
        print(f"created role {ROLE_NAME!r}: id={role['id']}")
    role_id = role["id"]

    # 2. read-only overwrites on member channels
    ok, fail = 0, 0
    for ch_id in CHANNELS:
        status, body = api(
            f"/channels/{ch_id}/permissions/{role_id}", method="PUT",
            payload={"allow": str(ALLOW_VIEW), "deny": str(DENY_SEND),
                     "type": 0})  # type 0 = role, 1 = member
        if status in (200, 201, 204):
            ok += 1
            print(f"  overwrite ok: channel {ch_id}")
        else:
            fail += 1
            print(f"  overwrite FAILED: channel {ch_id}: {status} {body}")

    # 3. verify
    status, roles2 = api(f"/guilds/{GUILD_ID}/roles")
    assert any(r["id"] == role_id for r in roles2), "role missing after create!"
    print(f"\nDONE: role_id={role_id} overwrites ok={ok} fail={fail}")
    with open(os.path.expanduser(
            "~/workspace/bot-ops/signal_trial_role.json"), "w") as f:
        json.dump({"role_id": role_id, "name": ROLE_NAME,
                   "channels": CHANNELS}, f, indent=2)


if __name__ == "__main__":
    main()
