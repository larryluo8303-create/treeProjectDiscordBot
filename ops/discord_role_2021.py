#!/usr/bin/env python3
"""Create Discord role '2021' and assign all 2021 human joiners. Read-only except role create + role PUTs."""
import json, time, os, requests, datetime

BASE = "https://discord.com/api/v10"
GUILD = "895349295975370802"
ROLE_NAME = "2021"
COLOR = 0x1ABC9C

token = None
with open(os.path.expanduser("~/workspace/user/files/env.txt")) as f:
    for line in f:
        if line.startswith("DISCORD_BOT_TOKEN="):
            token = line.split("=", 1)[1].strip().strip('"').strip("'")
assert token, "token missing"

s = requests.Session()
s.headers.update({"Authorization": "Bot " + token, "Content-Type": "application/json"})

def req(method, path, **kw):
    while True:
        try:
            r = s.request(method, BASE + path, timeout=30, **kw)
        except requests.RequestException as e:
            print(f"network error {e}, retry in 5s", flush=True)
            time.sleep(5)
            continue
        if r.status_code == 429:
            wait = float(r.headers.get("Retry-After", "2"))
            print(f"429, sleeping {wait}s", flush=True)
            time.sleep(wait + 0.5)
            continue
        return r

# 1. role
roles = req("GET", f"/guilds/{GUILD}/roles")
roles.raise_for_status()
role = next((x for x in roles.json() if x["name"] == ROLE_NAME), None)
if role:
    print(f"role '{ROLE_NAME}' already exists: {role['id']}", flush=True)
else:
    r = req("POST", f"/guilds/{GUILD}/roles",
            json={"name": ROLE_NAME, "color": COLOR, "mentionable": False, "hoist": False})
    r.raise_for_status()
    role = r.json()
    print(f"created role '{ROLE_NAME}': {role['id']}", flush=True)
role_id = role["id"]

# 2. members
members = []
after = "0"
while True:
    r = req("GET", f"/guilds/{GUILD}/members", params={"limit": 1000, "after": after})
    r.raise_for_status()
    batch = r.json()
    if not batch:
        break
    members.extend(batch)
    after = batch[-1]["user"]["id"]
    print(f"fetched {len(members)} members...", flush=True)
print(f"total members: {len(members)}", flush=True)

# 3. filter 2021 human joiners
targets = [m for m in members
           if m.get("joined_at", "").startswith("2021-") and not m["user"].get("bot")]
print(f"2021 human joiners: {len(targets)}", flush=True)

# 4. assign
ok = skipped = 0
failed = []
for i, m in enumerate(targets, 1):
    uid = m["user"]["id"]
    if role_id in m.get("roles", []):
        skipped += 1
        continue
    r = req("PUT", f"/guilds/{GUILD}/members/{uid}/roles/{role_id}")
    if r.status_code in (200, 201, 204):
        ok += 1
    else:
        failed.append({"user_id": uid, "username": m["user"].get("username"),
                       "status": r.status_code, "body": r.text[:200]})
    if i % 100 == 0:
        print(f"progress {i}/{len(targets)} ok={ok} skipped={skipped} failed={len(failed)}", flush=True)
    time.sleep(0.25)

report = f"""# Discord 身份组「2021」执行报告

- 执行时间：{datetime.datetime.now(datetime.timezone.utc).isoformat()} UTC
- 服务器：bigTreeSignal美股量化信号 (895349295975370802)
- 角色「2021」ID：{role_id}
- 全服务器成员总数：{len(members)}
- 2021 年加入的人类成员总数：{len(targets)}
- 成功添加：{ok}
- 跳过（已有该角色）：{skipped}
- 失败：{len(failed)}
"""
if failed:
    report += "\n## 失败名单\n" + "\n".join(
        f"- {f['username']} ({f['user_id']}): HTTP {f['status']} {f['body']}" for f in failed)
with open(os.path.expanduser("~/workspace/bot-ops/discord_role_2021_report.md"), "w") as f:
    f.write(report)
print("REPORT DONE", flush=True)
print(f"SUMMARY total={len(targets)} ok={ok} skipped={skipped} failed={len(failed)}", flush=True)
