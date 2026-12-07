"""Live-run launcher for the BigTree bot on the Muse VM.

- Patches aiohttp to honor proxy env vars (discord.py doesn't set trust_env).
- Loads the operator's .env file (values never printed).
- Forces SAFE MODE: all auto-push features off, so the bot connects and
  responds but never proactively sends messages into the server.
"""
import asyncio
import os
import sys

import aiohttp

_orig_session_init = aiohttp.ClientSession.__init__


def _patched_session_init(self, *args, **kwargs):
    kwargs.setdefault("trust_env", True)
    _orig_session_init(self, *args, **kwargs)


aiohttp.ClientSession.__init__ = _patched_session_init

# discord.py passes proxy=None explicitly to ws_connect, which overrides the
# session's trust_env. Drop those keys when unset so the env proxy is used.
import discord.http  # noqa: E402

# aiohttp only honors http/https/ws/wss *scheme* proxy vars; there is no
# wss_proxy in env, so resolve the wss proxy from the https proxy explicitly.
# NOTE: auth must be stripped from the URL and passed as proxy_auth —
# embedding userinfo in the proxy URL breaks the WS handshake via this proxy.
_ENV_PROXY = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")


def _proxy_parts():
    from yarl import URL

    u = URL(_ENV_PROXY)
    clean = str(u.with_user(None).with_password(None))
    auth = None
    if u.user:
        from aiohttp import BasicAuth

        auth = BasicAuth(u.user, u.password or "")
    return clean, auth


_ENV_PROXY_CLEAN, _ENV_PROXY_AUTH = _proxy_parts() if _ENV_PROXY else (None, None)


_orig_ws_connect = discord.http.HTTPClient.ws_connect


async def _patched_ws_connect(self, url: str, *, compress: int = 0):
    kwargs: dict = {}
    if self.proxy is not None:
        kwargs["proxy"] = self.proxy
        kwargs["proxy_auth"] = self.proxy_auth
    elif _ENV_PROXY_CLEAN:
        kwargs["proxy"] = _ENV_PROXY_CLEAN
        if _ENV_PROXY_AUTH is not None:
            kwargs["proxy_auth"] = _ENV_PROXY_AUTH
    try:
        timeout = aiohttp.ClientWSTimeout(ws_close=30.0)  # type: ignore[attr-defined]
    except (AttributeError, TypeError):
        timeout = 30.0
    session = self._HTTPClient__session
    return await session.ws_connect(
        url,
        max_msg_size=0,
        timeout=timeout,
        autoclose=False,
        headers={"User-Agent": self.user_agent},
        compress=compress,
        **kwargs,
    )


discord.http.HTTPClient.ws_connect = _patched_ws_connect


def _strip_inline_comment(value: str) -> str:
    # Remove " # comment" tails (whitespace + # outside quotes), bash-style.
    # A '#' without preceding whitespace is kept (may be part of a password).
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


# SAFE MODE: no proactive Discord sends (reactive replies still work).
# 2026-09-27 larry 已明确打开 WEEKLY/DAILY_SUMMARY（主动要求），从安全覆盖中移除，
# 其余自动推送继续保持关闭。
SAFE_OVERRIDES = {
    "PROMO_ENABLED": "false",
    # 2026-09-29 larry 明确要求打开金十重要新闻快讯推送（NEWS_FEED_ENABLED=true 在 env.txt），从安全覆盖中移除。
    "PROMO_MONITOR_ENABLED": "false",
    "FAQ_PUSH_ENABLED": "false",
    "INTENT_CONVERT_ENABLED": "false",
    # INVITE_TRACKING_ENABLED 已从安全模式移除：邀请追踪是被动度量（只读邀请列表），
    # 增长三件套（commit 8ee8e0b）依赖它；缺 MANAGE_GUILD 权限时自动降级不崩。
    # YOUTUBE_MONITOR_ENABLED 已从安全模式移除：2026-11-23 larry 明确要求打开
    # YouTube 新视频监控（env.txt 中为 true，每天 09:05 ET 检查、摘要发 923449257711763466）。
    "DIGEST_ENABLED": "false",
    # No startup backfill auto-replies: only answer live messages.
    "OFFLINE_BACKFILL_ENABLED": "false",
    # CHROMADB_PATH override removed 2026-09-28: the live bot must use the
    # real knowledge base at ./chromadb_store (rebuilt from owner history).
    # The old "/tmp/live-chromadb" scratch override left the bot with an
    # empty KB, so every question fell back to "不知道，等频道主来回答".
}

load_env_file(os.path.expanduser("~/workspace/user/files/env.txt"))
os.environ.update(SAFE_OVERRIDES)

REPO = os.path.expanduser("~/workspace/treeProjectDiscordBot")
os.chdir(REPO)
sys.path.insert(0, REPO)

from bot.main import main  # noqa: E402

asyncio.run(main())
