#!/usr/bin/env python3
"""Create the opt-in promo-notify role and seed it from the trial role.

Owner approved 2026-11-11: create a NEW role "🔔活动通知" (no permissions,
pure marker), copy all current members of the trial role 信号体验
(1561038127412551725) into it, and print the new role id so the caller can
write it into env.txt as PROMO_NOTIFY_ROLE_IDS and restart the bot.

REST-only (httpx, trust_env proxy from the current shell). Token is read
from ~/workspace/user/files/env.txt and never printed.
"""
from __future__ import annotations

import os
import sys
import time

import httpx

GUILD_ID = "895349295975370802"
TRIAL_ROLE_ID = "1561038127412551725"
NEW_ROLE_NAME = "🔔活动通知"
ENV_PATH = os.path.expanduser("~/workspace/user/files/env.txt")
AUDIT_REASON = "Owner approved 2026-11-11: promo notify opt-in role"


def load_token() -> str:
    with open(ENV_PATH, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            if key.strip() in ("DISCORD_BOT_TOKEN", "DISCORD_TOKEN", "BOT_TOKEN"):
                return value.strip().strip('"').strip("'")
    raise SystemExit("bot token key not found in env file")


def req(client: httpx.Client, method: str, path: str, **kw) -> httpx.Response:
    for attempt in range(5):
        resp = client.request(method, path, **kw)
        if resp.status_code == 429:
            wait = float(resp.json().get("retry_after", 2))
            print(f"  429 rate limited, wait {wait}s")
            time.sleep(wait + 0.5)
            continue
        return resp
    return resp


def all_members(client: httpx.Client) -> list[dict]:
    members: list[dict] = []
    after = "0"
    while True:
        resp = req(client, "GET", f"/guilds/{GUILD_ID}/members",
                   params={"limit": 1000, "after": after})
        resp.raise_for_status()
        batch = resp.json()
        if not batch:
            break
        members.extend(batch)
        after = batch[-1]["user"]["id"]
        if len(batch) < 1000:
            break
    return members


def main() -> None:
    # The shell NO_PROXY contains bracketed IPv6 ([::1]) which httpx cannot
    # parse (same pitfall the restart script works around). Sanitize it.
    os.environ["NO_PROXY"] = "localhost,127.0.0.1"
    os.environ["no_proxy"] = "localhost,127.0.0.1"
    token = load_token()
    headers = {
        "Authorization": f"Bot {token}",
        "User-Agent": "BigTreeBot/1.0",
        "X-Audit-Log-Reason": AUDIT_REASON,
    }
    with httpx.Client(base_url="https://discord.com/api/v10", headers=headers,
                      trust_env=True, timeout=30) as client:
        # 1) find or create the role
        resp = req(client, "GET", f"/guilds/{GUILD_ID}/roles")
        resp.raise_for_status()
        roles = resp.json()
        role_id = next((r["id"] for r in roles if r["name"] == NEW_ROLE_NAME), None)
        if role_id:
            print(f"role exists, reuse id={role_id}")
        else:
            resp = req(client, "POST", f"/guilds/{GUILD_ID}/roles", json={
                "name": NEW_ROLE_NAME,
                "permissions": "0",
                "hoist": False,
                "mentionable": False,
            })
            resp.raise_for_status()
            role_id = resp.json()["id"]
            print(f"role created id={role_id}")

        # 2) collect trial-role holders
        members = all_members(client)
        holders = [m["user"]["id"] for m in members if TRIAL_ROLE_ID in m.get("roles", [])]
        already = {m["user"]["id"] for m in members if role_id in m.get("roles", [])}
        todo = [uid for uid in holders if uid not in already]
        print(f"guild members scanned: {len(members)}; trial holders: {len(holders)}; "
              f"already in new role: {len(already)}; to add: {len(todo)}")

        # 3) add the role
        ok, fail = 0, []
        for uid in todo:
            r = req(client, "PUT", f"/guilds/{GUILD_ID}/members/{uid}/roles/{role_id}")
            if r.status_code == 204:
                ok += 1
            else:
                fail.append((uid, r.status_code))
            time.sleep(0.4)
        print(f"added ok={ok} fail={fail}")

        # 4) verify by rescan
        members2 = all_members(client)
        final = sum(1 for m in members2 if role_id in m.get("roles", []))
        print(f"FINAL role_id={role_id} member_count={final}")


if __name__ == "__main__":
    main()
