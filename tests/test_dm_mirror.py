"""Tests for the DM mirror (bot/dm_mirror.py), listener wiring, /dm_history, review label."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from bot import dm_mirror
from bot.dm_mirror import DMMirrorState, format_mirror, is_noise

OWNER = 111


@pytest.fixture(autouse=True)
def _isolated_id_lists(tmp_path, monkeypatch):
    """Never touch real data/ files from these tests."""
    monkeypatch.setattr(dm_mirror, "DM_RECENT_FILE", str(tmp_path / "dm_recent.json"))
    monkeypatch.setattr(dm_mirror, "DM_QUERIED_FILE", str(tmp_path / "dm_history_queried.json"))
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


def _cog_for(u):
    """Cog whose bot resolves the string '777' to user object ``u``."""
    cog = MagicMock()
    cog.bot.guilds = []
    cog.bot.get_user = MagicMock(return_value=u)
    cog.bot.fetch_user = AsyncMock(return_value=u)
    return cog


async def test_dm_history_owner_gate(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(MEMBER)
    u, _ = _user_with([])
    cog = _cog_for(u)
    await _cmd()(cog, i, "777")
    cog.bot.get_user.assert_not_called()
    cog.bot.fetch_user.assert_not_awaited()
    i.response.send_message.assert_awaited_once()
    assert i.response.send_message.await_args.kwargs["ephemeral"] is True
    i.response.defer.assert_not_awaited()
    u.create_dm.assert_not_awaited()


async def test_dm_history_renders_chronologically_and_clamps(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(OWNER)
    u, dm = _user_with([_hist_msg(5, "second"), _hist_msg(1, "first")])
    await _cmd()(_cog_for(u), i, "777", limit=9999)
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
    await _cmd()(_cog_for(u), i, "777")
    kw = i.followup.send.await_args.kwargs
    assert isinstance(kw["file"], discord.File) and kw["ephemeral"] is True
    assert "共 2 条" in i.followup.send.await_args.args[0]


async def test_dm_history_empty_and_error(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    for u in (_user_with([])[0], _user_with(exc=discord.Forbidden(MagicMock(), "no"))[0]):
        i = _interaction(OWNER)
        await _cmd()(_cog_for(u), i, "777")
        assert "没有" in i.followup.send.await_args.args[0]


async def test_dm_history_limit_floor(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(OWNER)
    u, dm = _user_with([])
    await _cmd()(_cog_for(u), i, "777", limit=-5)
    dm.history.assert_called_once_with(limit=1)


async def test_dm_history_fails_closed_when_owner_unset(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", 0)
    # a user whose id is 0 must not match an unconfigured owner either
    for uid in (MEMBER, 0):
        i = _interaction(uid)
        u, _ = _user_with([])
        cog = _cog_for(u)
        await _cmd()(cog, i, "777")
        cog.bot.get_user.assert_not_called()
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
    user_opt = next(o for o in payload[0]["options"] if o["name"] == "user")
    assert user_opt["type"] == 3 and user_opt["autocomplete"] is True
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


# ── /dm_history member search + resolution ────────────────────────────────

def _member(uid, name, display=None, nick=None, global_name=None, bot=False):
    m = MagicMock()
    m.id, m.name = uid, name
    m.display_name = display or nick or global_name or name
    m.nick, m.global_name = nick, global_name
    m.bot = bot
    return m


def _guild(*members):
    g = MagicMock()
    g.members = list(members)
    return g


def _ac_cog(*guilds):
    cog = MagicMock()
    cog.bot.guilds = list(guilds)
    return cog


async def _ac(cog, uid, text):
    from bot.commands import PromotionCommands
    fn = PromotionCommands.dm_history_user_autocomplete
    return await fn(cog, _interaction(uid), text)


async def test_autocomplete_by_display_name_and_username(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    cog = _ac_cog(_guild(_member(1, "alice99", global_name="Alice W"), _member(2, "bob")))
    res = await _ac(cog, OWNER, "alice w")  # case-insensitive display name
    assert [(c.name, c.value) for c in res] == [("Alice W (@alice99)", "1")]
    res = await _ac(cog, OWNER, "BOB")  # username
    assert [(c.name, c.value) for c in res] == [("bob (@bob)", "2")]
    assert isinstance(res[0].value, str)


async def test_autocomplete_prefix_before_contains(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    cog = _ac_cog(_guild(_member(1, "xxtom"), _member(2, "tomato"), _member(3, "atom")))
    res = await _ac(cog, OWNER, "tom")
    assert [c.value for c in res][0] == "2"
    assert {c.value for c in res} == {"1", "2", "3"}


async def test_autocomplete_max_25_and_name_truncated(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    ms = [_member(i, f"user{i}") for i in range(1, 60)]
    ms.append(_member(999, "userlong", display="u" * 150))
    res = await _ac(_ac_cog(_guild(*ms)), OWNER, "user")
    assert len(res) == 25
    res = await _ac(_ac_cog(_guild(_member(999, "userlong", display="u" * 150))), OWNER, "u")
    assert len(res[0].name) <= 100


async def test_autocomplete_non_owner_empty_and_empty_input(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    cog = _ac_cog(_guild(_member(1, "alice")))
    assert await _ac(cog, MEMBER, "alice") == []
    assert await _ac(cog, OWNER, "") == []


async def test_autocomplete_dedupes_across_guilds(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    a = _member(1, "alice")
    res = await _ac(_ac_cog(_guild(a), _guild(_member(1, "alice"), _member(2, "alina"))), OWNER, "ali")
    assert sorted(c.value for c in res) == ["1", "2"]


def _bot(*members, user=None, fetch=None):
    bot = MagicMock()
    bot.guilds = [_guild(*members)]
    bot.get_user = MagicMock(return_value=user)
    bot.fetch_user = AsyncMock(return_value=fetch, side_effect=None if fetch else discord.NotFound(MagicMock(), "x"))
    return bot


async def test_resolve_by_id_username_display():
    from bot.dm_mirror import resolve_member
    a = _member(1, "alice", global_name="Alice W")
    b = _member(2, "bob")
    bot = _bot(a, b)
    assert await resolve_member(bot, "1") is a
    assert await resolve_member(bot, "@Alice") is a
    assert await resolve_member(bot, "bob") is b
    assert await resolve_member(bot, "alice w") is a


async def test_resolve_id_falls_back_to_get_user_then_fetch():
    from bot.dm_mirror import resolve_member
    u = MagicMock()
    assert await resolve_member(_bot(user=u), "55") is u
    f = MagicMock()
    bot = _bot(fetch=f)
    assert await resolve_member(bot, "55") is f
    assert await resolve_member(_bot(), "55") is None  # fetch fails


async def test_resolve_ambiguous_display_name_not_guessed():
    from bot.dm_mirror import resolve_member
    bot = _bot(_member(1, "a1", global_name="Same"), _member(2, "a2", global_name="Same"))
    assert await resolve_member(bot, "Same") is None
    assert await resolve_member(bot, "@a2") is not None
    assert await resolve_member(bot, "") is None


async def test_dm_history_not_found_replies_ephemeral(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(OWNER)
    cog = MagicMock()
    cog.bot = _bot()
    await _cmd()(cog, i, "nobody")
    sent = i.followup.send.await_args
    assert "找不到" in sent.args[0] and "@用户名" in sent.args[0]
    assert sent.kwargs["ephemeral"] is True


async def test_dm_history_resolves_typed_username(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    i = _interaction(OWNER)
    u, dm = _user_with([_hist_msg(1, "hi")])
    u.id, u.name = 5, "carol"
    cog = MagicMock()
    cog.bot = _bot(u)
    await _cmd()(cog, i, "@carol")
    u.create_dm.assert_awaited_once()
    assert "hi" in i.followup.send.await_args.args[0]


def test_search_members_excludes_bots():
    guilds = [_guild(_member(1, "helper_bot", bot=True), _member(2, "helper"))]
    assert [v for _, v in dm_mirror.search_members(guilds, "helper")] == ["2"]


def test_search_members_numeric_id_prefix_ranking():
    guilds = [_guild(_member(123456, "zed"), _member(9, "x123y"), _member(12399, "123abc"),
                     _member(777, "other"))]
    res = [v for _, v in dm_mirror.search_members(guilds, "123")]
    # name prefix first, then id prefix, then substring
    assert res == ["12399", "123456", "9"]


async def test_resolve_mention_formats():
    from bot.dm_mirror import resolve_member
    a = _member(123456, "alice")
    bot = _bot(a)
    assert await resolve_member(bot, "<@123456>") is a
    assert await resolve_member(bot, " <@!123456> ") is a
    u = MagicMock()
    assert await resolve_member(_bot(user=u), "<@999>") is u


# ── three-tier autocomplete ordering ───────────────────────────────────────


def _vals(res):
    return [v for _, v in res]


def test_search_tiers_queried_then_paid_then_stranger():
    ms = [_member(1, "amy_stranger"), _member(2, "amy_paid"), _member(3, "amy_queried"),
          _member(4, "amy_both")]
    paid = lambda m: m.id in (2, 4)  # noqa: E731
    res = dm_mirror.search_members([_guild(*ms)], "amy", is_paid=paid, queried_ids=[4, 3])
    assert _vals(res) == ["4", "3", "2", "1"]  # queried (recency) > paid > stranger


def test_search_match_quality_within_group_and_group_beats_quality():
    ms = [_member(1, "zzamy"), _member(2, "amyb"), _member(3, "amya"), _member(4, "xamy")]
    # all strangers: prefix (alphabetical) before substring (alphabetical)
    res = dm_mirror.search_members([_guild(*ms)], "amy")
    assert _vals(res) == ["3", "2", "4", "1"]
    # a queried substring match still outranks stranger prefix matches
    res = dm_mirror.search_members([_guild(*ms)], "amy", queried_ids=[4])
    assert _vals(res)[0] == "4"


def test_search_queried_group_same_tier_by_recency_not_alpha():
    ms = [_member(1, "amy_a"), _member(2, "amy_b"), _member(3, "amy_c")]
    res = dm_mirror.search_members([_guild(*ms)], "amy", queried_ids=[3, 1, 2])
    assert _vals(res) == ["3", "1", "2"]


def test_search_queried_group_prefix_before_substring():
    ms = [_member(1, "xamy"), _member(2, "amy")]
    res = dm_mirror.search_members([_guild(*ms)], "amy", queried_ids=[1, 2])
    assert _vals(res) == ["2", "1"]


def test_search_single_letter_returns_candidates():
    res = dm_mirror.search_members([_guild(_member(1, "alice"), _member(2, "bob"))], "a")
    assert _vals(res) == ["1"]


def test_labels_marks():
    m = _member(1, "al", global_name="Al")
    assert dm_mirror.member_choice_label(m) == "Al (@al)"
    assert dm_mirror.member_choice_label(m, paid=True) == "Al (@al) 🌲会员"
    assert dm_mirror.member_choice_label(m, queried=True) == "Al (@al) 🕘查过"
    assert dm_mirror.member_choice_label(m, paid=True, queried=True) == "Al (@al) 🕘查过 🌲会员"


def test_label_truncation_keeps_markers():
    m = _member(1, "n" * 80, global_name="D" * 80)
    label = dm_mirror.member_choice_label(m, paid=True, queried=True)
    assert len(label) <= 100
    assert label.endswith(" 🕘查过 🌲会员") and "…" in label
    assert len(dm_mirror.member_choice_label(m)) <= 100


def test_search_labels_per_tier():
    ms = [_member(1, "amy1"), _member(2, "amy2"), _member(3, "amy3")]
    res = dm_mirror.search_members([_guild(*ms)], "amy", is_paid=lambda m: m.id in (2, 3), queried_ids=[3])
    assert [n for n, _ in res] == ["amy3 (@amy3) 🕘查过 🌲会员", "amy2 (@amy2) 🌲会员", "amy1 (@amy1)"]


# ── persisted lists ────────────────────────────────────────────────────────


def test_queried_persist_refresh_and_cap():
    dm_mirror.record_queried(1, now=1)
    dm_mirror.record_queried(2, now=2)
    dm_mirror.record_queried(1, now=3)  # refresh -> front, no dup
    assert dm_mirror.load_queried() == [1, 2]
    for i in range(100, 160):
        dm_mirror.record_queried(i)
    got = dm_mirror.load_queried()
    assert len(got) == 50 and got[0] == 159 and 1 not in got


def test_recent_dm_persist_refresh_and_cap():
    dm_mirror.record_recent_dm(1, now=1)
    dm_mirror.record_recent_dm(2, now=2)
    dm_mirror.record_recent_dm(1, now=3)
    assert dm_mirror.load_recent_dm() == [1, 2]
    for i in range(100, 160):
        dm_mirror.record_recent_dm(i)
    assert len(dm_mirror.load_recent_dm()) == 50


def test_lists_independent_and_store_only_id_and_ts(tmp_path):
    import json
    dm_mirror.record_queried(5, now=9)
    assert dm_mirror.load_recent_dm() == []
    raw = json.load(open(dm_mirror.DM_QUERIED_FILE))
    assert raw == [{"id": 5, "ts": 9}]


def test_lists_missing_or_corrupt_degrade(monkeypatch, tmp_path):
    assert dm_mirror.load_queried() == [] and dm_mirror.load_recent_dm() == []
    for path, load, rec in ((dm_mirror.DM_QUERIED_FILE, dm_mirror.load_queried, dm_mirror.record_queried),
                            (dm_mirror.DM_RECENT_FILE, dm_mirror.load_recent_dm, dm_mirror.record_recent_dm)):
        open(path, "w").write("{not json")
        assert load() == []
        rec(7)  # overwrites the corrupt file, no raise
        assert load() == [7]
        open(path, "w").write('[{"id": "x"}, {"nope": 1}, {"id": 3}]')
        assert load() == [3]
    monkeypatch.setattr(dm_mirror, "atomic_json_write", MagicMock(side_effect=OSError("disk")))
    dm_mirror.record_queried(1)  # must not raise


# ── empty input ────────────────────────────────────────────────────────────


def test_empty_input_order_queried_recent_paid_dedup():
    ms = [_member(1, "q1"), _member(2, "r2"), _member(3, "p3"), _member(4, "s4"),
          _member(5, "paidq"), _member(6, "p1")]
    paid = lambda m: m.id in (3, 5, 6)  # noqa: E731
    res = dm_mirror.search_members([_guild(*ms)], "", is_paid=paid,
                                   recent_ids=[2, 1, 99, 5], queried_ids=[5, 1])
    # queried (5,1) -> recent not queried (2; 99 not cached) -> paid alpha (p1, p3)
    assert _vals(res) == ["5", "1", "2", "6", "3"]
    assert res[0][0].endswith("🕘查过 🌲会员")


def test_empty_input_fills_to_25_and_skips_bots():
    ms = [_member(i, f"m{i:03d}") for i in range(1, 41)] + [_member(900, "bot", bot=True)]
    res = dm_mirror.search_members([_guild(*ms)], "  ", is_paid=lambda m: True,
                                   recent_ids=[900], queried_ids=[900, 40])
    assert len(res) == 25 and len(set(_vals(res))) == 25
    assert _vals(res)[0] == "40" and "900" not in _vals(res)


def test_empty_input_no_data_returns_empty():
    assert dm_mirror.search_members([_guild(_member(1, "a"))], "") == []


# ── command wiring ─────────────────────────────────────────────────────────


async def test_dm_history_records_queried_on_success_only(monkeypatch):
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    cog = MagicMock()
    # not found -> not recorded
    cog.bot = _bot()
    await _cmd()(cog, _interaction(OWNER), "nobody")
    assert dm_mirror.load_queried() == []
    # fetch error -> not recorded
    bad, _ = _user_with(exc=RuntimeError("boom"))
    bad.id, bad.name = 8, "bad"
    cog.bot = _bot(bad)
    await _cmd()(cog, _interaction(OWNER), "@bad")
    assert dm_mirror.load_queried() == []
    # success -> recorded; second lookup of another, then refresh
    for uid, name in ((5, "carol"), (6, "dave"), (5, "carol")):
        u, _ = _user_with([_hist_msg(1, "hi")])
        u.id, u.name = uid, name
        cog.bot = _bot(u)
        await _cmd()(cog, _interaction(OWNER), f"@{name}")
    assert dm_mirror.load_queried() == [5, 6]


async def test_autocomplete_passes_queried_and_blocks_non_owner(monkeypatch):
    from bot.commands import PromotionCommands
    monkeypatch.setattr("bot.commands.OWNER_USER_ID", OWNER)
    dm_mirror.record_queried(2)
    cog = MagicMock()
    cog.bot.guilds = [_guild(_member(1, "amy1"), _member(2, "amy2"))]
    ac = PromotionCommands.dm_history_user_autocomplete
    got = await ac(cog, _interaction(OWNER), "a")
    assert [c.value for c in got] == ["2", "1"] and "🕘查过" in got[0].name
    assert await ac(cog, _interaction(999), "a") == []
