"""One-off: delete all GLOBAL application commands (they duplicate the guild copies).

Usage: python3 clear_global_commands.py [--dry-run]
"""
import json
import os
import sys
import urllib.parse
import urllib.request

API = "https://discord.com/api/v10"
UA = "BigTreeBot/1.0 (discord_admin_setup)"


def load_token():
    with open(os.path.expanduser("~/workspace/user/files/env.txt")) as f:
        for line in f:
            if line.startswith("DISCORD_BOT_TOKEN="):
                return line.split("=", 1)[1].strip()
    raise SystemExit("token not found")


def req(method, path, body=None):
    url = API + path
    data = json.dumps(body).encode() if body is not None else None
    r = urllib.request.Request(
        url, data=data, method=method,
        headers={"Authorization": f"Bot {TOKEN}",
                 "Content-Type": "application/json",
                 "User-Agent": UA},
    )
    proxy = os.environ.get("https_proxy") or os.environ.get("HTTPS_PROXY")
    opener = urllib.request.build_opener(
        urllib.request.ProxyHandler({"https": proxy})) if proxy else urllib.request.build_opener()
    try:
        with opener.open(r, timeout=30) as resp:
            raw = resp.read().decode()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(errors="replace")[:500]


TOKEN = load_token()
dry_run = "--dry-run" in sys.argv

st, me = req("GET", "/users/@me")
assert st == 200, f"GET /users/@me failed: {st} {me}"
app_id = me["id"]
print(f"app_id={app_id} bot={me.get('username')}")

st, cmds = req("GET", f"/applications/{app_id}/commands")
assert st == 200, f"GET global commands failed: {st} {cmds}"
print(f"global commands currently registered: {len(cmds)}")
for c in cmds[:5]:
    print("  -", c.get("name"))

if dry_run:
    print("dry-run: not deleting")
    sys.exit(0)

st, res = req("PUT", f"/applications/{app_id}/commands", [])
print(f"PUT [] -> {st} {res}")
if st == 200:
    print("OK: global commands cleared (client cache may take up to ~1h to drop the stale copies)")
else:
    sys.exit(1)
