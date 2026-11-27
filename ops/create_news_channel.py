"""One-off: create the 时事新闻 channel in the BigTree guild. Prints the new channel ID.

Uses REST only (client.login, no gateway), so the launcher's ws_connect proxy
patch is not needed. The egress proxy is picked up from HTTPS_PROXY env
(with userinfo intact) via aiohttp trust_env.
"""
import asyncio
import os
import sys

sys.path.insert(0, os.path.expanduser("~/workspace/treeProjectDiscordBot"))

import aiohttp
import discord

ENV = os.path.expanduser("~/workspace/user/files/env.txt")
GUILD_ID = 895349295975370802


def load_env(path):
    out = {}
    with open(path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                out[k.strip()] = v.strip()
    return out


# Patch HTTPClient the same way run_bot_live.py does for the gateway:
# force trust_env on the REST session so HTTPS_PROXY (with userinfo) is honored.
_orig_static_login = discord.http.HTTPClient.static_login


async def _patched_static_login(self, token: str):
    if self.connector is None or self.connector is discord.http.MISSING:
        self.connector = aiohttp.TCPConnector(limit=0)
    self._HTTPClient__session = aiohttp.ClientSession(
        connector=self.connector,
        ws_response_class=discord.http.DiscordClientWebSocketResponse,
        trace_configs=None,
        cookie_jar=aiohttp.DummyCookieJar(),
        trust_env=True,
    )
    self._global_over = asyncio.Event()
    self._global_over.set()
    old_token = self.token
    self.token = token
    try:
        data = await self.request(discord.http.Route("GET", "/users/@me"))
    except discord.HTTPException as exc:
        self.token = old_token
        raise exc
    return data


discord.http.HTTPClient.static_login = _patched_static_login


async def main():
    env = load_env(ENV)
    token = env.get("DISCORD_BOT_TOKEN") or env.get("BOT_TOKEN")
    if not token:
        print("NO_TOKEN", flush=True)
        return
    intents = discord.Intents.default()
    client = discord.Client(intents=intents)
    try:
        await client.login(token)
        guild = await client.fetch_guild(GUILD_ID)
        for ch in await guild.fetch_channels():
            if getattr(ch, "name", "") == "时事新闻":
                print(f"CHANNEL_ID={ch.id}", flush=True)
                return
        ch = await guild.create_text_channel(
            "时事新闻",
            topic="美股时事新闻推送：金十重要快讯、盘前简报、宏观日历提醒、公司公告",
        )
        print(f"CHANNEL_ID={ch.id}", flush=True)
    except Exception as exc:  # noqa: BLE001
        print(f"ERROR={type(exc).__name__}: {exc}", flush=True)
    finally:
        await client.close()


asyncio.run(main())
