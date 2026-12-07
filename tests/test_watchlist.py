"""Tests for the /watch watchlist and owner-post alerts."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import discord
import pytest

import bot.watchlist as wl


@pytest.fixture
def store(tmp_path):
    return wl.Watchlist(path=str(tmp_path / "watchlist.json"))


class TestWatchlistStore:
    def test_add_persist_and_reload(self, store):
        assert store.add(1, "NVDA") == "added"
        assert store.add(1, "NVDA") == "exists"
        reloaded = wl.Watchlist(path=store.path)
        assert reloaded.tickers_for(1) == ["NVDA"]

    def test_limit(self, store):
        store.add(1, "AAA", max_per_user=2)
        store.add(1, "BBB", max_per_user=2)
        assert store.add(1, "CCC", max_per_user=2) == "full"

    def test_remove(self, store):
        store.add(1, "NVDA")
        assert store.remove(1, "NVDA") is True
        assert store.remove(1, "NVDA") is False

    def test_subscribers_only_matching(self, store):
        store.add(1, "NVDA")
        store.add(2, "TSLA")
        store.add(3, "NVDA")
        store.add(3, "TSLA")
        subs = store.subscribers(["NVDA", "TSLA"])
        assert subs == {1: ["NVDA"], 2: ["TSLA"], 3: ["NVDA", "TSLA"]}

    def test_cooldown(self, store):
        assert store.take_cooldown(1, "NVDA", 60, now=1000) is True
        assert store.take_cooldown(1, "NVDA", 60, now=1030) is False
        assert store.take_cooldown(1, "NVDA", 60, now=1061) is True
        assert store.take_cooldown(1, "TSLA", 60, now=1030) is True


class TestSignalDetection:
    def test_signal_words(self):
        assert wl.is_signal_post("NVDA 这里加仓")
        assert wl.is_signal_post("TSLA short here")
        assert not wl.is_signal_post("NVDA 财报后结构还在，继续观察")


class TestBuildAlert:
    def test_view_post_quotes_excerpt_and_link(self):
        text = wl.build_alert(["NVDA"], "结构还在\n继续观察", "general", "https://x/1",
                              signal=False, premium=False)
        assert "**NVDA**" in text and "> 结构还在" in text and "https://x/1" in text

    def test_signal_teaser_hides_content(self):
        text = wl.build_alert(["NVDA"], "NVDA 这里加仓 120", "general", "https://x/1",
                              signal=True, premium=False)
        assert "🔒" in text
        assert "加仓" not in text and "https://x/1" not in text

    def test_signal_premium_gets_full_text(self):
        text = wl.build_alert(["NVDA"], "NVDA 这里加仓", "general", "https://x/1",
                              signal=True, premium=True)
        assert "加仓" in text and "🔔" in text

    def test_long_view_is_truncated(self):
        text = wl.build_alert(["NVDA"], "字" * 1000, "g", "", signal=False, premium=False)
        assert "…" in text and len(text) < 600


def _member(role_ids):
    return SimpleNamespace(roles=[SimpleNamespace(id=r) for r in role_ids])


def _owner_message(content, *, channel_id=10, members=None):
    guild = MagicMock()
    guild.get_member = lambda uid: (members or {}).get(uid)
    return SimpleNamespace(
        id=555,
        content=content,
        author=SimpleNamespace(id=42, bot=False),
        guild=guild,
        channel=SimpleNamespace(id=channel_id, name="general", parent_id=None),
        jump_url="https://discord.com/channels/1/10/555",
    )


def _bot(users):
    bot = MagicMock()
    bot.get_user = lambda uid: users.get(uid)
    bot.fetch_user = AsyncMock(side_effect=lambda uid: users[uid])
    return bot


def _user():
    u = MagicMock()
    u.send = AsyncMock()
    return u


@pytest.mark.asyncio
class TestNotify:
    @pytest.fixture(autouse=True)
    def _config(self, monkeypatch, tmp_path):
        monkeypatch.setattr(wl, "OWNER_USER_ID", 42)
        monkeypatch.setattr(wl, "WATCHLIST_ENABLED", True)
        monkeypatch.setattr(wl, "WATCHLIST_SOURCE_CHANNEL_IDS", [10])
        monkeypatch.setattr(wl, "WATCHLIST_PREMIUM_ROLE_IDS", [900])
        monkeypatch.setattr(wl, "WATCHLIST_DM_DELAY_SECONDS", 0)
        monkeypatch.setattr(wl, "WATCHLIST_COOLDOWN_MINUTES", 60)
        monkeypatch.setattr("bot.acquisition.FUNNEL_FILE", str(tmp_path / "funnel.json"))

    async def test_dms_only_subscribers(self, store):
        store.add(1, "NVDA")
        store.add(2, "TSLA")
        u1, u2 = _user(), _user()
        cog = wl.WatchlistCog(_bot({1: u1, 2: u2}), store=store)
        sent = await cog.notify(_owner_message("NVDA 结构还在"), ["NVDA"])
        assert sent == 1
        u1.send.assert_awaited_once()
        u2.send.assert_not_awaited()

    async def test_signal_gating_by_role(self, store):
        store.add(1, "NVDA")
        store.add(2, "NVDA")
        u1, u2 = _user(), _user()
        msg = _owner_message("NVDA 这里加仓", members={1: _member([900]), 2: _member([])})
        cog = wl.WatchlistCog(_bot({1: u1, 2: u2}), store=store)
        await cog.notify(msg, ["NVDA"])
        assert "加仓" in u1.send.call_args.args[0]
        assert "🔒" in u2.send.call_args.args[0]
        from bot.acquisition import funnel_snapshot
        assert funnel_snapshot(1)["lifetime"]["watch_signal_teaser"] == 1

    async def test_cooldown_blocks_second_alert(self, store):
        store.add(1, "NVDA")
        u1 = _user()
        cog = wl.WatchlistCog(_bot({1: u1}), store=store)
        await cog.notify(_owner_message("NVDA 一"), ["NVDA"])
        await cog.notify(_owner_message("NVDA 二"), ["NVDA"])
        assert u1.send.await_count == 1

    async def test_blocked_dms_do_not_stop_others(self, store):
        store.add(1, "NVDA")
        store.add(2, "NVDA")
        u1, u2 = _user(), _user()
        u1.send.side_effect = discord.Forbidden(MagicMock(status=403), "no dms")
        cog = wl.WatchlistCog(_bot({1: u1, 2: u2}), store=store)
        assert await cog.notify(_owner_message("NVDA"), ["NVDA"]) == 1
        u2.send.assert_awaited_once()

    async def test_source_post_filter(self, store):
        cog = wl.WatchlistCog(_bot({}), store=store)
        assert cog._is_source_post(_owner_message("NVDA"))
        assert not cog._is_source_post(_owner_message("NVDA", channel_id=99))
        other = _owner_message("NVDA")
        other.author = SimpleNamespace(id=7, bot=False)
        assert not cog._is_source_post(other)


def _interaction(user_id=1):
    interaction = MagicMock()
    interaction.user.id = user_id
    interaction.response.send_message = AsyncMock()
    return interaction


@pytest.mark.asyncio
class TestCommands:
    async def test_watch_normalizes_alias(self, store, monkeypatch):
        monkeypatch.setattr(wl, "WATCHLIST_ENABLED", True)
        cog = wl.WatchlistCog(MagicMock(), store=store)
        interaction = _interaction()
        await cog.watch.callback(cog, interaction, "英伟达")
        assert store.tickers_for(1) == ["NVDA"]
        assert interaction.response.send_message.call_args.kwargs["ephemeral"] is True

    async def test_watch_rejects_invalid(self, store, monkeypatch):
        monkeypatch.setattr(wl, "WATCHLIST_ENABLED", True)
        cog = wl.WatchlistCog(MagicMock(), store=store)
        await cog.watch.callback(cog, _interaction(), "买什么")
        assert store.tickers_for(1) == []

    async def test_unwatch_and_list(self, store):
        store.add(1, "NVDA")
        cog = wl.WatchlistCog(MagicMock(), store=store)
        interaction = _interaction()
        await cog.show_watchlist.callback(cog, interaction)
        assert "NVDA" in interaction.response.send_message.call_args.args[0]
        await cog.unwatch.callback(cog, _interaction(), "nvda")
        assert store.tickers_for(1) == []


class TestSignalDetectionBroadened:
    @pytest.mark.parametrize("text", [
        "NVDA在118接了一些，目标130",
        "TSLA 空了 250",
        "我long了NVDA",
        "QQQ 这里抄底",
    ])
    def test_trade_calls_are_signals(self, text):
        assert wl.is_signal_post(text)

    def test_free_tier_excerpt_has_prices_redacted(self):
        text = wl.build_alert(["NVDA"], "NVDA 突破 130 后看 140 一带", "g", "",
                              signal=False, premium=False)
        assert "130" not in text and "140" not in text

    def test_premium_keeps_prices(self):
        text = wl.build_alert(["NVDA"], "NVDA 突破 130 后看 140 一带", "g", "",
                              signal=False, premium=True)
        assert "130" in text
