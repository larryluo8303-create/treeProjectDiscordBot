"""Tests for the DM mirror (bot/dm_mirror.py), listener wiring, /dm_history, review label."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot import dm_mirror
from bot.dm_mirror import DMMirrorState, format_mirror, is_noise

OWNER = 111
BOT = 222
MEMBER = 333
CH = 900


def _decide(state, **kw):
    args = dict(
        message_id=1, channel_id=CH, author_id=MEMBER, author_is_bot=False,
        bot_id=BOT, owner_id=OWNER, recipient_id=MEMBER, content="hello",
        has_attachments=False, now=1000.0,
    )
    args.update(kw)
    return state.decide(**args)


class TestNoise:
    @pytest.mark.parametrize("w", ["STOP", "stop", " Stop ", "退订", "取消", "unsubscribe", "TD", "Td"])
    def test_opt_out_words(self, w):
        assert is_noise(w)

    def test_opt_out_must_be_whole_message(self):
        assert not is_noise("please stop")
        assert not is_noise("td ameritrade")

    @pytest.mark.parametrize("w", ["👍", "👍👍", "!!!", "。。。", " 👍 ", ""])
    def test_emoji_punct_only(self, w):
        assert is_noise(w)

    def test_normal_and_mixed(self):
        assert not is_noise("你好")
        assert not is_noise("👍 thanks")
        assert not is_noise("123")

    def test_attachment_only_not_noise(self):
        assert not is_noise("", has_attachments=True)
        assert not is_noise("👍", has_attachments=True)


class TestDecide:
    def test_member_forwarded(self):
        assert _decide(DMMirrorState()) == "member"

    def test_reply_within_window(self):
        s = DMMirrorState()
        _decide(s, message_id=1, now=1000.0)
        assert _decide(s, message_id=2, author_id=BOT, author_is_bot=True, now=1000.0 + 29 * 60) == "bot"

    def test_reply_after_window_is_proactive(self):
        s = DMMirrorState()
        _decide(s, message_id=1, now=1000.0)
        assert _decide(s, message_id=2, author_id=BOT, author_is_bot=True, now=1000.0 + 31 * 60) is None

    def test_proactive_without_member_message(self):
        assert _decide(DMMirrorState(), author_id=BOT, author_is_bot=True) is None

    def test_other_bot_ignored(self):
        s = DMMirrorState()
        _decide(s, message_id=1)
        assert _decide(s, message_id=2, author_id=999, author_is_bot=True) is None

    @pytest.mark.parametrize("noise", ["STOP", "👍"])
    def test_noise_not_forwarded_but_opens_window(self, noise):
        s = DMMirrorState()
        assert _decide(s, message_id=1, content=noise) is None
        assert _decide(s, message_id=2, author_id=BOT, author_is_bot=True) == "bot"

    def test_window_is_per_channel(self):
        s = DMMirrorState()
        _decide(s, message_id=1, channel_id=CH)
        assert _decide(s, message_id=2, channel_id=CH + 1, author_id=BOT, author_is_bot=True) is None

    def test_owner_dm_excluded(self):
        s = DMMirrorState()
        assert _decide(s, author_id=OWNER, recipient_id=OWNER) is None
        # bot message in the owner's DM (e.g. our own forwarded copy)
        _decide(s, message_id=5, channel_id=CH + 2, recipient_id=MEMBER)
        assert _decide(s, message_id=6, channel_id=CH + 2, author_id=BOT,
                       author_is_bot=True, recipient_id=OWNER) is None

    def test_dedupe(self):
        s = DMMirrorState()
        assert _decide(s, message_id=7) == "member"
        assert _decide(s, message_id=7) is None

    def test_seen_set_bounded(self, monkeypatch):
        monkeypatch.setattr(dm_mirror, "SEEN_MAX", 10)
        s = DMMirrorState()
        for i in range(50):
            s.seen_before(i)
        assert len(s._seen) == 10
        assert not s.seen_before(0)  # evicted long ago


class TestFormat:
    def test_toronto_time_and_attachments(self):
        # 2026-07-01 16:00 UTC == 12:00 EDT
        ts = datetime(2026, 7, 1, 16, 0, tzinfo=timezone.utc)
        out = format_mirror(direction="member", display_name="Disp", username="uname",
                            content="hi", attachment_urls=["https://x/a.png"], created_at=ts)
        assert "Disp (@uname)" in out
        assert "2026-07-01 12:00:00 EDT" in out
        assert "hi" in out and "https://x/a.png" in out

    def test_winter_time_and_long_clip(self):
        ts = datetime(2026, 1, 1, 17, 0, tzinfo=timezone.utc)
        out = format_mirror(direction="bot", display_name="D", username="u",
                            content="x" * 5000, attachment_urls=[], created_at=ts)
        assert "12:00:00 EST" in out
        assert len(out) <= 2000


class TestEmbedFallback:
    TS = datetime(2026, 7, 1, 16, 0, tzinfo=timezone.utc)
    EMB = [("Title", "Desc", [("F1", "V1"), ("F2", "V2")])]

    def _fmt(self, content, embeds=EMB):
        return format_mirror(direction="bot", display_name="D", username="u",
                             content=content, attachment_urls=[], created_at=self.TS,
                             embeds=embeds)

    def test_embed_only_included(self):
        out = self._fmt("")
        assert "Title\nDesc\nF1: V1\nF2: V2" in out

    def test_thin_content_gets_embed(self):
        out = self._fmt("👍")
        assert "👍" in out and "Desc" in out

    def test_real_content_ignores_embed(self):
        out = self._fmt("real answer")
        assert "real answer" in out and "Desc" not in out

    def test_embed_clipped(self):
        out = self._fmt("", [(None, "x" * 5000, [])])
        assert len(out) <= 2000

    def test_embed_text_helper(self):
        assert dm_mirror.embed_text([(None, None, [])]) == ""
        assert dm_mirror.embed_text([("T", None, [("n", "")])]) == "T\nn"


# ── listener wiring ───────────────────────────────────────────────────────

def _make_listener(monkeypatch):
    from bot import listener as lst
    monkeypatch.setattr(lst, "OWNER_USER_ID", OWNER)
    monkeypatch.setattr(lst, "DM_MIRROR_ENABLED", True)
    obj = lst.MessageListener.__new__(lst.MessageListener)
    obj.bot = MagicMock()
    obj.bot.user.id = BOT
    owner = MagicMock()
    owner.send = AsyncMock()
    obj.bot.get_user.return_value = owner
    obj._bg_tasks = set()
    obj._dm_mirror_state = DMMirrorState()
    return obj, owner


def _dm_msg(mid, author_id=MEMBER, bot=False, recipient_id=MEMBER, content="hello"):
    ch = MagicMock(spec=discord.DMChannel)
    ch.id = CH
    ch.recipient = MagicMock()
    ch.recipient.id = recipient_id
    ch.recipient.name = "uname"
    ch.recipient.display_name = "Disp"
    m = MagicMock()
    m.id = mid
    m.guild = None
    m.channel = ch
    m.author.id = author_id
    m.author.bot = bot
    m.author.name = "uname"
    m.author.display_name = "Disp"
    m.content = content
    m.attachments = []
    m.embeds = []
    m.created_at = datetime(2026, 7, 1, 16, 0, tzinfo=timezone.utc)
    return m


async def _drain(obj):
    await asyncio.gather(*list(obj._bg_tasks))


async def test_listener_forwards_member_then_reply(monkeypatch):
    obj, owner = _make_listener(monkeypatch)
    obj._maybe_mirror_dm(_dm_msg(1))
    obj._maybe_mirror_dm(_dm_msg(2, author_id=BOT, bot=True, content="answer"))
    await _drain(obj)
    assert owner.send.await_count == 2


async def test_listener_skips_proactive_and_owner(monkeypatch):
    obj, owner = _make_listener(monkeypatch)
    obj._maybe_mirror_dm(_dm_msg(1, author_id=BOT, bot=True))
    obj._maybe_mirror_dm(_dm_msg(2, author_id=OWNER, recipient_id=OWNER))
    guild_msg = _dm_msg(3)
    guild_msg.channel = MagicMock(spec=discord.TextChannel)
    obj._maybe_mirror_dm(guild_msg)
    await _drain(obj)
    owner.send.assert_not_awaited()


async def test_listener_disabled_flag(monkeypatch):
    obj, owner = _make_listener(monkeypatch)
    monkeypatch.setattr("bot.listener.DM_MIRROR_ENABLED", False)
    obj._maybe_mirror_dm(_dm_msg(1))
    assert not obj._bg_tasks


async def test_listener_swallows_errors(monkeypatch):
    obj, owner = _make_listener(monkeypatch)
    obj._dm_mirror_state = None  # forces an exception in setup
    obj._maybe_mirror_dm(_dm_msg(1))  # must not raise
    obj._dm_mirror_state = DMMirrorState()
    owner.send.side_effect = RuntimeError("closed")
    obj._maybe_mirror_dm(_dm_msg(2))
    await _drain(obj)  # send failure only logs


# ── /dm_history ───────────────────────────────────────────────────────────

def _interaction(uid):
    i = MagicMock()
    i.user.id = uid
    i.response.send_message = AsyncMock()
    i.response.defer = AsyncMock()
    i.followup.send = AsyncMock()
    return i


def _hist_msg(minute, text, name="Disp"):
    m = MagicMock()
    m.created_at = datetime(2026, 7, 1, 16, minute, tzinfo=timezone.utc)
    m.author.display_name = name
    m.content = text
    e = MagicMock()
    e.title, e.description = None, None
    m.embeds = [e]
    m.attachments = []
    return m


def _user_with(msgs=None, exc=None):
    u = MagicMock()
    u.display_name = "Disp"
    dm = MagicMock()

    async def hist(limit):
        if exc:
            raise exc
        for m in msgs:
            yield m

    dm.history = MagicMock(side_effect=lambda limit: hist(limit))
    u.create_dm = AsyncMock(return_value=dm)
    return u, dm


def _cmd():
    from bot.commands import PromotionCommands
    return PromotionCommands(MagicMock()).dm_history_cmd.callback


async def test_dm_history_owner_gate(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(MEMBER)
    u, _ = _user_with([])
    cog = MagicMock()
    await _cmd()(cog, i, u)
    i.response.send_message.assert_awaited_once()
    assert i.response.send_message.await_args.kwargs["ephemeral"] is True
    i.response.defer.assert_not_awaited()
    u.create_dm.assert_not_awaited()


async def test_dm_history_renders_chronologically_and_clamps(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(OWNER)
    u, dm = _user_with([_hist_msg(5, "second"), _hist_msg(1, "first")])
    await _cmd()(MagicMock(), i, u, limit=9999)
    dm.history.assert_called_once_with(limit=100)
    i.response.defer.assert_awaited_once_with(ephemeral=True)
    sent = i.followup.send.await_args
    body = sent.args[0]
    assert body.index("first") < body.index("second")
    assert "12:01:00 EDT" in body and "共 2 条" in body
    assert sent.kwargs["ephemeral"] is True


async def test_dm_history_long_goes_to_file(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(OWNER)
    u, _ = _user_with([_hist_msg(1, "y" * 1000), _hist_msg(2, "z" * 1000)])
    await _cmd()(MagicMock(), i, u)
    kw = i.followup.send.await_args.kwargs
    assert isinstance(kw["file"], discord.File) and kw["ephemeral"] is True
    assert "共 2 条" in i.followup.send.await_args.args[0]


async def test_dm_history_empty_and_error(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    for u in (_user_with([])[0], _user_with(exc=discord.Forbidden(MagicMock(), "no"))[0]):
        i = _interaction(OWNER)
        await _cmd()(MagicMock(), i, u)
        assert "没有" in i.followup.send.await_args.args[0]


async def test_dm_history_limit_floor(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(OWNER)
    u, dm = _user_with([])
    await _cmd()(MagicMock(), i, u, limit=-5)
    dm.history.assert_called_once_with(limit=1)


async def test_dm_history_fails_closed_when_owner_unset(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", 0)
    # a user whose id is 0 must not match an unconfigured owner either
    for uid in (MEMBER, 0):
        i = _interaction(uid)
        u, _ = _user_with([])
        await _cmd()(MagicMock(), i, u)
        i.response.send_message.assert_awaited_once()
        assert i.response.send_message.await_args.kwargs["ephemeral"] is True
        i.response.defer.assert_not_awaited()
        u.create_dm.assert_not_awaited()


def test_dm_history_available_in_dms_and_not_permission_gated():
    from bot.commands import PromotionCommands
    cmd = PromotionCommands.dm_history_cmd
    ctx = cmd.allowed_contexts
    assert ctx.guild and ctx.dm_channel and ctx.private_channel
    assert cmd.default_permissions is None


def test_global_payload_only_dm_history():
    from discord import app_commands
    from bot.commands import PromotionCommands, build_global_dm_history_payload
    real = PromotionCommands.dm_history_cmd
    real_tree = app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    cmd = app_commands.Command(
        name="dm_history", description="d", callback=real.callback,
    )
    cmd.allowed_contexts = real.allowed_contexts
    cmd.allowed_installs = real.allowed_installs
    real_tree.add_command(cmd)
    payload = build_global_dm_history_payload(real_tree)
    assert len(payload) == 1 and payload[0]["name"] == "dm_history"
    assert payload[0]["contexts"] == [0, 1, 2]
    assert payload[0]["integration_types"] == [0]
    assert payload[0].get("default_member_permissions") is None
    empty = app_commands.CommandTree(discord.Client(intents=discord.Intents.none()))
    assert build_global_dm_history_payload(empty) == []


async def test_listener_mirror_fails_closed_when_owner_unset(monkeypatch):
    obj, owner = _make_listener(monkeypatch)
    monkeypatch.setattr("bot.listener.OWNER_USER_ID", 0)
    obj._maybe_mirror_dm(_dm_msg(1))
    obj._maybe_mirror_dm(_dm_msg(2, author_id=BOT, bot=True, content="answer"))
    assert not obj._bg_tasks
    owner.send.assert_not_awaited()
    obj.bot.get_user.assert_not_called()
    obj.bot.fetch_user.assert_not_called()


# ── review label ──────────────────────────────────────────────────────────

def test_review_channel_label():
    from bot.review import channel_label
    dm = MagicMock(spec=discord.DMChannel)
    dm.id = 5
    assert channel_label(dm) == "私信 (DM)"
    tc = MagicMock(spec=discord.TextChannel)
    tc.id = 42
    assert channel_label(tc) == "<#42>"


async def test_listener_mirrors_embed_only_bot_reply(monkeypatch):
    obj, owner = _make_listener(monkeypatch)
    obj._maybe_mirror_dm(_dm_msg(1))
    reply = _dm_msg(2, author_id=BOT, bot=True, content="")
    emb = MagicMock()
    emb.title, emb.description = "EmbTitle", "EmbDesc"
    field = MagicMock()
    field.name, field.value = "fn", "fv"
    emb.fields = [field]
    reply.embeds = [emb]
    obj._maybe_mirror_dm(reply)
    await _drain(obj)
    sent = owner.send.await_args_list[1].args[0]
    assert "EmbTitle" in sent and "EmbDesc" in sent and "fn: fv" in sent
