"""One-off: re-send a pending review-queue item as a fresh owner review DM.

Used 2026-10-23 for item 85363b2f: the original DM's buttons died when
the bot restarted (pre-persistence-fix). The re-sent DM carries the new
persistent buttons (fixed custom_ids), handled by the running bot's
registered template view.

REST only (client.login, no gateway). Proxy handling mirrors
run_bot_live.py: aiohttp trust_env patch + the exec shell's proxy env.
Env values are loaded from the operator env file and never printed.
"""
import asyncio
import json
import os
import sys

import aiohttp

_orig_session_init = aiohttp.ClientSession.__init__


def _patched_session_init(self, *args, **kwargs):
    kwargs.setdefault("trust_env", True)
    _orig_session_init(self, *args, **kwargs)


aiohttp.ClientSession.__init__ = _patched_session_init


def _strip_inline_comment(value: str) -> str:
    out: list[str] = []
    in_single = in_double = False
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if out and out[-1] in (" ", "\t"):
                break
        out.append(ch)
        i += 1
    return "".join(out).rstrip()


def load_env_file(path: str) -> None:
    with open(path, "r", encoding="utf-8") as f:
        for raw in f:
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, _, value = line.partition("=")
            key = key.strip()
            value = _strip_inline_comment(value.strip()).strip('"').strip("'")
            if key:
                os.environ[key] = value


load_env_file(os.path.expanduser("~/workspace/user/files/env.txt"))

REPO = os.path.expanduser("~/workspace/treeProjectDiscordBot")
os.chdir(REPO)
sys.path.insert(0, REPO)

ITEM_ID = sys.argv[1] if len(sys.argv) > 1 else "85363b2f"


async def amain() -> int:
    import discord

    from bot.config import DISCORD_BOT_TOKEN
    from bot.review import send_for_review

    with open(os.path.join(REPO, "data", "review_queue.json"), encoding="utf-8") as f:
        items = json.load(f)
    item = next((i for i in items if i["id"] == ITEM_ID), None)
    if item is None:
        print(f"ITEM {ITEM_ID} NOT FOUND")
        return 1
    if item["status"] != "pending":
        print(f"ITEM {ITEM_ID} status={item['status']} — not resending")
        return 1

    intents = discord.Intents.default()
    intents.message_content = True
    client = discord.Client(intents=intents)
    try:
        await client.login(DISCORD_BOT_TOKEN)
        channel = client.get_channel(item["channel_id"])
        if channel is None:
            channel = await client.fetch_channel(item["channel_id"])
        original = await channel.fetch_message(item["message_id"])
        await send_for_review(
            client,
            original,
            item["draft_answer"],
            item["confidence"],
            item.get("context_snippets") or None,
        )
        print(f"RESENT review DM for item {ITEM_ID} (message {item['message_id']})")
        return 0
    finally:
        await client.close()


if __name__ == "__main__":
    raise SystemExit(asyncio.run(amain()))
