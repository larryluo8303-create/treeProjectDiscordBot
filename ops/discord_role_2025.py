#!/usr/bin/env python3
"""Create Discord role "2025" and assign to all members who joined in 2025 (excluding bots).

Uses curl subprocess (Python urllib TLS fingerprint is blocked by Cloudflare 1010).
Token read from ~/workspace/user/files/env.txt, stored in a 0600 header file, never printed.
"""
import json, os, subprocess, time, datetime

GUILD_ID = "895349295975370802"
ROLE_NAME = "2025"
ROLE_COLOR = 0x3498DB
TARGET_YEAR = 2025
REPORT_PATH = os.path.expanduser("~/workspace/bot-ops/discord_role_2025_report.md")
PROGRESS_PATH = os.path.expanduser("~/workspace/bot-ops/discord_role_2025_progress.json")
HDR_FILE = "/tmp/discord_auth_hdr_2025"
BASE = "https://discord.com/api/v10"

def load_token():
    with open(os.path.expanduser("~/workspace/user/files/env.txt")) as f:
        for line in f:
            line = line.strip()
            if line.startswith("DISCORD_BOT_TOKEN="):
                return line.split("=", 1)[1].strip().strip('"').strip("'")
    raise SystemExit("DISCORD_BOT_TOKEN not found in env.txt")

TOKEN = load_token()
with open(HDR_FILE, "w") as f:
    f.write(f"Authorization: Bot {TOKEN}")
os.chmod(HDR_FILE, 0o600)
del TOKEN

def curl_json(method, path, payload=None):
    cmd = ["curl", "-s", "-w", "\n%{http_code}", "--max-time", "40",
           "-H", f"@{HDR_FILE}", "-H", "Content-Type: application/json",
           "-X", method]
    if payload is not None:
        cmd += ["-d", json.dumps(payload)]
    cmd.append(BASE + path)
    for attempt in range(10):
        p = subprocess.run(cmd, capture_output=True, text=True)
        body, _, code = p.stdout.rpartition("\n")
        code = code.strip()
        if code == "429":
            try:
                wait = float(json.loads(body or "{}").get("retry_after", 2)) + 0.5
            except Exception:
                wait = 5.0
            print(f"  429, sleeping {wait:.1f}s", flush=True)
            time.sleep(wait)
            continue
        if code.startswith("5") or code in ("", "000"):
            print(f"  network/5xx (http={code}), retry in 4s", flush=True)
            time.sleep(4)
            continue
        if code == "403":
            print(f"  403 (edge block?), retry in 10s", flush=True)
            time.sleep(10)
            continue
        return int(code), json.loads(body) if body.strip() else None
    raise RuntimeError(f"curl {method} {path} failed after retries")

def curl_status(method, path, payload=None):
    cmd = ["curl", "-s", "-o", "/dev/null", "-w", "%{http_code}", "--max-time", "40",
           "-H", f"@{HDR_FILE}", "-H", "Content-Type: application/json",
           "-X", method]
    if payload is not None:
        cmd += ["-d", json.dumps(payload)]
    cmd.append(BASE + path)
    for attempt in range(10):
        p = subprocess.run(cmd, capture_output=True, text=True)
        code = p.stdout.strip()
        if code == "429":
            time.sleep(3)
            continue
        if code in ("", "000") or code.startswith("5"):
            time.sleep(4)
            continue
        if code == "403":
            print(f"  403 (edge block?), retry in 10s", flush=True)
            time.sleep(10)
            continue
        return int(code)
    return -1

# 1. Check / create role
code, roles = curl_json("GET", f"/guilds/{GUILD_ID}/roles")
assert code == 200, f"GET roles -> {code}"
role = next((r for r in roles if r["name"] == ROLE_NAME), None)
if role:
    print(f"Role '{ROLE_NAME}' already exists: id={role['id']}", flush=True)
else:
    code, role = curl_json("POST", f"/guilds/{GUILD_ID}/roles",
                           {"name": ROLE_NAME, "color": ROLE_COLOR,
                            "mentionable": False, "hoist": False})
    assert code in (200, 201), f"POST role -> {code}"
    print(f"Created role '{ROLE_NAME}': id={role['id']}", flush=True)
ROLE_ID = role["id"]

# 2. Paginate all members
members = []
after = "0"
while True:
    code, batch = curl_json("GET", f"/guilds/{GUILD_ID}/members?limit=1000&after={after}")
    assert code == 200, f"GET members -> {code}"
    if not batch:
        break
    members.extend(batch)
    after = batch[-1]["user"]["id"]
    print(f"  fetched {len(members)} members...", flush=True)
    if len(batch) < 1000:
        break
print(f"Total members fetched: {len(members)}", flush=True)

# 3. Filter joined in 2025, non-bots
targets = []
skipped_have_role = 0
for m in members:
    user = m["user"]
    if user.get("bot"):
        continue
    ja = m.get("joined_at", "")
    if ja.startswith(str(TARGET_YEAR) + "-"):
        if ROLE_ID in (m.get("roles") or []):
            skipped_have_role += 1
        else:
            targets.append(user["id"])
print(f"2025-join human members: {len(targets) + skipped_have_role}; "
      f"already have role: {skipped_have_role}; to add: {len(targets)}", flush=True)

# 4. Add role, ~2/s
added = 0
failed = []
for i, uid in enumerate(targets):
    code = curl_status("PUT", f"/guilds/{GUILD_ID}/members/{uid}/roles/{ROLE_ID}")
    if code in (200, 201, 204):
        added += 1
    else:
        failed.append({"user_id": uid, "http": code})
        print(f"  FAILED {uid}: HTTP {code}", flush=True)
    if (i + 1) % 100 == 0:
        print(f"  progress: {i + 1}/{len(targets)}", flush=True)
    with open(PROGRESS_PATH, "w") as f:
        json.dump({"added": added, "processed": i + 1, "total": len(targets),
                   "failed": len(failed)}, f)
    time.sleep(0.5)

# 5. Report
lines = [
    "# 「2025」身份组分配报告",
    "",
    f"- 生成时间: {datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=-4))).strftime('%Y-%m-%d %H:%M EDT')}",
    f"- 角色: 2025 (id={ROLE_ID})",
    f"- 扫描成员总数: {len(members)}",
    f"- 2025 年加入的人类成员: {len(targets) + skipped_have_role}",
    f"- 已有该角色（跳过）: {skipped_have_role}",
    f"- 本次成功添加: {added}",
    f"- 失败: {len(failed)}",
    "",
]
if failed:
    lines.append("## 失败名单")
    for x in failed:
        lines.append(f"- {x['user_id']}: HTTP {x['http']}")
else:
    lines.append("## 失败名单\n\n无。")
with open(REPORT_PATH, "w") as f:
    f.write("\n".join(lines) + "\n")
os.remove(HDR_FILE)
print(f"DONE: added={added} failed={len(failed)} skipped={skipped_have_role}", flush=True)
