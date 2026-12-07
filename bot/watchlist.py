"""Watchlist — members ``/watch NVDA`` and get a DM when the owner posts about it.

Free members get the owner's view in full; posts that look like trade signals
are sent in full only to members with a ``WATCHLIST_PREMIUM_ROLE_IDS`` role,
everyone else gets a teaser pointing at the signal product.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time

import discord
from discord import app_commands
from discord.ext import commands

from bot.config import (
    OWNER_USER_ID,
    SIGNAL_PRODUCT_NAME,
    SIGNAL_PRODUCT_URL,
    TARGET_CHANNEL_IDS,
    WATCHLIST_COOLDOWN_MINUTES,
    WATCHLIST_DM_DELAY_SECONDS,
    WATCHLIST_ENABLED,
    WATCHLIST_MAX_DMS_PER_POST,
    WATCHLIST_MAX_PER_USER,
    WATCHLIST_PREMIUM_ROLE_IDS,
    WATCHLIST_SOURCE_CHANNEL_IDS,
)
from bot.tickers import extract_tickers, normalize_ticker
from bot.utils import atomic_json_write, data_path

logger = logging.getLogger(__name__)

WATCHLIST_FILE = data_path("data/watchlist.json")
_EXCERPT_CHARS = 300
_FULL_CHARS = 1500

# Wording that makes an owner post a trade signal (gated for free members).
# Deliberately broad: a false positive only turns a view into a teaser.
# English words use ASCII-only boundaries because Python's \b treats CJK
# characters as word characters ("我long了" must match).
_SIGNAL_POST_PATTERN = re.compile(
    r"(买|卖|进场|入场|开仓|平仓|建仓|加仓|减仓|止损|止盈|做多|做空|多单|空单|"
    r"空了|多了|接了|接一|抄底|上车|下车|出货|跑了|清仓|目标|"
    r"信号|信號|仓位|点位)"
    r"|(?<![A-Za-z])(buy|sell|long|short|entry|stop|target|calls?|puts?)(?![A-Za-z])",
    re.IGNORECASE,
)


def is_signal_post(text: str) -> bool:
    """True if an owner post reads like a trade signal."""
    if not text:
        return False
    from bot.confidence import is_signal_query
    return bool(_SIGNAL_POST_PATTERN.search(text)) or is_signal_query(text)


class Watchlist:
    """Per-user ticker subscriptions persisted to JSON."""

    def __init__(self, path: str = WATCHLIST_FILE) -> None:
        self.path = path
        self._users: dict[int, list[str]] = {}
        self._last_sent: dict[tuple[int, str], float] = {}
        self._load()

    def _load(self) -> None:
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                raw = json.load(f).get("users", {})
            self._users = {int(uid): list(tickers) for uid, tickers in raw.items()}
        except (FileNotFoundError, json.JSONDecodeError, OSError, ValueError):
            self._users = {}

    def _save(self) -> None:
        atomic_json_write(
            self.path,
            {"users": {str(uid): t for uid, t in self._users.items() if t}},
            ensure_ascii=False,
            indent=2,
        )

    def tickers_for(self, user_id: int) -> list[str]:
        return list(self._users.get(user_id, []))

    def add(self, user_id: int, ticker: str, max_per_user: int = WATCHLIST_MAX_PER_USER) -> str:
        """Subscribe. Returns ``added``, ``exists`` or ``full``."""
        tickers = self._users.setdefault(user_id, [])
        if ticker in tickers:
            return "exists"
        if len(tickers) >= max_per_user:
            return "full"
        tickers.append(ticker)
        self._save()
        return "added"

    def remove(self, user_id: int, ticker: str) -> bool:
        tickers = self._users.get(user_id, [])
        if ticker not in tickers:
            return False
        tickers.remove(ticker)
        self._save()
        return True

    def subscribers(self, tickers: list[str]) -> dict[int, list[str]]:
        """Map user id -> which of *tickers* they watch (only users with a match)."""
        wanted = set(tickers)
        result: dict[int, list[str]] = {}
        for uid, watched in self._users.items():
            hits = [t for t in tickers if t in watched and t in wanted]
            if hits:
                result[uid] = hits
        return result

    def take_cooldown(
        self, user_id: int, ticker: str, cooldown_seconds: float, now: float | None = None,
    ) -> bool:
        """True (and start the cooldown) if this user may be alerted about *ticker* now."""
        now = now if now is not None else time.time()
        key = (user_id, ticker)
        if now - self._last_sent.get(key, 0.0) < cooldown_seconds:
            return False
        self._last_sent[key] = now
        return True


watchlist = Watchlist()


def build_alert(
    tickers: list[str],
    text: str,
    channel_name: str,
    jump_url: str,
    *,
    signal: bool,
    premium: bool,
) -> str:
    """The DM text for one subscriber."""
    names = "、".join(f"**{t}**" for t in tickers)
    if signal and not premium:
        lines = [
            f"🔒 频道主刚发布了与 {names} 相关的交易信号。",
            f"完整信号仅对 {SIGNAL_PRODUCT_NAME} 会员实时推送。",
        ]
        if SIGNAL_PRODUCT_URL:
            lines.append(f"了解 {SIGNAL_PRODUCT_NAME}：<{SIGNAL_PRODUCT_URL}>")
        return "\n".join(lines)

    limit = _FULL_CHARS if signal else _EXCERPT_CHARS
    body = text.strip()
    if not premium:
        # Free members never get concrete price levels, whatever the post type.
        from bot.rag import _redact_price_levels
        body, _ = _redact_price_levels(body)
    if len(body) > limit:
        body = body[:limit].rstrip() + "…"
    quoted = "\n".join(f"> {line}" for line in body.splitlines() if line.strip())
    head = f"🔔 你关注的 {names} 有新信号" if signal else f"📈 你关注的 {names} 有新动态"
    lines = [head, f"频道主在 #{channel_name} 说：", quoted]
    if jump_url:
        lines.append(f"[查看原帖](<{jump_url}>)")
    lines.append("（/unwatch 可取消关注）")
    return "\n".join(lines)


def _source_channels() -> list[int]:
    return WATCHLIST_SOURCE_CHANNEL_IDS or TARGET_CHANNEL_IDS


def _is_premium(member: discord.Member | None) -> bool:
    if member is None or not WATCHLIST_PREMIUM_ROLE_IDS:
        return False
    return any(role.id in WATCHLIST_PREMIUM_ROLE_IDS for role in member.roles)


class WatchlistCog(commands.Cog):
    """/watch, /unwatch, /watchlist and owner-post alerts."""

    def __init__(self, bot: commands.Bot, store: Watchlist | None = None):
        self.bot = bot
        self.store = store or watchlist

    # ── commands ─────────────────────────────────────────────────────────

    @app_commands.command(name="watch", description="关注一只股票：频道主发帖提到它时私信提醒你")
    @app_commands.describe(ticker="股票代码，如 NVDA、TSLA、SPX，也可以写 英伟达")
    async def watch(self, interaction: discord.Interaction, ticker: str) -> None:
        if not WATCHLIST_ENABLED:
            await interaction.response.send_message("自选股提醒暂未开放。", ephemeral=True)
            return
        symbol = normalize_ticker(ticker)
        if symbol is None:
            await interaction.response.send_message(
                f"没认出 `{ticker}`，请输入股票代码，例如 NVDA。", ephemeral=True,
            )
            return
        result = self.store.add(interaction.user.id, symbol)
        if result == "full":
            msg = f"最多关注 {WATCHLIST_MAX_PER_USER} 只，先用 /unwatch 取消一些吧。"
        elif result == "exists":
            msg = f"你已经关注了 **{symbol}**。"
        else:
            msg = (
                f"✅ 已关注 **{symbol}**。频道主发帖提到它时，我会私信你。\n"
                "请确认允许服务器成员给你发私信。"
            )
        await interaction.response.send_message(msg, ephemeral=True)

    @app_commands.command(name="unwatch", description="取消关注一只股票")
    @app_commands.describe(ticker="股票代码")
    async def unwatch(self, interaction: discord.Interaction, ticker: str) -> None:
        symbol = normalize_ticker(ticker) or ticker.strip().upper()
        if self.store.remove(interaction.user.id, symbol):
            msg = f"已取消关注 **{symbol}**。"
        else:
            msg = f"你没有关注 **{symbol}**。"
        await interaction.response.send_message(msg, ephemeral=True)

    @app_commands.command(name="watchlist", description="查看我关注的股票")
    async def show_watchlist(self, interaction: discord.Interaction) -> None:
        tickers = self.store.tickers_for(interaction.user.id)
        if not tickers:
            msg = "你还没有关注任何股票。用 `/watch NVDA` 开始关注。"
        else:
            msg = "你关注的股票：" + "、".join(f"**{t}**" for t in tickers)
        await interaction.response.send_message(msg, ephemeral=True)

    # ── alerts ───────────────────────────────────────────────────────────

    def _is_source_post(self, message: discord.Message) -> bool:
        if not WATCHLIST_ENABLED or message.author.bot or message.author.id != OWNER_USER_ID:
            return False
        if message.guild is None or not (message.content or "").strip():
            return False
        channels = _source_channels()
        if not channels:
            return True
        channel = message.channel
        parent_id = getattr(channel, "parent_id", None)
        return channel.id in channels or (parent_id is not None and parent_id in channels)

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        if not self._is_source_post(message):
            return
        tickers = extract_tickers(message.content)
        if not tickers:
            return
        asyncio.create_task(self.notify(message, tickers))

    async def notify(self, message: discord.Message, tickers: list[str]) -> int:
        """DM every subscriber of *tickers* about this owner post. Returns DMs sent."""
        subs = self.store.subscribers(tickers)
        if not subs:
            return 0
        signal = is_signal_post(message.content)
        channel_name = getattr(message.channel, "name", "")
        jump_url = getattr(message, "jump_url", "")
        cooldown = WATCHLIST_COOLDOWN_MINUTES * 60
        sent = teasers = 0
        for user_id, hits in subs.items():
            if sent >= WATCHLIST_MAX_DMS_PER_POST:
                logger.warning("Watchlist: DM cap %d reached for post %s",
                               WATCHLIST_MAX_DMS_PER_POST, message.id)
                break
            if user_id == OWNER_USER_ID:
                continue
            hits = [t for t in hits if self.store.take_cooldown(user_id, t, cooldown)]
            if not hits:
                continue
            premium = _is_premium(message.guild.get_member(user_id))
            text = build_alert(
                hits, message.content, channel_name, jump_url, signal=signal, premium=premium,
            )
            try:
                user = self.bot.get_user(user_id) or await self.bot.fetch_user(user_id)
                await user.send(text, allowed_mentions=discord.AllowedMentions.none())
                sent += 1
                if signal and not premium:
                    teasers += 1
            except discord.Forbidden:
                logger.info("Watchlist: user %s does not accept DMs", user_id)
            except Exception as exc:
                logger.warning("Watchlist DM to %s failed: %s", user_id, exc)
            if WATCHLIST_DM_DELAY_SECONDS > 0:
                await asyncio.sleep(WATCHLIST_DM_DELAY_SECONDS)
        if teasers:
            try:
                from bot.acquisition import record_funnel
                record_funnel("watch_signal_teaser", teasers)
            except Exception:
                pass
        logger.info("Watchlist: post %s tickers=%s -> %d DM(s) (%d teaser)",
                    message.id, tickers, sent, teasers)
        return sent
