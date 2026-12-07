#!/usr/bin/env python3
"""BigTree Discord：创建身份组「2024」并为 2024 年加入的成员添加。
只做这件事：建角色 + 批量加角色，不发消息、不动其他角色/频道。
幂等：角色已存在则复用；成员已有该角色则跳过。
用法: python3 discord_role_2024_assign.py
产出: ~/workspace/bot-ops/discord_role_2024_report.md + discord_role_2024_state.json
"""
import json, os, sys, time
import urllib.request, urllib.error

BASE = "https://discord.com/api/v10"
GUILD_ID = "895349295975370802"
ROLE_NAME = "2024"
ROLE_COLOR = 0xE67E22  # 橙色
STATE_PATH = os.path.expanduser("~/workspace/bot-ops/discord_role_2024_state.json")

TOKEN = None
with open(os.path.expanduser("~/workspace/user/files/env.txt")) as f:
    for line in f:
        line = line.strip()
        if line.startswith("DISCORD_BOT_TOKEN="):
            TOKEN = line.split("=", 1)[1].strip().strip('"').strip("'")
            break
if not TOKEN:
    print("ERROR: no DISCORD_BOT_TOKEN", file=sys.stderr); sys.exit(1)

def api(path, method="GET", body=None, max_retry=10):
    """REST 调用；429 按 retry_after 退避；5xx 重试."""
    url = f"{BASE}{path}"
    data = json.dumps(body).encode() if body is not None else None
    last_wait = 1.0
    for attempt in range(max_retry):
        req = urllib.request.Request(url, data=data, method=method,
            headers={"Authorization": f"Bot {TOKEN}",
                     "User-Agent": "bigTree-admin-role/1.0-2024",
                     "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status == 204:
                    return None
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429:
                try: eb = json.loads(e.read() or "{}")
                except Exception: eb = {}
                wait = float(eb.get("retry_after", last_wait))
                print(f"  [429] {method} {path} -> wait {wait:.1f}s", flush=True)
                time.sleep(wait + 0.5); last_wait = min(wait * 2, 60)
                continue
            if 500 <= e.code < 600:
                print(f"  [{e.code}] retry {method} {path}", flush=True)
                time.sleep(2 * (attempt + 1)); continue
            raise
    raise RuntimeError(f"rate limited exhausted: {method} {path}")

# 1. 检查/创建角色
print("[1/4] 获取角色列表...", flush=True)
roles = api(f"/guilds/{GUILD_ID}/roles")
role = next((r for r in roles if r["name"] == ROLE_NAME), None)
if role:
    role_id = role["id"]
    print(f"  角色「{ROLE_NAME}」已存在: id={role_id}，复用", flush=True)
else:
    print(f"  角色「{ROLE_NAME}」不存在，创建中...", flush=True)
    role = api(f"/guilds/{GUILD_ID}/roles", method="POST",
               body={"name": ROLE_NAME, "color": ROLE_COLOR,
                     "permissions": "0", "hoist": False, "mentionable": False})
    role_id = role["id"]
    print(f"  已创建: id={role_id}", flush=True)

# 2. 拉取全量成员
print("[2/4] 拉取全量成员...", flush=True)
members, after = [], "0"
while True:
    batch = api(f"/guilds/{GUILD_ID}/members?limit=1000&after={after}")
    if not batch: break
    members.extend(batch)
    after = batch[-1]["user"]["id"]
    print(f"  已取 {len(members)} ...", flush=True)
    if len(batch) < 1000: break

# 3. 筛选 2024 年加入、非机器人
targets, skipped_has = [], 0
for m in members:
    if m["user"].get("bot"):
        continue
    joined = m.get("joined_at") or ""
    if not joined.startswith("2024-"):
        continue
    if role_id in m.get("roles", []):
        skipped_has += 1
        continue
    targets.append(m["user"]["id"])
print(f"[3/4] 2024 年加入人类成员总数: {skipped_has + len(targets)}；"
      f"已拥有该角色 {skipped_has}；待添加 {len(targets)}", flush=True)

# 4. 逐个添加（节流 ~5 req/s）
print(f"[4/4] 开始逐个添加（节流）...", flush=True)
success, failed, failures = 0, 0, []
t0 = time.time()
MIN_GAP = 0.22  # 约 4.5 req/s
last = 0.0
for i, uid in enumerate(targets, 1):
    try:
        dt = time.time() - last
        if dt < MIN_GAP:
            time.sleep(MIN_GAP - dt)
        api(f"/guilds/{GUILD_ID}/members/{uid}/roles/{role_id}", method="PUT")
        last = time.time()
        success += 1
    except urllib.error.HTTPError as e:
        try: eb = e.read().decode()[:300]
        except Exception: eb = ""
        print(f"  [失败] uid={uid} code={e.code} {eb}", flush=True)
        failed += 1
        failures.append({"user_id": uid, "code": e.code, "detail": eb})
    if i % 100 == 0:
        print(f"  进度 {i}/{len(targets)} 成功={success} 失败={failed} "
              f"耗时={time.time()-t0:.0f}s", flush=True)

state = {"role_id": role_id, "role_name": ROLE_NAME,
         "total_2024_humans": skipped_has + len(targets),
         "success": success, "skipped_already": skipped_has,
         "failed": failed, "failures": failures,
         "elapsed_s": round(time.time() - t0)}
with open(STATE_PATH, "w") as f:
    json.dump(state, f, ensure_ascii=False, indent=2)

report = f"""# Discord 身份组「2024」创建与批量添加报告

- 执行时间：{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime())}（美东）
- 服务器：bigTreeSignal美股量化信号（895349295975370802）
- 角色：「{ROLE_NAME}」，ID `{role_id}`，颜色橙色(0xE67E22)，无额外权限，不可提及，不顶层展示

## 数据
- 2024 年加入的人类成员总数：{skipped_has + len(targets)}
- 成功添加：{success}
- 跳过（已有该角色）：{skipped_has}
- 失败：{failed}

## 失败名单
"""
if failures:
    for f_ in failures:
        report += f"- user_id={f_['user_id']} code={f_['code']} detail={f_['detail']}\n"
else:
    report += "无失败。\n"
with open(os.path.expanduser("~/workspace/bot-ops/discord_role_2024_report.md"), "w") as f:
    f.write(report)

print(f"[完成] 成功={success} 跳过={skipped_has} 失败={failed}", flush=True)
