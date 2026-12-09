"""会员到期续订提醒 Cog — 每天 10:00 (America/Toronto) 扫到期会员发 DM。

逻辑层在 bot/renewal_reminders.py（纯逻辑、可离线测试）：
到期前 30/7/1 天各提醒一次，已发台账 data/renewal_reminders_sent.json
防重复；发送失败（关私信等）同一门槛不重试。

订阅数据 data/member_subscriptions.json 由
ops/sync_member_subscriptions.py 从记账 App 同步生成。

开关：环境变量 RENEWAL_REMINDERS_ENABLED（默认 "true"；
"false"/"0"/"no"/"off" 时每日 loop 直接跳过，不发任何 DM）。
离线预览（不发消息）：ops/renewal_reminders_preview.py。
"""

from __future__ import annotations

import asyncio
import logging
import os
from datetime import datetime, time
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from bot import credit
from bot.renewal_reminders import (
    active_promo,
    add_optout,
    build_message,
    build_my_membership_message,
    build_winback_message,
    due_reminders,
    due_winbacks,
    find_subscriptions,
    is_optout_command,
    load_optout,
    load_sent,
    load_subscriptions,
    mark_sent,
)

OPTOUT_CONFIRM = "已退订，之后不会再收到 bigTreeSignal 会员提醒。如需恢复，私信群主即可。"

logger = logging.getLogger(__name__)

_TORONTO = ZoneInfo("America/Toronto")
_SEND_INTERVAL = 1.5  # 每条 DM 之间的间隔（秒），避开限流


def _enabled() -> bool:
    return os.getenv("RENEWAL_REMINDERS_ENABLED", "true").strip().lower() not in (
        "false", "0", "no", "off",
    )


def _winback_enabled() -> bool:
    return os.getenv("WINBACK_REMINDERS_ENABLED", "true").strip().lower() not in (
        "false", "0", "no", "off",
    )


def _credit_balance(sub: dict) -> float:
    """查会员 credit 余额：优先按 discord 反查 TV 账户，回退按 TV 名查。"""
    try:
        key = credit.resolve_by_discord(sub["discord_id"])
        if key:
            return credit.get_balance(key)
        if sub.get("tv_username"):
            return credit.get_balance(sub["tv_username"])
    except Exception as exc:
        logger.warning("renewal: balance lookup failed for %s: %s",
                       sub.get("tv_username"), exc)
    return 0.0


class RenewalReminderCog(commands.Cog):
    """Daily membership-expiry renewal DM reminders."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @commands.Cog.listener()
    async def on_ready(self) -> None:
        # 必须在 on_ready 里启动：cog_load 阶段 bot 还没 login，
        # bot._ready 尚不存在，before_loop 的 wait_until_ready() 会抛
        # RuntimeError，loop 任务在启动瞬间静默死亡（2026-11-29 实测教训）。
        # 与 MacroCog / PremarketCog 用同一套写法。
        if not self._reminder_loop.is_running():
            self._reminder_loop.start()
            logger.info("Renewal reminder loop started (enabled=%s)", _enabled())

    def cog_unload(self) -> None:
        self._reminder_loop.cancel()

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message) -> None:
        """DM 退订：只处理私信里整条就是退订词的消息，其余一律放行。"""
        if message.guild is not None or message.author.bot:
            return
        if not is_optout_command(message.content):
            return
        uid = str(message.author.id)
        if uid in load_optout():
            return  # 已退订：不再回复，避免循环对话
        add_optout(uid)
        logger.info("renewal: user %s opted out of membership reminders", uid)
        try:
            await message.author.send(OPTOUT_CONFIRM)
        except Exception as exc:
            logger.info("renewal: opt-out confirm to %s failed: %s", uid, exc)

    @app_commands.command(
        name="my_membership", description="查看我的 bigTreeSignal 会员到期时间"
    )
    async def my_membership(self, interaction: discord.Interaction) -> None:
        """会员自查到期时间：按 Discord ID 查订阅快照，查不到再按
        credit 台账绑定的 TV 用户名回退。结果只给本人看（ephemeral）。"""
        uid = interaction.user.id
        subs = load_subscriptions()
        mine = find_subscriptions(subs, discord_id=uid)
        if not mine:
            tv = None
            try:
                key = credit.resolve_by_discord(uid)
                if key:
                    info = credit.get_account_info(key) or {}
                    tv = info.get("tv_username") or key
            except Exception as exc:
                logger.warning("my_membership: tv lookup failed %s: %s", uid, exc)
            if tv:
                mine = find_subscriptions(subs, tv_username=tv)
        balance = 0.0
        if mine:
            balance = _credit_balance(mine[0])
        today = datetime.now(_TORONTO).date()
        await interaction.response.send_message(
            build_my_membership_message(mine, today, balance), ephemeral=True
        )

    @tasks.loop(time=time(hour=10, minute=0, tzinfo=_TORONTO))
    async def _reminder_loop(self) -> None:
        try:
            await self.run_once()
        except Exception as exc:
            logger.warning("Renewal reminder loop failed: %s", exc)

    @_reminder_loop.before_loop
    async def _before_loop(self) -> None:
        await self.bot.wait_until_ready()

    async def _run_winback(
        self, subs: list[dict], state: dict, opted_out: set[str],
        today, promo: dict | None, summary: dict,
    ) -> None:
        """过期召回一轮；结果累加进 summary 的 winback_* 键。"""
        due = due_winbacks(subs, state, today, opted_out)
        summary["winback_due"] = len(due)
        for item in due:
            sub, stage = item["sub"], item["stage"]
            when_iso = datetime.now(_TORONTO).isoformat(timespec="seconds")
            try:
                user = await self.bot.fetch_user(int(sub["discord_id"]))
                text = build_winback_message(
                    sub, stage, item["days_expired"], promo, _credit_balance(sub)
                )
                await user.send(text)
                mark_sent(state, sub, -stage, "sent", when_iso)
                summary["winback_sent"] += 1
                logger.info(
                    "winback: sent tv=%s discord=%s end=%s days_expired=%d stage=%d",
                    sub.get("tv_username"), sub.get("discord_id"),
                    sub.get("end_date"), item["days_expired"], stage,
                )
            except discord.Forbidden:
                mark_sent(state, sub, -stage, "failed", when_iso)
                summary["winback_failed"] += 1
                logger.info(
                    "winback: DM forbidden (closed DMs) tv=%s discord=%s",
                    sub.get("tv_username"), sub.get("discord_id"),
                )
            except Exception as exc:
                mark_sent(state, sub, -stage, "failed", when_iso)
                summary["winback_failed"] += 1
                logger.warning(
                    "winback: send failed tv=%s discord=%s: %s",
                    sub.get("tv_username"), sub.get("discord_id"), exc,
                )
            await asyncio.sleep(_SEND_INTERVAL)

    async def run_once(self) -> dict:
        """跑一轮提醒，返回汇总 {checked, no_discord, due, sent, failed,
        winback_due, winback_sent, winback_failed}。"""
        summary = {
            "checked": 0, "no_discord": 0, "due": 0, "sent": 0, "failed": 0,
            "winback_due": 0, "winback_sent": 0, "winback_failed": 0,
        }
        if not _enabled():
            logger.info("renewal: RENEWAL_REMINDERS_ENABLED off — skipping")
            return summary
        try:
            subs = load_subscriptions()
            state = load_sent()
            opted_out = load_optout()
            today = datetime.now(_TORONTO).date()
            promo = active_promo(today)
            summary["checked"] = len(subs)
            summary["no_discord"] = sum(1 for s in subs if not s.get("discord_id"))
            due = [
                i for i in due_reminders(subs, state, today)
                if str(i["sub"].get("discord_id")) not in opted_out
            ]
            summary["due"] = len(due)
            for item in due:
                sub = item["sub"]
                when_iso = datetime.now(_TORONTO).isoformat(timespec="seconds")
                try:
                    user = await self.bot.fetch_user(int(sub["discord_id"]))
                    text = build_message(
                        sub, item["days_left"], promo, _credit_balance(sub)
                    )
                    await user.send(text)
                    mark_sent(state, sub, item["threshold"], "sent", when_iso)
                    summary["sent"] += 1
                    logger.info(
                        "renewal: sent tv=%s discord=%s end=%s days_left=%d "
                        "threshold=%d",
                        sub.get("tv_username"), sub.get("discord_id"),
                        sub.get("end_date"), item["days_left"], item["threshold"],
                    )
                except discord.Forbidden:
                    mark_sent(state, sub, item["threshold"], "failed", when_iso)
                    summary["failed"] += 1
                    logger.info(
                        "renewal: DM forbidden (closed DMs) tv=%s discord=%s",
                        sub.get("tv_username"), sub.get("discord_id"),
                    )
                except Exception as exc:
                    mark_sent(state, sub, item["threshold"], "failed", when_iso)
                    summary["failed"] += 1
                    logger.warning(
                        "renewal: send failed tv=%s discord=%s: %s",
                        sub.get("tv_username"), sub.get("discord_id"), exc,
                    )
                await asyncio.sleep(_SEND_INTERVAL)
            if _winback_enabled():
                await self._run_winback(subs, state, opted_out, today, promo, summary)
        except Exception as exc:
            logger.warning("renewal: run_once failed: %s", exc)
        logger.info("renewal: run summary %s", summary)
        return summary
