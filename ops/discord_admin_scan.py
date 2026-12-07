#!/usr/bin/env python3
"""BigTree Discord 服务器只读扫描（管理分组计划用）.
全程只读：仅 GET，不发帖、不创建、不修改。
用法: python3 discord_admin_scan.py
  产出: ~/workspace/bot-ops/discord_admin_snapshot.json
"""
import json, os, re, sys, time
import urllib.request, urllib.error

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

GUILD_ID = "895349295975370802"

CH_TYPE = {0: "text", 2: "voice", 4: "category", 5: "news",
           10: "news_thread", 11: "public_thread", 12: "private_thread",
           13: "stage", 15: "forum", 16: "media"}

class RateLimited(Exception):
    pass

def api(path, params="", method="GET"):
    """GET 只读调用；429 按 retry-after 退避，5xx 重试 3 次."""
    url = f"{BASE}{path}{params}"
    last_wait = 1.0
    for attempt in range(8):
        req = urllib.request.Request(url, method=method,
            headers={"Authorization": f"Bot {TOKEN}", "User-Agent": "bigTree-admin-scan/1.0"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try: body = json.loads(e.read() or "{}")
                except Exception: body = {}
                wait = float(body.get("retry_after", last_wait))
                print(f"  [429] wait {wait:.1f}s retry {path}", flush=True)
                time.sleep(wait + 0.5); last_wait = min(wait * 2, 60)
                continue
            if 500 <= e.code < 600:
                print(f"  [{e.code}] retry {path}", flush=True)
                time.sleep(2 * (attempt + 1)); continue
            raise
    raise RateLimited(f"still rate limited: {path}")

t0 = time.time()
def elapsed(): return f"{time.time()-t0:.0f}s"

print(f"[{elapsed()}] 1/4 guild 基本信息...", flush=True)
my_guilds = api("/users/@me/guilds")
guild = api(f"/guilds/{GUILD_ID}", params="?with_counts=true")
print(f"  guild: {guild.get('name')} (id={guild.get('id')}), "
      f"approx_members={guild.get('approximate_member_count')}, presences={guild.get('approximate_presence_count')}", flush=True)
print(f"  bot 所在服务器数: {len(my_guilds)}; 目标 guild 在列表: {any(g['id']==GUILD_ID for g in my_guilds)}", flush=True)

print(f"[{elapsed()}] 2/4 频道 + 角色...", flush=True)
channels = api(f"/guilds/{GUILD_ID}/channels")
roles = api(f"/guilds/{GUILD_ID}/roles")
role_by_id = {r["id"]: r["name"] for r in roles}

print(f"[{elapsed()}] 3/4 成员分页拉取 (limit=1000)...", flush=True)
members = []
after = "0"
while True:
    batch = api(f"/guilds/{GUILD_ID}/members", params=f"?limit=1000&after={after}")
    if not batch: break
    members.extend(batch)
    after = batch[-1]["user"]["id"]
    print(f"  已取 {len(members)} ... ({elapsed()})", flush=True)
    if len(batch) < 1000: break

print(f"[{elapsed()}] 4/4 统计...", flush=True)
humans = sum(1 for m in members if not m["user"].get("bot"))
bots = len(members) - humans

role_counts = {}
no_role = 0
for m in members:
    rids = m.get("roles", [])
    if not rids: no_role += 1
    for rid in rids:
        role_counts[rid] = role_counts.get(rid, 0) + 1

role_dist = sorted(
    [{"role_id": rid, "name": role_by_id.get(rid, "(已删除角色)"), "count": c}
     for rid, c in role_counts.items()],
    key=lambda x: -x["count"])[:30]

TRIAL_ROLE_ID = "1553533226142924910"
trial_members = [m for m in members if TRIAL_ROLE_ID in m.get("roles", [])]
lazy_roles = [r for r in roles if re.match(r"^懒人.*\d", r["name"])]
lazy_info = [{"role_id": r["id"], "name": r["name"],
              "count": role_counts.get(r["id"], 0)} for r in lazy_roles]

cat_names = {c["id"]: c["name"] for c in channels if c["type"] == 4}
chan_list = []
for c in channels:
    if c["type"] in (10, 11, 12):  # 跳过 thread，归档无意义
        continue
    ow = []
    for p in c.get("permission_overwrites", []):
        name = (role_by_id.get(p["id"], f"用户{p['id']}") if p["type"] == 0
                else f"用户{p['id']}")
        ow.append({"id": p["id"], "type": "role" if p["type"] == 0 else "member",
                   "name": name, "allow": p["allow"], "deny": p["deny"]})
    chan_list.append({"id": c["id"], "name": c["name"],
                      "type": CH_TYPE.get(c["type"], str(c["type"])),
                      "category": cat_names.get(c.get("parent_id"), "") if c.get("parent_id") else "",
                      "position": c.get("position"),
                      "overwrites": ow})

def find_channels(*names):
    return [{"id": c["id"], "name": c["name"], "type": c["type"],
             "category": c["category"],
             "overwrites": c["overwrites"]}
            for c in chan_list
            if any(n.lower() in c["name"].lower() for n in names)]

snapshot = {
    "scanned_at": time.strftime("%Y-%m-%d %H:%M:%S EDT"),
    "guild": {"id": guild.get("id"), "name": guild.get("name"),
              "approx_member_count": guild.get("approximate_member_count"),
              "approx_presence_count": guild.get("approximate_presence_count"),
              "member_list_fetched": len(members),
              "humans": humans, "bots": bots, "no_role_members": no_role},
    "channel_count": len(chan_list),
    "channels": chan_list,
    "role_count": len(roles),
    "roles": [{"id": r["id"], "name": r["name"], "position": r["position"],
               "color": r["color"], "count": role_counts.get(r["id"], 0)}
              for r in sorted(roles, key=lambda r: -r["position"])],
    "role_distribution_top30": role_dist,
    "trial_role": {"id": TRIAL_ROLE_ID, "name": role_by_id.get(TRIAL_ROLE_ID),
                   "count": len(trial_members)},
    "lazy_cohort_roles": lazy_info,
    "key_channels": {
        "fullversion": find_channels("fullversion", "full version"),
        "etf": find_channels("etf"),
        "bigtreesignal_ai": find_channels("bigtreesignal"),
        "jintao": [],
    },
}

out = os.path.expanduser("~/workspace/bot-ops/discord_admin_snapshot.json")
with open(out, "w") as f:
    json.dump(snapshot, f, ensure_ascii=False, indent=1)
print(f"[{elapsed()}] 完成: {out}", flush=True)
print(f"  成员: {len(members)} (人类 {humans} / 机器 {bots}), 无角色 {no_role}, "
      f"体验15天 {len(trial_members)}, 懒人组 {len(lazy_info)} 个, 频道 {len(chan_list)}, 角色 {len(roles)}", flush=True)
