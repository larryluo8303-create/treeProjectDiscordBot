"""个股订阅提醒 —— Discord 命令 Cog（独立模块，部署时接入 bot）。

命令（前缀 !，中文）：
- !订阅 NVDA      订阅某标的信号变化提醒
- !退订 NVDA      取消订阅
- !我的订阅       查看自己的订阅列表

接入方式（部署时由主 agent 在 repo 的 bot/main.py 中加两行即可，
不改 repo 任何现有逻辑）：
    from subscription_cog import SubscriptionCog   # 需 sys.path 含 ~/workspace/bot-ops
    await bot.add_cog(SubscriptionCog(bot))
"""
from __future__ import annotations

import logging
import os
import sys

# 保证与同目录的 subscription_store.py 可互相 import（bot 进程 cwd 是 repo）。
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import subscription_store as store  # noqa: E402

from discord.ext import commands  # noqa: E402

logger = logging.getLogger(__name__)


class SubscriptionCog(commands.Cog, name="个股订阅"):
    """!订阅 / !退订 / !我的订阅"""

    def __init__(self, bot: commands.Bot):
        self.bot = bot

    @commands.command(
        name="订阅",
        help="订阅个股信号提醒。用法：!订阅 NVDA（AI 共振日报出现信号变化时私信提醒）",
    )
    async def subscribe_cmd(self, ctx: commands.Context, ticker: str = ""):
        result = store.subscribe(ctx.author.id, ticker)
        logger.info("subscribe user=%s ticker=%r -> %s",
                    ctx.author.id, ticker, result["code"])
        await ctx.reply(result["message"])

    @commands.command(
        name="退订",
        help="取消个股订阅。用法：!退订 NVDA",
    )
    async def unsubscribe_cmd(self, ctx: commands.Context, ticker: str = ""):
        result = store.unsubscribe(ctx.author.id, ticker)
        logger.info("unsubscribe user=%s ticker=%r -> %s",
                    ctx.author.id, ticker, result["code"])
        await ctx.reply(result["message"])

    @commands.command(
        name="我的订阅",
        help="查看我订阅的标的。用法：!我的订阅",
    )
    async def my_subs_cmd(self, ctx: commands.Context):
        mine = store.get_subscriptions(ctx.author.id)
        if not mine:
            await ctx.reply(
                "你还没有订阅任何标的。\n"
                "订阅方法：`!订阅 NVDA`（AI 共振日报出现信号变化时私信提醒）"
            )
            return
        await ctx.reply(
            f"你订阅的标的（{len(mine)}/{store.MAX_SUBS_PER_USER}）："
            + "、".join(f"`{t}`" for t in mine)
            + "\n退订某标的：`!退订 <代码>`，如 `!退订 NVDA`"
        )
